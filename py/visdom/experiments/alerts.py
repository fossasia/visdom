#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Metric alert rules, and the folding of observations into them.

An :class:`Alert` is a rule attached to one experiment: a metric name, a
condition, and the bookkeeping that decides when the condition has held for
long enough to be worth telling someone about. A rule is shaped to live on
the experiment record alongside the params and metrics it watches, so that
it will be persisted, searched and forked with the environment and survive a
server restart once the record carries it.

A condition is a **fixed enum with a numeric operand**, never an expression:
``>``, ``<`` and ``==`` compare against a constant, ``nan`` catches an
observation that is not a finite number -- including the ``null`` a NaN
becomes on the wire -- and ``stalled`` catches a metric that has stopped
improving. :func:`parse_condition` is the only thing that reads the operand,
and it reads it with ``int()`` or ``float()`` -- an integer operand stays an
integer, because ``float()`` would round the very value the rule names;
nothing here evaluates user text.

Evaluation is a fold, not a query. Every rule carries its own running state
-- the streak of matching observations, the best value seen so far, how many
observations have passed since -- so deciding whether an observation fires
costs the same whether the run has logged ten of them or ten thousand, and
reads nothing but the rule itself. That is what lets it run on the event loop
beside the append rather than behind a re-read of the environment.

A rule fires on the observation that *completes* its streak and not again
until the streak breaks, so a metric that stays over its threshold for an
hour is one notification rather than one per observation. An observation
that is not a finite number does not break a streak: a diverging run is
precisely the one that logs them, and re-arming there would spend a second
notification on the run that already sent one.
"""

from __future__ import annotations

import copy
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional, Union
from urllib.parse import urlsplit


CONDITION_GT = ">"
CONDITION_LT = "<"
CONDITION_EQ = "=="
CONDITION_NAN = "nan"
CONDITION_STALLED = "stalled"

# The conditions that compare an observation against a constant, and so need
# one. The two without an operand watch the shape of the series instead.
THRESHOLD_CONDITIONS = (CONDITION_GT, CONDITION_LT, CONDITION_EQ)
VALID_CONDITIONS = THRESHOLD_CONDITIONS + (CONDITION_NAN, CONDITION_STALLED)

ACTION_TOAST = "toast"
ACTION_WEBHOOK = "webhook"
VALID_ACTIONS = (ACTION_TOAST, ACTION_WEBHOOK)

# The schemes a webhook may be posted to. Everything else -- ``file:``,
# ``gopher:``, a scheme the url author invented -- is refused where the rule
# is written rather than skipped where it would have been sent, so a rule that
# can never be delivered cannot be stored in the first place.
WEBHOOK_SCHEMES = ("http", "https")

# A url is user input kept on the record, so it is bounded the way the message
# is. Browsers stop caring somewhere above 2000 characters and so does this.
MAX_URL_LENGTH = 2000

GOAL_MIN = "min"
GOAL_MAX = "max"
VALID_GOALS = (GOAL_MIN, GOAL_MAX)

DEFAULT_PATIENCE = 10
DEFAULT_FOR_STEPS = 1
DEFAULT_GOAL = GOAL_MIN

# A rule is user input stored on the record and evaluated on every logged
# observation, so the number of them an environment may hold is bounded. The
# same ceiling the tag mapping uses.
MAX_ALERTS_PER_ENV = 20
MAX_MESSAGE_LENGTH = 200

# The fields that are the fold's running state rather than the rule its
# author wrote. They are stored with the rule so that a restart finds the
# streak it left off at, and they are what :meth:`Alert.rearmed` -- and so
# every replacement of a rule -- starts over from.
STATE_FIELDS = (
    "streak",
    "fire_count",
    "last_fired_at",
    "last_fired_step",
    "best",
    "since_best",
)

# ``==`` on two floats is exact, which is the right answer for the integral
# and interned values a threshold is actually written against (``== 0``) and
# the wrong one for everything else. Documented rather than fudged with a
# tolerance nobody asked for: ``>``/``<`` is what a real-valued metric wants.
#
# Which is also why an integer stays an integer everywhere below -- in the
# operand the grammar reads, in the field the rule stores and in the
# observation it is compared against. ``float()`` is lossy past 2**53, so
# ``== 9007199254740993`` would otherwise be stored, reloaded and compared as
# 9007199254740992: a rule watching the integer next to the one written.


def _is_finite_number(value: Any) -> bool:
    """Whether ``value`` is a real number that can be compared with another.

    A ``bool`` is excluded so that ``True`` does not compare as ``1``, and an
    integer too wide to become a float is excluded rather than raising --
    JSON puts no bound on integer length, so an observation can hold one, and
    ``math.isfinite`` would otherwise raise ``OverflowError`` out of a
    request rather than answering. The same exclusion
    :func:`~visdom.experiments.store._is_number` makes, for the same reason.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _as_number(value: Any) -> Optional[Union[int, float]]:
    """``value`` as the number it is, or ``None`` if it is not a finite one.

    A metric logged as a string, a ``None`` or a ``NaN`` cannot be over or
    under a threshold, and saying so here keeps every condition free of the
    question.

    An integer comes back as itself rather than as ``float(value)``: a
    threshold that was kept exact is of no use if the observation it is
    compared against is rounded on the way in, and the comparison operators
    are exact across the two types anyway.
    """
    if not _is_finite_number(value):
        return None
    return value


