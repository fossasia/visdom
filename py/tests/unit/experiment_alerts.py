#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Tests for metric alert rules: the grammar, the fold, and the record.

A rule is three separable things, and they are tested separately here. The
*grammar* is what turns ``"> 2.0"`` into an operator and a number, and is the
only place user text is read. The *fold* is what decides whether an
observation fires a rule, and is a pure function of the rule's own state --
never of the metric history, which is the property that lets it run on the
event loop beside the append. The *record* is where rules live, which is the
experiment, so that a restart finds the streak it left off at.

The store tests assert the fourth thing, which is the one a reader is most
likely to doubt: that evaluating a rule reads no environment. A rule is
evaluated inside the one read-append-write ``log_metrics`` already makes, so
the datastore handed to it here raises on every call it could make.
"""

import builtins
import json
import math
import sys

import pytest

from visdom.data_model import JSONStore
from visdom.data_model.base import DataStore
from visdom.experiments import ExperimentStore
from visdom.experiments.alerts import (
    ACTION_TOAST,
    Alert,
    AlertEvent,
    build_alert,
    condition_name,
    DEFAULT_PATIENCE,
    describe,
    evaluate,
    GOAL_MAX,
    MAX_ALERTS_PER_ENV,
    observe,
    parse_condition,
)
from visdom.experiments.models import Experiment, Metric, STATUS_FINISHED

pytestmark = pytest.mark.unit


class Record:
    """The least an ``evaluate`` caller can be: something holding rules."""

    def __init__(self, *alerts):
        self.alerts = list(alerts)


def _refuse(name):
    """A ``DataStore`` method that fails rather than answering."""

    def method(self, *args, **kwargs):
        raise AssertionError("the alert path reached storage: {0}".format(name))

    method.__name__ = name
    return method


class ExplodingStore(DataStore):
    """A ``DataStore`` whose every operation fails.

    The alert fold runs where the server already has the environment in hand.
    Anything that went looking for it again would be reading a file on the
    event loop, which is the one thing this feature must not do -- and a
    store that raises turns that from a performance regression nobody
    measures into a failed test.
    """


# Filled in rather than spelled out: thirteen abstract methods are thirteen
# places to forget the refusal, and the point is that *nothing* answers.
for _abstract in sorted(DataStore.__abstractmethods__):
    setattr(ExplodingStore, _abstract, _refuse(_abstract))
ExplodingStore.__abstractmethods__ = frozenset()


def live_store(env):
    """A store over one in-memory env, with no storage behind it at all.

    The same shape the server builds for every metadata write: the env is
    served from memory and the write is somebody else's job.
    """
    written = []
    store = ExperimentStore(
        ExplodingStore(),
        env_provider=lambda _eid, _env=env: _env,
        persist=lambda eid, env_data: written.append(eid),
    )
    return store, written


# CPython's own default. Pinned by the fixture below rather than assumed,
# because it is settable per interpreter -- PYTHONINTMAXSTRDIGITS=0 removes the
# limit outright -- and two tests here are about what happens when an operand
# runs past it. Without the pin they would pass or fail on the environment
# rather than on the code, and a build that removed the limit would read the
# padded operand exactly and report a bug that is not there.
DEFAULT_INT_MAX_STR_DIGITS = 4300


@pytest.fixture
def int_digit_limit():
    """Pin the integer string conversion limit, and yield what it was pinned to.

    Yielded rather than hardcoded at the call site so the padding a test builds
    is always one digit past the limit actually in force. The limit is a
    CPython facility, so a build without it skips the two tests that read it --
    they are about that limit's interaction with ``float()``, and there is
    nothing to assert where it does not exist.
    """
    if not hasattr(sys, "set_int_max_str_digits"):
        pytest.skip("this interpreter has no integer string conversion limit")
    previous = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(DEFAULT_INT_MAX_STR_DIGITS)
    try:
        yield DEFAULT_INT_MAX_STR_DIGITS
    finally:
        sys.set_int_max_str_digits(previous)


# ------------------------------------------------------------------ grammar --


class TestParseCondition:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("> 2.0", (">", 2.0)),
            (">2.0", (">", 2.0)),
            ("  >   2  ", (">", 2.0)),
            ("< 0.5", ("<", 0.5)),
            ("== 0", ("==", 0.0)),
            ("> -1e-3", (">", -0.001)),
            ("nan", ("nan", None)),
            ("stalled", ("stalled", None)),
            ("NaN", ("nan", None)),
            ("NAN", ("nan", None)),
            ("Stalled", ("stalled", None)),
            (" STALLED ", ("stalled", None)),
        ],
    )
    def test_accepted_spellings(self, text, expected):
        assert parse_condition(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "   ",
            ">",
            "> ",
            "> abc",
            ">= 2.0",
            "<= 2.0",
            "!= 2.0",
            "= 2.0",
            "val_loss > 2.0",
            "2.0 >",
            "nan 2.0",
            "stalled 10",
            "NaN 2.0",
            "__import__('os')",
        ],
    )
    def test_refused_spellings(self, text):
        with pytest.raises(ValueError):
            parse_condition(text)

    def test_a_condition_is_never_evaluated(self, monkeypatch):
        # The refusal above is necessary but not sufficient: a grammar that
        # ran the text through eval() and then refused the result would pass
        # it too. This fails instead, because the probe records being called
        # and the condition is written as a call to it.
        called = []
        monkeypatch.setattr(
            builtins, "_visdom_alert_probe", called.append, raising=False
        )
        with pytest.raises(ValueError):
            parse_condition("> _visdom_alert_probe(1)")
        assert called == []

    @pytest.mark.parametrize("text", [">= 2.0", "<= 2.0", "!= 2.0"])
    def test_a_rejected_operator_is_named_in_the_message(self, text):
        # '>= 2.0' matches the '>' of a real condition first, which without
        # this would report '= 2.0' as not being a number and point its
        # author at the operand rather than at the operator.
        with pytest.raises(ValueError, match=text[:2]):
            parse_condition(text)

    def test_a_lone_equals_is_pointed_at_the_condition_that_exists(self):
        with pytest.raises(ValueError, match="== <number>"):
            parse_condition("= 2.0")

    @pytest.mark.parametrize("text", ["> inf", "> nan", "< -inf"])
    def test_a_threshold_has_to_be_finite(self, text):
        # float('nan') parses, and a rule comparing against it could never
        # match: every comparison with NaN is false. The 'nan' condition is
        # what that caller wanted.
        with pytest.raises(ValueError):
            parse_condition(text)

    def test_an_integer_operand_is_read_as_an_integer(self):
        # float('9007199254740993') is 9007199254740992.0 -- the integer
        # below the one written -- so reading every operand as a float would
        # hand back a rule watching a value its author never typed.
        condition, threshold = parse_condition("== 9007199254740993")
        assert (condition, threshold) == ("==", 9007199254740993)
        assert isinstance(threshold, int)

    @pytest.mark.parametrize("text", ["> 2.0", "< 0.5", "> -1e-3", "== 2."])
    def test_a_decimal_operand_is_still_read_as_a_float(self, text):
        assert isinstance(parse_condition(text)[1], float)

    def test_a_digit_padded_integer_is_refused_rather_than_rounded(
        self, int_digit_limit
    ):
        # int() refuses a run of digits longer than CPython's conversion
        # limit, and float() does not -- so leading zeros alone used to walk
        # an exact integer operand back into the rounding the test above
        # exists to prevent.
        padded = "0" * int_digit_limit + "9007199254740993"
        assert float(padded) != 9007199254740993
        with pytest.raises(ValueError):
            parse_condition("== " + padded)

    def test_a_grouped_integer_too_long_to_read_is_refused_too(self, int_digit_limit):
        # The same padding written with the digit separators Python allows.
        # They do not count toward the conversion limit, so int() refuses this
        # operand as well -- while float() reads it, and str.isdigit() says it
        # is not a run of digits at all. Recognising the separators is what
        # keeps the operand off the float path.
        padded = "0_" * int_digit_limit + "9007199254740993"
        assert float(padded) != 9007199254740993
        with pytest.raises(ValueError):
            parse_condition("== " + padded)

    @pytest.mark.parametrize("text", ["== 1_000", "> -1_000", "< +9_007_199"])
    def test_a_grouped_integer_short_enough_to_read_stays_exact(self, text):
        # The separators are part of the grammar int() reads, not a reason to
        # refuse: a grouped operand short enough to convert is the integer it
        # spells, with no rounding on the way in.
        threshold = parse_condition(text)[1]
        assert isinstance(threshold, int)
        assert threshold == int(text.split(" ", 1)[1])

    def test_an_integer_no_observation_could_reach_is_refused(self):
        # An integer operand is not bounded by float's range the way a
        # decimal one is -- '1e400' parses as an infinity and is refused
        # below -- so the width has to be refused rather than overflowed.
        with pytest.raises(ValueError):
            parse_condition("== {0}".format(10**400))

    @pytest.mark.parametrize("text", [None, 2.0, [">", 2.0], True])
    def test_a_condition_has_to_be_text(self, text):
        with pytest.raises(ValueError):
            parse_condition(text)

    @pytest.mark.parametrize(
        "text,expected",
        [(">", ">"), ("> 2.0", ">"), ("nan", "nan"), ("  stalled ", "stalled")],
    )
    def test_condition_name_takes_either_spelling(self, text, expected):
        assert condition_name(text) == expected

    def test_condition_name_still_refuses_nonsense(self):
        with pytest.raises(ValueError):
            condition_name("> abc")


# --------------------------------------------------------------------- rule --


class TestAlertValidation:
    def test_a_threshold_condition_needs_its_operand(self):
        with pytest.raises(ValueError):
            Alert(key="loss", condition=">")

    def test_a_shapeless_condition_refuses_an_operand(self):
        # Not ignored: a threshold beside 'nan' means its author expected it
        # to do something, and silently dropping it leaves them with a rule
        # that fires on a different thing than they wrote.
        with pytest.raises(ValueError):
            Alert(key="loss", condition="nan", threshold=2.0)

    @pytest.mark.parametrize("key", ["", "   ", None, 7])
    def test_a_rule_needs_a_metric(self, key):
        with pytest.raises(ValueError):
            Alert(key=key, condition="nan")

    def test_the_metric_name_is_kept_exactly_as_supplied(self):
        # A trimmed key would watch a name the series does not have.
        assert Alert(key="  val_loss  ", condition="nan").key == "  val_loss  "

    @pytest.mark.parametrize("for_steps", [0, -1, 1.5, True, "3"])
    def test_for_steps_must_be_a_positive_integer(self, for_steps):
        with pytest.raises(ValueError):
            build_alert("loss", "> 2.0", for_steps=for_steps)

    def test_for_steps_defaults_when_left_out(self):
        assert build_alert("loss", "> 2.0").for_steps == 1

    def test_for_steps_normalises_an_explicit_none(self):
        assert build_alert("loss", "> 2.0", for_steps=None).for_steps == 1

    def test_patience_defaults_only_for_the_stall_watch(self):
        assert build_alert("loss", "stalled").patience == DEFAULT_PATIENCE
        assert build_alert("loss", "> 2.0").patience is None

    @pytest.mark.parametrize("condition", ["> 2.0", "nan"])
    def test_patience_and_goal_are_refused_elsewhere(self, condition):
        with pytest.raises(ValueError):
            build_alert("loss", condition, patience=5)
        with pytest.raises(ValueError):
            build_alert("loss", condition, goal="max")

    def test_the_goal_defaults_to_minimising(self):
        # A loss is the metric people set a stall watch on first, and down is
        # better for it. An accuracy has to say so.
        assert build_alert("loss", "stalled").goal == "min"

    @pytest.mark.parametrize("goal", ["lower", "MIN", "", 0])
    def test_an_unknown_goal_is_refused(self, goal):
        with pytest.raises(ValueError):
            build_alert("loss", "stalled", goal=goal)

    @pytest.mark.parametrize("action", ["email", "toasted", "", 7])
    def test_an_unknown_action_is_refused(self, action):
        # An action nobody delivers is a rule configured to do nothing, which
        # is worse than a refusal: it looks armed on the record.
        with pytest.raises(ValueError):
            build_alert("loss", "nan", action=action)

    def test_the_action_defaults_to_the_toast(self):
        assert build_alert("loss", "nan", action=None).action == ACTION_TOAST

    def test_a_message_is_trimmed_and_bounded(self):
        assert build_alert("loss", "nan", message="  diverged  ").message == "diverged"
        with pytest.raises(ValueError):
            build_alert("loss", "nan", message="x" * 500)

    @pytest.mark.parametrize("message", [7, ["a"], {"a": 1}])
    def test_a_message_has_to_be_text(self, message):
        with pytest.raises(ValueError):
            build_alert("loss", "nan", message=message)

    def test_the_rule_identity_is_the_metric_and_the_condition(self):
        assert build_alert("loss", "> 2.0").rule_id == ("loss", ">")
        assert build_alert("loss", "> 9.0").rule_id == ("loss", ">")
        assert build_alert("loss", "stalled").rule_id != ("loss", ">")

    def test_a_rule_round_trips_through_its_dict(self):
        # Including the running state, which is the reason the state is on the
        # record at all: a restarted server has to find the streak it left.
        alert = build_alert("loss", "> 2.0", for_steps=3, message="too high")
        alert.streak, alert.fire_count, alert.last_fired_step = 3, 1, 42
        restored = Alert.from_dict(alert.to_dict())
        assert restored.to_dict() == alert.to_dict()
        assert (restored.streak, restored.fire_count) == (3, 1)

    def test_an_integer_threshold_survives_the_written_rule(self):
        alert = build_alert("count", "== 9007199254740993")
        assert alert.threshold == 9007199254740993
        assert isinstance(alert.threshold, int)

    def test_an_integer_threshold_survives_the_saved_rule(self):
        # Through JSON, which is what an environment is stored as: the
        # rounding the grammar avoids would otherwise be reapplied on every
        # load, so the rule would drift to the neighbouring integer and stay
        # there.
        alert = build_alert("count", "== 9007199254740993")
        restored = Alert.from_dict(json.loads(json.dumps(alert.to_dict())))
        assert restored.threshold == 9007199254740993
        assert isinstance(restored.threshold, int)
        assert restored.to_dict() == alert.to_dict()

    @pytest.mark.parametrize("pad", ["0", "0_"])
    def test_a_digit_padded_threshold_never_reaches_a_saved_rule(
        self, pad, int_digit_limit
    ):
        # The same operand through the written form a caller sends: refused
        # at build time, so no rounded threshold is ever stored to be read
        # back exactly on the next load. Both spellings of the padding, since
        # only one of them looks like a run of digits.
        with pytest.raises(ValueError):
            build_alert("count", "== " + pad * int_digit_limit + "9007199254740993")

    def test_a_remembered_best_is_not_rounded_at_load(self):
        # 'best' is an observation the record kept, and the stall watch
        # compares the next one against it.
        restored = Alert.from_dict(
            {"metric": "count", "condition": "stalled", "best": 9007199254740993}
        )
        assert restored.best == 9007199254740993

    def test_an_old_record_without_the_new_fields_still_loads(self):
        restored = Alert.from_dict({"metric": "loss", "condition": "nan"})
        assert restored.for_steps == 1
        assert restored.fire_count == 0

    def test_a_record_that_names_its_metric_as_key_keeps_its_state(self):
        rule = build_alert("loss", "> 2.0", for_steps=3)
        feed(rule, [2.5, 2.5, 2.5, 2.5], step=7)
        old = rule.to_dict()
        old["key"] = old.pop("metric")
        experiment = Experiment.from_dict({"env_id": "run", "alerts": [old]})
        [restored] = experiment.alerts
        assert (restored.key, restored.streak, restored.fire_count) == ("loss", 4, 1)
        assert experiment.to_dict()["alerts"] == [rule.to_dict()]
        assert feed(restored, [2.5]) == []

    @pytest.mark.parametrize("counter", ["streak", "fire_count", "since_best"])
    @pytest.mark.parametrize("value", ["3", -1, 1.5, True, None, float("nan")])
    def test_a_counter_has_to_be_a_whole_number_of_observations(self, counter, value):
        with pytest.raises(ValueError):
            Alert(key="loss", condition="nan", **{counter: value})

    def test_a_zero_counter_is_legal_where_a_zero_for_steps_is_not(self):
        assert Alert(key="loss", condition="nan", streak=0).streak == 0

    @pytest.mark.parametrize("field_name", ["best", "last_fired_at", "created_at"])
    @pytest.mark.parametrize("value", ["2.5", float("inf"), float("nan"), 10**400])
    def test_a_remembered_number_has_to_be_finite(self, field_name, value):
        with pytest.raises(ValueError):
            Alert(key="loss", condition="stalled", **{field_name: value})

    @pytest.mark.parametrize("value", ["42", 1.5, True])
    def test_the_step_a_rule_fired_at_has_to_be_whole(self, value):
        with pytest.raises(ValueError):
            Alert(key="loss", condition="nan", last_fired_step=value)

    def test_a_negative_step_is_the_callers_own_business(self):
        assert Alert(key="loss", condition="nan", last_fired_step=-5)

    def test_a_corrupted_record_is_refused_at_load(self):
        # An environment is a JSON file somebody can edit, and the state is
        # the half of a rule that comes back from it.
        with pytest.raises(ValueError):
            Alert.from_dict({"metric": "loss", "condition": "nan", "streak": "3"})
        with pytest.raises(ValueError):
            Alert.from_dict({"metric": "loss", "condition": "nan", "best": "low"})

    def test_a_blank_metric_name_is_still_refused(self):
        with pytest.raises(ValueError):
            Alert(key="   ", condition="nan")


class TestWebhookRules:
    """The url half of a rule: required by one action and refused by the other.

    None of this asks whether the server may *reach* the host -- that answer
    comes from the flags the server was started with, so it lives next to the
    request in ``visdom.server.webhooks`` and is tested there. What a rule
    owes on its own is a url that is a url.
    """

    def test_a_webhook_rule_keeps_its_url(self):
        alert = build_alert(
            "loss", "nan", action="webhook", url="  https://hooks.example.com/t  "
        )
        assert alert.action == "webhook"
        assert alert.url == "https://hooks.example.com/t"

    @pytest.mark.parametrize("url", [None, "", "   "])
    def test_a_webhook_rule_needs_a_url(self, url):
        with pytest.raises(ValueError):
            build_alert("loss", "nan", action="webhook", url=url)

    def test_a_toast_rule_refuses_a_url(self):
        # Like patience without a stall watch, a url that is never used.
        with pytest.raises(ValueError):
            build_alert("loss", "nan", url="https://hooks.example.com/t")

    def test_a_toast_rule_has_an_empty_url(self):
        assert build_alert("loss", "nan").url == ""
        assert build_alert("loss", "nan", url=None).url == ""
        assert build_alert("loss", "nan", url="").url == ""

    @pytest.mark.parametrize("url", [[], {}, 0, False, ()])
    def test_a_toast_rule_refuses_a_url_that_is_not_a_string(self, url):
        # Falsy, so a truth test would wave it through and store a list as the
        # url of a rule that posts nowhere.
        with pytest.raises(ValueError):
            build_alert("loss", "nan", url=url)

    @pytest.mark.parametrize(
        "url",
        [
            "file:///etc/passwd",
            "ftp://hooks.example.com/t",
            "javascript:alert(1)",
            "hooks.example.com/t",
        ],
    )
    def test_only_http_and_https_are_posted_to(self, url):
        with pytest.raises(ValueError):
            build_alert("loss", "nan", action="webhook", url=url)

    def test_credentials_in_a_url_are_refused(self):
        # https://hooks.example.com@attacker.example/ is a request to
        # attacker.example, and a secret on the experiment record besides.
        with pytest.raises(ValueError):
            build_alert(
                "loss",
                "nan",
                action="webhook",
                url="https://hooks.example.com@attacker.example/t",
            )

    @pytest.mark.parametrize(
        "url", ["https://", "https:///t", "http://[notanaddress]/t", "http://h:70000/"]
    )
    def test_a_url_the_stdlib_cannot_take_apart_is_refused(self, url):
        # A bad bracketed address and a bad port raise from an accessor.
        with pytest.raises(ValueError):
            build_alert("loss", "nan", action="webhook", url=url)

    def test_a_url_is_bounded(self):
        with pytest.raises(ValueError):
            build_alert(
                "loss",
                "nan",
                action="webhook",
                url="https://hooks.example.com/" + "t" * 2100,
            )

    def test_a_webhook_rule_round_trips_through_its_dict(self):
        alert = build_alert(
            "loss", "> 2.0", action="webhook", url="https://hooks.example.com/t"
        )
        restored = Alert.from_dict(alert.to_dict())
        assert restored.to_dict() == alert.to_dict()
        assert restored.url == "https://hooks.example.com/t"

    def test_a_record_written_before_webhooks_loads_with_no_url(self):
        assert Alert.from_dict({"metric": "loss", "condition": "nan"}).url == ""

    def test_a_stored_webhook_rule_with_a_bad_url_is_refused_on_load(self):
        # A hand-edited record must not become a request the server makes.
        with pytest.raises(ValueError):
            Alert.from_dict(
                {
                    "metric": "loss",
                    "condition": "nan",
                    "action": "webhook",
                    "url": "file:///etc/passwd",
                }
            )


# --------------------------------------------------------------------- fold --


def feed(alert, values, step=None):
    """Fold ``values`` in one at a time; return the steps at which it fired."""
    fired = []
    for index, value in enumerate(values):
        if observe(alert, value, step if step is not None else index):
            fired.append(index)
    return fired


class TestThresholdConditions:
    def test_over_fires_on_the_first_observation_over(self):
        assert feed(build_alert("loss", "> 2.0"), [1.0, 2.0, 2.5]) == [2]

    def test_under_and_equal(self):
        assert feed(build_alert("loss", "< 0.5"), [1.0, 0.4]) == [1]
        assert feed(build_alert("loss", "== 0"), [1.0, 0.0]) == [1]

    def test_the_threshold_itself_does_not_fire_a_strict_comparison(self):
        assert feed(build_alert("loss", "> 2.0"), [2.0, 2.0, 2.0]) == []

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), None, "2.5", True])
    def test_a_value_that_is_not_a_finite_number_never_crosses_a_threshold(self, value):
        # NaN in particular: every comparison against it is false, so a
        # diverged loss would slip past '> 2.0' unnoticed. That is what the
        # 'nan' condition is for, and the test below holds it to it.
        assert feed(build_alert("loss", "> 2.0"), [value]) == []

    def test_an_integer_too_wide_for_a_float_is_refused_rather_than_raising(self):
        # JSON puts no bound on integer length, so an observation can hold
        # one. float() and math.isfinite() both raise OverflowError on it,
        # which would come out of the request that logged the metric. No
        # threshold can be compared against it, and the stall watch neither
        # improves on it nor counts it; what catches it is 'nan', because an
        # integer that wide is a diverging accumulator logged as an int.
        assert feed(build_alert("loss", "> 2.0"), [10**400]) == []
        assert feed(build_alert("loss", "nan"), [10**400]) == [0]
        assert feed(build_alert("loss", "stalled", patience=1), [10**400, 1]) == []

    def test_an_overflowing_integer_does_not_re_arm_a_rule_that_fired(self):
        # The same rule as the diverged-observation case below, and the same
        # reason: the run that has gone over its threshold is the one that
        # starts overflowing, and re-arming on the overflow would spend a
        # second notification on it.
        alert = build_alert("loss", "> 2.0")
        assert feed(alert, [2.5, 10**400, 2.5]) == [0]
        assert (alert.streak, alert.fire_count) == (2, 1)

    def test_a_non_numeric_observation_breaks_a_streak(self):
        alert = build_alert("loss", "> 2.0", for_steps=2)
        assert feed(alert, [2.5, "paused", 2.5]) == []
        assert alert.streak == 1

    def test_an_integer_too_wide_for_a_float_is_a_diverged_observation(self):
        # It is arithmetic that ran past the finite range, the same as an
        # infinity: the nan watch catches it, and it does not break a streak.
        assert feed(build_alert("loss", "nan"), [10**400]) == [0]
        rule = build_alert("loss", "> 2.0")
        assert feed(rule, [3.0, 3.0, 10**400, 3.0]) == [0]
        assert rule.fire_count == 1

    @pytest.mark.parametrize(
        "value,crosses",
        [(9007199254740991, "<"), (9007199254740992, "=="), (9007199254740993, ">")],
    )
    @pytest.mark.parametrize("condition", [">", "==", "<"])
    def test_an_integer_a_float_cannot_hold_is_judged_exactly(
        self, value, crosses, condition
    ):
        # 9007199254740993 is the first integer a float cannot hold: made one
        # it *is* 9007199254740992, the threshold here. So a fold that
        # rounded the observation -- or a grammar that rounded the operand --
        # would have that observation fire '==' and miss '>', two rules
        # disagreeing about which side of one threshold it fell. All three
        # comparisons are asserted against all three integers because only
        # the pair of them shows the disagreement.
        alert = build_alert("count", "{0} 9007199254740992".format(condition))
        assert feed(alert, [value]) == ([0] if condition == crosses else [])

    def test_an_integer_observation_still_crosses_a_decimal_threshold(self):
        # The fold hands the comparison whichever kind of number arrived, so
        # the mixed pair has to still be judged -- Python compares an int
        # against a float exactly, which is what makes that safe.
        assert feed(build_alert("loss", "> 2.5"), [3]) == [0]
        assert feed(build_alert("loss", "< 2.5"), [2]) == [0]
        assert feed(build_alert("loss", "== 2.0"), [2]) == [0]


class TestNanCondition:
    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_every_non_finite_float_fires(self, value):
        assert feed(build_alert("loss", "nan"), [value]) == [0]

    def test_a_null_fires_too_because_that_is_what_crosses_the_wire(self):
        # The one that matters: standard JSON cannot spell a non-finite
        # number, so the client's encoder writes one as null. A condition
        # that only matched the float would be dead for every real client.
        assert feed(build_alert("loss", "nan"), [None]) == [0]

    @pytest.mark.parametrize("value", [0.0, -1, 1e308, True])
    def test_a_number_does_not(self, value):
        assert feed(build_alert("loss", "nan"), [value]) == []

    @pytest.mark.parametrize("value", ["nan", [float("nan")], {"a": 1}])
    def test_a_value_of_the_wrong_kind_does_not(self, value):
        # This condition is about arithmetic going wrong, not about a metric
        # being logged as something other than a number -- which the store
        # does not treat as absent either.
        assert feed(build_alert("loss", "nan"), [value]) == []


class TestStalledCondition:
    def test_it_fires_once_patience_observations_bring_no_improvement(self):
        alert = build_alert("loss", "stalled", patience=2)
        assert feed(alert, [1.0, 0.9, 0.9, 0.9]) == [3]
        assert alert.best == 0.9

    def test_an_improvement_resets_the_count(self):
        alert = build_alert("loss", "stalled", patience=2)
        assert feed(alert, [1.0, 1.0, 0.5, 1.0, 1.0, 1.0]) == [4]

    def test_the_goal_decides_which_way_is_better(self):
        rising = [0.1, 0.2, 0.3, 0.4]
        assert (
            feed(build_alert("acc", "stalled", patience=2, goal=GOAL_MAX), rising) == []
        )
        assert feed(build_alert("acc", "stalled", patience=2), rising) == [2]

    def test_the_first_observation_is_the_best_so_far_and_never_fires(self):
        alert = build_alert("loss", "stalled", patience=1)
        assert feed(alert, [5.0]) == []
        assert alert.best == 5.0

    def test_a_non_finite_observation_is_neither_a_stall_nor_an_improvement(self):
        alert = build_alert("loss", "stalled", patience=1)
        assert feed(alert, [1.0, float("nan"), float("nan")]) == []
        assert alert.best == 1.0
        assert alert.since_best == 0

    def test_an_improvement_a_float_could_not_see_is_still_an_improvement(self):
        # Rounded into floats the two observations are one number, so the
        # second would count as a step that brought no improvement and -- at
        # patience 1 -- stall a run that is in fact still improving.
        alert = build_alert("count", "stalled", patience=1)
        assert feed(alert, [9007199254740993, 9007199254740992]) == []
        assert alert.best == 9007199254740992

    def test_a_non_numeric_observation_does_not_re_arm_the_stall_watch(self):
        # The string must not reset the streak, or the stall fires twice.
        alert = build_alert("loss", "stalled", patience=2)
        assert feed(alert, [1.0, 1.5, 1.5, "n/a", 1.5]) == [2]
        assert alert.fire_count == 1


class TestDebounce:
    def test_the_condition_has_to_hold_for_the_whole_streak(self):
        alert = build_alert("loss", "> 2.0", for_steps=3)
        assert feed(alert, [2.5, 2.5]) == []
        assert feed(alert, [2.5]) == [0]

    def test_one_observation_under_the_threshold_starts_the_streak_over(self):
        alert = build_alert("loss", "> 2.0", for_steps=3)
        assert feed(alert, [2.5, 2.5, 1.0, 2.5, 2.5]) == []
        assert alert.streak == 2

    def test_a_rule_fires_once_per_unbroken_run(self):
        # The whole point of the debounce: a metric that sits over its
        # threshold for an hour is one notification, not one per step.
        alert = build_alert("loss", "> 2.0", for_steps=2)
        assert feed(alert, [2.5] * 10) == [1]
        assert alert.fire_count == 1

    def test_it_re_arms_once_the_streak_breaks(self):
        alert = build_alert("loss", "> 2.0", for_steps=2)
        assert feed(alert, [2.5, 2.5, 1.0, 2.5, 2.5]) == [1, 4]
        assert alert.fire_count == 2

    def test_the_streak_survives_a_round_trip_through_the_record(self):
        # The reason the state is stored rather than held in memory: a server
        # restarted mid-run picks the streak up where it left off instead of
        # re-arming every rule it reloads.
        alert = build_alert("loss", "> 2.0", for_steps=3)
        feed(alert, [2.5, 2.5])
        restored = Alert.from_dict(alert.to_dict())
        assert feed(restored, [2.5]) == [0]

    def test_a_diverged_observation_does_not_re_arm_the_rule(self):
        # The run that fires a threshold rule is the one that goes on to log
        # nulls, and a null is not the metric coming back under the
        # threshold. Re-arming there is a second notification for one run.
        alert = build_alert("loss", "> 2.0", for_steps=3)
        assert feed(alert, [2.5, 2.5, 2.5, 2.5, None, 2.5, 2.5, 2.5]) == [2]
        assert alert.fire_count == 1

    def test_a_diverged_observation_does_not_re_arm_the_stall_watch(self):
        # Here the metric demonstrably never improved -- the NaN leaves the
        # count since the best alone -- so a second firing would contradict
        # the message it carries.
        alert = build_alert("loss", "stalled", patience=2)
        assert feed(alert, [1.0, 1.5, 1.5, 1.5, float("nan"), 1.5, 1.5]) == [2]
        assert alert.fire_count == 1

    def test_firing_records_where_it_happened(self):
        alert = build_alert("loss", "> 2.0")
        assert feed(alert, [2.5], step=120) == [0]
        assert alert.last_fired_step == 120
        assert alert.last_fired_at is not None

    def test_a_step_the_record_could_not_read_back_is_not_kept(self):
        # A step is whatever the request that logged the metric sent, and a
        # stored rule refuses one that is not a whole number -- so keeping a
        # float would leave an experiment that raises on its next read.
        alert = build_alert("loss", "> 2.0")
        assert feed(alert, [2.5], step=1.5) == [0]
        assert alert.last_fired_step is None
        assert Alert.from_dict(alert.to_dict()).last_fired_step is None


# ---------------------------------------------------------------- evaluate --


class TestEvaluate:
    def test_only_the_metrics_in_the_batch_are_judged(self):
        # The second rule would fire on the first one's observation, so a
        # fold that ignored the key shows up here as two events rather than
        # passing quietly.
        experiment = Record(build_alert("loss", "> 2.0"))
        experiment.alerts.append(build_alert("acc", "> 2.0"))
        fired = evaluate(experiment, [("loss", 2.5)], step=3)
        assert [event.alert.key for event in fired] == ["loss"]
        assert fired[0].value == 2.5 and fired[0].step == 3

    def test_every_rule_on_one_metric_sees_the_observation(self):
        # Both calls are asserted: the threshold rule fires on the first
        # observation and the stall watch on the second, so a fold that
        # judged only one rule per metric fails on one of them.
        experiment = Record(build_alert("loss", "> 2.0"))
        experiment.alerts.append(build_alert("loss", "stalled", patience=1))
        first = evaluate(experiment, [("loss", 2.5)])
        assert [event.alert.condition for event in first] == [">"]
        fired = evaluate(experiment, [("loss", 2.5)])
        assert [event.alert.condition for event in fired] == ["stalled"]

    def test_an_experiment_with_no_rules_is_not_walked(self):
        assert evaluate(Record(), [("loss", 2.5)]) == []

    def test_a_batch_is_judged_in_the_order_it_was_logged(self):
        # Two observations whose order decides the outcome: the 2.5 completes
        # the streak and the 1.0 then breaks it, where the other way round
        # nothing fires at all.
        experiment = Record(build_alert("loss", "> 2.0", for_steps=2))
        evaluate(experiment, [("loss", 2.5)])
        fired = evaluate(experiment, [("loss", 2.5), ("loss", 1.0)])
        assert [event.value for event in fired] == [2.5]
        assert experiment.alerts[0].streak == 0


class TestDescribe:
    def test_a_threshold_message_names_the_value_and_the_rule(self):
        alert = build_alert("val_loss", "> 2.0", for_steps=3)
        message = describe(AlertEvent(alert, 2.41, 120), env_id="run-7")
        assert message == (
            "run-7: val_loss is 2.41, > 2.0 for 3 observations at step 120"
        )

    def test_a_stall_message_names_the_best_seen(self):
        # Fired for real rather than assembled: the count in the text is the
        # one the rule reached, so an event made by hand would prove nothing
        # about what a notification says.
        alert = build_alert("acc", "stalled", patience=10, goal=GOAL_MAX)
        feed(alert, [0.91] + [0.9] * 10, step=30)
        message = describe(AlertEvent(alert, 0.9, 30), env_id="run-7")
        assert message == (
            "run-7: acc is 0.9 and has not improved in 10 observations "
            "(best 0.91) at step 30"
        )

    def test_a_stall_message_names_the_value_that_fired_it(self):
        rule = build_alert("loss", "stalled", patience=1)
        evaluate(Record(rule), [("loss", 0.5)], step=1)
        fired = evaluate(Record(rule), [("loss", 0.75)], step=2)
        assert describe(fired[0]) == (
            "loss is 0.75 and has not improved in 1 observation " "(best 0.5) at step 2"
        )

    def test_a_stall_message_names_the_best_at_the_time_it_fired(self):
        # The rule keeps folding after the event comes out, and the later
        # 0.95 in this very batch must not rewrite what the notification for
        # the 0.80 says.
        experiment = Record(build_alert("acc", "stalled", patience=1, goal=GOAL_MAX))
        evaluate(experiment, [("acc", 0.90)], step=1)
        fired = evaluate(experiment, [("acc", 0.80), ("acc", 0.95)], step=2)
        assert describe(fired[0], env_id="run-7") == (
            "run-7: acc is 0.8 and has not improved in 1 observation "
            "(best 0.9) at step 2"
        )

    def test_a_stall_message_counts_the_observations_it_waited(self):
        # patience is when the rule starts matching; for_steps is how many
        # matches it wants before firing. With both over one it fires later
        # than the patience alone, and the text has to say how long the
        # metric really sat rather than repeating the setting back.
        alert = build_alert("acc", "stalled", for_steps=3, patience=2, goal=GOAL_MAX)
        experiment = Record(alert)
        evaluate(experiment, [("acc", 0.91)], step=1)
        fired = []
        for index in range(5):
            fired += evaluate(experiment, [("acc", 0.9)], step=index + 2)
        assert len(fired) == 1
        assert describe(fired[0]) == (
            "acc is 0.9 and has not improved in 4 observations (best 0.91) at step 5"
        )

    def test_a_message_keeps_the_precision_that_made_the_rule_fire(self):
        # Six significant digits round both sides of this comparison to 1,
        # and "loss is 1, > 1" is worse than no notification at all.
        alert = build_alert("loss", "> 1.0000001")
        assert describe(AlertEvent(alert, 1.00000011)) == (
            "loss is 1.00000011, > 1.0000001"
        )

    def test_no_number_of_digits_is_enough_so_none_is_fixed(self):
        # Twelve significant digits are enough for the rule above and not for
        # this one, which is the argument against picking a number at all: a
        # float is written as the shortest text that reads back as itself.
        alert = build_alert("loss", "> 1.000000000000001")
        assert describe(AlertEvent(alert, 1.000000000000002)) == (
            "loss is 1.000000000000002, > 1.000000000000001"
        )

    def test_an_integer_threshold_is_written_as_the_integer_it_is(self):
        # The grammar and the record keep this threshold exact; a message
        # that rendered it as 9.00719925474e+15 would be the only place the
        # rule's author ever saw it, rounded.
        alert = build_alert("count", "== 9007199254740993")
        assert describe(AlertEvent(alert, 9007199254740993)) == (
            "count is 9007199254740993, == 9007199254740993"
        )

    def test_an_overflowing_integer_is_named_rather_than_spelled_out(self):
        # Four hundred digits in a toast say less than the sentence does.
        alert = build_alert("loss", "nan")
        assert describe(AlertEvent(alert, 10**400)) == "loss is not a finite number"

    def test_a_nan_message_says_what_arrived(self):
        alert = build_alert("loss", "nan")
        assert describe(AlertEvent(alert, float("nan"), 12), env_id="run-7") == (
            "run-7: loss is nan at step 12"
        )

    def test_a_null_is_described_as_what_it_means(self):
        # "loss is None" is not what happened: the observation was a NaN or
        # an infinity, and the wire turned it into null on the way here.
        alert = build_alert("loss", "nan")
        assert describe(AlertEvent(alert, None, 12), env_id="run-7") == (
            "run-7: loss is not a finite number at step 12"
        )

    def test_a_caller_s_own_message_is_used_verbatim(self):
        # Never interpolated into: a rule's text would otherwise be a format
        # string, and one with a stray brace in it would raise from the
        # notification path rather than from the call that set it.
        alert = build_alert("loss", "nan", message="the loss diverged {oops}")
        assert describe(AlertEvent(alert, float("nan")), env_id="run-7") == (
            "run-7: the loss diverged {oops}"
        )

    def test_the_step_is_left_out_when_there_was_none(self):
        alert = build_alert("loss", "> 2.0")
        assert describe(AlertEvent(alert, 2.5)) == "loss is 2.5, > 2.0"

    def test_a_message_writes_an_integer_out_in_full(self):
        # Twelve significant digits is not enough for the pair this rule
        # fired on: both sides would be written '9.00719925474e+15', and the
        # notification would say a value is over a threshold it names as the
        # same number. The fold tells those two apart, so the text must.
        alert = build_alert("count", "> 9007199254740992")
        assert describe(AlertEvent(alert, 9007199254740993, 7)) == (
            "count is 9007199254740993, > 9007199254740992 at step 7"
        )

    def test_a_stall_message_names_an_integer_best_in_full(self):
        alert = build_alert("count", "stalled", patience=1, goal=GOAL_MAX)
        feed(alert, [9007199254740993])
        assert describe(AlertEvent(alert, 9007199254740992, 2, since_best=1)) == (
            "count is 9007199254740992 and has not improved in 1 observation "
            "(best 9007199254740993) at step 2"
        )

    def test_a_stall_message_pluralises_only_above_one(self):
        two = build_alert("acc", "stalled", patience=2)
        feed(two, [0.5, 0.5, 0.5])
        assert describe(AlertEvent(two, 0.5, 9), env_id="run-7") == (
            "run-7: acc is 0.5 and has not improved in 2 observations "
            "(best 0.5) at step 9"
        )


# ------------------------------------------------- review follow-ups --


class TestStepIsKeptAsAWholeNumber:
    @pytest.mark.parametrize("step", [1.5, "3", True])
    def test_a_step_that_is_not_a_whole_number_is_not_written(self, step):
        rule = build_alert("loss", "> 2.0")
        fired = evaluate(Record(rule), [("loss", 3.0)], step=step)
        assert fired[0].step is None
        assert rule.last_fired_step is None

    def test_a_float_step_round_trips_through_the_record(self):
        # The regression: a rule that fired at 1.5 was written, then refused
        # on every read of the record that held it.
        rule = build_alert("loss", "> 2.0")
        evaluate(Record(rule), [("loss", 3.0)], step=1.5)
        assert Alert.from_dict(rule.to_dict()).last_fired_step is None

    def test_a_whole_step_is_kept(self):
        rule = build_alert("loss", "> 2.0")
        evaluate(Record(rule), [("loss", 3.0)], step=7)
        assert rule.last_fired_step == 7


class TestStallCountIsWhatWasCounted:
    def test_for_steps_on_a_stall_reports_the_observations_it_waited_for(self):
        # patience 2 and for_steps 3: the streak only starts once the count is
        # past patience, so it fires after patience + for_steps - 1 unimproved
        # observations, and the text has to say that many.
        rule = build_alert("loss", "stalled", patience=2, for_steps=3)
        fired = evaluate(Record(rule), [("loss", v) for v in (1.0, 1.0, 1.0, 1.0, 1.0)])
        assert len(fired) == 1
        assert fired[0].since_best == 2 + 3 - 1
        assert describe(fired[0], env_id="run-7") == (
            "run-7: loss is 1.0 and has not improved in 4 observations " "(best 1.0)"
        )

    def test_the_event_keeps_the_count_it_fired_with(self):
        # The rule keeps folding after the event comes out, so the count the
        # event reports must not follow it.
        rule = build_alert("loss", "stalled", patience=1)
        evaluate(Record(rule), [("loss", 1.0)])
        fired = evaluate(Record(rule), [("loss", 2.0)])
        assert fired[0].since_best == 1
        assert evaluate(Record(rule), [("loss", 3.0)]) == []
        assert rule.since_best == 2
        assert fired[0].since_best == 1


class TestEventIsASnapshot:
    def test_the_event_does_not_share_the_rule_it_came_from(self):
        rule = build_alert("loss", "> 2.0")
        fired = evaluate(Record(rule), [("loss", 3.0)])
        assert fired[0].alert is not rule
        assert fired[0].alert == rule

    def test_a_later_fold_does_not_change_an_earlier_event(self):
        rule = build_alert("loss", "> 2.0")
        fired = evaluate(Record(rule), [("loss", 3.0)], step=1)
        before = fired[0]
        evaluate(Record(rule), [("loss", 1.0), ("loss", 3.0)], step=2)
        assert rule.fire_count == 2
        assert before.alert.fire_count == 1
        assert before.alert.streak == 1
        assert before.step == 1


class TestEvaluateTakesARealExperiment:
    def test_a_real_experiment_with_rules_attached_fires(self):
        experiment = Experiment(env_id="run-7")
        experiment.alerts = [build_alert("loss", "> 2.0")]
        fired = evaluate(experiment, [("loss", 3.0)], step=4)
        assert [event.value for event in fired] == [3.0]

    def test_a_real_experiment_without_rules_fires_nothing(self):
        assert evaluate(Experiment(env_id="run-7"), [("loss", 3.0)]) == []

    def test_a_record_that_cannot_hold_rules_is_an_error(self):
        with pytest.raises(AttributeError):
            evaluate(object(), [("loss", 3.0)])


class TestEvaluateTakesEitherBatchShape:
    def test_a_mapping_is_judged_the_same_as_its_pairs(self):
        rule = build_alert("loss", "> 2.0")
        fired = evaluate(Record(rule), {"loss": 3.0, "acc": 0.1})
        assert [event.value for event in fired] == [3.0]

    def test_judging_a_batch_leaves_it_as_it_was(self):
        # The same batch goes to every rule that watches it, and to the record
        # write after it, so the fold must not consume or change it.
        batch = {"loss": 3.0}
        assert len(evaluate(Record(build_alert("loss", "> 2.0")), batch)) == 1
        assert batch == {"loss": 3.0}


class TestDuplicateRulesAreRefused:
    def test_two_rules_on_one_metric_and_condition_are_refused(self):
        first = build_alert("loss", "> 2.0")
        second = build_alert("loss", "> 5.0")
        with pytest.raises(ValueError, match="names 'loss' '>'"):
            evaluate(Record(first, second), [("loss", 3.0)])

    def test_nothing_is_folded_when_the_record_is_refused(self):
        first = build_alert("loss", "> 2.0")
        second = build_alert("loss", "> 5.0")
        with pytest.raises(ValueError):
            evaluate(Record(first, second), [("loss", 3.0)])
        assert first.streak == 0
        assert second.streak == 0

    def test_one_metric_with_two_conditions_is_two_rules(self):
        fired = evaluate(
            Record(build_alert("loss", "> 2.0"), build_alert("loss", "nan")),
            [("loss", float("nan"))],
        )
        assert [event.alert.condition for event in fired] == ["nan"]


class TestStoredRecordIsRefusedAsAValueError:
    @pytest.mark.parametrize(
        "data",
        [{"condition": "nan"}, {"metric": "loss"}, {}, ["loss", "nan"], None],
    )
    def test_a_missing_or_malformed_record_is_a_value_error(self, data):
        with pytest.raises(ValueError):
            Alert.from_dict(data)


class TestMetricNameMatchesTheLogger:
    def test_a_name_the_logger_accepts_can_be_watched(self):
        # The logger stores any metric name, so a rule must accept one longer
        # than the tag limit, and it must survive the stored record.
        key = "validation/" + "k" * 42
        assert len(key) == 53
        experiment = Experiment(env_id="run-7")
        experiment.add_metric(key, 1.0)
        rule = build_alert(key, "nan")
        assert Alert.from_dict(json.loads(json.dumps(rule.to_dict()))).key == key
        assert experiment.latest_metric(key).key == key


class TestConditionRejectionsSayWhatToWriteInstead:
    def test_an_inclusive_comparison_is_pointed_at_the_strict_one(self):
        with pytest.raises(ValueError, match="'>' against a threshold"):
            parse_condition(">= 2.0")

    def test_a_negation_is_pointed_at_the_exact_comparison(self):
        with pytest.raises(ValueError, match="'=='"):
            parse_condition("!= 2.0")


# ------------------------------------------------------------------ records --


class TestExperimentRules:
    def test_a_metric_may_carry_several_rules_of_different_conditions(self):
        experiment = Experiment(env_id="run-7")
        experiment.set_alert(build_alert("loss", "> 2.0"))
        experiment.set_alert(build_alert("loss", "stalled"))
        assert [a.rule_id for a in experiment.alerts] == [
            ("loss", ">"),
            ("loss", "stalled"),
        ]

    def test_restating_a_rule_replaces_it_and_resets_its_state(self):
        experiment = Experiment(env_id="run-7")
        first = build_alert("loss", "> 2.0", for_steps=2)
        experiment.set_alert(first)
        feed(first, [2.5, 2.5])
        experiment.set_alert(build_alert("loss", "> 9.0", for_steps=2))
        assert len(experiment.alerts) == 1
        assert experiment.alerts[0].threshold == 9.0
        assert experiment.alerts[0].streak == 0

    def test_a_rule_read_back_and_set_again_is_rearmed_too(self):
        # Editing a rule means reading it, changing it and setting it again,
        # so the rule handed in is routinely one that has been folding all
        # run. Its state cannot be assumed to be clean just because the
        # docstring says a replacement starts clean.
        experiment = Experiment(env_id="run-7")
        experiment.set_alert(build_alert("loss", "> 2.0", for_steps=2))
        stored = experiment.get_alerts("loss")[0]
        feed(stored, [2.5, 2.5])
        assert (stored.streak, stored.fire_count) == (2, 1)

        stored.threshold = 1.0
        replacement = experiment.set_alert(stored)
        assert replacement.threshold == 1.0
        assert (replacement.streak, replacement.fire_count) == (0, 0)
        assert (replacement.best, replacement.since_best) == (None, 0)
        assert experiment.get_alerts("loss") == [replacement]

    def test_a_first_attachment_is_rearmed_as_well(self):
        # A rule arrives with state whether it is replacing one or not, and
        # there is only one place it can be cleared. A rule folded in one
        # experiment and then set on another used to go in as it stood, so the
        # second experiment started life holding a spent streak.
        source = Experiment(env_id="run-7")
        source.set_alert(build_alert("loss", "> 2.0", for_steps=2))
        folded = source.get_alerts("loss")[0]
        feed(folded, [2.5, 2.5])
        assert (folded.streak, folded.fire_count) == (2, 1)

        other = Experiment(env_id="run-8")
        attached = other.set_alert(folded)
        assert (attached.streak, attached.fire_count) == (0, 0)
        assert other.get_alerts("loss") == [attached]

    def test_two_experiments_given_one_rule_do_not_share_its_state(self):
        # The consequence of storing the caller's own object: the two records
        # would hold the same rule, so an observation logged against either
        # run would advance one streak and fire one of the two rules at a
        # moment that had nothing to do with it.
        rule = build_alert("loss", "> 2.0")
        first = Experiment(env_id="run-7")
        second = Experiment(env_id="run-8")
        first.set_alert(rule)
        second.set_alert(rule)

        # the attached rules themselves are what observations fold into
        assert first.alerts[0] is not second.alerts[0]
        feed(first.alerts[0], [2.5])
        assert first.alerts[0].fire_count == 1
        assert second.alerts[0].fire_count == 0

    def test_get_alerts_hands_back_detached_copies(self):
        # Editing a rule read with get_alerts must not reach the attached one,
        # and an edit that is refused leaves the attached rule as it was.
        experiment = Experiment(env_id="run-7")
        experiment.set_alert(build_alert("loss", "> 2.0", for_steps=2))
        feed(experiment.alerts[0], [2.5])

        read = experiment.get_alerts("loss")[0]
        assert read is not experiment.alerts[0]
        assert read.streak == 1
        read.threshold = 9.0
        read.for_steps = 0
        assert experiment.alerts[0].threshold == 2.0
        with pytest.raises(ValueError):
            experiment.set_alert(read)
        assert experiment.alerts[0].threshold == 2.0
        assert experiment.alerts[0].streak == 1
        assert experiment.alerts[0].for_steps == 2

    def test_a_rule_loaded_from_the_record_keeps_the_streak_it_was_saved_with(
        self,
    ):
        # The other half of rearming on attachment: the restore path is
        # from_dict, not set_alert, so a restarted server picks a streak up
        # where it left off rather than re-arming every rule it reloads.
        experiment = Experiment(env_id="run-7")
        experiment.set_alert(build_alert("loss", "> 2.0", for_steps=2))
        feed(experiment.alerts[0], [2.5])

        restored = Experiment.from_dict(json.loads(json.dumps(experiment.to_dict())))
        assert restored.get_alerts("loss")[0].streak == 1

    def test_a_replacement_can_fire_where_the_rule_it_replaced_already_had(self):
        # The consequence of carrying a streak over, and the reason this is
        # not only tidiness: a rule fires as its streak is completed and not
        # again until it breaks, so a replacement that inherited a streak
        # which had already fired would stay silent through a run that went
        # on matching it -- the one run its author wanted to hear about.
        experiment = Experiment(env_id="run-7")
        experiment.set_alert(build_alert("loss", "> 2.0", for_steps=2))
        evaluate(experiment, [("loss", 2.5)], step=1)
        assert len(evaluate(experiment, [("loss", 2.5)], step=2)) == 1

        experiment.set_alert(experiment.get_alerts("loss")[0])
        assert evaluate(experiment, [("loss", 2.5)], step=3) == []
        assert [e.step for e in evaluate(experiment, [("loss", 2.5)], step=4)] == [4]

    def test_the_number_of_rules_is_bounded(self):
        experiment = Experiment(env_id="run-7")
        for index in range(MAX_ALERTS_PER_ENV):
            experiment.set_alert(build_alert("m{0}".format(index), "nan"))
        with pytest.raises(ValueError):
            experiment.set_alert(build_alert("one-too-many", "nan"))

    def test_the_bound_does_not_stop_a_replacement(self):
        experiment = Experiment(env_id="run-7")
        for index in range(MAX_ALERTS_PER_ENV):
            experiment.set_alert(build_alert("m{0}".format(index), "> 1.0"))
        experiment.set_alert(build_alert("m0", "> 5.0"))
        assert len(experiment.alerts) == MAX_ALERTS_PER_ENV

    def test_clearing_a_metric_drops_every_rule_on_it(self):
        experiment = Experiment(env_id="run-7")
        experiment.set_alert(build_alert("loss", "> 2.0"))
        experiment.set_alert(build_alert("loss", "stalled"))
        experiment.set_alert(build_alert("acc", "nan"))
        assert experiment.clear_alerts("loss") == 2
        assert [a.rule_id for a in experiment.alerts] == [("acc", "nan")]

    def test_clearing_one_condition_leaves_the_others(self):
        experiment = Experiment(env_id="run-7")
        experiment.set_alert(build_alert("loss", "> 2.0"))
        experiment.set_alert(build_alert("loss", "stalled"))
        assert experiment.clear_alerts("loss", ">") == 1
        assert [a.rule_id for a in experiment.alerts] == [("loss", "stalled")]

    def test_a_rule_can_be_cleared_by_the_condition_it_was_written_with(self):
        # '> 2.0' is the spelling its author has in hand; the stored rule's
        # condition is '>'. Comparing the two as text clears nothing and
        # reports that it cleared nothing, which is a rule you can set and
        # cannot remove.
        experiment = Experiment(env_id="run-7")
        experiment.set_alert(build_alert("loss", "> 2.0"))
        experiment.set_alert(build_alert("loss", "stalled"))
        assert experiment.clear_alerts("loss", "> 2.0") == 1
        assert [a.rule_id for a in experiment.alerts] == [("loss", "stalled")]

    def test_clearing_by_something_that_is_not_a_condition_is_refused(self):
        experiment = Experiment(env_id="run-7")
        experiment.set_alert(build_alert("loss", "> 2.0"))
        with pytest.raises(ValueError):
            experiment.clear_alerts("loss", ">= 2.0")
        assert len(experiment.alerts) == 1

    def test_clearing_nothing_removes_nothing(self):
        experiment = Experiment(env_id="run-7")
        assert experiment.clear_alerts("loss") == 0

    def test_rules_survive_the_record_round_trip(self):
        experiment = Experiment(env_id="run-7")
        experiment.set_alert(build_alert("loss", "> 2.0", for_steps=2))
        restored = Experiment.from_dict(experiment.to_dict())
        assert [a.rule_id for a in restored.alerts] == [("loss", ">")]

    def test_an_experiment_recorded_before_alerts_existed_still_loads(self):
        blob = Experiment(env_id="run-7").to_dict()
        del blob["alerts"]
        assert Experiment.from_dict(blob).alerts == []

    def test_get_alerts_can_be_narrowed_to_one_metric(self):
        experiment = Experiment(env_id="run-7")
        experiment.set_alert(build_alert("loss", "nan"))
        experiment.set_alert(build_alert("acc", "nan"))
        assert [a.key for a in experiment.get_alerts("acc")] == ["acc"]
        assert len(experiment.get_alerts()) == 2

    def test_get_alerts_hands_back_a_list_the_caller_cannot_grow(self):
        experiment = Experiment(env_id="run-7")
        experiment.get_alerts().append(build_alert("loss", "nan"))
        assert experiment.alerts == []


# ------------------------------------------------------------------- store --


class TestStoreEvaluation:
    def test_logging_a_metric_folds_the_rules_and_reads_no_storage(self):
        env = {"jsons": {}, "reload": {}}
        store, written = live_store(env)
        store.set_alert("run-7", build_alert("loss", "> 2.0"))

        fired = []
        store.log_metrics("run-7", {"loss": 2.5}, step=4, fired=fired)

        assert [event.alert.key for event in fired] == ["loss"]
        assert written == ["run-7", "run-7"]

    def test_the_new_state_is_in_the_blob_the_write_carried(self):
        # The fold happens between the append and the serialisation on
        # purpose: state updated afterwards would be lost on the next read.
        env = {"jsons": {}, "reload": {}}
        store, _ = live_store(env)
        store.set_alert("run-7", build_alert("loss", "> 2.0", for_steps=5))

        store.log_metrics("run-7", {"loss": 2.5}, fired=[])

        stored = env["experiment"]["alerts"][0]
        assert stored["streak"] == 1
        assert stored["fire_count"] == 0

    def test_the_rules_are_folded_even_when_nobody_collects_the_events(self):
        # The state belongs to the record, not to the caller. A path that
        # logs observations without asking what they set off would otherwise
        # leave the streak counting a series the run never had, and the next
        # caller that does ask would be answered from it.
        env = {"jsons": {}, "reload": {}}
        store, _ = live_store(env)
        store.set_alert("run-7", build_alert("loss", "> 2.0", for_steps=2))

        store.log_metrics("run-7", {"loss": 2.5})
        assert env["experiment"]["alerts"][0]["streak"] == 1

        fired = []
        store.log_metrics("run-7", {"loss": 2.5}, fired=fired)
        assert [event.alert.key for event in fired] == ["loss"]

    def test_one_observation_is_folded_the_same_way(self):
        env = {"jsons": {}, "reload": {}}
        store, _ = live_store(env)
        store.set_alert("run-7", build_alert("loss", "> 2.0"))

        fired = []
        store.log_metric("run-7", "loss", 2.5, fired=fired)

        assert [event.value for event in fired] == [2.5]
        assert env["experiment"]["alerts"][0]["fire_count"] == 1

    @pytest.mark.parametrize("live", [False, True], ids=["from-disk", "live-env"])
    def test_a_failed_write_and_its_retry_report_one_event(
        self, tmp_path, monkeypatch, live
    ):
        datastore = JSONStore(str(tmp_path))
        env = {"jsons": {}, "reload": {}}
        provider = (lambda _eid: env) if live else None
        store = ExperimentStore(datastore, env_provider=provider)
        store.set_alert("run-7", build_alert("loss", "> 2.0"))

        def refuse(_eid, _env):
            raise OSError("no space left on device")

        fired = []
        with monkeypatch.context() as broken:
            broken.setattr(datastore, "save_env", refuse)
            with pytest.raises(OSError):
                store.log_metrics("run-7", {"loss": 2.5}, fired=fired)
        assert fired == []

        store.log_metrics("run-7", {"loss": 2.5}, fired=fired)

        assert [event.value for event in fired] == [2.5]
        stored = ExperimentStore(JSONStore(str(tmp_path))).get_experiment("run-7")
        assert stored.alerts[0].fire_count == 1
        assert [metric.value for metric in stored.metrics] == [2.5]

    def test_a_rule_can_be_set_before_the_run_logs_anything(self):
        env = {"jsons": {}, "reload": {}}
        store, _ = live_store(env)
        experiment = store.set_alert("run-7", build_alert("loss", "nan"))
        assert experiment.env_id == "run-7"
        assert len(env["experiment"]["alerts"]) == 1

    def test_a_finished_run_refuses_a_new_rule(self):
        env = {"jsons": {}, "reload": {}}
        store, _ = live_store(env)
        store.log_metrics("run-7", {"loss": 1.0})
        store.finish_experiment("run-7", STATUS_FINISHED)
        with pytest.raises(Exception) as caught:
            store.set_alert("run-7", build_alert("loss", "nan"))
        assert "terminal" in str(caught.value)

    def test_a_finished_run_still_lets_a_rule_be_cleared(self):
        env = {"jsons": {}, "reload": {}}
        store, _ = live_store(env)
        store.set_alert("run-7", build_alert("loss", "nan"))
        store.log_metrics("run-7", {"loss": 1.0})
        store.finish_experiment("run-7", STATUS_FINISHED)
        store.clear_alerts("run-7", "loss")
        assert env["experiment"]["alerts"] == []

    def test_clearing_a_rule_that_was_never_set_writes_nothing(self):
        env = {"jsons": {}, "reload": {}}
        store, written = live_store(env)
        store.set_alert("run-7", build_alert("loss", "nan"))
        written.clear()
        store.clear_alerts("run-7", "accuracy")
        assert written == []

    def test_clearing_on_an_env_with_no_experiment_is_a_key_error(self):
        env = {"jsons": {}, "reload": {}}
        store, _ = live_store(env)
        with pytest.raises(KeyError):
            store.clear_alerts("run-7", "loss")

    def test_get_alerts_answers_from_the_env_it_was_given(self):
        env = {"jsons": {}, "reload": {}}
        store, _ = live_store(env)
        store.set_alert("run-7", build_alert("loss", "> 2.0"))
        assert [a.rule_id for a in store.get_alerts("run-7")] == [("loss", ">")]

    def test_get_alerts_on_an_env_without_an_experiment_is_empty(self):
        store, _ = live_store({"jsons": {}, "reload": {}})
        assert store.get_alerts("run-7") == []

    def test_a_long_history_costs_the_fold_nothing(self, monkeypatch):
        # The fold reads the rule, never the series. A record with ten
        # thousand observations behind it is the same work as one on its
        # first step -- which is what lets this run on the event loop.
        #
        # Asserting the event alone would not catch a fold that scanned the
        # history first: it would arrive at the same answer, only Theta(m)
        # later. So the one thing a scan cannot avoid is taken away instead.
        # Reading a stored observation back out of a LazyMetricList builds a
        # Metric from its dict, and iterating the series does it once per
        # observation, so a from_dict that raises turns a history scan from a
        # regression nobody measures into a failed test. Nothing else on this
        # path builds one: the append constructs a Metric directly, and the
        # write hands the stored dicts back untouched.
        env = {"jsons": {}, "reload": {}}
        store, _ = live_store(env)
        store.set_alert("run-7", build_alert("loss", "> 2.0"))
        store.log_metrics("run-7", [("loss", 1.0)] * 10, fired=[])
        env["experiment"]["metrics"].extend(
            {"key": "loss", "value": 1.0, "step": index, "timestamp": 0.0}
            for index in range(10000)
        )

        def unread(_data):
            raise AssertionError("the fold read an observation out of the series")

        monkeypatch.setattr(Metric, "from_dict", staticmethod(unread))

        fired = []
        store.log_metrics("run-7", {"loss": 2.5}, fired=fired)

        assert len(fired) == 1
        assert math.isclose(fired[0].value, 2.5)
        assert len(env["experiment"]["metrics"]) == 10011


def test_package_exports_the_alert_api():
    import visdom.experiments as experiments
    from visdom.experiments import alerts

    for name in ("Alert", "build_alert", "parse_condition", "condition_name"):
        assert getattr(experiments, name) is getattr(alerts, name)
        assert name in experiments.__all__


# ---------------------------------------------- public webhook URL form --


class TestPublicWebhookUrl:
    @pytest.mark.parametrize(
        "url, expected",
        [
            (
                "https://hooks.slack.com/services/T/B/secret",
                "https://hooks.slack.com/***",
            ),
            ("https://hooks.example.com:8443/t?k=v", "https://hooks.example.com/***"),
            ("https://hooks.example.com:8443", "https://hooks.example.com/***"),
            ("https://hooks.example.com?k=v", "https://hooks.example.com/***"),
            ("http://[::1]:9000/hook", "http://[::1]/***"),
            ("https://user:pw@hooks.example.com/t", "https://hooks.example.com/***"),
            ("https://hooks.example.com", "https://hooks.example.com"),
            ("http://[::1]/", "http://[::1]"),
        ],
    )
    def test_only_the_scheme_and_host_are_shown(self, url, expected):
        from visdom.experiments.alerts import public_url

        assert public_url(url) == expected

    def test_a_comparison_accepts_an_experiment_whose_to_dict_takes_no_arguments(
        self,
    ):
        from visdom.experiments.compare import build_comparison

        class Plain:
            env_id = "run"
            params = []
            metrics = []
            tags = []

            def to_dict(self):
                return {
                    "env_id": "run",
                    "alerts": [{"metric": "loss", "url": "https://h.example.com/s"}],
                }

        comparison = build_comparison([Plain()])
        assert comparison["experiments"][0]["alerts"][0]["url"] == (
            "https://h.example.com/***"
        )


class TestExactObservations:
    def test_an_integer_observation_keeps_its_precision_against_a_float_threshold(self):
        # float(9007199254740993) rounds to the threshold, and this rule would
        # never fire. The integer is compared as it was logged.
        experiment = Record(build_alert("loss", "> 9007199254740992"))
        fired = evaluate(experiment, [("loss", 9007199254740993)])
        assert len(fired) == 1

    @pytest.mark.parametrize("reloaded", [False, True], ids=["built", "reloaded"])
    @pytest.mark.parametrize(
        "value, fires",
        [
            (9007199254740992, False),
            (9007199254740993, True),
            (9007199254740994, False),
        ],
    )
    def test_an_integer_equality_rule_fires_on_the_exact_value_only(
        self, value, fires, reloaded
    ):
        alert = build_alert("count", "== 9007199254740993")
        if reloaded:
            alert = Alert.from_dict(json.loads(json.dumps(alert.to_dict())))
        fired = evaluate(Record(alert), [("count", value)])
        assert bool(fired) is fires

    @pytest.mark.parametrize("operand", ["1" + "0" * 400, "0" * 5000 + "1"])
    def test_an_integer_too_long_to_compare_is_refused(self, operand):
        with pytest.raises(ValueError):
            parse_condition("== " + operand)

    def test_an_integer_at_the_threshold_does_not_fire_a_greater_than_rule(self):
        experiment = Record(build_alert("loss", "> 9007199254740992"))
        assert evaluate(experiment, [("loss", 9007199254740992)]) == []

    def test_a_message_writes_a_value_in_full_where_twelve_digits_would_hide_it(self):
        alert = build_alert("loss", "> 1")
        assert describe(AlertEvent(alert, 1.0000000000000002)) == (
            "loss is 1.0000000000000002, > 1"
        )


class TestFiringSnapshot:
    def test_an_event_keeps_the_firing_it_was_made_for(self):
        # The first event must still report its own firing.
        experiment = Record(build_alert("loss", "> 2.0"))
        first = evaluate(experiment, [("loss", 2.5)])
        fired_at_first = experiment.alerts[0].last_fired_at

        evaluate(experiment, [("loss", 1.0), ("loss", 2.5)])

        assert first[0].fire_count == 1
        assert first[0].fired_at == fired_at_first
        assert experiment.alerts[0].fire_count == 2


class TestFoldOnEveryLoggingPath:
    def test_a_rule_folds_when_the_caller_collects_no_events(self):
        # log_metric passes no list. The streak and the fire count are part of
        # the record, so they advance whether or not anyone collects the event.
        env = {"jsons": {}, "reload": {}}
        store, _ = live_store(env)
        store.set_alert("run-7", build_alert("loss", "nan"))

        store.log_metric("run-7", "loss", None)

        assert store.get_alerts("run-7")[0].fire_count == 1


class TestFailedWriteDoesNotSpendAFiring:
    def test_a_retry_after_a_failed_write_fires_again(self):
        env = {"jsons": {}, "reload": {}}
        saves = []

        def persist(eid, env_data):
            saves.append(eid)
            if len(saves) == 2:
                raise OSError("disk full")

        store = ExperimentStore(
            ExplodingStore(),
            env_provider=lambda _eid: env,
            persist=persist,
        )
        store.set_alert("run-7", build_alert("loss", "> 2.0"))

        failed = []
        with pytest.raises(OSError):
            store.log_metrics("run-7", {"loss": 2.5}, fired=failed)
        assert failed == []
        assert store.get_alerts("run-7")[0].fire_count == 0

        retried = []
        store.log_metrics("run-7", {"loss": 2.5}, fired=retried)
        assert len(retried) == 1
        assert store.get_alerts("run-7")[0].fire_count == 1
