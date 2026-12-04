#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Tests for the webhook request itself, with no socket involved.

The delivery against a real receiver is an integration test
(``experiment_alerts_webhooks.py``). What is asserted here is which answers
count as delivered, which are reported, and that none of them ever raises.
Coroutine bodies run under ``tornado.testing.AsyncTestCase`` + ``@gen_test``,
the way the other async unit tests here do; there is no pytest-asyncio.
"""

import asyncio
import json

import pytest
import tornado.testing
from tornado.testing import gen_test

from visdom.experiments.alerts import AlertEvent, build_alert
from visdom.server import webhooks
from visdom.server.webhooks import WebhookPolicy

pytestmark = pytest.mark.unit

URL = "https://hooks.example.com/t"


def allowing():
    return WebhookPolicy(enabled=True, hosts="hooks.example.com")


def firing(**kwargs):
    """A fired webhook rule, as ``_dispatch_alerts`` would have it."""
    kwargs.setdefault("action", "webhook")
    kwargs.setdefault("url", URL)
    alert = build_alert("loss", "> 2.0", **kwargs)
    alert.fire_count, alert.last_fired_at = 1, 1700000000.0
    return AlertEvent(alert=alert, value=2.5, step=4)


class Answering:
    """A client that answers with one code, and records what it was asked."""

    def __init__(self, code=200, raises=None):
        self.code = code
        self.raises = raises
        self.calls = []

    async def fetch(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.raises is not None:
            raise self.raises
        return type("Response", (), {"code": self.code})()


class TestPayload:
    def test_the_body_takes_the_firing_apart(self):
        body = webhooks.payload(firing(), "run-7", "run-7: loss is 2.5, > 2")

        assert body["env"] == "run-7"
        assert body["metric"] == "loss"
        assert body["condition"] == ">"
        assert body["threshold"] == 2.0
        assert body["value"] == 2.5
        assert body["step"] == 4
        assert body["fire_count"] == 1
        assert body["fired_at"] == 1700000000.0

    def test_the_sentence_is_carried_as_well_as_the_fields(self):
        body = webhooks.payload(firing(), "run-7", "the loss diverged")
        assert body["message"] == "the loss diverged"

    def test_the_firing_count_and_time_are_the_events_own(self):
        # The rule fired again after this event was made, while its body was
        # waiting. The body must still carry the firing it was made for.
        event = firing()
        event.alert.fire_count = 5
        event.alert.last_fired_at = 1800000000.0

        body = webhooks.payload(event, "run-7", "loss is 2.5")

        assert body["fire_count"] == 1
        assert body["fired_at"] == 1700000000.0


class TestRequestBody:
    def test_a_slack_endpoint_is_sent_the_text_field_it_reads(self):
        url = "https://hooks.slack.com/services/T000/B000/SECRET"
        body = {"message": "loss is 2.5, > 2", "value": 2.5}
        assert webhooks.request_body(url, body) == {"text": "loss is 2.5, > 2"}

    @pytest.mark.parametrize(
        "url",
        [
            "https://discord.com/api/webhooks/1/SECRET",
            "https://canary.discord.com/api/webhooks/1/SECRET",
            "https://discordapp.com/api/webhooks/1/SECRET",
        ],
    )
    def test_a_discord_endpoint_is_sent_the_content_field_it_reads(self, url):
        body = {"message": "loss is 2.5, > 2"}
        assert webhooks.request_body(url, body) == {"content": "loss is 2.5, > 2"}

    @pytest.mark.parametrize(
        "url",
        [
            URL,
            "https://hooks.slack.com.attacker.example/x",
            "https://notdiscord.com/api/webhooks/1/x",
        ],
    )
    def test_any_other_host_gets_the_generic_body(self, url):
        body = {"message": "m", "value": 2.5}
        assert webhooks.request_body(url, body) is body


class TestDestination:
    def test_a_log_names_the_host_and_never_the_secret_in_the_path(self):
        url = "https://hooks.slack.com/services/T000/B000/SECRET?token=also"
        assert webhooks.destination(url) == "hooks.slack.com"


class TestPost(tornado.testing.AsyncTestCase):
    @gen_test
    async def test_a_nan_value_is_posted_as_null(self):
        # The NaN is what the rule saw. The body that reaches the wire must
        # parse with a standard parser, so it goes out as null.
        client = Answering()
        event = AlertEvent(alert=firing().alert, value=float("nan"), step=None)
        body = webhooks.payload(event, "main", "diverged")

        await webhooks.post(URL, body, client=client)

        raw = client.calls[0][1]["body"]
        assert "NaN" not in raw
        assert json.loads(raw)["value"] is None

    @gen_test
    async def test_a_slack_rule_is_posted_in_the_field_slack_reads(self):
        client = Answering()
        url = "https://hooks.slack.com/services/T000/B000/SECRET"
        await webhooks.post(url, {"message": "fired"}, client=client)
        assert json.loads(client.calls[0][1]["body"]) == {"text": "fired"}

    @gen_test
    async def test_a_failure_reason_names_no_part_of_the_url(self):
        url = "https://hooks.slack.com/services/T000/B000/SECRET"
        client = Answering(raises=OSError("failed reaching " + url))

        reason = await webhooks.post(url, {"message": "fired"}, client=client)

        assert reason == "could not be reached (OSError)"
        assert "SECRET" not in reason
        assert "hooks.slack.com" not in reason

    @gen_test
    async def test_a_name_that_resolves_to_loopback_is_refused_when_local_is_off(self):
        # No socket is opened: the resolver refuses before any connection is
        # made, which is the point of checking there.
        reason = await webhooks.post("http://127.0.0.1:9/hook", {}, allow_local=False)
        assert reason is not None
        assert "not on the network" in reason

    @gen_test
    async def test_a_2xx_is_a_delivery(self):
        for code in (200, 201, 204):
            assert await webhooks.post(URL, {}, client=Answering(code)) is None

    @gen_test
    async def test_the_request_is_fixed_and_the_redirect_is_not_followed(self):
        client = Answering()
        await webhooks.post(URL, {"a": 1}, client=client)

        url, kwargs = client.calls[0]
        assert url == URL
        assert kwargs["method"] == "POST"
        assert kwargs["follow_redirects"] is False
        assert kwargs["raise_error"] is False
        assert kwargs["headers"] == {"Content-Type": "application/json"}
        assert json.loads(kwargs["body"]) == {"a": 1}
        assert kwargs["request_timeout"] == webhooks.REQUEST_TIMEOUT
        assert kwargs["connect_timeout"] == webhooks.CONNECT_TIMEOUT

    @gen_test
    async def test_a_redirect_is_reported_as_a_delivery_that_did_not_happen(self):
        refusal = await webhooks.post(URL, {}, client=Answering(302))
        assert "redirect" in refusal

    @gen_test
    async def test_an_error_response_is_reported(self):
        assert "500" in await webhooks.post(URL, {}, client=Answering(500))
        assert "404" in await webhooks.post(URL, {}, client=Answering(404))
        # Tornado's code for a connection that never got anywhere.
        assert "could not be reached" in await webhooks.post(
            URL, {}, client=Answering(599)
        )

    @gen_test
    async def test_a_client_that_raises_is_reported_rather_than_raised(self):
        refusal = await webhooks.post(
            URL, {}, client=Answering(raises=OSError("no route to host"))
        )
        assert "could not be reached" in refusal
        assert "OSError" in refusal
        assert "no route to host" not in refusal


class TestCheckedResolver(tornado.testing.AsyncTestCase):
    @gen_test
    async def test_a_loopback_answer_is_refused_unless_local_is_allowed(self):
        with pytest.raises(webhooks.DestinationRefused):
            await webhooks._CheckedResolver(allow_local=False).resolve("127.0.0.1", 80)

    @gen_test
    async def test_a_loopback_answer_passes_when_local_is_allowed(self):
        answers = await webhooks._CheckedResolver(allow_local=True).resolve(
            "127.0.0.1", 80
        )
        assert answers


class TestDispatch(tornado.testing.AsyncTestCase):
    @gen_test
    async def test_a_delivery_is_started_and_registered(self):
        pending = set()
        client = Answering()

        task = webhooks.dispatch(
            allowing(), firing(), "main", "fired", pending, client=client
        )

        assert task in pending
        await webhooks.drain(pending)
        assert client.calls
        # Discarded when it finishes, so the set is not a leak.
        assert pending == set()

    @gen_test
    async def test_a_full_pending_set_skips_the_delivery(self):
        # A receiver that hangs holds each delivery for the request timeout,
        # so the number in flight is bounded rather than growing with the
        # logging rate.
        pending = {object() for _ in range(webhooks.MAX_PENDING)}
        client = Answering()

        task = webhooks.dispatch(
            allowing(), firing(), "main", "fired", pending, client=client
        )

        assert task is None
        assert client.calls == []
        assert len(pending) == webhooks.MAX_PENDING

    @gen_test
    async def test_the_policy_is_asked_again_here(self):
        # A rule outlives the flags it was set under.
        pending = set()
        client = Answering()

        assert (
            webhooks.dispatch(
                WebhookPolicy(), firing(), "main", "fired", pending, client=client
            )
            is None
        )
        assert pending == set()
        assert client.calls == []

    @gen_test
    async def test_a_host_outside_the_allowlist_is_not_posted_to(self):
        pending = set()
        client = Answering()
        event = firing(url="https://attacker.example/t")

        assert (
            webhooks.dispatch(
                allowing(), event, "main", "fired", pending, client=client
            )
            is None
        )
        assert client.calls == []

    @gen_test
    async def test_a_failed_delivery_does_not_surface_as_an_exception(self):
        pending = set()
        webhooks.dispatch(
            allowing(),
            firing(),
            "main",
            "fired",
            pending,
            client=Answering(raises=OSError("down")),
        )

        await webhooks.drain(pending)
        assert pending == set()


class TestDrain(tornado.testing.AsyncTestCase):
    @gen_test
    async def test_draining_nothing_returns_at_once(self):
        await webhooks.drain(set())

    @gen_test
    async def test_a_bounded_drain_gives_up_rather_than_holding_a_shutdown_open(self):
        hanging = asyncio.ensure_future(asyncio.Event().wait())
        pending = {hanging}
        try:
            await webhooks.drain(pending, timeout=0.05)
            assert pending == {hanging}
        finally:
            hanging.cancel()
