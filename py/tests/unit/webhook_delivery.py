#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Tests for what an alert webhook posts, and what a failed post logs.

Slack and Discord display one field each and ignore the rest, so the body is
checked as those services read it. A webhook url carries its secret in the
path, so a failed delivery must log the receiver without it.
"""

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest
from tornado.httpclient import HTTPClientError, HTTPRequest

from visdom.server import webhooks
from visdom.server.webhooks import post_alert, redact_url, webhook_body

pytestmark = pytest.mark.unit

SLACK = "https://hooks.slack.com/services/T000/B000/s3cr3tToken"
DISCORD = "https://discord.com/api/webhooks/123/s3cr3tToken"
GENERIC = "https://hooks.example.com/alerts?token=s3cr3tToken"

PAYLOAD = {
    "env": "main",
    "metric": "loss",
    "condition": ">",
    "threshold": 2.0,
    "value": 2.5,
    "step": 7,
    "message": "main: loss is 2.5, > 2.0 at step 7",
}


class FakeClient:
    """Records the request instead of sending it, or fails with ``error``."""

    def __init__(self, error=None):
        self.requests = []
        self.error = error

    async def fetch(self, url, raise_error=True, **kwargs):
        self.requests.append(HTTPRequest(url, **kwargs))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(code=200)


def deliver(url, client):
    asyncio.run(post_alert(url, PAYLOAD, client=client))


class TestBody:
    def test_slack_gets_its_text_field(self):
        assert webhook_body(SLACK, PAYLOAD) == {"text": PAYLOAD["message"]}

    def test_discord_gets_its_content_field(self):
        assert webhook_body(DISCORD, PAYLOAD) == {"content": PAYLOAD["message"]}

    def test_a_discord_message_is_cut_to_what_discord_accepts(self):
        body = webhook_body(DISCORD, dict(PAYLOAD, message="x" * 2500))
        assert len(body["content"]) == 2000

    def test_any_other_receiver_gets_the_generic_payload(self):
        assert webhook_body(GENERIC, PAYLOAD) == PAYLOAD

    def test_a_discord_host_without_the_webhook_path_is_generic(self):
        url = "https://discord.com/somewhere/else"
        assert webhook_body(url, PAYLOAD) == PAYLOAD

    def test_a_slack_delivery_posts_the_text_body(self):
        client = FakeClient()
        deliver(SLACK, client)
        (request,) = client.requests
        assert request.method == "POST"
        assert request.url == SLACK
        assert request.headers["Content-Type"] == "application/json"
        assert json.loads(request.body) == {"text": PAYLOAD["message"]}
        assert request.follow_redirects is False


class TestRedaction:
    @pytest.mark.parametrize(
        "url, expected",
        [
            (SLACK, "https://hooks.slack.com"),
            (GENERIC, "https://hooks.example.com"),
            ("http://hooks.example.com:8443/a/b", "http://hooks.example.com:8443"),
            ("https://user:pw@hooks.example.com/t", "https://hooks.example.com"),
            ("http://[::1]:9000/t", "http://[::1]:9000"),
            ("not a url", "<invalid url>"),
            ("http://host:notaport/x", "<invalid url>"),
        ],
    )
    def test_only_the_scheme_and_host_are_kept(self, url, expected):
        assert redact_url(url) == expected

    @pytest.mark.parametrize(
        "error, reason",
        [
            (HTTPClientError(404), "HTTP 404"),
            (OSError("cannot reach " + SLACK), "OSError"),
        ],
    )
    def test_a_failed_delivery_logs_no_secret(self, caplog, error, reason):
        with caplog.at_level(logging.WARNING, logger=webhooks.logger.name):
            deliver(SLACK, FakeClient(error=error))
        assert "s3cr3tToken" not in caplog.text
        assert "/services/" not in caplog.text
        assert redact_url(SLACK) in caplog.text
        assert reason in caplog.text