def _is_diverged(value: Any) -> bool:
    """Whether ``value`` is an observation that is not a finite number.

    That is a NaN or an infinity -- and ``None``, which is the same thing
    after a round trip. An integer too wide to become a float is one as well:
    arithmetic that ran past the finite range, which is what an infinity is.
    Treating it as anything else would have it break a streak here, while the
    ``nan`` condition, which asks only for a non-finite number, would never
    catch it.

    Standard JSON cannot spell a non-finite number, so
    ``NanSafeEncoder`` writes one as ``null``: by the time a diverged metric
    reaches the server it *is* ``None``, and a condition that only matched the
    float would never fire for any client that went over the wire. The store's
    own ``_is_absent`` treats the two spellings as one for the same reason.

    A metric logged as a string is not covered: that is a value of the wrong
    kind rather than arithmetic that went wrong, and it is not absent either.
    """
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return not _is_finite_number(value)
    if isinstance(value, float):
        return not math.isfinite(value)
    return False


def _step_of(step: Any) -> Optional[int]:
    """The step an observation was logged at, as a rule may keep it.

    A step is the caller's counter and is stored on the rule as a whole
    number, so anything else -- a float, a string, a ``bool`` -- is not kept
    rather than written to the record, where it would make the rule unloadable
    on the next read. ``None`` is what a missing step is.
    """
    if isinstance(step, bool) or not isinstance(step, int):
        return None
    return step


def _positive_int(value: Any, field_name: str) -> int:
    """``value`` as an ``int >= 1``, or raise ``ValueError``.

    ``bool`` is refused before ``int`` because it is an ``int`` subclass, and
    ``for_steps=True`` means nothing.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "{0} must be a positive integer, got {1!r}".format(field_name, value)
        )
    if value < 1:
        raise ValueError("{0} must be at least 1, got {1!r}".format(field_name, value))
    return value


def _counter(value: Any, field_name: str) -> int:
    """``value`` as an ``int >= 0``, or raise ``ValueError``.

    A counter starts at zero and only climbs, so zero is legal here where it
    is not for ``for_steps``.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "{0} must be a whole number of observations, got {1!r}".format(
                field_name, value
            )
        )
    if value < 0:
        raise ValueError("{0} cannot be negative, got {1!r}".format(field_name, value))
    return value


def _optional_number(value: Any, field_name: str) -> Optional[Union[int, float]]:
    """``value`` as a finite number, or ``None``; anything else raises.

    A remembered value and a timestamp are either absent or a number that can
    be compared with another one. An integer is left as one, for the reason
    the threshold is: ``best`` is an observation that was written to the
    record, and rounding it on the way back in would have the stall watch
    comparing against a value the series never held.
    """
    if value is None:
        return None
    if not _is_finite_number(value):
        raise ValueError(
            "{0} must be a finite number or absent, got {1!r}".format(field_name, value)
        )
    return value if isinstance(value, int) else float(value)


