#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Bodies /delete_env and /env_state have to refuse rather than crash on.

``DeleteEnvHandler`` and ``EnvStateHandler`` decoded their bodies with a bare
``tornado.escape.json_decode`` and assumed a dict payload, so malformed JSON,
non-UTF-8 bytes, deeply nested payloads, non-object JSON, or a non-string
``eid`` on ``/delete_env`` all raised unhandled exceptions and returned HTTP
500. These tests hold each of those shapes to HTTP 400 and verify no
environments are deleted on a refused ``/delete_env`` request.
"""

import json
from unittest import mock

import pytest

from testutils.http import VisdomHTTPTestCase

pytestmark = pytest.mark.integration


def post_raw(case, path, body):
    """POST a body exactly as given, so a test can send invalid JSON."""
    return case.fetch(
        path,
        method="POST",
        body=body,
        headers={"Content-Type": "application/json"},
    )


def env_list(case):
    """Return the list of environment IDs currently known to the server."""
    resp = case.post_json("/env_state", {})
    case.assertEqual(resp.code, 200)
    return json.loads(resp.body)


class TestDeleteEnvValidation(VisdomHTTPTestCase):
    """POST ``/delete_env`` answers 400 for a body it cannot read."""

    def test_a_body_that_is_not_json_is_a_bad_request(self):
        resp = post_raw(self, "/delete_env", "{not json")
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)

    def test_a_body_that_is_not_utf8_is_a_bad_request(self):
        self.create_text_window(eid="keep_me", content="safe")
        resp = post_raw(self, "/delete_env", b"\xff\xfe")
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)
        self.assertIn("keep_me", env_list(self))

    def test_a_deeply_nested_body_is_a_bad_request(self):
        with mock.patch(
            "tornado.escape.json_decode",
            side_effect=RecursionError("maximum recursion depth exceeded"),
        ):
            resp = post_raw(self, "/delete_env", '{"eid": "keep_me"}')
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)

    def test_a_body_that_is_not_an_object_is_a_bad_request(self):
        for body in ("[1, 2, 3]", "42", "true", '"main"'):
            resp = post_raw(self, "/delete_env", body)
            self.assertEqual(resp.code, 400)
            self.assertIn("request body must be an object", resp.reason)

    def test_a_non_string_eid_deletes_nothing(self):
        self.create_text_window(eid="keep_me", content="safe")
        for eid in (5, ["keep_me"], True, {"eid": "keep_me"}):
            resp = self.post_json("/delete_env", {"eid": eid})
            self.assertEqual(resp.code, 400)
            self.assertIn("invalid required field: eid", resp.reason)
        self.assertIn("keep_me", env_list(self))

    def test_an_empty_body_or_null_eid_is_a_noop(self):
        self.create_text_window(eid="keep_me", content="safe")
        for resp in (
            post_raw(self, "/delete_env", ""),
            self.post_json("/delete_env", {"eid": None}),
        ):
            self.assertEqual(resp.code, 200)
        self.assertIn("keep_me", env_list(self))

    def test_a_valid_delete_env_still_removes_the_environment(self):
        self.create_text_window(eid="doomed", content="bye")
        self.assertIn("doomed", env_list(self))
        resp = self.post_json("/delete_env", {"eid": "doomed"})
        self.assertEqual(resp.code, 200)
        self.assertNotIn("doomed", env_list(self))


class TestEnvStateValidation(VisdomHTTPTestCase):
    """POST ``/env_state`` answers 400 for a body it cannot read."""

    def test_a_body_that_is_not_json_is_a_bad_request(self):
        resp = post_raw(self, "/env_state", "{not json")
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)

    def test_a_body_that_is_not_utf8_is_a_bad_request(self):
        resp = post_raw(self, "/env_state", b"\xff\xfe")
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)

    def test_a_deeply_nested_body_is_a_bad_request(self):
        with mock.patch(
            "tornado.escape.json_decode",
            side_effect=RecursionError("maximum recursion depth exceeded"),
        ):
            resp = post_raw(self, "/env_state", '{"eid": "main"}')
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)

    def test_a_body_that_is_not_an_object_is_a_bad_request(self):
        for body in ("[1, 2, 3]", "42", "true", '"main"'):
            resp = post_raw(self, "/env_state", body)
            self.assertEqual(resp.code, 400)
            self.assertIn("request body must be an object", resp.reason)

    def test_an_empty_body_lists_environments(self):
        self.create_text_window(eid="listed_env", content="hello")
        resp = post_raw(self, "/env_state", "")
        self.assertEqual(resp.code, 200)
        eids = json.loads(resp.body)
        self.assertIsInstance(eids, list)
        self.assertIn("main", eids)
        self.assertIn("listed_env", eids)

    def test_non_string_eid_preserves_str_coercion_and_returns_404_when_missing(self):
        resp = self.post_json("/env_state", {"eid": 7})
        self.assertEqual(resp.code, 404)
        self.assertEqual(json.loads(resp.body), {"error": "env '7' not found"})

        self.create_text_window(eid="7", win="w_num", content="num")
        resp = self.post_json("/env_state", {"eid": 7})
        self.assertEqual(resp.code, 200)
        self.assertIn("w_num", json.loads(resp.body))

    def test_a_valid_eid_returns_its_state(self):
        self.create_text_window(eid="state_test", win="w1", content="hello")
        resp = self.post_json("/env_state", {"eid": "state_test"})
        self.assertEqual(resp.code, 200)
        self.assertIn("w1", json.loads(resp.body))


class TestForkEnvValidation(VisdomHTTPTestCase):
    """POST ``/fork_env`` answers 400 for deeply nested payloads."""

    def test_a_deeply_nested_body_is_a_bad_request(self):
        with mock.patch(
            "tornado.escape.json_decode",
            side_effect=RecursionError("maximum recursion depth exceeded"),
        ):
            resp = post_raw(self, "/fork_env", '{"prev_eid": "main", "eid": "f"}')
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)
