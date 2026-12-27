#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Unit tests for ``Visdom.env_exists`` and ``Visdom.health``."""

import json
import unittest
from unittest.mock import Mock, patch

import pytest
import requests

import visdom

pytestmark = pytest.mark.unit


def _make_client(raise_exceptions=True):
    with (
        patch.object(visdom.Visdom, "_handle_post", return_value=True),
        patch.object(visdom.Visdom, "_start_session_reaper"),
    ):
        client = visdom.Visdom(
            use_incoming_socket=False,
            raise_exceptions=raise_exceptions,
        )
    return client


def _mock_response(status_code=200, payload=None, text=None):
    resp = Mock()
    resp.status_code = status_code
    if payload is not None:
        resp.text = json.dumps(payload)
    else:
        resp.text = text or ""
    return resp


class TestEnvExistsAndHealth(unittest.TestCase):
    def test_env_exists_returns_true_when_present_and_false_otherwise(self):
        client = _make_client()
        client._handle_post = Mock(return_value=json.dumps(["main", "exp_1"]))

        self.assertTrue(client.env_exists("main"))
        self.assertTrue(client.env_exists("exp_1"))
        self.assertFalse(client.env_exists("missing"))

    def test_env_exists_respects_raise_exceptions_on_connection_error(self):
        strict = _make_client(raise_exceptions=True)
        lenient = _make_client(raise_exceptions=False)

        strict._handle_post = Mock(side_effect=requests.ConnectionError("refused"))
        lenient._handle_post = Mock(side_effect=requests.ConnectionError("refused"))

        with self.assertRaises(ConnectionError):
            strict.env_exists("main")
        self.assertFalse(lenient.env_exists("main"))

    def test_env_exists_rejects_non_string_and_handles_offline(self):
        client = _make_client()
        with self.assertRaises(AssertionError):
            client.env_exists(None)
        client.offline = True
        self.assertTrue(client.env_exists("main"))
        self.assertFalse(client.env_exists("other"))

    def test_health_queries_endpoint_and_returns_parsed_json(self):
        client = _make_client()
        client._handle_get = Mock(return_value=_mock_response(200, {"status": "ok"}))

        result = client.health()

        self.assertEqual(result, {"status": "ok"})
        url = client._handle_get.call_args[0][0]
        self.assertTrue(url.endswith("/health"))

    def test_health_respects_raise_exceptions_on_errors(self):
        strict = _make_client(raise_exceptions=True)
        lenient = _make_client(raise_exceptions=False)

        strict._handle_get = Mock(side_effect=requests.ConnectionError("refused"))
        lenient._handle_get = Mock(side_effect=requests.ConnectionError("refused"))
        with self.assertRaises(ConnectionError):
            strict.health()
        self.assertIsNone(lenient.health())

        strict._handle_get = Mock(return_value=_mock_response(503, text="unavailable"))
        lenient._handle_get = Mock(return_value=_mock_response(503, text="unavailable"))
        with self.assertRaises(RuntimeError):
            strict.health()
        self.assertIsNone(lenient.health())

        strict._handle_get = Mock(return_value=_mock_response(200, text="not json"))
        lenient._handle_get = Mock(return_value=_mock_response(200, text="not json"))
        with self.assertRaises(ValueError):
            strict.health()
        self.assertIsNone(lenient.health())