def _optional_int(value: Any, field_name: str) -> Optional[int]:
    """``value`` as an ``int``, or ``None``; anything else raises.

    A step is the caller's own counter, so a negative one is theirs to pick.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "{0} must be a whole number or absent, got {1!r}".format(field_name, value)
        )
    return value


# The grammar ``int()`` reads: an optional sign, then decimal digits with at
# most one underscore between any two of them. It is spelled out here because
# the operand that gets this far is one ``int()`` has already refused, and the
# only question left is whether it refused the *number* or merely its length.
#
# ``\d`` rather than ``str.isdigit``, which is the wider test -- it answers
# True for '\u00b2', which ``int()`` will not read -- and the underscores are
# part of the grammar rather than noise to strip: they do not count toward the
# conversion limit, so a grouped operand can exceed it while looking nothing
# like a run of digits, and ``float()`` accepts them just as happily.
_WRITTEN_INTEGER = re.compile(r"[+-]?\d(?:_?\d)*")


def _written_number(operand: str) -> Union[int, float]:
    """The number written in ``operand``, as the kind of number it is written as.

    An integer literal comes back as an ``int``. ``float()`` is lossy past
    sixteen digits -- ``float("9007199254740993")`` is ``9007199254740992.0``
    -- and a threshold is the one number in a rule that is written rather
    than measured, so rounding it hands its author a rule watching the
    integer beside the one they typed. Anything else is a ``float``, which is
    what a metric usually is.

    ``ValueError`` out of either conversion is the caller's to report, which
    is where the operand it was read out of is still in hand.
    """
    try:
        return int(operand)
    except ValueError:
        if _WRITTEN_INTEGER.fullmatch(operand.strip()):
            # ``int()`` refuses an operand written as an integer for exactly
            # one reason: it is longer than CPython's integer string
            # conversion limit. Falling through to ``float()`` would parse it
            # anyway -- that limit is ``int()``'s alone -- and round it, which
            # is the one thing this function exists to prevent. A padded
            # threshold is refused where it is written instead of silently
            # becoming its neighbour.
            raise ValueError(
                "{0!r} is written as an integer but is too long for one to "
                "be read exactly".format(operand)
            )
        return float(operand)


# The comparisons are strict and '==' is exact, so an inclusive or negated one
# has no spelling here. Each rejection says what to write instead.
_REJECTED_CONDITIONS = {
    ">=": "the comparison is strict, so write '>' against a threshold a step below",
    "<=": "the comparison is strict, so write '<' against a threshold a step above",
    "!=": "write '==' for the exact value, or '>' or '<' for the side of it",
}


def parse_condition(text: Any) -> tuple:
    """Split a written condition into ``(condition, threshold)``.

    The spelling a caller writes is the one in the docs --
    ``"> 2.0"``, ``"< 0.5"``, ``"== 0"``, ``"nan"``, ``"stalled"`` -- and this
    is the only place it is read. The operand goes through ``int()`` or
    ``float()`` and nothing else, so the worst a hostile condition can be is
    a ``ValueError``; an integer one keeps every digit it was written with.

    ``>=``, ``<=`` and ``!=`` are deliberately absent rather than silently
    read as a neighbouring operator: ``>=`` is not ``>``, and quietly treating
    it as one would move the threshold the caller asked for. A rule that should
    include its threshold is written with a threshold a step away instead.

    The ``nan`` and ``stalled`` keywords are read without regard to case.
    """
    if not isinstance(text, str):
        raise ValueError("condition must be a string, got {0!r}".format(text))
    condition = " ".join(text.split())
    if not condition:
        raise ValueError("condition must not be empty")

    for rejected, instead in _REJECTED_CONDITIONS.items():
        # Checked before the operators below, which would otherwise match the
        # '>' of '>= 2.0' and report its operand '= 2.0' as not being a
        # number -- sending its author looking for the wrong mistake. A lone
        # '=' falls through to the message at the end, which names '=='
        # among the conditions that do exist.
        if condition.startswith(rejected):
            raise ValueError(
                "{0!r} is not one of the conditions; {1}".format(rejected, instead)
            )

    for operator in THRESHOLD_CONDITIONS:
        if not condition.startswith(operator):
            continue
        operand = condition[len(operator) :].strip()
        if not operand:
            raise ValueError(
                "condition {0!r} needs a number to compare against, "
                "for example {0!r} 2.0".format(operator)
            )
        try:
            threshold = _written_number(operand)
        except ValueError:
            raise ValueError("{0!r} is not a number to compare against".format(operand))
        # Not ``math.isfinite``, which raises ``OverflowError`` rather than
        # answering for an integer too wide to become a float -- a 400-digit
        # operand is a number no observation can reach, and it is refused
        # here for the same reason an infinite one is.
        if not _is_finite_number(threshold):
            raise ValueError(
                "a threshold must be a finite number an observation can "
                "reach, got {0!r}; use the 'nan' condition to catch a "
                "metric that is not a finite number".format(operand)
            )
        return operator, threshold

    # The keywords are read without regard to case, so "NaN" -- the way the
    # value itself is usually written -- and "Stalled" name the same rules.
    if condition.lower() in (CONDITION_NAN, CONDITION_STALLED):
        return condition.lower(), None

    raise ValueError(
        "unknown condition {0!r}; expected one of {1}, 'nan', 'stalled'".format(
            text,
            ", ".join("'{0} <number>'".format(op) for op in THRESHOLD_CONDITIONS),
        )
    )


def condition_name(text: Any) -> str:
    """The condition of a rule a caller is naming rather than defining.

    Clearing or picking out one rule needs the condition without its operand,
    so both spellings answer the same way: ``">"`` names the rule, and
    ``"> 2.0"`` -- the way it was written when it was set -- names it too. The
    operand is parsed and discarded rather than ignored, so a nonsense one is
    still an error here.
    """
    if not isinstance(text, str):
        raise ValueError("condition must be a string, got {0!r}".format(text))
    candidate = " ".join(text.split())
    if candidate in VALID_CONDITIONS:
        return candidate
    return parse_condition(candidate)[0]


def parse_webhook_url(text: Any) -> str:
    """The url a webhook rule posts to, refusing everything it is not.

    Shape only: a scheme this server speaks, a host to send it to, no
    credentials, and a length. *Whether* that host may be reached is a
    different question with a different answer, asked by
    :mod:`visdom.server.webhooks` -- it depends on the flags the server was
    started with rather than on the rule, so the same rule is legal on one
    server and refused on another, and a rule reloaded from a record written
    before those flags changed still has to parse.
    """
    if not isinstance(text, str) or not text.strip():
        raise ValueError(
            "the {0!r} action needs a url to post to".format(ACTION_WEBHOOK)
        )
    url = text.strip()
    if len(url) > MAX_URL_LENGTH:
        raise ValueError(
            "a webhook url is limited to {0} characters".format(MAX_URL_LENGTH)
        )

    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        # Read for the check, not for the value. A bracketed address that is
        # not one and a port that is not a number both raise out of the
        # accessor rather than out of the split, which is why all three are in
        # one try: a url the stdlib cannot take apart is not a url this server
        # should be storing.
        parsed.port
    except ValueError as error:
        raise ValueError("{0!r} is not a url: {1}".format(url, error))

    if parsed.scheme not in WEBHOOK_SCHEMES:
        raise ValueError(
            "a webhook url must be {0}, got {1!r}".format(
                " or ".join(WEBHOOK_SCHEMES), parsed.scheme or url
            )
        )
    if "@" in parsed.netloc:
        # Credentials in a url are a secret written onto the experiment record
        # and the oldest way to make a hostile url read as a friendly one:
        # https://hooks.example.com@attacker.example/ is a request to
        # attacker.example. Refused rather than stripped, so nobody is told
        # their secret was kept and then quietly dropped.
        raise ValueError("a webhook url must not carry credentials")
    if not host:
        raise ValueError("{0!r} names no host to post to".format(url))
    return url


@dataclass
class Alert:
    """One alert rule, with the state that decides when it fires.

    ``key`` names the metric watched. ``condition`` is one of
    :data:`VALID_CONDITIONS`, and carries ``threshold`` for the three that
    compare against a constant. ``for_steps`` is the debounce: the condition
    has to hold for that many consecutive observations of ``key`` before the
    rule fires, so a noisy metric crossing a threshold once stays quiet.

    ``patience`` and ``goal`` belong to ``stalled`` alone and are refused on
    any other condition -- a ``patience`` silently doing nothing beside a
    ``>`` is a rule its author would have to read the source to understand.
    ``goal`` says which way the metric improves. Left out, it is ``"min"``,
    which suits a loss; a metric that should rise, such as accuracy, needs
    ``goal="max"`` or the rule will count every gain as a stall.
    ``url`` is the same shape of rule for ``action``: required by ``webhook``
    and refused by ``toast``, which posts nowhere.

    ``for_steps`` composes with ``patience`` on a stall watch: the streak
    counts observations that are already past patience, so a stall held for
    ``for_steps`` observations fires after ``patience + for_steps - 1``
    unimproved ones, and its message reports that many.

    The remaining fields are the fold's running state, and are part of the
    stored record on purpose: a restarted server picks up a streak where it
    left off instead of re-arming every rule it reloads.
    """

    key: str
    condition: str
    threshold: Optional[float] = None
    for_steps: int = DEFAULT_FOR_STEPS
    patience: Optional[int] = None
    goal: Optional[str] = None
    action: str = ACTION_TOAST
    message: str = ""
    url: str = ""
    created_at: float = field(default_factory=time.time)
    streak: int = 0
    fire_count: int = 0
    last_fired_at: Optional[float] = None
    last_fired_step: Optional[int] = None
    best: Optional[float] = None
    since_best: int = 0

    def __post_init__(self):
        # Kept exactly as supplied: a logged key is stored verbatim and every
        # reader compares keys exactly, so a trimmed one would never match.
        if not isinstance(self.key, str) or not self.key.strip():
            raise ValueError("an alert needs the name of the metric to watch")
        # No length limit of its own: a rule has to be able to watch any
        # metric the logger accepted, and the logger takes any name.

        if self.condition not in VALID_CONDITIONS:
            raise ValueError(
                "invalid condition {0!r}; expected one of {1}".format(
                    self.condition, ", ".join(VALID_CONDITIONS)
                )
            )
        if self.action not in VALID_ACTIONS:
            raise ValueError(
                "invalid action {0!r}; expected one of {1}".format(
                    self.action, ", ".join(VALID_ACTIONS)
                )
            )

        if self.condition in THRESHOLD_CONDITIONS:
            if not _is_finite_number(self.threshold):
                raise ValueError(
                    "condition {0!r} needs a finite number to compare "
                    "against, got {1!r}".format(self.condition, self.threshold)
                )
            # An integer is left alone rather than floated: it is already
            # exact, and the rounding would land in the stored record and be
            # redone on every load, so the rule would watch the wrong integer
            # for good rather than only in the comparison.
            if not isinstance(self.threshold, int):
                self.threshold = float(self.threshold)
        elif self.threshold is not None:
            raise ValueError(
                "condition {0!r} compares against nothing, so it takes no "
                "threshold".format(self.condition)
            )

        if self.condition == CONDITION_STALLED:
            self.patience = (
                DEFAULT_PATIENCE
                if self.patience is None
                else _positive_int(self.patience, "patience")
            )
            self.goal = DEFAULT_GOAL if self.goal is None else self.goal
            if self.goal not in VALID_GOALS:
                raise ValueError(
                    "invalid goal {0!r}; expected one of {1}".format(
                        self.goal, ", ".join(VALID_GOALS)
                    )
                )
        else:
            if self.patience is not None:
                raise ValueError(
                    "patience applies to the {0!r} condition only".format(
                        CONDITION_STALLED
                    )
                )
            if self.goal is not None:
                raise ValueError(
                    "goal applies to the {0!r} condition only".format(CONDITION_STALLED)
                )

        self.for_steps = _positive_int(self.for_steps, "for_steps")

        if self.message is None:
            self.message = ""
        if not isinstance(self.message, str):
            raise ValueError(
                "an alert message must be a string, got {0!r}".format(self.message)
            )
        self.message = self.message.strip()
        if len(self.message) > MAX_MESSAGE_LENGTH:
            raise ValueError(
                "an alert message is limited to {0} characters".format(
                    MAX_MESSAGE_LENGTH
                )
            )

        # The running state arrives from storage rather than from a caller,
        # and a junk counter would raise out of the request that logged an
        # observation rather than here.
        self.created_at = _optional_number(self.created_at, "created_at")
        if self.created_at is None:
            self.created_at = time.time()
        self.streak = _counter(self.streak, "streak")
        self.fire_count = _counter(self.fire_count, "fire_count")
        self.since_best = _counter(self.since_best, "since_best")
        self.last_fired_at = _optional_number(self.last_fired_at, "last_fired_at")
        self.last_fired_step = _optional_int(self.last_fired_step, "last_fired_step")
        self.best = _optional_number(self.best, "best")

        if self.url is None:
            self.url = ""
        if self.action == ACTION_WEBHOOK:
            self.url = parse_webhook_url(self.url)
        elif self.url != "":
            # Compared with the empty string rather than tested for truth, so
            # an empty list or a zero is refused instead of being stored as
            # the url of a rule that posts nowhere.
            raise ValueError(
                "a url applies to the {0!r} action only; {1!r} posts nowhere".format(
                    ACTION_WEBHOOK, self.action
                )
            )

    @property
    def rule_id(self) -> tuple:
        """What makes two rules the same rule.

        A metric is allowed more than one rule -- a threshold and a stall
        watch on the same loss are different questions -- so the condition is
        part of the identity and only a repeat of both replaces.
        """
        return (self.key, self.condition)

    def rearmed(self) -> "Alert":
        """A copy of this rule with the fold's running state back at its start.

        What a replacement is built from. Re-stating a rule is how its author
        changes it, and the rule they get back has to be judged by the
        observations it sees rather than by the ones the rule it replaced saw:
        a streak only fires as it is completed, so a replacement that
        inherited a streak which had already fired would stay silent for the
        whole run that follows. The rule handed in may even be one the caller
        read off the record, state and all.

        Loading a rule from storage and forking an environment keep the state
        they find, and go through :meth:`from_dict` rather than through here.
        """
        return Alert.from_dict(
            {
                name: value
                for name, value in self.to_dict().items()
                if name not in STATE_FIELDS
            }
        )

    def to_dict(self) -> dict:
        return {
            "metric": self.key,
            "condition": self.condition,
            "threshold": self.threshold,
            "for_steps": self.for_steps,
            "patience": self.patience,
            "goal": self.goal,
            "action": self.action,
            "message": self.message,
            "url": self.url,
            "created_at": self.created_at,
            "streak": self.streak,
            "fire_count": self.fire_count,
            "last_fired_at": self.last_fired_at,
            "last_fired_step": self.last_fired_step,
            "best": self.best,
            "since_best": self.since_best,
        }

    def to_public_dict(self) -> dict:
        """The rule as a read returns it, with the webhook's path and query cut.

        For Slack and Discord the secret is in the path of the URL, so anyone
        who can read an environment could copy it and post to that channel.
        The server keeps the full URL, which it needs to post after a reload;
        only the scheme and host are shown.
        """
        return public_rule(self.to_dict())

    @classmethod
    def from_dict(cls, data: Any) -> "Alert":
        """The rule a stored record holds, or ``ValueError`` if it is damaged.

        A record is a file somebody can edit, so a missing field is refused
        the same way a wrong one is: as a ``ValueError``, not a ``KeyError``
        out of a dict lookup.
        """
        if not isinstance(data, dict):
            raise ValueError("a stored alert must be an object, got {0!r}".format(data))
        for name in ("metric", "condition"):
            if name not in data:
                raise ValueError("a stored alert has no {0!r}".format(name))
        return cls(
            key=data["metric"],
            condition=data["condition"],
            threshold=data.get("threshold"),
            for_steps=data.get("for_steps", DEFAULT_FOR_STEPS),
            patience=data.get("patience"),
            goal=data.get("goal"),
            action=data.get("action", ACTION_TOAST),
            message=data.get("message", ""),
            url=data.get("url", ""),
            created_at=data.get("created_at", time.time()),
            streak=data.get("streak", 0),
            fire_count=data.get("fire_count", 0),
            last_fired_at=data.get("last_fired_at"),
            last_fired_step=data.get("last_fired_step"),
            best=data.get("best"),
            since_best=data.get("since_best", 0),
        )


def public_url(url: Any) -> Any:
    """``url`` cut to its scheme and host, the form an API response shows.

    The port goes with the path and query, so what a read returns is exactly
    the scheme and host the API describes. An IPv6 host keeps its brackets.
    """
    if not isinstance(url, str) or not url:
        return url
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    if not parts.scheme or not host:
        return None
    if ":" in host:
        host = "[{0}]".format(host)
    return "{0}://{1}".format(parts.scheme, host)


def public_rule(data: Any) -> Any:
    """A copy of one stored rule dict with its webhook URL made public."""
    if not isinstance(data, dict) or not data.get("url"):
        return data
    return dict(data, url=public_url(data["url"]))


@dataclass(frozen=True)
class AlertEvent:
    """A rule that has just fired, and the observation that fired it.

    ``best`` and ``since_best`` are the stall watch's best value and the count
    of observations since it, as they stood at that moment, read off the rule
    here rather than when the text is built: the rule goes on folding, and a
    later observation -- in the batch this event came out of, even -- can
    improve it, leaving the notification quoting a best that was never the
    one the rule stalled against.

    ``fire_count`` and ``fired_at`` are read off the rule for the same reason:
    the webhook body reports the firing this event is, and the rule may have
    fired again by the time that body is built.
    """

    alert: Alert
    value: Any
    step: Optional[int] = None
    best: Optional[float] = None
    since_best: Optional[int] = None
    fire_count: Optional[int] = None
    fired_at: Optional[float] = None

    def __post_init__(self):
        # The rule goes on folding after it fires, so the event keeps its own
        # copy: the equality of an event, and what its text says, must not
        # move with a rule that a later observation has already changed.
        object.__setattr__(self, "alert", copy.copy(self.alert))
        if self.best is None:
            object.__setattr__(self, "best", self.alert.best)
        if self.since_best is None:
            object.__setattr__(self, "since_best", self.alert.since_best)
        if self.fire_count is None:
            object.__setattr__(self, "fire_count", self.alert.fire_count)
        if self.fired_at is None:
            object.__setattr__(self, "fired_at", self.alert.last_fired_at)


def _read_condition(condition: Any, threshold: Any) -> tuple:
    """``(condition, threshold)`` from either way a rule spells them.

    The number is written in the condition (``"> 2.0"``) or beside a bare one
    (``">"`` and ``2.0``), which is how a stored rule reads back.
    """
    if threshold is None:
        return parse_condition(condition)
    name = condition_name(condition)
    if name in THRESHOLD_CONDITIONS and " ".join(condition.split()) != name:
        if parse_condition(condition)[1] != threshold:
            raise ValueError(
                "condition {0!r} and threshold {1!r} name different "
                "numbers".format(condition, threshold)
            )
    return name, threshold


def build_alert(
    key: Any,
    condition: Any,
    for_steps: Any = DEFAULT_FOR_STEPS,
    patience: Any = None,
    goal: Any = None,
    action: Any = ACTION_TOAST,
    message: Any = None,
    url: Any = None,
    threshold: Any = None,
) -> Alert:
    """An :class:`Alert` from the written form a caller sends.

    The one entry point that turns a request into a rule: it reads the
    operand out of ``condition`` and lets :class:`Alert` refuse everything
    else, so a caller gets one kind of error however the rule is wrong.
    """
    parsed, threshold = _read_condition(condition, threshold)
    return Alert(
        key=key,
        condition=parsed,
        threshold=threshold,
        for_steps=DEFAULT_FOR_STEPS if for_steps is None else for_steps,
        patience=patience,
        goal=goal,
        action=ACTION_TOAST if action is None else action,
        message=message,
        url=url,
    )


def _matches(alert: Alert, value: Any) -> bool:
    """Whether this observation satisfies ``alert``, folding in its state.

    The stall watch is the one condition that cannot be a pure predicate: it
    is the series that stalls, not the value, so the best seen so far and the
    count since it was seen are updated here.
    """
    if alert.condition == CONDITION_NAN:
        return _is_diverged(value)

    number = _as_number(value)
    if number is None:
        return False

    if alert.condition == CONDITION_STALLED:
        improved = alert.best is None or (
            number < alert.best if alert.goal == GOAL_MIN else number > alert.best
        )
        if improved:
            alert.best = number
            alert.since_best = 0
            return False
        alert.since_best += 1
        return alert.since_best >= alert.patience

    # Two ints, two floats or one of each: Python compares the pair exactly,
    # which is the whole reason neither the threshold nor the observation was
    # rounded into a float on the way here. Rounding either one would have an
    # observation of 9007199254740993 equal to a threshold of
    # 9007199254740992 and not over it.
    if alert.condition == CONDITION_GT:
        return number > alert.threshold
    if alert.condition == CONDITION_LT:
        return number < alert.threshold
    return number == alert.threshold


def observe(alert: Alert, value: Any, step: Optional[int] = None) -> bool:
    """Fold one observation of ``alert.key`` in; return whether it fires.

    The streak is compared to ``for_steps`` for equality rather than for
    having reached it, which is what makes a rule fire once per unbroken run
    of matching observations: the streak keeps climbing past the threshold
    without firing again, and an observation that does not match resets it and
    re-arms the rule.

    An observation that is not a finite number is the exception, and leaves
    the streak where it is. It is not evidence that the condition stopped
    holding -- a run that is already over its threshold is the one that
    starts logging nulls -- and resetting on it would re-arm the rule and
    spend a second notification on the same run. A value of the wrong kind
    still breaks the streak for a threshold rule: that is a metric logged as
    something other than a number, not arithmetic that went wrong. It does not
    break a stall, since a value that is not a number is not an improvement.
    """
    if alert.condition != CONDITION_NAN and _is_diverged(value):
        return False

    if alert.condition == CONDITION_STALLED and _as_number(value) is None:
        return False

    if _matches(alert, value):
        alert.streak += 1
    else:
        alert.streak = 0
        return False

    if alert.streak != alert.for_steps:
        return False

    alert.fire_count += 1
    alert.last_fired_at = time.time()
    alert.last_fired_step = _step_of(step)
    return True


def evaluate(experiment, observations, step: Optional[int] = None) -> list:
    """Fold ``observations`` into ``experiment``'s rules; return what fired.

    ``experiment`` is anything with an ``alerts`` list, which is the rules it
    holds. It is read as an attribute, so an object without one is an error
    rather than a quiet "no rules".

    ``observations`` is what was just logged, either as a mapping or as
    ``(key, value)`` pairs, the same two shapes ``log_metrics`` takes. It is
    the values themselves, not the series they were appended to. Nothing here
    reads the metric history, so a run with a long one costs no more than a
    run on its first step.

    The rules are mutated in place, so the caller's next write of the
    experiment carries the new state. That is the only reason this is called
    before the record is serialised rather than after.

    The list holds at most one rule per metric and condition, which is what
    :func:`~visdom.experiments.store.ExperimentStore` enforces when a rule is
    set. A record that holds two, from a file edited by hand, is refused here
    before anything is folded, rather than folding each on its own streak.
    """
    alerts = experiment.alerts
    if not alerts:
        return []

    watched: dict = {}
    seen: set = set()
    for alert in alerts:
        if alert.rule_id in seen:
            raise ValueError(
                "more than one alert rule names {0!r} {1!r}; a metric and a "
                "condition name one rule".format(alert.key, alert.condition)
            )
        seen.add(alert.rule_id)
        watched.setdefault(alert.key, []).append(alert)

    step = _step_of(step)
    items = observations.items() if hasattr(observations, "items") else observations
    fired = []
    for key, value in items:
        for alert in watched.get(key, ()):
            if observe(alert, value, step):
                fired.append(AlertEvent(alert=alert, value=value, step=step))
    return fired


def _written(number: Any) -> str:
    """``number`` as it goes into a notification, without rounding it.

    An integer is written out in full. ``"{0:.12g}"`` turns
    ``9007199254740993`` into ``'9.00719925474e+15'`` -- which is also what
    the threshold beside it would be written as, so a message about a value
    crossing a threshold would name the same number twice and read as though
    the rule had fired on its own threshold. The fold judges those two apart;
    the text has to as well.

    A float is written as ``repr`` gives it: the shortest text that reads back
    as the same float. Any fixed digit count is a guess at how close two
    values are, and a wrong one prints a crossing as if nothing had happened.
    """
    if isinstance(number, int) and not isinstance(number, bool):
        return str(number)
    return repr(float(number))


def describe(event: AlertEvent, env_id: Optional[str] = None) -> str:
    """The notification text for a fired rule.

    A caller's own ``message`` is used verbatim when it set one -- it is the
    sentence they wanted, and interpolating into it would make the rule's text
    a format string. Otherwise the message is built from the rule, the
    observation that fired it and the environment it fired in, because a toast
    arrives with none of that context around it.

    Numbers are written by :func:`_written`, which is what keeps the
    crossing visible: a rule on ``> 1.0000001`` that fired on ``1.00000011``
    would otherwise report that "loss is 1, > 1".
    """
    alert = event.alert
    where = "" if not env_id else "{0}: ".format(env_id)
    if alert.message:
        return "{0}{1}".format(where, alert.message)

    at = "" if event.step is None else " at step {0}".format(event.step)

    if alert.condition == CONDITION_NAN:
        # ``None`` is what a NaN or an infinity looks like after the JSON on
        # the wire has been through it, and "is None" is not what happened.
        # So is an integer too wide for a float, whose digits would fill the text.
        overflowed = isinstance(event.value, int) and _is_diverged(event.value)
        arrived = (
            "not a finite number"
            if event.value is None or overflowed
            else str(event.value)
        )
        return "{0}{1} is {2}{3}".format(where, alert.key, arrived, at)

    if alert.condition == CONDITION_STALLED:
        # The value that fired the rule leads, as it does for a threshold:
        # "has not improved" says nothing about where the metric now sits.
        now = "" if event.value is None else " is {0} and".format(_written(event.value))
        best = "" if event.best is None else " (best {0})".format(_written(event.best))
        unit = "observation" if event.since_best == 1 else "observations"
        return "{0}{1}{2} has not improved in {3} {4}{5}{6}".format(
            where, alert.key, now, event.since_best, unit, best, at
        )

    held = (
        "" if alert.for_steps == 1 else " for {0} observations".format(alert.for_steps)
    )
    return "{0}{1} is {2}, {3} {4}{5}{6}".format(
        where,
        alert.key,
        _written(event.value),
        alert.condition,
        _written(alert.threshold),
        held,
        at,
    )
