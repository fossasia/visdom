#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Integration tests for the alert endpoint and the notification it sends.

Two halves. The endpoint is an ordinary metadata write -- it answers with the
environment's rules, persists them inside the experiment, and is refused on a
readonly server the way the other writes are. The notification is the half
nothing else in the suite can see: a rule is evaluated where the metrics it
watches arrive, so what proves the feature works is that logging a metric to
``/experiments/log`` makes a toast appear on the sockets watching that
environment, with the state behind it written to disk.
"""

import asyncio
import contextlib
import json
import os
import threading
from unittest import mock
from urllib.parse import urlsplit

import pytest
import requests

import visdom
from visdom.data_model import JSONStore
from visdom.server import webhooks
from visdom.server.handlers import socket_handlers, web_handlers
from visdom.experiments import ExperimentStore
from visdom.experiments.store import METADATA_KEY

from testutils.fakes import FakeSocket, SpyStore
from testutils.http import VisdomHTTPTestCase
from testutils.sockets import open_sub

pytestmark = pytest.mark.integration


class AlertsTestCase(VisdomHTTPTestCase):
    def set_alert(self, metric="loss", condition="> 2.0", eid="main", **extra):
        alert = {"metric": metric, "condition": condition}
        alert.update(extra)
        return self.post_json(
            "/experiments/alerts", {"action": "set", "eid": eid, "alert": alert}
        )

    def clear_alert(self, metric="loss", condition=None, eid="main"):
        return self.post_json(
            "/experiments/alerts",
            {
                "action": "clear",
                "eid": eid,
                "metric": metric,
                "condition": condition,
            },
        )

    def log_metric(self, value, metric="loss", step=None, eid="main"):
        return self.post_json(
            "/experiments/log",
            {"action": "metrics", "eid": eid, "metrics": {metric: value}, "step": step},
        )

    def stored_alerts(self, eid="main"):
        """The rules as they were written to disk, not as the reply had them."""
        experiment = ExperimentStore(JSONStore(self.env_path)).get_experiment(eid)
        return [] if experiment is None else [a.to_dict() for a in experiment.alerts]

    def notifications(self, sub):
        return [
            message["data"]["message"]
            for message in sub.sent
            if message.get("command") == "notification"
        ]

    def subscribe(self, eid="main", sid="sub"):
        sub = FakeSocket(sid, eid)
        self._app.subs[sid] = sub
        return sub


class TestAlertsEndpoint(AlertsTestCase):
    def test_a_rule_is_stored_and_returned(self):
        response = self.set_alert(for_steps=3, message="too high")

        self.assertEqual(response.code, 200)
        rules = json.loads(response.body)
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["metric"], "loss")
        self.assertEqual(rules[0]["condition"], ">")
        self.assertEqual(rules[0]["threshold"], 2.0)
        self.assertEqual(rules[0]["for_steps"], 3)
        self.assertEqual(rules[0]["message"], "too high")
        self.assertEqual(rules[0]["fire_count"], 0)
        self.assertEqual(self.stored_alerts(), rules)

    def test_a_rule_needs_no_experiment_to_exist_first(self):
        # The order that makes the feature useful: the rule goes on before the
        # run has logged anything for it to judge.
        self.assertEqual(self.stored_alerts(), [])
        self.set_alert()
        self.assertEqual(len(self.stored_alerts()), 1)

    def test_get_answers_with_the_rules(self):
        self.set_alert()
        self.set_alert(condition="stalled", patience=4)

        from_get = self.fetch("/experiments/alerts?eid=main")
        from_post = self.post_json("/experiments/alerts", {"action": "get"})

        self.assertEqual(from_get.code, 200)
        self.assertEqual(json.loads(from_get.body), json.loads(from_post.body))
        self.assertEqual(
            [rule["condition"] for rule in json.loads(from_get.body)],
            [">", "stalled"],
        )

    def test_get_on_an_environment_with_no_rules_is_an_empty_list(self):
        response = self.fetch("/experiments/alerts?eid=never-seen")
        self.assertEqual(response.code, 200)
        self.assertEqual(json.loads(response.body), [])

    def test_restating_a_rule_replaces_it(self):
        self.set_alert(condition="> 2.0")
        rules = json.loads(self.set_alert(condition="> 9.0").body)

        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["threshold"], 9.0)

    def test_a_rule_read_back_can_be_set_again(self):
        self.set_alert(condition="> 9007199254740993", for_steps=3, message="high")
        self.set_alert(condition="nan")
        self.set_alert(metric="acc", condition="stalled", patience=4, goal="max")
        rules = json.loads(self.fetch("/experiments/alerts?eid=main").body)

        for rule in rules:
            response = self.post_json(
                "/experiments/alerts", {"action": "set", "eid": "copy", "alert": rule}
            )
            self.assertEqual(response.code, 200, response.body)

        def without_time(rule):
            return {k: v for k, v in rule.items() if k != "created_at"}

        copied = json.loads(response.body)
        self.assertEqual(
            [without_time(rule) for rule in copied],
            [without_time(rule) for rule in rules],
        )

    def test_a_threshold_beside_the_condition_has_to_fit_it(self):
        for condition, threshold, code in (
            (">", 2, 200),
            ("> 2.0", 2, 200),
            ("> 2.0", 3, 400),
            (">", None, 400),
            (">", "2", 400),
            (">", True, 400),
            ("nan", 2, 400),
            ("stalled", 2, 400),
        ):
            with self.subTest(condition=condition, threshold=threshold):
                response = self.set_alert(condition=condition, threshold=threshold)
                self.assertEqual(response.code, code, response.body)

    def test_one_metric_may_carry_two_conditions(self):
        self.set_alert(condition="> 2.0")
        rules = json.loads(self.set_alert(condition="nan").body)

        self.assertEqual([rule["condition"] for rule in rules], [">", "nan"])

    def test_clearing_a_metric_drops_all_of_its_rules(self):
        self.set_alert(condition="> 2.0")
        self.set_alert(condition="nan")
        self.set_alert(metric="acc", condition="< 0.1")

        rules = json.loads(self.clear_alert("loss").body)

        self.assertEqual([rule["metric"] for rule in rules], ["acc"])
        self.assertEqual(len(self.stored_alerts()), 1)

    def test_clearing_one_condition_leaves_the_other(self):
        self.set_alert(condition="> 2.0")
        self.set_alert(condition="nan")

        rules = json.loads(self.clear_alert("loss", condition="> 2.0").body)

        self.assertEqual([rule["condition"] for rule in rules], ["nan"])

    def test_set_and_clear_agree_on_a_metric_with_whitespace_around_it(self):
        # A rule must be clearable under the exact name it was set with.
        self.set_alert(metric="  loss  ", condition="> 2.0")
        self.assertEqual(len(self.stored_alerts()), 1)

        rules = json.loads(self.clear_alert("  loss  ").body)

        self.assertEqual(rules, [])
        self.assertEqual(self.stored_alerts(), [])

    def test_a_condition_may_be_named_without_its_operand(self):
        self.set_alert(condition="> 2.0")
        rules = json.loads(self.clear_alert("loss", condition=">").body)
        self.assertEqual(rules, [])

    def test_clearing_a_rule_that_was_never_set_is_not_an_error(self):
        self.set_alert()
        response = self.clear_alert("accuracy")
        self.assertEqual(response.code, 200)
        self.assertEqual(len(json.loads(response.body)), 1)

    def test_clearing_on_an_environment_with_no_experiment_is_404(self):
        response = self.clear_alert("loss", eid="never-seen")
        self.assertEqual(response.code, 404)

    def test_a_finished_run_refuses_a_new_rule(self):
        self.log_metric(1.0)
        self.post_json(
            "/experiments/log",
            {"action": "finish", "eid": "main", "status": "finished"},
        )

        response = self.set_alert()

        self.assertEqual(response.code, 409)
        self.assertEqual(self.stored_alerts(), [])

    def test_a_rule_that_does_not_make_sense_is_400(self):
        # pytest cannot parametrize a unittest method.
        refused = [
            {"metric": "loss", "condition": ">= 2.0"},
            {"metric": "loss", "condition": "> abc"},
            {"metric": "loss", "condition": ""},
            {"metric": "", "condition": "> 2.0"},
            {"metric": "loss"},
            {"condition": "> 2.0"},
            {"metric": "loss", "condition": "nan", "patience": 3},
            {"metric": "loss", "condition": "> 2.0", "for_steps": 0},
            {"metric": "loss", "condition": "stalled", "goal": "lower"},
            {"metric": "loss", "condition": "nan", "action": "webhook"},
        ]
        for alert in refused:
            with self.subTest(alert=alert):
                response = self.post_json(
                    "/experiments/alerts",
                    {"action": "set", "eid": "main", "alert": alert},
                )
                self.assertEqual(response.code, 400)
        self.assertEqual(self.stored_alerts(), [])

    def test_a_refused_condition_keeps_a_non_latin1_character_in_its_error(self):
        # U+4E2D is outside Latin-1, which is what a status line can carry; the
        # error has to reach the body whole for the caller to read it.
        response = self.post_json(
            "/experiments/alerts",
            {
                "action": "set",
                "eid": "main",
                "alert": {"metric": "loss", "condition": "> 中"},
            },
        )

        self.assertEqual(response.code, 400)
        self.assertIn("中", json.loads(response.body)["error"])
        self.assertEqual(self.stored_alerts(), [])

    def test_a_set_without_a_rule_object_is_400(self):
        for body in (
            {"action": "set", "eid": "main"},
            {"action": "set", "eid": "main", "alert": "loss > 2"},
            {"action": "set", "eid": "main", "alert": ["loss", "> 2"]},
        ):
            with self.subTest(body=body):
                self.assertEqual(self.post_json("/experiments/alerts", body).code, 400)

    def test_a_refusal_explains_itself_in_the_body(self):
        response = self.set_alert(condition=">= 2.0")

        self.assertEqual(response.code, 400)
        answer = json.loads(response.body)
        self.assertFalse(answer["success"])
        self.assertIn(">=", answer["error"])

    def test_a_condition_outside_latin_1_is_refused_rather_than_breaking(self):
        # The body can carry U+4E2D; the latin-1 HTTP status line cannot.
        response = self.set_alert(condition="> 2.0\u4e2d")

        self.assertEqual(response.code, 400)
        answer = json.loads(response.body)
        self.assertFalse(answer["success"])
        self.assertIn("\u4e2d", answer["error"])

    def test_an_environment_name_outside_latin_1_is_refused_the_same_way(self):
        self.log_metric(1.0, eid="env_\u00e9\u00e0\u00fc\u4e2d")
        self.post_json(
            "/experiments/log",
            {
                "action": "finish",
                "eid": "env_\u00e9\u00e0\u00fc\u4e2d",
                "status": "finished",
            },
        )

        response = self.set_alert(eid="env_\u00e9\u00e0\u00fc\u4e2d")

        self.assertEqual(response.code, 409)
        self.assertFalse(json.loads(response.body)["success"])

    def test_an_environment_that_is_not_named_by_a_string_is_400(self):
        for action in ("get", "set", "clear"):
            for eid in (12, ["main"], {"eid": "main"}, True):
                with self.subTest(action=action, eid=eid):
                    response = self.post_json(
                        "/experiments/alerts", {"action": action, "eid": eid}
                    )

                    self.assertEqual(response.code, 400)
                    self.assertIn("eid", json.loads(response.body)["error"])

    def test_a_null_environment_is_main(self):
        self.set_alert(metric="loss", condition="> 2.0")

        response = self.post_json("/experiments/alerts", {"action": "get", "eid": None})

        self.assertEqual(response.code, 200)
        self.assertEqual([r["metric"] for r in json.loads(response.body)], ["loss"])

    def test_a_clear_without_a_metric_is_400(self):
        response = self.post_json(
            "/experiments/alerts", {"action": "clear", "eid": "main"}
        )
        self.assertEqual(response.code, 400)

    def test_an_unknown_key_in_the_alert_is_400_and_named(self):
        response = self.set_alert(for_step=3)

        self.assertEqual(response.code, 400)
        self.assertIn("for_step", json.loads(response.body)["error"])
        self.assertEqual(self.stored_alerts(), [])

    def test_an_unknown_key_in_the_request_is_400_and_named(self):
        response = self.post_json(
            "/experiments/alerts",
            {
                "action": "set",
                "eid": "main",
                "alert": {"metric": "loss", "condition": "> 2.0"},
                "bogus": 1,
            },
        )

        self.assertEqual(response.code, 400)
        self.assertIn("bogus", json.loads(response.body)["error"])
        self.assertEqual(self.stored_alerts(), [])

    def test_an_unknown_action_is_400(self):
        response = self.post_json("/experiments/alerts", {"action": "fire"})
        self.assertEqual(response.code, 400)

    def test_the_rules_survive_a_fork_pointing_at_the_new_environment(self):
        self.set_alert()
        self.post_json("/fork_env", {"prev_eid": "main", "eid": "forked"})

        self.assertEqual(len(self.stored_alerts("forked")), 1)


class TestWebhookRulesAreRefusedByDefault(AlertsTestCase):
    """A server nobody configured takes no webhook rule at all.

    The refusal is at set time, which is the whole point of the flag: a rule
    the server would never post is a rule that would sit on the record looking
    armed, and the person who set it is here now with a response to read.
    """

    def test_a_webhook_rule_is_403(self):
        response = self.set_alert(action="webhook", url="https://hooks.example.com/t")

        self.assertEqual(response.code, 403)
        body = json.loads(response.body)
        self.assertFalse(body["success"])
        self.assertIn("-allow_webhooks", body["error"])

    def test_nothing_is_stored_for_a_refused_rule(self):
        self.set_alert(action="webhook", url="https://hooks.example.com/t")
        self.assertEqual(self.stored_alerts(), [])

    def test_a_toast_rule_is_unaffected(self):
        self.assertEqual(self.set_alert().code, 200)

    def test_a_webhook_rule_with_no_url_is_400_not_403(self):
        # The rule is unreadable before the policy is ever asked: a caller who
        # forgot the url gets told that rather than being told about a flag.
        response = self.set_alert(action="webhook")

        self.assertEqual(response.code, 400)
        self.assertNotIn("-allow_webhooks", json.loads(response.body)["error"])


class TestAWebhookTargetInTheSharedRange(AlertsTestCase):
    """A shared-range address is refused even when the allowlist names it.

    The allowlist is named here on purpose, and ``-allow_local_webhooks`` is
    left off: 100.64.0.0/10 is carrier-grade NAT space, which Python does not
    call private and which is not on the internet either, so only the address
    check can refuse it.
    """

    app_kwargs = {
        "allow_webhooks": True,
        "webhook_hosts": ["100.100.100.200"],
    }

    def test_a_shared_address_is_403_even_when_named(self):
        response = self.set_alert(action="webhook", url="http://100.100.100.200/t")

        self.assertEqual(response.code, 403)
        self.assertIn("-allow_local_webhooks", json.loads(response.body)["error"])
        self.assertEqual(self.stored_alerts(), [])


class TestWebhookRulesWithTheFlags(AlertsTestCase):
    app_kwargs = {
        "allow_webhooks": True,
        "webhook_hosts": ["hooks.example.com", ".relay.example"],
    }

    def test_an_allowed_host_is_stored_with_its_url(self):
        response = self.set_alert(action="webhook", url="https://hooks.example.com/t")

        self.assertEqual(response.code, 200)
        rules = json.loads(response.body)
        self.assertEqual(rules[0]["action"], "webhook")
        self.assertEqual(rules[0]["url"], "https://hooks.example.com/***")
        self.assertEqual(self.stored_alerts()[0]["url"], "https://hooks.example.com/t")

    def test_a_read_never_returns_the_path_of_a_webhook_url(self):
        # For Slack and Discord the path is the secret, so a reader who can
        # see the rules must not be able to copy it.
        secret = "https://hooks.example.com/services/T0/B0/SECRET?token=abc"
        self.set_alert(action="webhook", url=secret)

        read = json.loads(self.fetch("/experiments/alerts?eid=main").body)
        self.assertEqual(read[0]["url"], "https://hooks.example.com/***")
        self.assertNotIn("SECRET", json.dumps(read))
        self.assertEqual(self.stored_alerts()[0]["url"], secret)

    def test_a_webhook_rule_set_again_from_a_read_keeps_its_full_url(self):
        secret = "https://hooks.example.com/services/T000/B000/secret"
        self.set_alert(action="webhook", url=secret)
        rule = json.loads(self.fetch("/experiments/alerts?eid=main").body)[0]
        self.assertNotIn("secret", json.dumps(rule))

        rule["message"] = "edited"
        body = {"action": "set", "eid": "main", "alert": rule}
        response = self.post_json("/experiments/alerts", body)

        self.assertEqual(response.code, 200, response.body)
        self.assertNotIn(b"secret", response.body)
        [stored] = self.stored_alerts()
        self.assertEqual((stored["url"], stored["message"]), (secret, "edited"))

    def deliveries_after_setting(self, url):
        """Where a firing is posted once a rule for ``:8443/old`` is set to ``url``."""
        self.set_alert(action="webhook", url="https://hooks.example.com:8443/old")
        response = self.set_alert(action="webhook", url=url)
        self.assertEqual(response.code, 200, response.body)
        with mock.patch.object(web_handlers.webhooks, "dispatch") as dispatch:
            self.log_metric(2.5)
        return [call.args[1].alert.url for call in dispatch.call_args_list]

    def test_a_bare_host_replaces_the_stored_url(self):
        bare = "https://hooks.example.com"
        self.assertEqual(self.deliveries_after_setting(bare), [bare])

    def test_a_hidden_url_keeps_the_stored_url(self):
        self.assertEqual(
            self.deliveries_after_setting("https://hooks.example.com/***"),
            ["https://hooks.example.com:8443/old"],
        )

    def test_a_hidden_url_with_no_stored_rule_is_400(self):
        response = self.set_alert(action="webhook", url="https://hooks.example.com/***")
        self.assertEqual(response.code, 400)
        self.assertIn("full url", json.loads(response.body)["error"])
        self.assertEqual(self.stored_alerts(), [])

    def test_log_search_and_compare_never_return_the_path_of_a_webhook_url(self):
        secret = "https://hooks.example.com/services/T0/B0/SECRET?token=abc"
        self.set_alert(action="webhook", url=secret)

        responses = [
            self.log_metric(1.0),
            self.post_json("/experiments/search", {"query": ""}),
            self.post_json("/experiments/compare", {"env_ids": ["main"]}),
        ]

        for response in responses:
            self.assertEqual(response.code, 200)
            self.assertNotIn("SECRET", response.body.decode())
            self.assertIn("https://hooks.example.com", response.body.decode())
        self.assertEqual(self.stored_alerts()[0]["url"], secret)

    def test_a_subdomain_of_a_dotted_entry_is_allowed(self):
        response = self.set_alert(
            metric="acc", action="webhook", url="https://eu.relay.example/t"
        )
        self.assertEqual(response.code, 200)

    def test_a_webhook_rule_is_posted_and_never_toasted(self):
        posted = []

        async def post_alert(url, payload, **_kwargs):
            posted.append((url, payload))

        sub = self.subscribe()
        with mock.patch.object(webhooks, "post_alert", post_alert):
            self.set_alert(action="webhook", url="https://hooks.example.com/t")
            self.log_metric(2.5, step=1)
            # the post is spawned on the loop, so let it run before looking
            self.io_loop.run_sync(lambda: asyncio.sleep(0.05))

        self.assertEqual(self.notifications(sub), [])
        self.assertEqual(len(posted), 1)
        url, payload = posted[0]
        self.assertEqual(url, "https://hooks.example.com/t")
        self.assertEqual(payload["metric"], "loss")
        self.assertEqual(payload["value"], 2.5)

    def test_a_host_nobody_named_is_403(self):
        response = self.set_alert(action="webhook", url="https://attacker.example/t")

        self.assertEqual(response.code, 403)
        self.assertIn("-webhook_hosts", json.loads(response.body)["error"])

    def test_a_loopback_target_is_403_even_when_named(self):
        # The allowlist says which hosts, and the local flag says whether an
        # address off the internet counts. This server set only the first.
        response = self.set_alert(action="webhook", url="http://127.0.0.1:9/t")

        self.assertEqual(response.code, 403)
        self.assertIn("-allow_local_webhooks", json.loads(response.body)["error"])

    def test_the_metadata_service_is_403(self):
        response = self.set_alert(
            action="webhook", url="http://169.254.169.254/latest/meta-data/"
        )
        self.assertEqual(response.code, 403)
        # Refused by the address check, not only by the allowlist.
        self.assertIn("-allow_local_webhooks", json.loads(response.body)["error"])

    def test_a_scheme_this_server_does_not_speak_is_400(self):
        response = self.set_alert(action="webhook", url="file:///etc/passwd")
        self.assertEqual(response.code, 400)

    def test_a_toast_rule_still_refuses_a_url(self):
        response = self.set_alert(url="https://hooks.example.com/t")
        self.assertEqual(response.code, 400)

    def test_a_webhook_rule_can_be_cleared_like_any_other(self):
        self.set_alert(action="webhook", url="https://hooks.example.com/t")
        self.assertEqual(json.loads(self.clear_alert().body), [])


class TestAlertWritesAreOnlyForChanges(AlertsTestCase):
    """What a change to the rules costs when it is not a change at all.

    A rule lives inside the environment file, so persisting one means writing
    the whole of it -- every window, every metric series, every pane of layout
    beside the few hundred bytes of metadata that actually changed. A request
    that removed no rule has no business queueing that, and marking the
    environment dirty would have the autosave write it a second time.
    """

    def get_app(self):
        # ``ServerState`` keeps its own reference to the store, so the spy has
        # to be what the application builds for itself.
        with mock.patch("visdom.server.app.JSONStore", SpyStore):
            app = super().get_app()
        self.spy = app.storage
        return app

    def dirty(self, eid="main"):
        return self._app.server_state.dirty_envs.get(eid, 0)

    def quiet(self):
        """Forget what setting the rule up cost, and watch only what follows."""
        self.spy.calls["save_env"].clear()
        self._app.server_state.dirty_envs.clear()

    def test_a_clear_that_removes_nothing_writes_nothing(self):
        self.set_alert()
        self.quiet()

        response = self.clear_alert("accuracy")

        self.assertEqual(response.code, 200)
        self.assertEqual(len(json.loads(response.body)), 1)
        self.assertEqual(self.spy.calls["save_env"], [])
        self.assertEqual(self.dirty(), 0)

    def test_a_clear_naming_a_condition_no_rule_has_writes_nothing(self):
        # The other way a clear matches nothing: the metric is watched, but
        # not by a rule with that condition.
        self.set_alert(condition="> 2.0")
        self.quiet()

        response = self.clear_alert("loss", condition="stalled")

        self.assertEqual(response.code, 200)
        self.assertEqual(len(json.loads(response.body)), 1)
        self.assertEqual(self.spy.calls["save_env"], [])
        self.assertEqual(self.dirty(), 0)

    def test_a_clear_that_removes_a_rule_still_writes_and_marks(self):
        # The half that must not be lost in the skipping.
        self.set_alert()
        self.quiet()

        response = self.clear_alert("loss")

        self.assertEqual(response.code, 200)
        self.assertEqual(json.loads(response.body), [])
        self.assertEqual(self.spy.calls["save_env"], ["main"])
        self.assertEqual(self.dirty(), 1)
        self.assertEqual(self.stored_alerts(), [])

    def test_setting_a_rule_writes_and_marks(self):
        self.quiet()

        response = self.set_alert()

        self.assertEqual(response.code, 200)
        self.assertEqual(self.spy.calls["save_env"], ["main"])
        self.assertEqual(self.dirty(), 1)


class TestAlertsReadonly(AlertsTestCase):
    app_kwargs = {"readonly": True}

    def test_reading_the_rules_is_allowed(self):
        response = self.fetch("/experiments/alerts?eid=main")
        self.assertEqual(response.code, 200)
        self.assertEqual(json.loads(response.body), [])

    def test_setting_and_clearing_are_refused(self):
        for response in (self.set_alert(), self.clear_alert("loss")):
            self.assertEqual(response.code, 403)
            self.assertFalse(json.loads(response.body)["success"])
        self.assertEqual(self.stored_alerts(), [])


class TestAlertNotifications(AlertsTestCase):
    def test_a_crossed_threshold_notifies_the_environment(self):
        sub = self.subscribe()
        self.set_alert(condition="> 2.0")

        quiet = self.log_metric(1.0, step=1)
        self.assertEqual(self.notifications(sub), [])

        loud = self.log_metric(2.5, step=2)

        self.assertEqual(quiet.code, 200)
        self.assertEqual(loud.code, 200)
        self.assertEqual(
            self.notifications(sub), ["main: loss is 2.5, > 2.0 at step 2"]
        )
        self.assertEqual(sub.last("notification")["data"]["type"], "warning")

    def test_the_firing_is_recorded_on_the_rule(self):
        self.set_alert(condition="> 2.0")
        self.log_metric(2.5, step=7)

        stored = self.stored_alerts()[0]
        self.assertEqual(stored["fire_count"], 1)
        self.assertEqual(stored["last_fired_step"], 7)
        self.assertIsNotNone(stored["last_fired_at"])

    def test_the_debounce_holds_across_requests(self):
        # Each observation is its own request, so the streak only works
        # because it is read back out of the stored record every time.
        sub = self.subscribe()
        self.set_alert(condition="> 2.0", for_steps=3)

        for step, value in enumerate([2.5, 2.5]):
            self.log_metric(value, step=step)
        self.assertEqual(self.notifications(sub), [])
        self.assertEqual(self.stored_alerts()[0]["streak"], 2)

        self.log_metric(2.5, step=2)

        self.assertEqual(len(self.notifications(sub)), 1)
        self.assertIn("for 3 observations", self.notifications(sub)[0])

    def test_a_metric_that_stays_over_its_threshold_notifies_once(self):
        sub = self.subscribe()
        self.set_alert(condition="> 2.0")

        for step in range(5):
            self.log_metric(2.5, step=step)

        self.assertEqual(len(self.notifications(sub)), 1)
        self.assertEqual(self.stored_alerts()[0]["fire_count"], 1)

    def test_a_diverged_metric_fires_the_nan_rule_and_not_the_threshold(self):
        # Visdom's encoder sends a non-finite metric as null.
        sub = self.subscribe()
        self.set_alert(condition="> 2.0")
        self.set_alert(condition="nan")

        self.log_metric(None, step=3)

        messages = self.notifications(sub)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0], "main: loss is not a finite number at step 3")
        self.assertEqual([rule["fire_count"] for rule in self.stored_alerts()], [0, 1])

    def test_a_non_finite_number_sent_as_one_fires_it_too(self):
        # Tornado's decoder accepts the Infinity/NaN tokens, so a caller that
        # is not a visdom client can still put one in the body.
        sub = self.subscribe()
        self.set_alert(condition="nan")

        self.log_metric(float("inf"), step=4)

        self.assertEqual(self.notifications(sub), ["main: loss is inf at step 4"])

    def test_an_integer_too_wide_for_a_float_does_not_break_the_request(self):
        # Too wide for a float: only the 'nan' rule catches it.
        sub = self.subscribe()
        self.set_alert(condition="> 2.0")
        self.set_alert(condition="nan")

        response = self.log_metric(10**400, step=5)

        self.assertEqual(response.code, 200)
        self.assertEqual(
            self.notifications(sub), ["main: loss is not a finite number at step 5"]
        )

    def test_an_eid_that_is_not_a_string_is_refused_rather_than_raising(self):
        # A numeric eid must not raise out of ``extract_eid`` as a 500.
        response = self.post_json("/experiments/alerts", {"action": "get", "eid": 42})
        self.assertEqual(response.code, 400)
        self.assertIn("eid", json.loads(response.body)["error"])

    def test_a_stall_watch_fires_on_the_run_that_stopped_improving(self):
        sub = self.subscribe()
        self.set_alert(metric="acc", condition="stalled", patience=2, goal="max")

        for step, value in enumerate([0.1, 0.9, 0.5, 0.5]):
            self.log_metric(value, metric="acc", step=step)

        self.assertEqual(len(self.notifications(sub)), 1)
        self.assertIn("has not improved in 2 observations", self.notifications(sub)[0])
        self.assertIn("best 0.9", self.notifications(sub)[0])

    def test_a_stall_toast_after_a_save_retry_names_both_losses(self):
        sub = self.subscribe()
        self.set_alert(condition="stalled", patience=1)
        self.log_metric(0.5, step=1)

        error = OSError("no space left on device")
        with mock.patch.object(self._app.storage, "save_env", side_effect=error):
            self.assertEqual(self.log_metric(0.75, step=2).code, 500)
        self.assertEqual(self.notifications(sub), [])

        self.assertEqual(self.log_metric(0.75, step=2).code, 200)
        self.assertEqual(
            self.notifications(sub),
            [
                "main: loss is 0.75 and has not improved in 1 observation "
                "(best 0.5) at step 2"
            ],
        )

    def test_a_caller_s_own_message_is_what_arrives(self):
        sub = self.subscribe()
        self.set_alert(condition="nan", message="the loss diverged")

        self.log_metric(float("nan"))

        self.assertEqual(self.notifications(sub), ["main: the loss diverged"])

    def test_a_websocket_subscriber_gets_the_notification(self):
        # Polling is covered by ``TestAlertNotificationsOverPolling``.
        websocket = self.subscribe(sid="websocket")
        self.set_alert(condition="> 2.0")

        self.log_metric(2.5, step=1)

        expected = {
            "command": "notification",
            "data": {
                "message": "main: loss is 2.5, > 2.0 at step 1",
                "type": "warning",
            },
        }
        self.assertEqual(websocket.last("notification"), expected)

    def test_only_the_environment_being_watched_hears_about_it(self):
        watching = self.subscribe(eid="main", sid="watching")
        elsewhere = self.subscribe(eid="other", sid="elsewhere")
        self.set_alert(condition="> 2.0")

        self.log_metric(2.5)

        self.assertEqual(len(self.notifications(watching)), 1)
        self.assertEqual(self.notifications(elsewhere), [])

    def test_a_cleared_rule_stops_notifying(self):
        sub = self.subscribe()
        self.set_alert(condition="> 2.0")
        self.clear_alert("loss")

        self.log_metric(2.5)

        self.assertEqual(self.notifications(sub), [])

    def test_a_refused_observation_notifies_nothing(self):
        # A refused request leaves neither a toast nor a streak behind.
        sub = self.subscribe()
        self.set_alert(condition="> 2.0")
        self.log_metric(1.0)
        self.post_json(
            "/experiments/log",
            {"action": "finish", "eid": "main", "status": "finished"},
        )

        refused = self.log_metric(2.5)

        self.assertEqual(refused.code, 409)
        self.assertEqual(self.notifications(sub), [])
        self.assertEqual(self.stored_alerts()[0]["streak"], 0)

    def test_an_environment_with_no_rules_logs_metrics_as_before(self):
        sub = self.subscribe()
        response = self.log_metric(2.5)

        self.assertEqual(response.code, 200)
        self.assertEqual(self.notifications(sub), [])
        # A dropped metric would also give a 200 and no toast.
        experiment = ExperimentStore(JSONStore(self.env_path)).get_experiment("main")
        self.assertEqual(experiment.latest_metric("loss").value, 2.5)


class TestAlertNotificationsOverPolling(AlertsTestCase):
    """The notification over the polling transport itself, not a fake of it.

    ``TestAlertNotifications`` subscribes ``FakeSocket`` objects, which skip the
    polling wrapper's delivery path. This server runs the way
    ``visdom -use_frontend_client_polling`` does, and the subscriber is minted
    and drained over HTTP the way the browser does it.
    """

    app_kwargs = {"use_frontend_client_polling": True}

    def drain(self, sid):
        """Every message queued for the polling subscriber ``sid``, decoded."""
        response = self.post_json("/socket_wrap", {"sid": sid, "message_type": "query"})
        answer = json.loads(response.body)
        self.assertTrue(answer["success"], answer)
        return [json.loads(message) for message in answer["messages"]]

    def test_a_polling_subscriber_gets_the_same_notification(self):
        sid = json.loads(self.fetch("/socket_wrap").body)["sid"]
        self.drain(sid)
        websocket = self.subscribe(sid="websocket")
        self.set_alert(condition="> 2.0")

        self.log_metric(2.5, step=1)

        expected = {
            "command": "notification",
            "data": {
                "message": "main: loss is 2.5, > 2.0 at step 1",
                "type": "warning",
            },
        }
        polled = [m for m in self.drain(sid) if m.get("command") == "notification"]
        self.assertEqual(polled, [expected])
        self.assertEqual(websocket.last("notification"), expected)


class TestAWriteThatFails(AlertsTestCase):
    """What a rule is left holding when the save behind it raises.

    The fold runs on the loop and the write of what it produced runs off it,
    which leaves one window in which an observation can be judged and then not
    persisted. The rules are the only part of the record that cannot be put
    right by sending the request again: a streak that completed has fired, and
    ``observe`` fires on the streak reaching ``for_steps`` exactly, so a
    streak left standing at ``for_steps`` goes on counting without ever firing
    again. The notification would be gone rather than merely late.
    """

    def setUp(self):
        self.arrivals = []
        self._announce_arrivals()
        super().setUp()

    # names the request in a race, so its arrival is told from the others'
    RACE_ID = "X-Race-Id"

    def _announce_arrivals(self):
        """Record each request reaching the point a race test waits on.

        Each arrival is the request's race id and what it reached. A metadata
        write, a read of the rules and a copy of an environment ask for that
        environment's metadata ``"lock"``; a save, of one environment or of
        several, has taken its ``"snapshot"``; a window has been filed or its
        close recorded, an ``"edit"``. Elapsed time says none of that, so
        :meth:`race_a_failing_save` waits on these instead.
        """
        arrivals = self.arrivals

        def arrive(handler, label):
            arrivals.append((handler.request.headers.get(self.RACE_ID), label))

        def announced_lock(real):
            @contextlib.asynccontextmanager
            async def lock(handler, eid):
                arrive(handler, "lock")
                async with real(handler, eid):
                    yield

            return lock

        def announced_call(real, label):
            def call(handler, *args, **kwargs):
                # the snapshot is taken when the save is queued, so by the
                # time this returns it has been
                queued = real(handler, *args, **kwargs)
                arrive(handler, label)
                return queued

            return call

        def announced_save(real):
            return announced_call(real, "snapshot")

        def announced_edit(real):
            return announced_call(real, "edit")

        for module, name, announced in [
            (web_handlers, "metadata_write_lock", announced_lock),
            (web_handlers, "save_env_off_loop", announced_save),
            (web_handlers, "save_envs_off_loop", announced_save),
            (web_handlers, "register_window", announced_edit),
            (web_handlers, "push_deleted_many_off_loop", announced_edit),
            (socket_handlers, "metadata_write_lock", announced_lock),
        ]:
            patcher = mock.patch.object(module, name, announced(getattr(module, name)))
            patcher.start()
            self.addCleanup(patcher.stop)

    def get_app(self):
        with mock.patch("visdom.server.app.JSONStore", SpyStore):
            app = super().get_app()
        self.spy = app.storage
        self.breaking = None
        real_save = self.spy.save_env

        self.holding = None
        # Whether a manual ``/save`` raises; ``save_env`` calls are let by.
        self.break_manual_saves = False
        real_save_envs = self.spy.save_envs
        saving_one = False

        def save_envs(state, eids):
            if self.break_manual_saves and not saving_one:
                raise OSError("no space left on device")
            return real_save_envs(state, eids)

        self.spy.save_envs = save_envs

        def save_env(eid, env_data):
            nonlocal saving_one
            if self.breaking is not None:
                breaking, self.breaking = self.breaking, None
                breaking()
                raise OSError("no space left on device")
            if self.holding is not None:
                holding, self.holding = self.holding, None
                holding()
            saving_one = True
            try:
                return real_save(eid, env_data)
            finally:
                saving_one = False

        self.spy.save_env = save_env
        return app

    def break_next_save(self, during=lambda: None):
        """Make the next env save raise, running ``during`` just before it does.

        ``during`` runs on the storage worker, inside the save, so it can hold
        the save there while the loop serves other requests -- see
        :meth:`race_a_failing_save`.
        """
        self.breaking = during

    def live_alerts(self, eid="main"):
        """The rules on the environment the server is serving, not on disk."""
        return [rule["metric"] for rule in json.loads(self.fetch_rules(eid).body)]

    def fetch_rules(self, eid="main"):
        return self.fetch("/experiments/alerts?eid={0}".format(eid))

    def test_a_failed_metric_save_puts_the_streak_back(self):
        sub = self.subscribe()
        self.set_alert(condition="> 2.0")

        self.break_next_save()
        failed = self.log_metric(2.5, step=1)

        self.assertEqual(failed.code, 500)
        self.assertEqual(self.notifications(sub), [])
        self.assertEqual(json.loads(self.fetch_rules().body)[0]["streak"], 0)

        # the retry the 500 asks for, and the notification it was owed
        retried = self.log_metric(2.5, step=1)

        self.assertEqual(retried.code, 200)
        self.assertEqual(
            self.notifications(sub), ["main: loss is 2.5, > 2.0 at step 1"]
        )
        self.assertEqual(self.stored_alerts()[0]["fire_count"], 1)
        # the observation the failed request appended must not survive it, or
        # the retry would store the same observation twice
        experiment = ExperimentStore(JSONStore(self.env_path)).get_experiment("main")
        stored = [m for m in experiment.metrics if m.key == "loss"]
        self.assertEqual(len(stored), 1)

    def test_a_failed_metric_save_takes_the_observation_back_out(self):
        # The observation is rolled back with its streak; earlier ones stay.
        sub = self.subscribe()
        self.set_alert(condition="> 2.0", for_steps=2)
        self.assertEqual(self.log_metric(1.0, step=0).code, 200)

        self.break_next_save()
        self.assertEqual(self.log_metric(2.5, step=1).code, 500)
        self.assertEqual(self.log_metric(2.6, step=2).code, 200)

        experiment = ExperimentStore(JSONStore(self.env_path)).get_experiment("main")
        self.assertEqual([m.value for m in experiment.metrics], [1.0, 2.6])
        self.assertEqual(self.notifications(sub), [])

        self.assertEqual(self.log_metric(2.7, step=3).code, 200)
        self.assertEqual(len(self.notifications(sub)), 1)

    def test_a_failed_first_rule_is_not_left_on_the_environment(self):
        # With no record before the write, no rule may stay in memory.
        sub = self.subscribe()
        self.break_next_save()
        failed = self.set_alert(condition="> 2.0")

        self.assertEqual(failed.code, 500)
        self.assertEqual(self.live_alerts(), [])
        self.assertEqual(self.stored_alerts(), [])

        logged = self.log_metric(2.5)

        self.assertEqual(logged.code, 200)
        self.assertEqual(self.notifications(sub), [])

    def test_a_failed_save_leaves_an_earlier_rule_alone(self):
        # The case the rollback is for: a record that already had rules goes
        # back to having exactly those.
        self.set_alert(metric="loss", condition="> 2.0")

        self.break_next_save()
        failed = self.set_alert(metric="accuracy", condition="< 0.5")

        self.assertEqual(failed.code, 500)
        self.assertEqual(self.live_alerts(), ["loss"])
        self.assertEqual([r["metric"] for r in self.stored_alerts()], ["loss"])

    def race_a_held_save(self, first, second, *later, **options):
        """As :meth:`race_a_failing_save`, but ``first``'s save then succeeds."""
        return self.race_a_failing_save(first, second, *later, fail=False, **options)

    def race_a_failing_save(
        self, first, second, *later, fail=True, send=None, reaching=None
    ):
        """Send ``first`` with its save failing, and ``second`` while it is held.

        Both go through the HTTP handler. ``first`` is held inside its save on
        the storage worker until ``second`` has been sent, and only then made
        to fail, so ``second`` is a real request arriving while ``first`` is
        off the loop waiting on its write. Any ``later`` requests are sent
        after ``second``, one at a time and in order, while the first is still
        held. ``send`` sends those later requests, as
        ``send(path, body, headers)``, in place of a JSON POST. ``reaching``
        names the arrival each of them must have made before the next goes, for
        a request that makes more than one. Answers with every response, in the
        order the requests went.
        """
        entered = threading.Event()
        release = threading.Event()

        def hold():
            entered.set()
            release.wait(10)

        if fail:
            self.break_next_save(during=hold)
        else:
            self.holding = hold

        def post(path, body, headers):
            return self.http_client.fetch(
                self.get_url(path),
                method="POST",
                body=json.dumps(body),
                headers={"Content-Type": "application/json", **headers},
                raise_error=False,
            )

        send_later = send or post

        def arrived(race_id):
            return any(
                who == race_id and reaching in (None, label)
                for who, label in self.arrivals
            )

        async def wait_until(condition, what):
            for _ in range(1000):
                if condition():
                    return
                await asyncio.sleep(0.01)
            self.fail(what)

        async def race():
            pending = [post(*first, {})]
            try:
                await wait_until(entered.is_set, "the first save never started")
                for count, request in enumerate((second,) + later, start=1):
                    race_id = str(count)
                    pending.append(send_later(*request, {self.RACE_ID: race_id}))
                    # wait for this request to arrive before sending the next
                    await wait_until(
                        lambda race_id=race_id: arrived(race_id),
                        "request {0} never reached the server".format(count),
                    )
            finally:
                # let the held save go whether or not the others arrived, so
                # a failure here does not leave the worker stuck
                release.set()
            return tuple([await response for response in pending])

        return self.io_loop.run_sync(race, timeout=20)

    def test_a_read_during_a_failing_set_sees_only_committed_rules(self):
        self.set_alert(metric="loss", condition="> 2.0")

        def read(path, body, headers):
            return self.http_client.fetch(
                self.get_url(path), headers=headers, raise_error=False
            )

        failed, read_back = self.race_a_failing_save(
            self.alert_request("accuracy", "< 0.5"),
            ("/experiments/alerts?eid=main", None),
            send=read,
        )

        self.assertEqual(failed.code, 500)
        self.assertEqual([r["metric"] for r in json.loads(read_back.body)], ["loss"])

    def test_a_fork_over_a_pending_rule_keeps_the_forked_rules(self):
        # The fork's save must write other's rules, not main's old ones.
        self.set_alert(metric="accuracy", condition="< 0.5", eid="main")
        self.set_alert(metric="loss", condition="> 2.0", eid="other")

        set_on_main, forked = self.race_a_held_save(
            self.alert_request("speed", "> 1.0"),
            ("/fork_env", {"prev_eid": "other", "eid": "main"}),
            reaching="snapshot",
        )

        self.assertEqual(set_on_main.code, 200)
        self.assertEqual(forked.code, 200)
        self.assertEqual([r["metric"] for r in self.stored_alerts("main")], ["loss"])

    def test_a_fork_of_a_pending_rule_waits_for_the_rule_to_be_saved(self):
        fork = ("/fork_env", {"prev_eid": "main", "eid": "copy"})
        self.set_alert(metric="accuracy", condition="< 0.5")

        refused, forked = self.race_a_failing_save(
            self.alert_request("loss", "> 2.0"), fork
        )

        # nothing would take the refused rule back out of the fork
        self.assertEqual(refused.code, 500)
        self.assertEqual(forked.code, 200)
        self.assertEqual(self.live_alerts("copy"), ["accuracy"])
        self.assertEqual(
            [r["metric"] for r in self.stored_alerts("copy")], ["accuracy"]
        )

        answered, forked = self.race_a_held_save(
            self.alert_request("loss", "> 2.0"), fork
        )

        # while one that was saved goes with the environment
        self.assertEqual(answered.code, 200)
        self.assertEqual(forked.code, 200)
        self.assertEqual(
            [r["metric"] for r in self.stored_alerts("copy")], ["accuracy", "loss"]
        )

    def test_a_socket_clone_of_a_pending_rule_waits_for_it_too(self):
        self.set_alert(metric="accuracy", condition="< 0.5")
        clone = {"cmd": "save", "prev_eid": "main", "eid": "copy", "data": {}}

        def dispatch(path, body, headers):
            sub = open_sub(self._app)
            sub.request.headers = headers
            return asyncio.ensure_future(sub.on_message(json.dumps(body)))

        refused, _ = self.race_a_failing_save(
            self.alert_request("loss", "> 2.0"), (None, clone), send=dispatch
        )

        self.assertEqual(refused.code, 500)
        self.assertEqual(self.live_alerts("copy"), ["accuracy"])
        self.assertEqual(
            [r["metric"] for r in self.stored_alerts("copy")], ["accuracy"]
        )

    @staticmethod
    def alert_request(metric, condition):
        return (
            "/experiments/alerts",
            {
                "action": "set",
                "eid": "main",
                "alert": {"metric": metric, "condition": condition},
            },
        )

    def test_a_rule_set_while_a_metric_save_fails_survives_it(self):
        sub = self.subscribe()
        self.set_alert(metric="loss", condition="> 2.0")

        failed, answered = self.race_a_failing_save(
            (
                "/experiments/log",
                {"action": "metrics", "eid": "main", "metrics": {"loss": 2.5}},
            ),
            self.alert_request("accuracy", "< 0.5"),
        )

        # The accepted rule stays, and the failed metric's streak is put back.
        self.assertEqual(failed.code, 500)
        self.assertEqual(answered.code, 200)
        self.assertEqual(self.live_alerts(), ["loss", "accuracy"])
        self.assertEqual(
            [r["metric"] for r in self.stored_alerts()], ["loss", "accuracy"]
        )
        self.assertEqual(json.loads(self.fetch_rules().body)[0]["streak"], 0)
        self.assertEqual(self.notifications(sub), [])

        retried = self.log_metric(2.5)

        self.assertEqual(retried.code, 200)
        self.assertEqual(self.notifications(sub), ["main: loss is 2.5, > 2.0"])
        self.assertEqual(self.stored_alerts()[0]["fire_count"], 1)

    @staticmethod
    def clear_request(metric):
        return (
            "/experiments/alerts",
            {"action": "clear", "eid": "main", "metric": metric},
        )

    @staticmethod
    def metric_request(value):
        return (
            "/experiments/log",
            {"action": "metrics", "eid": "main", "metrics": {"loss": value}},
        )

    def test_a_failed_clear_then_a_set_and_a_clear_leave_the_rule_gone(self):
        self.set_alert(metric="loss", condition="> 2.0")

        failed, set_again, cleared = self.race_a_failing_save(
            self.clear_request("loss"),
            self.alert_request("loss", "> 2.0"),
            self.clear_request("loss"),
        )

        # The last write to succeed was the clear, so the rule is gone from the
        # live list exactly as it is gone from disk.
        self.assertEqual(failed.code, 500)
        self.assertEqual(set_again.code, 200)
        self.assertEqual(cleared.code, 200)
        self.assertEqual(self.live_alerts(), [])
        self.assertEqual(self.stored_alerts(), [])

    def test_a_failed_set_then_a_clear_and_a_set_leave_the_rule_live(self):
        # an environment that already exists, so the failed set is not the
        # write that would have created it
        self.set_alert(metric="accuracy", condition="< 0.5")

        failed, cleared, set_again = self.race_a_failing_save(
            self.alert_request("loss", "> 2.0"),
            self.clear_request("loss"),
            self.alert_request("loss", "> 2.0"),
        )

        self.assertEqual(failed.code, 500)
        self.assertEqual(cleared.code, 200)
        self.assertEqual(set_again.code, 200)
        self.assertEqual(self.live_alerts(), ["accuracy", "loss"])
        self.assertEqual(
            [r["metric"] for r in self.stored_alerts()], ["accuracy", "loss"]
        )

    def test_two_firing_metrics_with_the_first_save_failing_notify_once(self):
        sub = self.subscribe()
        self.set_alert(metric="loss", condition="> 2.0")

        failed, committed = self.race_a_failing_save(
            self.metric_request(2.5), self.metric_request(2.6)
        )

        # The failed write's firing is rolled back, so the one that committed
        # is the second, and it is the one the subscriber hears about.
        self.assertEqual(failed.code, 500)
        self.assertEqual(committed.code, 200)
        self.assertEqual(self.notifications(sub), ["main: loss is 2.6, > 2.0"])
        self.assertEqual(self.stored_alerts()[0]["fire_count"], 1)

    def test_two_firing_metrics_with_the_second_save_failing_notify_once(self):
        sub = self.subscribe()
        self.set_alert(metric="loss", condition="> 2.0")

        committed = self.log_metric(2.5)
        self.break_next_save()
        failed = self.log_metric(2.6)

        # The first firing is committed and notified; the second observation
        # only continues the streak, and its failed save changes nothing.
        self.assertEqual(committed.code, 200)
        self.assertEqual(failed.code, 500)
        self.assertEqual(self.notifications(sub), ["main: loss is 2.5, > 2.0"])
        self.assertEqual(self.stored_alerts()[0]["fire_count"], 1)

    @staticmethod
    def manual_save_request():
        return ("/save", {"data": ["main"]})

    def test_a_manual_save_during_a_failed_set_does_not_persist_the_rule(self):
        failed, saved = self.race_a_failing_save(
            self.alert_request("loss", "> 2.0"), self.manual_save_request()
        )

        # The set was answered with a 500, so the rule must not come back
        # after a restart through the save that overlapped it.
        self.assertEqual(failed.code, 500)
        self.assertEqual(saved.code, 200)
        self.assertEqual(self.live_alerts(), [])
        self.assertEqual(self.stored_alerts(), [])

    def test_a_manual_save_during_a_successful_set_keeps_the_rule(self):
        answered, saved = self.race_a_held_save(
            self.alert_request("loss", "> 2.0"), self.manual_save_request()
        )

        # The rule must be on disk without waiting for an autosave.
        self.assertEqual(answered.code, 200)
        self.assertEqual(saved.code, 200)
        self.assertEqual(self.live_alerts(), ["loss"])
        self.assertEqual([r["metric"] for r in self.stored_alerts()], ["loss"])

    def env_file_exists(self, eid="main"):
        """Whether ``eid`` has a file on disk, once the worker has caught up."""
        path = os.path.join(self.env_path, "{0}.json".format(eid))
        self.io_loop.run_sync(
            lambda: web_handlers.run_on_storage_executor(self._app, lambda: None)
        )
        return os.path.exists(path)

    def test_a_manual_save_during_a_failed_first_set_leaves_no_empty_env(self):
        # A failed first write must not leave an empty env on disk.
        # Not main, which the server files at startup.
        failed, saved = self.race_a_failing_save(
            (
                "/experiments/alerts",
                {
                    "action": "set",
                    "eid": "fresh",
                    "alert": {"metric": "loss", "condition": "> 2.0"},
                },
            ),
            ("/save", {"data": ["fresh"]}),
        )

        self.assertEqual(failed.code, 500)
        self.assertEqual(saved.code, 200)
        self.assertNotIn("fresh", self._app.state)
        self.assertFalse(self.env_file_exists("fresh"))

    def test_a_failed_first_set_keeps_an_env_that_was_used_meanwhile(self):
        # The env is empty again, but it has a close to undo.
        pane = {"type": "text", "content": "kept"}
        failed, *others = self.race_a_failing_save(
            (
                "/experiments/alerts",
                {
                    "action": "set",
                    "eid": "fresh",
                    "alert": {"metric": "loss", "condition": "> 2.0"},
                },
            ),
            ("/events", {"eid": "fresh", "win": "w", "data": [pane], "opts": {}}),
            ("/close", {"eid": "fresh", "win": "w"}),
            ("/save", {"data": ["fresh"]}),
        )

        self.assertEqual(failed.code, 500)
        self.assertEqual([response.code for response in others], [200, 200, 200])
        self.assertIn("fresh", self._app.state)
        self.assertEqual(self.live_alerts("fresh"), [])
        self.assertTrue(self.env_file_exists("fresh"))
        self.assertEqual(len(self.spy.load_undo("fresh")), 1)

    def stored_experiment(self, eid="main"):
        return ExperimentStore(JSONStore(self.env_path)).get_experiment(eid)

    def test_a_manual_save_during_a_failed_first_set_leaves_no_experiment(self):
        failed, saved = self.race_a_failing_save(
            self.alert_request("loss", "> 2.0"), self.manual_save_request()
        )

        self.assertEqual((failed.code, saved.code), (500, 200))
        self.assertNotIn(METADATA_KEY, self._app.state["main"])
        self.assertIsNone(self.stored_experiment())

    def test_a_manual_save_during_a_failed_finish_leaves_the_run_open(self):
        self.log_metric(1.0)

        failed, saved = self.race_a_failing_save(
            ("/experiments/log", {"action": "finish", "eid": "main"}),
            self.manual_save_request(),
        )

        self.assertEqual((failed.code, saved.code), (500, 200))
        self.assertEqual(self.stored_experiment().status, "running")
        self.assertEqual(self.log_metric(2.0).code, 200)

    def test_a_rule_stored_under_key_still_loads_and_folds(self):
        self.set_alert(metric="loss", condition="> 2.0")
        self.log_metric(2.5)
        rules = self._app.state["main"][METADATA_KEY]["alerts"]
        rules[0]["key"] = rules[0].pop("metric")

        sub = self.subscribe()
        self.assertEqual(self.log_metric(2.5).code, 200)
        self.assertEqual(self.notifications(sub), [])
        [stored] = self.stored_alerts()
        self.assertEqual((stored["metric"], stored["fire_count"]), ("loss", 1))
        self.assertEqual(stored["streak"], 2)

    def test_a_failed_manual_save_leaves_the_set_it_overlapped_saved(self):
        # The set is on disk by the time the manual save behind it fails, so
        # that failure is the manual save's alone.
        self.set_alert(metric="accuracy", condition="< 0.5")
        self.break_manual_saves = True

        answered, saved = self.race_a_held_save(
            self.alert_request("loss", "> 2.0"), self.manual_save_request()
        )

        self.assertEqual(answered.code, 200)
        self.assertEqual(saved.code, 500)
        self.assertEqual(self.live_alerts(), ["accuracy", "loss"])
        self.assertEqual(
            [r["metric"] for r in self.stored_alerts()], ["accuracy", "loss"]
        )

    def test_a_firing_overlapped_by_manual_saves_needs_one_write_of_its_own(self):
        sub = self.subscribe()
        self.set_alert(metric="loss", condition="> 2.0")
        del self.spy.calls["save_env"][:]

        answered, *saved = self.race_a_held_save(
            self.metric_request(2.5),
            self.manual_save_request(),
            self.manual_save_request(),
        )

        # The manual saves land after the metric's and carry what it committed,
        # so there is no second write of it to fail once the first is on disk.
        self.assertEqual(answered.code, 200)
        self.assertEqual([response.code for response in saved], [200, 200])
        self.assertEqual(self.spy.calls["save_env"], ["main"])
        self.assertEqual(len(self.notifications(sub)), 1)
        self.assertEqual(self.stored_alerts()[0]["fire_count"], 1)
        self.assertEqual(self.stored_alerts()[0]["streak"], 1)

    def test_a_failed_rule_is_not_left_live_by_one_set_meanwhile(self):
        self.set_alert(metric="loss", condition="> 2.0")

        failed, answered = self.race_a_failing_save(
            self.alert_request("accuracy", "< 0.5"),
            self.alert_request("lr", "> 1.0"),
        )

        # The failed rule is gone from memory and from disk, and the rule the
        # other request set -- answered 200 -- is in both.
        self.assertEqual(failed.code, 500)
        self.assertEqual(answered.code, 200)
        self.assertEqual(self.live_alerts(), ["loss", "lr"])
        self.assertEqual([r["metric"] for r in self.stored_alerts()], ["loss", "lr"])


class TestALostSetResponse(AlertsTestCase):
    def test_a_streak_fires_once_when_the_response_to_a_set_is_lost(self):
        """The server stores the rule, but its first response never arrives."""
        sub = self.subscribe()
        posts = []

        def post(url, data=None, timeout=None):
            response = self.fetch(urlsplit(url).path, method="POST", body=data)
            posts.append(response.code)
            if len(posts) == 1:
                self.log_metric(2.5)
                raise requests.ConnectionError("response lost")
            return mock.Mock(status_code=response.code, text=response.body.decode())

        with mock.patch.object(visdom.Visdom, "_handle_post", return_value=True):
            client = visdom.Visdom(use_incoming_socket=False, raise_exceptions=True)
        session = mock.Mock(post=post)
        client._session = session
        with mock.patch.object(
            visdom.Visdom, "session", new_callable=mock.PropertyMock
        ) as current:
            current.return_value = session
            with self.assertRaises(ConnectionError):
                client.set_alert("loss", "> 2.0", env="main")
        self.log_metric(2.5)

        self.assertEqual(posts, [200])
        self.assertEqual(len(self.notifications(sub)), 1)
        self.assertEqual(self.stored_alerts()[0]["fire_count"], 1)
