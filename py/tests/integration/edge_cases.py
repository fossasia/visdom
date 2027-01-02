#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Inputs the server has to survive rather than serve.

Environment ids become file names, so ``escape_eid`` rewrites the characters
that would escape the storage directory, and names too long for a file system
fall back to a hash. Everything else here is the awkward end of the range:
missing envs and windows, twenty creations in a row, empty and enormous and
markup-bearing content, and the pages that render straight from state.
"""

import json
import logging
import os
import unittest
from unittest import mock
import urllib.parse

try:
    import numpy as np
except ImportError:
    np = None

import pytest
import visdom

from visdom.utils.server_utils import LazyEnvData

from testutils.fakes import FakeSocket
from testutils.http import VisdomHTTPTestCase

pytestmark = pytest.mark.integration


class TestRootBaseURL(VisdomHTTPTestCase):
    app_kwargs = {"base_url": "/"}

    def test_events_endpoint_works_with_root_base_url(self):
        response = self.post_json(
            "/events",
            {
                "data": [{"type": "text", "content": "root base URL"}],
                "eid": "main",
                "layout": {},
            },
        )

        self.assertEqual(response.code, 200)
        window_id = response.body.decode()
        self.assertIn(window_id, self._app.state["main"]["jsons"])


class TestEnvIdEscaping(VisdomHTTPTestCase):
    def _assert_escaped_to(self, eid, stored):
        self.create_text_window(eid=eid, content="escaped")
        envs = self.get_envs()
        self.assertIn(stored, envs)
        if stored != eid:
            self.assertNotIn(eid, envs)

    def test_forward_slash_becomes_underscore(self):
        self._assert_escaped_to("a/b", "a_b")

    def test_env_page_escapes_environment_ids(self):
        self._assert_escaped_to("a/b", "a_b")
        self.assertEqual(self.fetch("/env/a%2Fb").code, 200)

    def test_backslash_becomes_underscore(self):
        self._assert_escaped_to("a\\b", "a_b")

    def test_newline_becomes_hyphen(self):
        self._assert_escaped_to("a\nb", "a-b")

    def test_unicode_is_kept(self):
        self._assert_escaped_to("env_éàü", "env_éàü")

    def test_an_over_long_env_name_falls_back_to_a_hash_file(self):
        long_name = "x" * 300
        self.create_text_window(eid=long_name, content="long name")
        self.save([long_name])
        files = os.listdir(self.env_path)
        hashed = [f for f in files if f.startswith("hash_") and f.endswith(".json")]
        self.assertTrue(hashed, files)


class TestErrorRoutes(VisdomHTTPTestCase):
    def test_non_numeric_status_is_rejected(self):
        self.assertEqual(self.fetch("/error/test_error_msg").code, 400)

    def test_server_error_status_is_echoed(self):
        self.assertEqual(self.fetch("/error/500").code, 500)

    def test_not_found_status_is_echoed(self):
        self.assertEqual(self.fetch("/error/404").code, 404)

    def test_the_server_survives_a_requested_error(self):
        self.fetch("/error/500")
        self.assertEqual(self.fetch("/health").code, 200)


class TestMalformedRequests(VisdomHTTPTestCase):
    def test_reading_an_unknown_window_is_a_bad_request(self):
        resp = self.post_json("/win_data", {"eid": "main", "win": "nonexistent"})
        self.assertEqual(resp.code, 400)
        self.assertIn("window doesn't exist", resp.reason)

    def test_naming_a_trace_while_sending_several_is_a_bad_request(self):
        trace = {"type": "scatter", "x": [1, 2], "y": [3, 4], "name": "t1"}
        win = self.create_window([trace])

        resp = self.update(win, [trace, dict(trace, name="t2")], name="t1")

        self.assertEqual(resp.code, 400)
        self.assertIn("exactly one data entry", resp.reason)

    def test_a_named_trace_update_with_one_entry_is_accepted(self):
        trace = {"type": "scatter", "x": [1, 2], "y": [3, 4], "name": "t1"}
        win = self.create_window([trace])

        replacement = dict(trace, y=[9, 9])
        self.assertEqual(self.update(win, [replacement], name="t1").code, 200)
        self.assertEqual(self.get_win_data(win)["content"]["data"][0]["y"], [9, 9])

    def test_updating_a_window_in_an_unknown_env_does_not_crash(self):
        resp = self.update(
            "w1", [{"type": "text", "content": "fail"}], eid="nonexistent_env"
        )
        self.assertEqual(resp.code, 200)
        self.assertEqual(resp.body.decode(), "win does not exist")


class TestVolumeAndIsolation(VisdomHTTPTestCase):
    def test_twenty_windows_in_a_row_all_land(self):
        wins = [self.create_text_window(content="win_%d" % n) for n in range(20)]
        self.assertEqual(len(set(wins)), 20)

        panes = self.panes()
        self.assertEqual(len(panes), 20)
        self.assertEqual(sorted(pane["i"] for pane in panes.values()), list(range(20)))

    def test_windows_do_not_leak_between_envs(self):
        self.create_text_window(eid="env_a", content="a_only", win="wa")
        self.create_text_window(eid="env_b", content="b_only", win="wb")

        self.assertTrue(self.win_exists("wa", eid="env_a"))
        self.assertFalse(self.win_exists("wb", eid="env_a"))
        self.assertTrue(self.win_exists("wb", eid="env_b"))
        self.assertFalse(self.win_exists("wa", eid="env_b"))


class TestAwkwardContent(VisdomHTTPTestCase):
    def _assert_round_trips(self, content):
        win = self.create_text_window(content=content)
        self.assertEqual(self.get_win_data(win)["content"], content)

    def test_empty_content_round_trips(self):
        self._assert_round_trips("")

    def test_very_long_content_round_trips(self):
        self._assert_round_trips("x" * 100000)

    def test_quotes_and_markup_round_trip(self):
        self._assert_round_trips('He said "hello" & <script>alert(1)</script>')


class TestDeleteMissingEnv(VisdomHTTPTestCase):
    def test_deleting_an_unknown_env_is_a_no_op(self):
        self.assertEqual(
            self.post_json("/delete_env", {"eid": "never_existed"}).code, 200
        )

    def test_deleting_a_none_env_is_a_no_op(self):
        self.assertEqual(self.post_json("/delete_env", {"eid": None}).code, 200)


class TestErrorPageDetails(VisdomHTTPTestCase):
    """What a 500 tells the client on an ordinary server.

    The error page renders the exception, its traceback and the request the
    handler was serving whenever the app is built with error details on. That
    used to be unconditional, so ``error.html``'s own "what happened" branch
    for a production server was unreachable.
    """

    def test_the_status_is_still_reported(self):
        body = self.fetch("/error/500").body.decode()

        self.assertIn("500", body)
        self.assertIn("Internal Server Error", body)

    def test_the_production_message_is_shown_instead(self):
        self.assertIn("What happened", self.fetch("/error/500").body.decode())

    def test_the_traceback_is_not_rendered(self):
        self.assertNotIn("Traceback", self.fetch("/error/500").body.decode())

    def test_the_source_paths_are_not_rendered(self):
        self.assertNotIn("web_handlers.py", self.fetch("/error/500").body.decode())

    def test_the_request_is_not_rendered(self):
        body = self.fetch("/error/500").body.decode()

        self.assertNotIn("Remote IP", body)
        self.assertNotIn("127.0.0.1", body)


class TestErrorPageUnderDebugLogging(VisdomHTTPTestCase):
    """``-logging_level DEBUG`` is the operator asking for the detail back."""

    def get_app(self):
        root = logging.getLogger()
        previous = root.level
        root.setLevel(logging.DEBUG)
        try:
            return super().get_app()
        finally:
            root.setLevel(previous)

    def test_the_traceback_is_rendered(self):
        self.assertIn("Traceback", self.fetch("/error/500").body.decode())

    def test_the_request_is_rendered(self):
        body = self.fetch("/error/500").body.decode()

        self.assertIn("Remote IP", body)
        self.assertIn("127.0.0.1", body)


class TestRenderedPages(VisdomHTTPTestCase):
    def test_env_page_renders(self):
        self.assertEqual(self.fetch("/env/main").code, 200)

    def test_compare_page_renders(self):
        self.assertEqual(self.fetch("/compare/main+main").code, 200)

    def test_compare_page_escapes_environment_ids(self):
        """Compare page sanitizes environment IDs containing surrounding whitespace."""
        self.assertEqual(self.fetch("/compare/%20main%20+main").code, 200)

    def test_missing_env_pages_name_the_env_in_ascii(self):
        """The 404 names the missing env, with non-ASCII characters escaped."""
        for eid, shown in (
            ("missing_env", "missing_env"),
            ("two  spaces", "two  spaces"),
            ("tab \t and  spaces", "tab and  spaces"),
            ("测试", r"\u6d4b\u8bd5"),
            ("🚀", r"\U0001f680"),
            ("éàü", r"\xe9\xe0\xfc"),
            ("a\x01b", r"a\x01b"),
        ):
            quoted = urllib.parse.quote(eid)
            for path in (
                f"/env/{quoted}",
                f"/compare/main+{quoted}",
                f"/compare/{quoted}+main",
            ):
                with self.subTest(path=path):
                    resp = self.fetch(path)
                    self.assertEqual(resp.code, 404)
                    self.assertEqual(resp.reason, f"Environment '{shown}' not found")

    def test_existing_non_ascii_env_pages_render(self):
        self.create_text_window(eid="测试", content="ok")
        quoted = urllib.parse.quote("测试")
        self.assertEqual(self.fetch(f"/env/{quoted}").code, 200)
        self.assertEqual(self.fetch(f"/compare/main+{quoted}").code, 200)


class TestCompareEndpoint(VisdomHTTPTestCase):
    """Integration tests for POST ``/compare/<eids>`` payload validation."""

    def test_missing_sid_returns_400(self):
        """A compare request without the required 'sid' returns HTTP 400."""
        resp = self.post_json("/compare/main+main", {"show_all": False})
        self.assertEqual(resp.code, 400)
        self.assertIn("missing required field: 'sid'", resp.reason)

    def test_empty_string_or_whitespace_sid_returns_400(self):
        """A compare request with empty or whitespace-only 'sid' returns HTTP 400."""
        for invalid_sid in ("", "   "):
            resp = self.post_json("/compare/main+main", {"sid": invalid_sid})
            self.assertEqual(resp.code, 400)
            self.assertIn("invalid required field: 'sid'", resp.reason)
            self.assertNotIn("missing", resp.reason)

    def test_non_string_sid_returns_400(self):
        """A compare request with non-string 'sid' (number, list, boolean) returns HTTP 400."""
        for invalid_sid in (123, [], True):
            resp = self.post_json("/compare/main+main", {"sid": invalid_sid})
            self.assertEqual(resp.code, 400)
            self.assertIn("invalid required field: 'sid'", resp.reason)
            self.assertNotIn("missing", resp.reason)

    def test_null_sid_uninitialized_socket_returns_200(self):
        """A compare request with null 'sid' (pre-socket client handshake) safely returns HTTP 200."""
        resp = self.post_json("/compare/main+main", {"sid": None, "show_all": False})
        self.assertEqual(resp.code, 200)
        self.assertEqual(resp.body, b"")

    def test_malformed_json_body_returns_400(self):
        """A compare request with invalid JSON returns HTTP 400."""
        resp = self.fetch(
            "/compare/main+main",
            method="POST",
            body="not-valid-json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)

    def test_non_object_json_body_returns_400(self):
        """A compare request where body is a list or non-object returns HTTP 400."""
        resp = self.fetch(
            "/compare/main+main",
            method="POST",
            body="[1, 2, 3]",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be an object", resp.reason)

    def test_valid_sid_unknown_subscriber_returns_200(self):
        """A compare request with a valid string 'sid' unknown in self.subs returns HTTP 200."""
        resp = self.post_json(
            "/compare/main+main", {"sid": "valid-session-id", "show_all": False}
        )
        self.assertEqual(resp.code, 200)
        self.assertEqual(resp.body, b"")

    def test_compare_endpoint_escapes_environment_ids(self):
        """A compare request normalizes environment IDs through escape_eid."""
        subscriber = FakeSocket(sid="valid-session-id")
        self._app.subs[subscriber.sid] = subscriber
        resp = self.post_json(
            "/compare/%20main%20+main",
            {"sid": "valid-session-id", "show_all": False},
        )
        self.assertEqual(resp.code, 200)
        self.assertEqual(resp.body, b"")
        self.assertEqual(subscriber.eid, ["main", "main"])
        self.assertEqual(subscriber.commands(), ["reload", "window", "layout"])


class TestDeleteEnvEndpoint(VisdomHTTPTestCase):
    """Integration tests for POST ``/delete_env`` payload validation."""

    def test_malformed_json_body_returns_400(self):
        """A delete_env request with invalid JSON returns HTTP 400."""
        resp = self.fetch(
            "/delete_env",
            method="POST",
            body="not-valid-json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)

    def test_json_constants_in_body_returns_400(self):
        """A delete_env request with non-standard JSON constants in 'eid' returns HTTP 400."""
        for constant_body in (
            '{"eid": NaN}',
            '{"eid": Infinity}',
            '{"eid": -Infinity}',
        ):
            resp = self.fetch(
                "/delete_env",
                method="POST",
                body=constant_body,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(resp.code, 400)
            self.assertIn("invalid required field: eid", resp.reason)

    def test_non_object_json_body_returns_400(self):
        """A delete_env request where body is not a JSON object returns HTTP 400."""
        resp = self.fetch(
            "/delete_env",
            method="POST",
            body="[1, 2, 3]",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be an object", resp.reason)

    def test_numeric_eid_is_coerced(self):
        """A delete_env request with numeric 'eid' is safely coerced to string."""
        self.create_text_window(eid="123", content="numeric")
        self.assertIn("123", self.get_envs())
        resp = self.post_json("/delete_env", {"eid": 123})
        self.assertEqual(resp.code, 200)
        self.assertNotIn("123", self.get_envs())

    def test_boolean_eid_returns_400(self):
        """A delete_env request with boolean 'eid' returns HTTP 400."""
        resp = self.post_json("/delete_env", {"eid": True})
        self.assertEqual(resp.code, 400)
        self.assertIn("invalid required field: eid", resp.reason)

    def test_structured_eid_returns_400(self):
        """A delete_env request with structured 'eid' returns HTTP 400."""
        resp = self.post_json("/delete_env", {"eid": [1, 2]})
        self.assertEqual(resp.code, 400)
        self.assertIn("invalid required field: eid", resp.reason)

    def test_empty_string_or_whitespace_eid_deletes_empty_env(self):
        """A delete_env request with empty or whitespace-only 'eid' deletes an empty env."""
        self.create_text_window(eid="main", content="keep main")
        self.create_text_window(eid="", content="in empty eid")
        self.assertIn("", self.get_envs())
        resp = self.post_json("/delete_env", {"eid": ""})
        self.assertEqual(resp.code, 200)
        self.assertNotIn("", self.get_envs())
        self.assertIn("main", self.get_envs())

        # Also when not present, whitespace eid is a safe no-op returning 200
        resp2 = self.post_json("/delete_env", {"eid": "   "})
        self.assertEqual(resp2.code, 200)
        self.assertIn("main", self.get_envs())

    def test_valid_eid_deletes_env(self):
        """A valid delete_env request deletes the environment."""
        self.create_text_window(eid="to_delete", content="hello")
        self.assertIn("to_delete", self.get_envs())
        resp = self.post_json("/delete_env", {"eid": "to_delete"})
        self.assertEqual(resp.code, 200)
        self.assertNotIn("to_delete", self.get_envs())


class TestEnvStateEndpoint(VisdomHTTPTestCase):
    """Integration tests for POST ``/env_state`` payload validation."""

    def test_malformed_json_body_returns_400(self):
        """An env_state request with invalid JSON returns HTTP 400."""
        resp = self.fetch(
            "/env_state",
            method="POST",
            body="not-valid-json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)

    def test_json_constants_in_body_returns_400(self):
        """An env_state request with non-standard JSON constants in 'eid' returns HTTP 400."""
        for constant_body in (
            '{"eid": NaN}',
            '{"eid": Infinity}',
            '{"eid": -Infinity}',
        ):
            resp = self.fetch(
                "/env_state",
                method="POST",
                body=constant_body,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(resp.code, 400)
            self.assertIn("invalid required field: eid", resp.reason)

    def test_non_object_json_body_returns_400(self):
        """An env_state request where body is not a JSON object returns HTTP 400."""
        resp = self.fetch(
            "/env_state",
            method="POST",
            body="[1, 2, 3]",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be an object", resp.reason)

    def test_numeric_eid_is_coerced_before_lookup(self):
        """An env_state request with numeric 'eid' is coerced to string before lookup."""
        resp_missing = self.post_json("/env_state", {"eid": 123})
        self.assertEqual(resp_missing.code, 404)
        self.assertIn("123", json.loads(resp_missing.body)["error"])

        win = self.create_text_window(eid="123", content="numeric env")
        resp = self.post_json("/env_state", {"eid": 123})
        self.assertEqual(resp.code, 200)
        panes = json.loads(resp.body.decode())
        self.assertIn(win, panes)

    def test_boolean_eid_returns_400(self):
        """An env_state request with boolean 'eid' returns HTTP 400."""
        resp = self.post_json("/env_state", {"eid": True})
        self.assertEqual(resp.code, 400)
        self.assertIn("invalid required field: eid", resp.reason)

    def test_structured_eid_returns_400(self):
        """An env_state request with structured 'eid' returns HTTP 400."""
        resp = self.post_json("/env_state", {"eid": [1, 2]})
        self.assertEqual(resp.code, 400)
        self.assertIn("invalid required field: eid", resp.reason)

    def test_empty_body_returns_all_envs(self):
        """An env_state request with an empty body or empty object returns all environment IDs."""
        for body in (json.dumps({}), ""):
            resp = self.fetch(
                "/env_state",
                method="POST",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(resp.code, 200)
            self.assertEqual(
                resp.headers.get("Content-Type"), "application/json; charset=UTF-8"
            )
            self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
            envs = json.loads(resp.body.decode())
            self.assertIn("main", envs)

    def test_known_eid_success_uses_write_json_headers(self):
        """A known env_state request returns panes with write_json headers."""
        win = self.create_text_window(eid="main", content="hello")
        resp = self.post_json("/env_state", {"eid": "main"})
        self.assertEqual(resp.code, 200)
        self.assertEqual(
            resp.headers.get("Content-Type"), "application/json; charset=UTF-8"
        )
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        panes = json.loads(resp.body.decode())
        self.assertIsInstance(panes, dict)
        self.assertIn(win, panes)

    def test_all_envs_success_escapes_html_in_eid(self):
        """All-envs list escapes HTML in environment IDs via write_json."""
        xss_eid = "<img src=x onerror=alert(1)>"
        self.create_text_window(eid=xss_eid, content="test")
        resp = self.post_json("/env_state", {})
        self.assertEqual(resp.code, 200)
        self.assertEqual(
            resp.headers.get("Content-Type"), "application/json; charset=UTF-8"
        )
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn(b"\\u003cimg src=x onerror=alert(1)\\u003e", resp.body)
        self.assertNotIn(b"<", resp.body)
        self.assertNotIn(b">", resp.body)
        envs = json.loads(resp.body.decode())
        self.assertIn(xss_eid, envs)

    def test_unknown_eid_escapes_html_and_sets_json_headers(self):
        """Unknown eid errors use write_json to prevent reflected XSS."""
        resp = self.post_json("/env_state", {"eid": "<img src=x onerror=alert(1)>"})
        self.assertEqual(resp.code, 404)
        self.assertEqual(
            resp.headers.get("Content-Type"), "application/json; charset=UTF-8"
        )
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn(b"\\u003cimg src=x onerror=alert(1)\\u003e", resp.body)
        self.assertNotIn(b"<", resp.body)
        self.assertNotIn(b">", resp.body)
        parsed = json.loads(resp.body)
        self.assertEqual(
            parsed["error"], "env '<img src=x onerror=alert(1)>' not found"
        )


class TestWinExistsEndpoint(VisdomHTTPTestCase):
    """Integration tests for POST ``/win_exists`` payload validation."""

    def test_malformed_json_body_returns_400(self):
        """A win_exists request with invalid JSON returns HTTP 400."""
        resp = self.fetch(
            "/win_exists",
            method="POST",
            body="not-valid-json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)

    def test_non_object_json_body_returns_400(self):
        """A win_exists request where body is not a JSON object returns HTTP 400."""
        resp = self.fetch(
            "/win_exists",
            method="POST",
            body="[1, 2, 3]",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be an object", resp.reason)

    def test_missing_win_field_returns_400(self):
        """A win_exists request missing 'win' returns HTTP 400."""
        resp = self.post_json("/win_exists", {"eid": "main"})
        self.assertEqual(resp.code, 400)
        self.assertIn("missing required field: win", resp.reason)

    def test_boolean_eid_returns_400(self):
        """A win_exists request with boolean 'eid' returns HTTP 400."""
        resp = self.post_json("/win_exists", {"win": "w1", "eid": True})
        self.assertEqual(resp.code, 400)
        self.assertIn("invalid required field: eid", resp.reason)

    def test_structured_eid_returns_400(self):
        """A win_exists request with structured 'eid' returns HTTP 400."""
        resp = self.post_json("/win_exists", {"win": "w1", "eid": [1, 2]})
        self.assertEqual(resp.code, 400)
        self.assertIn("invalid required field: eid", resp.reason)

    def test_structured_win_returns_400(self):
        """A win_exists request with structured 'win' returns HTTP 400."""
        resp = self.post_json("/win_exists", {"win": [1, 2], "eid": "main"})
        self.assertEqual(resp.code, 400)
        self.assertIn("invalid required field: win", resp.reason)

        resp2 = self.post_json("/win_exists", {"win": {"a": 1}, "eid": "main"})
        self.assertEqual(resp2.code, 400)
        self.assertIn("invalid required field: win", resp2.reason)

    def test_null_win_returns_false_and_boolean_win_returns_400(self):
        """A win_exists request with null 'win' returns false; boolean 'win' returns 400."""
        resp = self.post_json("/win_exists", {"win": None, "eid": "main"})
        self.assertEqual(resp.code, 200)
        self.assertEqual(resp.body.decode(), "false")

        resp_bad_eid = self.post_json("/win_exists", {"win": None, "eid": ["bad"]})
        self.assertEqual(resp_bad_eid.code, 400)
        self.assertIn("invalid required field: eid", resp_bad_eid.reason)

        resp2 = self.post_json("/win_exists", {"win": True, "eid": "main"})
        self.assertEqual(resp2.code, 400)
        self.assertIn("invalid required field: win", resp2.reason)

        resp3 = self.post_json("/win_exists", {"win": False, "eid": "main"})
        self.assertEqual(resp3.code, 400)
        self.assertIn("invalid required field: win", resp3.reason)

    def test_numeric_win_matches_string_key(self):
        """A win_exists request with numeric win matches window with string key."""
        self.create_text_window(eid="main", content="numeric win test", win="42")
        resp = self.post_json("/win_exists", {"win": 42, "eid": "main"})
        self.assertEqual(resp.code, 200)
        self.assertEqual(resp.body.decode(), "true")

        resp_float = self.post_json("/win_exists", {"win": 42.0, "eid": "main"})
        self.assertEqual(resp_float.code, 200)
        self.assertEqual(resp_float.body.decode(), "true")

        resp_missing = self.post_json("/win_exists", {"win": 999, "eid": "main"})
        self.assertEqual(resp_missing.code, 200)
        self.assertEqual(resp_missing.body.decode(), "false")

    def test_structured_or_boolean_win_returns_400_on_win_endpoints(self):
        """Structured or boolean win ids are rejected with 400 across win endpoints."""
        self.create_text_window(eid="main", content="valid win", win="42")
        for invalid_win in ([1, 2], {"a": 1}, True):
            resp_data = self.post_json("/win_data", {"win": invalid_win, "eid": "main"})
            self.assertEqual(resp_data.code, 400)
            self.assertIn("invalid required field: win", resp_data.reason)

            resp_close = self.post_json("/close", {"win": invalid_win, "eid": "main"})
            self.assertEqual(resp_close.code, 400)
            self.assertIn("invalid required field: win", resp_close.reason)

            resp_update = self.post_json(
                "/update",
                {"win": invalid_win, "eid": "main", "opts": {"title": "t"}},
            )
            self.assertEqual(resp_update.code, 400)
            self.assertIn("invalid required field: win", resp_update.reason)

    def test_empty_win_lifecycle_and_whitespace_win_returns_400(self):
        """Empty string win works across all win routes; whitespace-only returns 400."""
        eid = "empty_win_env"
        resp_empty_exists = self.post_json("/win_exists", {"win": "", "eid": eid})
        self.assertEqual(resp_empty_exists.code, 200)
        self.assertEqual(resp_empty_exists.body.decode(), "false")

        # Create via /events (e.g. vis.text("a", win=""))
        resp_create = self.post_json(
            "/events",
            {
                "eid": eid,
                "win": "",
                "data": [{"type": "text", "content": "blank-pane"}],
            },
        )
        self.assertEqual(resp_create.code, 200)
        self.assertEqual(resp_create.body.decode(), "")
        self.assertIn("", self.panes(eid))

        resp_exists_after = self.post_json("/win_exists", {"win": "", "eid": eid})
        self.assertEqual(resp_exists_after.code, 200)
        self.assertEqual(resp_exists_after.body.decode(), "true")

        resp_read = self.post_json("/win_data", {"win": "", "eid": eid})
        self.assertEqual(resp_read.code, 200)
        self.assertEqual(json.loads(resp_read.body.decode())["content"], "blank-pane")

        resp_write = self.post_json(
            "/win_data",
            {
                "win": "",
                "eid": eid,
                "data": json.dumps(
                    {"id": "", "type": "text", "content": "blank-overwritten"}
                ),
            },
        )
        self.assertEqual(resp_write.code, 200)
        self.assertEqual(self.panes(eid)[""]["content"], "blank-overwritten")

        resp_update = self.post_json(
            "/update",
            {
                "win": "",
                "eid": eid,
                "append": True,
                "data": [{"type": "text", "content": " +more"}],
            },
        )
        self.assertEqual(resp_update.code, 200)
        self.assertEqual(resp_update.body.decode(), "")
        self.assertIn("+more", self.panes(eid)[""]["content"])

        resp_close = self.post_json("/close", {"win": "", "eid": eid})
        self.assertEqual(resp_close.code, 200)
        self.assertNotIn("", self.panes(eid))

        # Whitespace-only strings remain rejected on every win route
        for ws_win in ("   ", "\t\n"):
            for path, payload in (
                ("/events", {"win": ws_win, "eid": "main", "data": []}),
                ("/win_exists", {"win": ws_win, "eid": "main"}),
                ("/win_data", {"win": ws_win, "eid": "main"}),
                (
                    "/update",
                    {"win": ws_win, "eid": "main", "opts": {"title": "t"}},
                ),
                ("/close", {"win": ws_win, "eid": "main"}),
            ):
                resp = self.post_json(path, payload)
                self.assertEqual(resp.code, 400, f"{path} win={ws_win!r}")
                self.assertIn("invalid required field: win", resp.reason)

    def test_string_win_ids_match_verbatim(self):
        """Numeric-looking string IDs must not alias a different pane ID."""
        self.create_text_window(eid="main", content="content for 42", win="42")
        for other_id in ("042", " 42", "4.2e1", "42.0"):
            resp_exists = self.post_json(
                "/win_exists", {"win": other_id, "eid": "main"}
            )
            self.assertEqual(resp_exists.code, 200)
            self.assertEqual(resp_exists.body.decode(), "false")

            resp_close = self.post_json("/close", {"win": other_id, "eid": "main"})
            self.assertEqual(resp_close.code, 200)
            self.assertIn("42", self.panes("main"))

    def test_data_endpoint_null_win_dumps_all_and_omitted_win_returns_400(self):
        """A win_data request with null 'win' dumps the whole env; omitting 'win' returns 400."""
        self.create_text_window(eid="main", content="first", win="w1")
        self.create_text_window(eid="main", content="second", win="w2")

        resp_none = self.post_json("/win_data", {"eid": "main", "win": None})
        self.assertEqual(resp_none.code, 200)
        data_none = json.loads(resp_none.body.decode())
        self.assertIn("w1", data_none)
        self.assertIn("w2", data_none)

        resp_omitted = self.post_json("/win_data", {"eid": "main"})
        self.assertEqual(resp_omitted.code, 400)
        self.assertIn("missing required field: win", resp_omitted.reason)

    def test_close_endpoint_validates_win_even_if_eid_missing(self):
        """A close request with invalid win returns 400 even if env does not exist."""
        resp = self.post_json("/close", {"eid": "nonexistent_env", "win": [1, 2]})
        self.assertEqual(resp.code, 400)
        self.assertIn("invalid required field: win", resp.reason)

        resp2 = self.post_json("/close", {"eid": "nonexistent_env", "win": "   "})
        self.assertEqual(resp2.code, 400)
        self.assertIn("invalid required field: win", resp2.reason)

        resp_empty = self.post_json("/close", {"eid": "nonexistent_env", "win": ""})
        self.assertEqual(resp_empty.code, 200)

    def test_client_check_connection_succeeds_against_validated_server(self):
        """Visdom.check_connection() succeeds against /win_exists validation."""
        with (
            mock.patch.object(visdom.Visdom, "_handle_post", return_value=True),
            mock.patch.object(visdom.Visdom, "_start_session_reaper"),
            mock.patch.object(visdom.logger, "warning"),
        ):
            client = visdom.Visdom(use_incoming_socket=False, raise_exceptions=False)

        def post(url, data=None):
            endpoint = url.rsplit("/", 1)[1]
            resp = self.fetch("/" + endpoint, method="POST", body=data)
            if resp.code != 200:
                return False
            return resp.body.decode()

        client._handle_post = post
        self.assertTrue(client.check_connection())

    def test_update_and_close_reject_malformed_or_null_win_without_creating_env(self):
        """/update and /close reject malformed JSON and null win without leaving empty envs."""
        for path in ("/update", "/close"):
            resp_bad_json = self.fetch(
                path,
                method="POST",
                body="{bad-json",
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(resp_bad_json.code, 400)

            resp_list = self.fetch(
                path,
                method="POST",
                body="[1, 2]",
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(resp_list.code, 400)

        resp_null_win = self.post_json(
            "/update",
            {"eid": "ghost_update_env", "win": None, "opts": {"title": "t"}},
        )
        self.assertEqual(resp_null_win.code, 400)
        self.assertNotIn("ghost_update_env", self.get_envs())

    def test_win_data_write_validation_and_integer_key_preservation(self):
        """/win_data writes reject omitted win/invalid data without orphan envs and preserve int keys."""
        resp_missing_win = self.post_json(
            "/win_data",
            {"eid": "ghost_data_env", "data": json.dumps({"w1": {}})},
        )
        self.assertEqual(resp_missing_win.code, 400)
        self.assertNotIn("ghost_data_env", self.get_envs())

        resp_bad_env_data = self.post_json(
            "/win_data",
            {"eid": "ghost_data_env", "win": None, "data": json.dumps([1, 2])},
        )
        self.assertEqual(resp_bad_env_data.code, 400)
        self.assertNotIn("ghost_data_env", self.get_envs())

        self._app.state["main"]["jsons"][100] = {
            "id": 100,
            "type": "text",
            "content": "old",
        }
        resp_int_update = self.post_json(
            "/win_data",
            {
                "eid": "main",
                "win": 100,
                "data": json.dumps({"id": 100, "type": "text", "content": "new"}),
            },
        )
        self.assertEqual(resp_int_update.code, 200)
        self.assertIn(100, self.panes("main"))
        self.assertNotIn("100", self.panes("main"))
        self.assertEqual(self.panes("main")[100]["content"], "new")

    def test_win_data_validates_win_before_env_lookup(self):
        """/win_data rejects invalid win with HTTP 400 even when eid does not exist."""
        for invalid_win in ([], {"a": 1}, "   ", True):
            resp = self.post_json(
                "/win_data", {"eid": "nonexistent_env", "win": invalid_win}
            )
            self.assertEqual(resp.code, 400)
            self.assertIn("invalid required field: win", resp.reason)

        resp_missing = self.post_json(
            "/win_data", {"eid": "nonexistent_env", "win": "w1"}
        )
        self.assertEqual(resp_missing.code, 404)
        self.assertEqual(resp_missing.reason, "environment not found")

    def test_large_float_win_does_not_alias_neighbor_pane(self):
        """Unsafe raw JSON float win IDs are rejected instead of aliasing rounded IDs."""
        self.create_text_window(eid="main", content="boundary", win="9007199254740992")

        # Raw JSON float 9007199254740993.0 rounds to 9007199254740992.0 in IEEE-754
        raw_unsafe = '{"eid": "main", "win": 9007199254740993.0}'
        for path in ("/win_exists", "/win_data", "/close"):
            resp = self.fetch(
                path,
                method="POST",
                body=raw_unsafe,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(resp.code, 400)
            self.assertIn("safe precision", resp.reason)

        # Non-integral decimal rounding to an existing integer pane is also rejected
        self.create_text_window(eid="main", content="forty-two", win="42")
        resp_round = self.fetch(
            "/win_exists",
            method="POST",
            body='{"eid": "main", "win": 42.0000000000000001}',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp_round.code, 400)

        # Exact arbitrary-precision integer 9007199254740993 does not alias 9007199254740992
        resp_int_missing = self.fetch(
            "/win_exists",
            method="POST",
            body='{"eid": "main", "win": 9007199254740993}',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp_int_missing.code, 200)
        self.assertEqual(resp_int_missing.body.decode(), "false")

        # Exact boundary float 9007199254740992.0 still resolves to "9007199254740992"
        resp_safe = self.fetch(
            "/win_exists",
            method="POST",
            body='{"eid": "main", "win": 9007199254740992.0}',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp_safe.code, 200)
        self.assertEqual(resp_safe.body.decode(), "true")

    def test_close_rejects_blank_and_invalid_utf8_bodies_without_closing_panes(self):
        """Blank, unicode-space, zero-width, and invalid UTF-8 /close bodies return 400."""
        self.create_text_window(eid="main", content="one", win="w1")
        self.create_text_window(eid="main", content="two", win="w2")

        for body in (b"", "   ", "\n\t", b"\xc2\xa0", "\u200b", b"\xff\xfe"):
            resp = self.fetch(
                "/close",
                method="POST",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(resp.code, 400)
            self.assertIn("request body must be valid JSON", resp.reason)

        self.assertEqual(set(self.panes("main")), {"w1", "w2"})

    def test_deeply_nested_json_returns_400_on_all_validated_endpoints(self):
        """Deeply nested request bodies and /win_data payloads never crash with 500."""
        unterminated = "[" * 100000
        balanced = "[" * 100000 + "]" * 100000
        for path in (
            "/win_exists",
            "/update",
            "/close",
            "/win_data",
            "/delete_env",
            "/env_state",
        ):
            resp_unterm = self.fetch(
                path,
                method="POST",
                body=unterminated,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(resp_unterm.code, 400)
            self.assertIn("request body must be valid JSON", resp_unterm.reason)

            resp_bal = self.fetch(
                path,
                method="POST",
                body=balanced,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(resp_bal.code, 400)

        resp_nested_data = self.post_json(
            "/win_data",
            {"eid": "ghost_nested_env", "win": "w1", "data": unterminated},
        )
        self.assertEqual(resp_nested_data.code, 400)
        self.assertNotIn("ghost_nested_env", self.get_envs())

    def test_win_data_rejects_non_object_pane_or_env_values_without_creating_env(self):
        """/win_data writes require pane JSON objects and leave no orphan env on failure."""
        for bad_pane in ("null", "[1]", "5", '"text"', 5, {"already": "decoded"}):
            resp = self.post_json(
                "/win_data",
                {"eid": "ghost_pane_env", "win": "w1", "data": bad_pane},
            )
            self.assertEqual(resp.code, 400)
            self.assertNotIn("ghost_pane_env", self.get_envs())

        for bad_env in ("null", "[1]", "5", '{"w1": 5}', '{"w1": null}'):
            resp = self.post_json(
                "/win_data",
                {"eid": "ghost_env_shape", "win": None, "data": bad_env},
            )
            self.assertEqual(resp.code, 400)
            self.assertNotIn("ghost_env_shape", self.get_envs())

        # Whole-env write of valid pane dicts still succeeds cleanly
        panes = {
            "w1": {"id": "w1", "type": "text", "content": "one"},
            "w2": {"id": "w2", "type": "text", "content": "two"},
        }
        resp_ok = self.post_json(
            "/win_data", {"eid": "main", "win": None, "data": json.dumps(panes)}
        )
        self.assertEqual(resp_ok.code, 200)
        self.assertEqual(set(self.panes("main")), {"w1", "w2"})

    def test_wrap_func_rejects_non_mapping_args_directly(self):
        """Direct wrap_func calls reject non-object args with HTTP 400 across all 6 handlers."""
        import asyncio

        import tornado.web
        from visdom.server.handlers.web_handlers import (
            CloseHandler,
            DataHandler,
            DeleteEnvHandler,
            EnvStateHandler,
            ExistsHandler,
            UpdateHandler,
        )

        for cls in (
            ExistsHandler,
            UpdateHandler,
            DeleteEnvHandler,
            EnvStateHandler,
            DataHandler,
        ):
            with self.assertRaises(tornado.web.HTTPError) as ctx:
                cls.wrap_func(None, [1, 2])
            self.assertEqual(ctx.exception.status_code, 400)

        with self.assertRaises(tornado.web.HTTPError) as ctx:
            asyncio.run(CloseHandler.wrap_func(None, [1, 2]))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_fractional_win_and_numeric_eid_consistent_across_routes(self):
        """Fractional float win IDs and numeric eids behave consistently across routes."""
        self.create_text_window(eid="123", content="frac", win="42.5")
        self.create_text_window(eid="123", content="plain", win="42")
        self.create_text_window(eid="123", content="padded", win="042")

        # /env_state accepts numeric eid 123
        resp_state = self.post_json("/env_state", {"eid": 123})
        self.assertEqual(resp_state.code, 200)
        self.assertIn("42.5", json.loads(resp_state.body.decode()))

        # /win_exists accepts numeric eid 123 and fractional float win 42.5
        for win, expected in (
            ("42.5", "true"),
            (42.5, "true"),
            ("42", "true"),
            (42, "true"),
            ("042", "true"),
            ("42.50", "false"),
            (42.75, "false"),
        ):
            resp = self.post_json("/win_exists", {"eid": 123, "win": win})
            self.assertEqual(resp.code, 200, f"win={win!r}")
            self.assertEqual(resp.body.decode(), expected, f"win={win!r}")

        # /win_data read keeps "42.5", "42", and "042" distinct with numeric eid 123
        resp_frac = self.post_json("/win_data", {"eid": 123, "win": 42.5})
        self.assertEqual(resp_frac.code, 200)
        self.assertEqual(json.loads(resp_frac.body.decode())["content"], "frac")

        resp_plain = self.post_json("/win_data", {"eid": 123, "win": "42"})
        self.assertEqual(resp_plain.code, 200)
        self.assertEqual(json.loads(resp_plain.body.decode())["content"], "plain")

        resp_pad = self.post_json("/win_data", {"eid": 123, "win": "042"})
        self.assertEqual(resp_pad.code, 200)
        self.assertEqual(json.loads(resp_pad.body.decode())["content"], "padded")

        # /win_data write with numeric eid and fractional win updates "42.5" in place
        updated = {"id": "42.5", "type": "text", "content": "frac-updated"}
        resp_write = self.post_json(
            "/win_data", {"eid": 123, "win": 42.5, "data": json.dumps(updated)}
        )
        self.assertEqual(resp_write.code, 200)
        self.assertEqual(set(self.panes("123")), {"42.5", "42", "042"})
        self.assertEqual(self.panes("123")["42.5"]["content"], "frac-updated")

        # /update with numeric eid and fractional win updates "42.5" in place
        resp_update = self.post_json(
            "/update",
            {
                "eid": 123,
                "win": 42.5,
                "append": True,
                "data": [{"type": "text", "content": " +more"}],
            },
        )
        self.assertEqual(resp_update.code, 200)
        self.assertEqual(set(self.panes("123")), {"42.5", "42", "042"})
        self.assertIn("frac-updated", self.panes("123")["42.5"]["content"])

        # Legacy literal float-string pane "42.0" resolves via float 42.0
        # without touching "42" first, and string "42.0" still matches verbatim.
        self.create_text_window(eid="123", content="dotzero", win="42.0")
        resp_data_42_0 = self.post_json("/win_data", {"eid": 123, "win": 42.0})
        self.assertEqual(resp_data_42_0.code, 200)
        self.assertEqual(json.loads(resp_data_42_0.body.decode())["content"], "dotzero")
        resp_close_42_0 = self.post_json("/close", {"eid": 123, "win": 42.0})
        self.assertEqual(resp_close_42_0.code, 200)
        self.assertEqual(set(self.panes("123")), {"42.5", "42", "042"})
        # Once "42.0" is gone, float 42.0 resolves to canonical "42".
        resp_close_42_canon = self.post_json("/close", {"eid": 123, "win": 42.0})
        self.assertEqual(resp_close_42_canon.code, 200)
        self.assertEqual(set(self.panes("123")), {"42.5", "042"})

        # Exact string eids "042" and "42" stay distinct
        self.create_text_window(eid="042", content="zero-padded", win="w")
        self.create_text_window(eid="42", content="plain-env", win="w")
        self.assertEqual(
            self.post_json("/win_exists", {"eid": "042", "win": "w"}).body.decode(),
            "true",
        )
        self.assertEqual(
            json.loads(
                self.post_json("/win_data", {"eid": "042", "win": "w"}).body.decode()
            )["content"],
            "zero-padded",
        )
        self.assertEqual(
            json.loads(
                self.post_json("/win_data", {"eid": 42, "win": "w"}).body.decode()
            )["content"],
            "plain-env",
        )

        # /close with numeric eid and fractional win removes only "42.5"
        resp_close = self.post_json("/close", {"eid": 123, "win": 42.5})
        self.assertEqual(resp_close.code, 200)
        self.assertEqual(set(self.panes("123")), {"042"})
        resp_gone = self.post_json("/win_exists", {"eid": 123, "win": 42.5})
        self.assertEqual(resp_gone.code, 200)
        self.assertEqual(resp_gone.body.decode(), "false")

        # Imprecise float win / eid and invalid eid types return 400 consistently
        for body in (
            '{"eid": 123, "win": 42.500000000000001}',
            '{"eid": 9007199254740993.0, "win": "w"}',
            '{"eid": 123.000000000000001, "win": "w"}',
            '{"eid": 1e309, "win": "w"}',
            '{"eid": true, "win": "w"}',
            '{"eid": [], "win": "w"}',
        ):
            for path in ("/win_exists", "/win_data", "/close", "/update", "/events"):
                resp = self.fetch(
                    path,
                    method="POST",
                    body=body,
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(resp.code, 400, f"{path} body={body}")

    def test_win_data_accepts_non_finite_values_and_saves_strict_json(self):
        """/win_data accepts NaN/Infinity/-Infinity/overflowing floats and persists null."""

        def _forbid_const(c):
            raise ValueError(f"non-standard JSON constant: {c}")

        eid = "nonfinite_win_data_env"
        for idx, (win, payload, expected) in enumerate(
            (
                ("w_nan", '{"id": "w_nan", "x": NaN}', {"id": "w_nan", "x": None}),
                (
                    "w_inf",
                    '{"id": "w_inf", "x": Infinity}',
                    {"id": "w_inf", "x": None},
                ),
                (
                    "w_ninf",
                    '{"id": "w_ninf", "x": -Infinity}',
                    {"id": "w_ninf", "x": None},
                ),
                (
                    "w_huge",
                    '{"id": "w_huge", "x": 1e309, "y": -1e309, "z": 1e99999999999999999999}',
                    {"id": "w_huge", "x": None, "y": None, "z": None},
                ),
                (
                    None,
                    '{"w1": {"id": "w1", "x": NaN, "y": Infinity, "z": 1e309}}',
                    {"w1": {"id": "w1", "x": None, "y": None, "z": None}},
                ),
            )
        ):
            case_eid = f"{eid}_{idx}"
            resp = self.post_json(
                "/win_data", {"eid": case_eid, "win": win, "data": payload}
            )
            self.assertEqual(resp.code, 200, f"win={win!r} data={payload}")

            # Reading back over HTTP produces strict RFC 8259 JSON with null
            resp_read = self.post_json("/win_data", {"eid": case_eid, "win": win})
            self.assertEqual(resp_read.code, 200)
            decoded = json.loads(resp_read.body.decode(), parse_constant=_forbid_const)
            self.assertEqual(decoded, expected)

            # Saving and reloading persists strict RFC 8259 JSON with null
            self._app.storage.save_env(case_eid, self._app.state[case_eid])
            env_file = os.path.join(self.env_path, f"{case_eid}.json")
            with open(env_file, "r", encoding="utf-8") as fn:
                on_disk = json.loads(fn.read(), parse_constant=_forbid_const)
            reloaded = self._app.storage.load_env(case_eid)
            if win is None:
                self.assertEqual(on_disk["jsons"], expected)
                self.assertEqual(reloaded["jsons"], expected)
            else:
                self.assertEqual(on_disk["jsons"][win], expected)
                self.assertEqual(reloaded["jsons"][win], expected)

    def test_legacy_float_window_ids_resolve_across_routes(self):
        """Pre-existing '42.0', '-0.0', and float dict keys stay reachable across routes."""
        eid = "legacy_float_env"
        # Legacy literal string keys created by POST /events on dev
        self.create_text_window(eid=eid, content="legacy-42.0", win="42.0")
        self.create_text_window(eid=eid, content="legacy-negzero", win="-0.0")

        for win, expected_key, expected_content in (
            (42.0, "42.0", "legacy-42.0"),
            (-0.0, "-0.0", "legacy-negzero"),
        ):
            self.assertEqual(
                self.post_json("/win_exists", {"eid": eid, "win": win}).body.decode(),
                "true",
            )
            resp_read = self.post_json("/win_data", {"eid": eid, "win": win})
            self.assertEqual(resp_read.code, 200)
            self.assertEqual(
                json.loads(resp_read.body.decode())["content"], expected_content
            )
            resp_wd = self.post_json(
                "/win_data",
                {
                    "eid": eid,
                    "win": win,
                    "data": json.dumps(
                        {
                            "id": expected_key,
                            "type": "text",
                            "i": self.panes(eid)[expected_key]["i"],
                            "content": f"{expected_content}-wd",
                        }
                    ),
                },
            )
            self.assertEqual(resp_wd.code, 200)
            self.assertEqual(
                self.panes(eid)[expected_key]["content"], f"{expected_content}-wd"
            )
            resp_upd = self.post_json(
                "/update",
                {
                    "eid": eid,
                    "win": win,
                    "append": True,
                    "data": [{"type": "text", "content": " +up"}],
                },
            )
            self.assertEqual(resp_upd.code, 200)
            self.assertEqual(resp_upd.body.decode(), expected_key)
            resp_ev = self.post_json(
                "/events",
                {
                    "eid": eid,
                    "win": win,
                    "data": [{"type": "text", "content": f"{expected_content}-ev"}],
                },
            )
            self.assertEqual(resp_ev.code, 200)
            self.assertEqual(resp_ev.body.decode(), expected_key)
            self.assertEqual(
                self.panes(eid)[expected_key]["content"], f"{expected_content}-ev"
            )
            self.assertEqual(
                self.post_json("/close", {"eid": eid, "win": win}).code, 200
            )
            self.assertNotIn(expected_key, self.panes(eid))

        # Integer win 42 must not match legacy string "42.0"
        self.create_text_window(eid=eid, content="still-42.0", win="42.0")
        self.assertEqual(
            self.post_json("/win_exists", {"eid": eid, "win": 42}).body.decode(),
            "false",
        )
        self.assertEqual(self.post_json("/close", {"eid": eid, "win": 42}).code, 200)
        self.assertIn("42.0", self.panes(eid))

        # Pre-existing Python float dict key (from legacy /win_data on dev) resolves too
        self._app.state[eid]["jsons"][66.0] = {
            "id": 66.0,
            "type": "text",
            "content": "float-key",
        }
        self.assertEqual(
            self.post_json("/win_exists", {"eid": eid, "win": 66.0}).body.decode(),
            "true",
        )
        self.assertEqual(
            json.loads(
                self.post_json("/win_data", {"eid": eid, "win": 66.0}).body.decode()
            )["content"],
            "float-key",
        )
        resp_fk_upd = self.post_json(
            "/update",
            {
                "eid": eid,
                "win": 66.0,
                "append": True,
                "data": [{"type": "text", "content": " +fk"}],
            },
        )
        self.assertEqual(resp_fk_upd.code, 200)
        self.assertEqual(resp_fk_upd.body.decode(), "66")
        self.assertEqual(self.post_json("/close", {"eid": eid, "win": 66.0}).code, 200)
        self.assertNotIn(66.0, self.panes(eid))

        # POST /events against legacy non-string keys (66.0, 77, 42.5) migrates
        # in place to canonical string keys without duplicating keys on save/reload.
        ev_legacy_eid = "legacy_events_numeric_keys"
        self._app.state[ev_legacy_eid] = {
            "jsons": {
                66.0: {
                    "id": 66.0,
                    "type": "text",
                    "content": "f66",
                    "i": 2,
                    "comment": "keep-66",
                },
                77: {
                    "id": 77,
                    "type": "text",
                    "content": "i77",
                    "i": 4,
                    "comment": "keep-77",
                },
                42.5: {
                    "id": 42.5,
                    "type": "text",
                    "content": "f42.5",
                    "i": 6,
                    "comment": "keep-42.5",
                },
            },
            "reload": {},
        }
        for req_win, expected_key, expected_i, expected_comment in (
            (66.0, "66", 2, "keep-66"),
            ("77", "77", 4, "keep-77"),
            (42.5, "42.5", 6, "keep-42.5"),
        ):
            resp_ev = self.post_json(
                "/events",
                {
                    "eid": ev_legacy_eid,
                    "win": req_win,
                    "data": [{"type": "text", "content": f"replaced-{expected_key}"}],
                },
            )
            self.assertEqual(resp_ev.code, 200)
            self.assertEqual(resp_ev.body.decode(), expected_key)
            self.assertEqual(self.panes(ev_legacy_eid)[expected_key]["i"], expected_i)
            self.assertEqual(
                self.panes(ev_legacy_eid)[expected_key]["comment"], expected_comment
            )
        self.assertEqual(list(self.panes(ev_legacy_eid).keys()), ["66", "77", "42.5"])
        self.assertTrue(
            all(isinstance(k, str) for k in self.panes(ev_legacy_eid).keys())
        )
        self._app.storage.save_env(ev_legacy_eid, self._app.state[ev_legacy_eid])
        env_file = os.path.join(self.env_path, f"{ev_legacy_eid}.json")
        with open(env_file, "r", encoding="utf-8") as fn:
            raw_json = fn.read()

        def _check_unique_keys(pairs):
            keys = [k for k, _ in pairs]
            self.assertEqual(len(keys), len(set(keys)), f"duplicate keys: {keys}")
            return dict(pairs)

        json.loads(raw_json, object_pairs_hook=_check_unique_keys)
        reloaded = self._app.storage.load_env(ev_legacy_eid)
        self.assertEqual(set(reloaded["jsons"].keys()), {"66", "77", "42.5"})

    def test_extreme_tiny_and_huge_numbers_return_400_without_aliasing(self):
        """Subnormal/underflowing/overflowing literals return 400, never 500 or '0'."""
        self.create_text_window(eid="main", content="zero-pane", win="0")
        self.create_text_window(eid="0", content="zero-env", win="w")
        int_5000 = "9" * 5000
        bad_win_bodies = [
            '{"eid": "main", "win": 1e-400}',
            '{"eid": "main", "win": -1e-400}',
            '{"eid": "main", "win": 1e-324}',
            '{"eid": "main", "win": 4.9406564584124654e-324}',
            '{"eid": "main", "win": 1e-9999999}',
            '{"eid": "main", "win": 1e-99999999999999999999}',
            '{"eid": "main", "win": 1e9999999}',
            '{"eid": "main", "win": 1e99999999999999999999}',
            '{"eid": "main", "win": ' + int_5000 + "}",
        ]
        bad_eid_bodies = [
            '{"eid": 1e-400, "win": "w"}',
            '{"eid": -1e-400, "win": "w"}',
            '{"eid": 1e-9999999, "win": "w"}',
            '{"eid": 1e-99999999999999999999, "win": "w"}',
            '{"eid": 1e9999999, "win": "w"}',
            '{"eid": 1e99999999999999999999, "win": "w"}',
            '{"eid": ' + int_5000 + ', "win": "w"}',
        ]
        for body in bad_win_bodies:
            for path in ("/win_exists", "/win_data", "/close", "/update", "/events"):
                resp = self.fetch(
                    path,
                    method="POST",
                    body=body,
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(resp.code, 400, f"{path} body={body[:60]}")
        for body in bad_eid_bodies:
            for path in (
                "/win_exists",
                "/win_data",
                "/close",
                "/update",
                "/env_state",
                "/delete_env",
            ):
                resp = self.fetch(
                    path,
                    method="POST",
                    body=body,
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(resp.code, 400, f"{path} body={body[:60]}")
        self.assertIn("0", self.panes("main"))
        self.assertIn("0", self.get_envs())

    def test_integral_float_win_matches_int_key_type_and_numeric_eid_5(self):
        """Integral float win resolves to int key (not float); numeric eid 5 is consistent."""
        self._app.state["main"]["jsons"][100] = {
            "id": 100,
            "type": "text",
            "content": "int-pane",
        }
        self.assertEqual(
            self.post_json("/win_exists", {"eid": "main", "win": 100.0}).body.decode(),
            "true",
        )
        self.assertEqual(
            self.post_json("/close", {"eid": "main", "win": 100.0}).code,
            200,
        )
        self.assertNotIn(100, self.panes("main"))

        self.create_text_window(eid="5", content="env-five", win="w1")
        self.assertEqual(
            self.post_json("/win_exists", {"eid": 5, "win": "w1"}).body.decode(),
            "true",
        )
        self.assertEqual(
            json.loads(
                self.post_json("/win_data", {"eid": 5, "win": "w1"}).body.decode()
            )["content"],
            "env-five",
        )
        self.assertEqual(
            self.post_json("/close", {"eid": 5, "win": "w1"}).code,
            200,
        )
        self.assertEqual(self.panes("5"), {})

        # New writes/creates normalize numeric keys to canonical strings so
        # 77.0 / 77 / "77" never create colliding keys on save/reload.
        resp_wd_int = self.post_json(
            "/win_data",
            {
                "eid": "main",
                "win": 77.0,
                "data": json.dumps({"id": 77, "type": "text", "content": "f-int"}),
            },
        )
        self.assertEqual(resp_wd_int.code, 200)
        self.assertIn("77", self.panes("main"))
        self.assertNotIn(77, self.panes("main"))
        self.assertEqual(
            self.post_json("/win_exists", {"eid": "main", "win": 77.0}).body.decode(),
            "true",
        )
        resp_wd_str = self.post_json(
            "/win_data",
            {
                "eid": "main",
                "win": "77",
                "data": json.dumps({"id": "77", "type": "text", "content": "str-77"}),
            },
        )
        self.assertEqual(resp_wd_str.code, 200)
        self.assertIn("77", self.panes("main"))
        self.assertNotIn(77, self.panes("main"))
        self.assertEqual(self.panes("main")["77"]["content"], "str-77")
        resp_wd_frac = self.post_json(
            "/win_data",
            {
                "eid": "main",
                "win": 77.5,
                "data": json.dumps({"id": "77.5", "type": "text", "content": "f-frac"}),
            },
        )
        self.assertEqual(resp_wd_frac.code, 200)
        self.assertIn("77.5", self.panes("main"))
        self.assertEqual(
            self.post_json("/win_exists", {"eid": "main", "win": 77.5}).body.decode(),
            "true",
        )
        resp_up_int = self.post_json(
            "/update",
            {
                "eid": "main",
                "win": 88.0,
                "append": True,
                "data": [{"type": "text", "content": "created"}],
            },
        )
        self.assertEqual(resp_up_int.code, 200)
        self.assertIn("88", self.panes("main"))
        self.assertNotIn("88.0", self.panes("main"))
        self.assertEqual(
            self.post_json("/win_exists", {"eid": "main", "win": 88.0}).body.decode(),
            "true",
        )

    def test_win_data_canonical_keys_save_reload_and_numeric_id_update(self):
        """/win_data 77.0 then '77' shares one key across save/reload; numeric id updates return 200."""
        eid = "canonical_roundtrip"
        resp_float = self.post_json(
            "/win_data",
            {
                "eid": eid,
                "win": 77.0,
                "data": json.dumps(
                    {"id": 77.0, "type": "text", "content": "from-float"}
                ),
            },
        )
        self.assertEqual(resp_float.code, 200)
        self.assertEqual(list(self.panes(eid).keys()), ["77"])
        self.assertEqual(self.panes(eid)["77"]["content"], "from-float")

        # Appending to a pane whose stored id is float 77.0 returns 200 with "77".
        resp_upd = self.post_json(
            "/update",
            {
                "eid": eid,
                "win": 77.0,
                "append": True,
                "data": [{"type": "text", "content": " +tail"}],
            },
        )
        self.assertEqual(resp_upd.code, 200)
        self.assertEqual(resp_upd.body.decode(), "77")

        # Writing to "77" updates the same canonical key instead of colliding.
        resp_str = self.post_json(
            "/win_data",
            {
                "eid": eid,
                "win": "77",
                "data": json.dumps({"id": "77", "type": "text", "content": "from-str"}),
            },
        )
        self.assertEqual(resp_str.code, 200)
        self.assertEqual(list(self.panes(eid).keys()), ["77"])

        # New int key 88 also uses canonical string key "88".
        resp_new_int = self.post_json(
            "/win_data",
            {
                "eid": eid,
                "win": 88,
                "data": json.dumps({"id": 88, "type": "text", "content": "from-int"}),
            },
        )
        self.assertEqual(resp_new_int.code, 200)
        self.assertIn("88", self.panes(eid))
        self.assertNotIn(88, self.panes(eid))

        # Save to disk and verify raw JSON has zero duplicate keys and survives reload.
        self._app.storage.save_env(eid, self._app.state[eid])
        env_file = os.path.join(self.env_path, f"{eid}.json")
        with open(env_file, "r", encoding="utf-8") as fn:
            raw_json = fn.read()

        def _check_unique_keys(pairs):
            keys = [k for k, _ in pairs]
            self.assertEqual(len(keys), len(set(keys)), f"duplicate keys: {keys}")
            return dict(pairs)

        json.loads(raw_json, object_pairs_hook=_check_unique_keys)
        reloaded = self._app.storage.load_env(eid)
        self.assertEqual(set(reloaded["jsons"].keys()), {"77", "88"})
        self.assertEqual(reloaded["jsons"]["77"]["content"], "from-str")
        self.assertEqual(reloaded["jsons"]["88"]["content"], "from-int")

        # Pre-existing integer key with numeric id still resolves via int (keeping 99)
        # on /update(win=99) and migrates 99 -> "99" when updated via string win "99".
        self._app.state[eid]["jsons"][99] = {
            "id": 99,
            "type": "text",
            "content": "legacy",
            "version": 1,
        }
        resp_legacy = self.post_json(
            "/update",
            {
                "eid": eid,
                "win": 99,
                "append": True,
                "data": [{"type": "text", "content": " +ok"}],
            },
        )
        self.assertEqual(resp_legacy.code, 200)
        self.assertEqual(resp_legacy.body.decode(), "99")
        self.assertIn(99, self.panes(eid))
        self.assertIn("+ok", self.panes(eid)[99]["content"])

        resp_legacy_str = self.post_json(
            "/win_data",
            {
                "eid": eid,
                "win": "99",
                "data": json.dumps(
                    {"id": "99", "type": "text", "content": "updated-via-str"}
                ),
            },
        )
        self.assertEqual(resp_legacy_str.code, 200)
        self.assertIn("99", self.panes(eid))
        self.assertNotIn(99, self.panes(eid))
        self.assertEqual(self.panes(eid)["99"]["content"], "updated-via-str")
        self.assertEqual(
            self.post_json("/win_exists", {"eid": eid, "win": "99"}).body.decode(),
            "true",
        )

        # Embeddings branch with numeric p["id"] also returns 200 with canonical str id.
        self._app.state[eid]["jsons"]["55"] = {
            "id": 55,
            "type": "embeddings",
            "content": {"data": [], "has_previous": False},
            "version": 1,
        }
        resp_emb = self.post_json(
            "/update",
            {
                "eid": eid,
                "win": 55,
                "data": {"update_type": "noop_unknown"},
            },
        )
        self.assertEqual(resp_emb.code, 200)
        self.assertEqual(resp_emb.body.decode(), "55")

        # POST /events canonicalizes float win 77.0 -> "77" and -0.0 -> "0".
        events_eid = "events_canonical"
        resp_ev_float = self.post_json(
            "/events",
            {
                "eid": events_eid,
                "win": 77.0,
                "data": [{"type": "text", "content": "ev-float"}],
            },
        )
        self.assertEqual(resp_ev_float.code, 200)
        self.assertEqual(resp_ev_float.body.decode(), "77")
        self.assertIn("77", self.panes(events_eid))
        self.assertNotIn("77.0", self.panes(events_eid))
        self.assertEqual(
            self.post_json(
                "/win_exists", {"eid": events_eid, "win": 77.0}
            ).body.decode(),
            "true",
        )

        resp_ev_negzero = self.post_json(
            "/events",
            {
                "eid": events_eid,
                "win": -0.0,
                "data": [{"type": "text", "content": "ev-zero"}],
            },
        )
        self.assertEqual(resp_ev_negzero.code, 200)
        self.assertEqual(resp_ev_negzero.body.decode(), "0")
        self.assertIn("0", self.panes(events_eid))
        self.assertNotIn("-0.0", self.panes(events_eid))

    def test_events_precision_guard_leaves_neighbor_envs_unchanged(self):
        """/events rejects imprecise or invalid eid/win without mutating any env."""
        env_lo = "9007199254740992"
        env_hi = "9007199254740993"
        self.create_text_window(eid=env_lo, content="keep-lo", win="w1")
        self.create_text_window(eid=env_hi, content="keep-hi", win="w1")
        before_envs = set(self.get_envs())
        before_lo = json.dumps(self.panes(env_lo), sort_keys=True)
        before_hi = json.dumps(self.panes(env_hi), sort_keys=True)

        for body in (
            '{"eid": 9007199254740993.0, "win": "w2", "data": [{"type": "text", "content": "bad"}]}',
            '{"eid": "9007199254740992", "win": 9007199254740993.0, "data": [{"type": "text", "content": "bad"}]}',
            '{"eid": 123.000000000000001, "win": "w2", "data": [{"type": "text", "content": "bad"}]}',
            '{"eid": 1e309, "win": "w2", "data": [{"type": "text", "content": "bad"}]}',
            '{"eid": "9007199254740992", "win": NaN, "data": [{"type": "text", "content": "bad"}]}',
            '{"eid": "9007199254740992", "win": Infinity, "data": [{"type": "text", "content": "bad"}]}',
            '{"eid": "9007199254740992", "win": -Infinity, "data": [{"type": "text", "content": "bad"}]}',
            '{"eid": "9007199254740992", "win": true, "data": [{"type": "text", "content": "bad"}]}',
            '{"eid": "9007199254740992", "win": "   ", "data": [{"type": "text", "content": "bad"}]}',
        ):
            resp = self.fetch(
                "/events",
                method="POST",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(resp.code, 400, body)

        self.assertEqual(set(self.get_envs()), before_envs)
        self.assertEqual(json.dumps(self.panes(env_lo), sort_keys=True), before_lo)
        self.assertEqual(json.dumps(self.panes(env_hi), sort_keys=True), before_hi)


class TestUpdatePayloadConstants(VisdomHTTPTestCase):
    """/update accepts non-finite payload constants (like visdom 0.2.4) but not ID constants."""

    def test_update_accepts_non_finite_payload_constants_and_broadcasts_null(self):
        """Bare Infinity/-Infinity/NaN and overflowing opts work and broadcast valid JSON."""
        subscriber = FakeSocket(sid="update-const-sub")
        self._app.subs[subscriber.sid] = subscriber
        self._app.state["main"]["jsons"]["42.5"] = {
            "id": "42.5",
            "type": "plot",
            "content": {
                "data": [{"x": [0], "y": [1.0], "type": "scatter"}],
                "layout": {},
            },
        }
        for body in (
            '{"eid": "main", "win": "42.5", "append": true, "data": [{"x": [1], "y": [Infinity], "type": "scatter"}]}',
            '{"eid": "main", "win": 42.5, "append": true, "data": [{"x": [2], "y": [-Infinity], "type": "scatter"}]}',
            '{"eid": "main", "win": 42.5, "append": true, "data": [{"x": [3], "y": [NaN], "type": "scatter"}]}',
            '{"eid": "main", "win": 42.5, "opts": {"huge": 1e309}}',
            '{"eid": "main", "win": 42.5, "opts": {"huge": 1e99999999999999999999}}',
            '{"eid": "main", "win": "42.5", "opts": {"huge": 1e309}}',
        ):
            subscriber.messages.clear()
            resp = self.fetch(
                "/update",
                method="POST",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(resp.code, 200, body)
        self.assertEqual(
            len(self.panes("main")["42.5"]["content"]["data"][0]["x"]),
            4,
        )
        # Verify broadcast payloads are strict RFC 8259 JSON (inf/nan -> null)
        subscriber.messages.clear()
        resp_inf = self.fetch(
            "/update",
            method="POST",
            body='{"eid": "main", "win": "42.5", "append": true, "data": [{"x": [4], "y": [Infinity], "type": "scatter"}]}',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp_inf.code, 200)
        self.assertTrue(subscriber.messages)

        def _forbid_const(c):
            raise ValueError(f"non-standard JSON constant on wire: {c}")

        raw_updates = [
            json.loads(m, parse_constant=_forbid_const) if isinstance(m, str) else m
            for m in subscriber.messages
        ]
        matching = [
            m for m in raw_updates if isinstance(m, dict) and m.get("id") == "42.5"
        ]
        self.assertTrue(matching, raw_updates)
        self.assertEqual(
            matching[-1]["content"]["data"][0]["y"], [1.0, None, None, None, None]
        )
        self.assertIsNone(matching[-1]["huge"])
        # Create-on-append with bare Infinity also works and broadcasts strict JSON
        subscriber.messages.clear()
        resp_create = self.fetch(
            "/update",
            method="POST",
            body='{"eid": "main", "win": "created_inf", "append": true, "data": [{"x": [0], "y": [Infinity], "type": "scatter"}]}',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp_create.code, 200)
        self.assertIn("created_inf", self.panes("main"))
        self.assertTrue(subscriber.messages)
        raw_creates = [
            json.loads(m, parse_constant=_forbid_const) if isinstance(m, str) else m
            for m in subscriber.messages
        ]
        created = [
            m
            for m in raw_creates
            if isinstance(m, dict) and m.get("id") == "created_inf"
        ]
        self.assertTrue(created, raw_creates)
        self.assertEqual(created[-1]["content"]["data"][0]["y"], [None])
        # IDs must still reject non-finite constants with 400
        for bad_id in (
            '{"eid": "main", "win": NaN}',
            '{"eid": "main", "win": Infinity}',
            '{"eid": "main", "win": -Infinity}',
            '{"eid": NaN, "win": "42.5"}',
            '{"eid": Infinity, "win": "42.5"}',
            '{"eid": -Infinity, "win": "42.5"}',
        ):
            resp = self.fetch(
                "/update",
                method="POST",
                body=bad_id,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(resp.code, 400, bad_id)

    def test_env_endpoints_ignore_non_id_win_field_precision(self):
        """/env_state and /delete_env only precision-check 'eid', not unused 'win'."""
        resp_state = self.fetch(
            "/env_state",
            method="POST",
            body='{"eid": "main", "win": 9007199254740993.0, "extra": NaN}',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp_state.code, 200)
        self.create_text_window(eid="del_target", content="temp", win="w1")
        resp_del = self.fetch(
            "/delete_env",
            method="POST",
            body='{"eid": "del_target", "win": 9007199254740993.0, "extra": NaN}',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp_del.code, 200)
        self.assertNotIn("del_target", self.get_envs())


class TestMalformedEnvFile(VisdomHTTPTestCase):
    """An env file that is not shaped like an env is reported, not served."""

    payload = {"jsons": [], "reload": {}}

    def setUp(self):
        super().setUp()
        self.path = os.path.join(self.env_path, "broken.json")
        with open(self.path, "w") as fn:
            json.dump(self.payload, fn)
        self._app.state["broken"] = LazyEnvData(self._app.storage, "broken")
        self.subscriber = FakeSocket(sid="valid-session-id")
        self._app.subs[self.subscriber.sid] = self.subscriber

    def assert_reported(self, resp, message):
        self.assertEqual(resp.code, 200)
        notes = [m for m in self.subscriber.sent if m.get("command") == "notification"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["data"]["type"], "error")
        self.assertEqual(notes[0]["data"]["message"], message)
        with open(self.path) as fn:
            self.assertEqual(json.load(fn), self.payload)

    def test_opening_it_reports_an_invalid_env(self):
        resp = self.post_json("/env/broken", {"sid": "valid-session-id"})
        self.assert_reported(
            resp, "Could not load environment: invalid environment JSON format"
        )

    def test_comparing_it_reports_an_invalid_env(self):
        resp = self.post_json(
            "/compare/main+broken", {"sid": "valid-session-id", "show_all": False}
        )
        self.assert_reported(
            resp, "Could not compare environments: invalid environment JSON format"
        )


class TestArchivedHistoryNumericWinCompat(VisdomHTTPTestCase):
    """Numeric and legacy win IDs stay consistent with scalar archive history."""

    def test_archived_plot_numeric_win_routes_and_legacy_migration(self):
        eid = "archive_num_win"
        # Create archived plot with float win 77.0 -> canonical "77"
        resp_create = self.post_json(
            "/events",
            {
                "eid": eid,
                "win": 77.0,
                "opts": {"archive_history": True, "max_points": 2},
                "layout": {},
                "data": [{"type": "scatter", "x": [1, 2], "y": [10, 20], "name": "s"}],
            },
        )
        self.assertEqual(resp_create.code, 200)
        self.assertEqual(resp_create.body.decode(), "77")
        self.assertEqual(list(self.panes(eid).keys()), ["77"])
        orig_history_id = self.panes(eid)["77"]["history_id"]

        # Append via int 77 (without archive_history opt) and float 77.0 (with opt)
        resp_upd_int = self.post_json(
            "/update",
            {
                "eid": eid,
                "win": 77,
                "append": True,
                "data": [{"type": "scatter", "x": [3], "y": [30], "name": "s"}],
            },
        )
        self.assertEqual(resp_upd_int.code, 200)
        resp_upd_float = self.post_json(
            "/update",
            {
                "eid": eid,
                "win": 77.0,
                "append": True,
                "opts": {"archive_history": True},
                "data": [{"type": "scatter", "x": [4], "y": [40], "name": "s"}],
            },
        )
        self.assertEqual(resp_upd_float.code, 200)
        self.assertEqual(list(self.panes(eid).keys()), ["77"])
        self.assertEqual(self.panes(eid)["77"]["history_id"], orig_history_id)

        # Non-append update with float win 77.0 enforces append-only (not false error)
        resp_non_append = self.post_json(
            "/update",
            {
                "eid": eid,
                "win": 77.0,
                "append": False,
                "opts": {"archive_history": True},
                "data": [{"type": "scatter", "x": [5], "y": [50], "name": "s"}],
            },
        )
        self.assertEqual(resp_non_append.code, 400)
        self.assertIn("append-only", resp_non_append.reason)

        # History read accepts numeric win 77 and 77.0 and returns all 4 points
        for win in (77, 77.0):
            resp_hist = self.post_json(
                "/win_data",
                {"eid": eid, "win": win, "history": {"offset": 0, "limit": 10}},
            )
            self.assertEqual(resp_hist.code, 200, f"win={win!r}")
            page = json.loads(resp_hist.body.decode())
            self.assertEqual(
                page["points"],
                [
                    {"trace": "s", "x": 1, "y": 10},
                    {"trace": "s", "x": 2, "y": 20},
                    {"trace": "s", "x": 3, "y": 30},
                    {"trace": "s", "x": 4, "y": 40},
                ],
            )
            self.assertFalse(page["has_more"])

        # Create-on-append with opts_create and float win 42.0 stays canonical "42"
        for step, yval in ((1, 100), (2, 200)):
            resp_co = self.post_json(
                "/update",
                {
                    "eid": eid,
                    "win": 42.0,
                    "append": True,
                    "opts_create": {"archive_history": True, "max_points": 2},
                    "data": [
                        {"type": "scatter", "x": [step], "y": [yval], "name": "c"}
                    ],
                },
            )
            self.assertEqual(resp_co.code, 200)
            self.assertEqual(resp_co.body.decode(), "42")
        self.assertIn("42", self.panes(eid))
        self.assertNotIn("42.0", self.panes(eid))
        hist_42 = json.loads(
            self.post_json(
                "/win_data",
                {"eid": eid, "win": 42.0, "history": {"offset": 0, "limit": 10}},
            ).body.decode()
        )
        self.assertEqual(
            hist_42["points"],
            [
                {"trace": "c", "x": 1, "y": 100},
                {"trace": "c", "x": 2, "y": 200},
            ],
        )

        # POST /events with archive_history=True against legacy key 66.0 migrates cleanly
        self._app.state[eid]["jsons"][66.0] = {
            "id": 66.0,
            "type": "text",
            "content": "legacy",
            "i": 9,
            "comment": "keep-66",
        }
        resp_mig = self.post_json(
            "/events",
            {
                "eid": eid,
                "win": 66.0,
                "opts": {"archive_history": True, "max_points": 2},
                "layout": {},
                "data": [{"type": "scatter", "x": [1], "y": [7], "name": "m"}],
            },
        )
        self.assertEqual(resp_mig.code, 200)
        self.assertEqual(resp_mig.body.decode(), "66")
        self.assertIn("66", self.panes(eid))
        self.assertNotIn(66.0, self.panes(eid))
        self.assertEqual(self.panes(eid)["66"]["i"], 9)
        self.assertEqual(self.panes(eid)["66"]["comment"], "keep-66")

        # Save produces unique JSON keys
        self._app.storage.save_env(eid, self._app.state[eid])
        with open(
            os.path.join(self.env_path, f"{eid}.json"), "r", encoding="utf-8"
        ) as fn:
            raw_json = fn.read()

        def _check_unique(pairs):
            keys = [k for k, _ in pairs]
            self.assertEqual(len(keys), len(set(keys)), f"duplicate keys: {keys}")
            return dict(pairs)

        json.loads(raw_json, object_pairs_hook=_check_unique)

    def test_close_numeric_win_waits_for_canonical_archive_lock(self):
        import asyncio
        import types
        from visdom.server.handlers.web_handlers import CloseHandler

        eid = "archive_close_lock"
        resp_create = self.post_json(
            "/events",
            {
                "eid": eid,
                "win": "77",
                "opts": {"archive_history": True, "max_points": 2},
                "layout": {},
                "data": [{"type": "scatter", "x": [1], "y": [10], "name": "s"}],
            },
        )
        self.assertEqual(resp_create.code, 200)

        async def _run():
            lock = asyncio.Lock()
            await lock.acquire()
            self._app.server_state.history_locks[(eid, "77")] = lock
            handler = types.SimpleNamespace(
                state=self._app.state,
                storage=self._app.storage,
                subs=self._app.subs,
                sources=self._app.sources,
                env_path=self._app.env_path,
                history_locks=self._app.server_state.history_locks,
                dirty_envs={},
                mark_dirty=lambda _e: None,
            )
            close_task = asyncio.create_task(
                CloseHandler.wrap_func(handler, {"eid": eid, "win": 77.0})
            )
            await asyncio.sleep(0.05)
            # Close must still be blocked on the canonical ("77") lock
            self.assertFalse(close_task.done())
            self.assertIn("77", self._app.state[eid]["jsons"])
            lock.release()
            await close_task
            self.assertNotIn("77", self._app.state[eid]["jsons"])

        asyncio.run(_run())

    def test_post_legacy_int_migration_serializes_with_close_and_skips_missing_target(
        self,
    ):
        """Migrating a legacy int key serializes on the legacy lock and never KeyErrors."""
        import asyncio
        import types
        from visdom.server.handlers.web_handlers import PostHandler

        eid = "archive_legacy_int_race"
        self._app.state[eid] = {
            "jsons": {
                19: {
                    "id": 19,
                    "type": "plot",
                    "archive_history": True,
                    "history_id": "h19",
                    "i": 3,
                    "content": {"data": [], "layout": {}},
                }
            },
            "reload": {},
        }

        async def _run():
            handler = types.SimpleNamespace(
                state=self._app.state,
                storage=self._app.storage,
                subs=self._app.subs,
                sources=self._app.sources,
                env_path=self._app.env_path,
                history_locks=self._app.server_state.history_locks,
                deleting_envs={},
                env_delete_watches={},
                storage_executor=None,
                dirty_envs={},
                mark_dirty=lambda _e: None,
                write_text=lambda _t: None,
            )
            # 1) Legacy lock (eid, 19) blocks POST /events migration of 19 -> "19"
            lock = asyncio.Lock()
            await lock.acquire()
            self._app.server_state.history_locks[(eid, 19)] = lock
            post_task = asyncio.create_task(
                PostHandler.dispatch(
                    handler,
                    {
                        "eid": eid,
                        "win": "19",
                        "data": [{"type": "text", "content": "replaced"}],
                    },
                    eid,
                    target_key=19,
                )
            )
            await asyncio.sleep(0.05)
            self.assertFalse(post_task.done())
            # 2) Simulate CloseHandler removing 19 before PostHandler resumes
            self._app.state[eid]["jsons"].pop(19)
            lock.release()
            await post_task
            self.assertIn("19", self._app.state[eid]["jsons"])
            self.assertNotIn(19, self._app.state[eid]["jsons"])

        asyncio.run(_run())

    def test_win_data_normalized_pane_without_index_replaced_by_events(self):
        """Replacing an already-normalized /win_data pane missing 'i' succeeds."""
        eid = "normalized_no_index"
        self.create_text_window(eid=eid, content="first", win="other")
        self.assertEqual(self.panes(eid)["other"]["i"], 0)

        resp_wd = self.post_json(
            "/win_data",
            {
                "eid": eid,
                "win": 77.0,
                "data": json.dumps({"id": "77", "type": "text", "content": "imported"}),
            },
        )
        self.assertEqual(resp_wd.code, 200)
        self.assertNotIn("i", self.panes(eid)["77"])

        for req_win, content in ((77.0, "replaced-float"), ("77", "replaced-str")):
            resp_ev = self.post_json(
                "/events",
                {
                    "eid": eid,
                    "win": req_win,
                    "data": [{"type": "text", "content": content}],
                },
            )
            self.assertEqual(resp_ev.code, 200)
            self.assertEqual(resp_ev.body.decode(), "77")
            pane = self.panes(eid)["77"]
            self.assertEqual(pane["content"], content)
            self.assertEqual(pane["i"], 1)
            self.assertEqual(
                self.post_json(
                    "/win_exists", {"eid": eid, "win": req_win}
                ).body.decode(),
                "true",
            )

        # Replacing an existing pane with i=0 preserves i=0.
        resp_zero = self.post_json(
            "/events",
            {"eid": eid, "win": "other", "data": [{"type": "text", "content": "new"}]},
        )
        self.assertEqual(resp_zero.code, 200)
        self.assertEqual(self.panes(eid)["other"]["i"], 0)

    def test_win_data_whole_env_import_rejects_whitespace_keys(self):
        """Whole-env import rejects whitespace-only keys before mutating state."""
        eid = "whole_env_ws_keys"
        for bad_key in ("   ", "\t\n", "\u00a0"):
            resp_bad = self.post_json(
                "/win_data",
                {
                    "eid": eid,
                    "win": None,
                    "data": json.dumps(
                        {
                            "ok": {"id": "ok", "type": "text", "content": "keep"},
                            bad_key: {"id": bad_key, "type": "text", "content": "bad"},
                        }
                    ),
                },
            )
            self.assertEqual(resp_bad.code, 400, repr(bad_key))
            self.assertNotIn(eid, self.get_envs())

        # Valid empty string and regular keys succeed and round-trip cleanly.
        resp_ok = self.post_json(
            "/win_data",
            {
                "eid": eid,
                "win": None,
                "data": json.dumps(
                    {
                        "": {"id": "", "type": "text", "content": "blank-id"},
                        "ok": {"id": "ok", "type": "text", "content": "valid"},
                    }
                ),
            },
        )
        self.assertEqual(resp_ok.code, 200)

        # Rejecting whitespace keys on an existing populated env leaves it intact.
        before = json.dumps(self.panes(eid), sort_keys=True)
        resp_existing_bad = self.post_json(
            "/win_data",
            {
                "eid": eid,
                "win": None,
                "data": json.dumps(
                    {
                        "ok": {"id": "ok", "type": "text", "content": "overwrite"},
                        "\u00a0": {"id": "\u00a0", "type": "text", "content": "bad"},
                    }
                ),
            },
        )
        self.assertEqual(resp_existing_bad.code, 400)
        self.assertEqual(json.dumps(self.panes(eid), sort_keys=True), before)

        for key in ("", "ok"):
            self.assertEqual(
                self.post_json("/win_exists", {"eid": eid, "win": key}).body.decode(),
                "true",
            )
            self.assertEqual(
                self.post_json("/close", {"eid": eid, "win": key}).code, 200
            )
            self.assertEqual(
                self.post_json("/win_exists", {"eid": eid, "win": key}).body.decode(),
                "false",
            )

    def test_win_data_and_update_migrate_legacy_numeric_keys_for_string_win(self):
        """String win writes migrate legacy int/float keys to canonical string keys."""
        eid = "migrate_str_win"
        self._app.state[eid] = {
            "jsons": {
                19: {"id": 19, "type": "text", "content": "old-19", "i": 0},
                20: {"id": 20, "type": "text", "content": "old-20", "i": 1},
                21: {
                    "id": 21,
                    "type": "plot",
                    "content": {"data": [{"type": "bar", "x": [1], "y": [2]}]},
                    "i": 2,
                },
                19.5: {"id": 19.5, "type": "text", "content": "old-19.5", "i": 3},
            },
            "reload": {},
        }
        # Rejected /update(append=True) leaves legacy int key untouched.
        resp_bad_upd = self.post_json(
            "/update",
            {
                "eid": eid,
                "win": "21",
                "append": True,
                "data": [{"type": "scatter", "x": [1], "y": [2]}],
            },
        )
        self.assertEqual(resp_bad_upd.code, 400)
        self.assertIn(21, self.panes(eid))
        self.assertNotIn("21", self.panes(eid))

        resp_wd = self.post_json(
            "/win_data",
            {
                "eid": eid,
                "win": "19",
                "data": json.dumps({"id": "19", "type": "text", "content": "new-19"}),
            },
        )
        self.assertEqual(resp_wd.code, 200)
        self.assertIn("19", self.panes(eid))
        self.assertNotIn(19, self.panes(eid))
        self.assertEqual(self.panes(eid)["19"]["content"], "new-19")

        resp_upd = self.post_json(
            "/update",
            {
                "eid": eid,
                "win": "20",
                "append": True,
                "data": [{"type": "text", "content": " +tail"}],
            },
        )
        self.assertEqual(resp_upd.code, 200)
        self.assertEqual(resp_upd.body.decode(), "20")
        self.assertIn("20", self.panes(eid))
        self.assertNotIn(20, self.panes(eid))
        self.assertEqual(self.panes(eid)["20"]["id"], "20")
        self.assertIn("+tail", self.panes(eid)["20"]["content"])

        resp_ev = self.post_json(
            "/events",
            {
                "eid": eid,
                "win": "19.5",
                "data": [{"type": "text", "content": "new-19.5"}],
            },
        )
        self.assertEqual(resp_ev.code, 200)
        self.assertIn("19.5", self.panes(eid))
        self.assertNotIn(19.5, self.panes(eid))
        self.assertEqual(self.panes(eid)["19.5"]["content"], "new-19.5")

        # Archived legacy int key updated via string win migrates, keeps history_id,
        # and appends new points to the existing disk history (with or without opts_create).
        for win_int, win_str, extra_opts in (
            (30, "30", {}),
            (31, "31", {"opts_create": {"archive_history": True, "max_points": 2}}),
        ):
            resp_arch_create = self.post_json(
                "/events",
                {
                    "eid": eid,
                    "win": win_str,
                    "opts": {"archive_history": True, "max_points": 2},
                    "data": [{"type": "scatter", "x": [1], "y": [10], "name": "s"}],
                },
            )
            self.assertEqual(resp_arch_create.code, 200)
            arch_pane = self._app.state[eid]["jsons"].pop(win_str)
            orig_history_id = arch_pane["history_id"]
            arch_pane["id"] = win_int
            self._app.state[eid]["jsons"][win_int] = arch_pane
            resp_arch_upd = self.post_json(
                "/update",
                {
                    "eid": eid,
                    "win": win_str,
                    "append": True,
                    "data": [{"type": "scatter", "x": [2], "y": [20], "name": "s"}],
                    **extra_opts,
                },
            )
            self.assertEqual(resp_arch_upd.code, 200)
            self.assertEqual(resp_arch_upd.body.decode(), win_str)
            self.assertIn(win_str, self.panes(eid))
            self.assertNotIn(win_int, self.panes(eid))
            self.assertEqual(self.panes(eid)[win_str]["id"], win_str)
            self.assertEqual(self.panes(eid)[win_str]["history_id"], orig_history_id)
            resp_hist = self.post_json(
                "/win_data",
                {"eid": eid, "win": win_str, "history": {"offset": 0, "limit": 10}},
            )
            self.assertEqual(resp_hist.code, 200)
            self.assertEqual(
                json.loads(resp_hist.body)["points"],
                [{"trace": "s", "x": 1, "y": 10}, {"trace": "s", "x": 2, "y": 20}],
            )

        # Non-archived legacy int key with opts_create updates existing pane instead
        # of treating it as missing and creating a duplicate archived pane.
        self._app.state[eid]["jsons"][32] = {
            "id": 32,
            "type": "text",
            "content": "plain-32",
            "i": 9,
        }
        resp_non_arch_opts_create = self.post_json(
            "/update",
            {
                "eid": eid,
                "win": "32",
                "append": True,
                "opts_create": {"archive_history": True, "max_points": 2},
                "data": [{"type": "text", "content": " +tail"}],
            },
        )
        self.assertEqual(resp_non_arch_opts_create.code, 200)
        self.assertEqual(resp_non_arch_opts_create.body.decode(), "32")
        self.assertIn("32", self.panes(eid))
        self.assertNotIn(32, self.panes(eid))
        self.assertEqual(self.panes(eid)["32"]["id"], "32")
        self.assertEqual(self.panes(eid)["32"]["type"], "text")
        self.assertNotIn("archive_history", self.panes(eid)["32"])
        self.assertIn("+tail", self.panes(eid)["32"]["content"])

        for key in ("19", "20", "19.5", "30", "31", "32"):
            self.assertEqual(
                self.post_json("/win_exists", {"eid": eid, "win": key}).body.decode(),
                "true",
            )
            self.assertEqual(
                self.post_json("/win_data", {"eid": eid, "win": key}).code, 200
            )
            self.assertEqual(
                self.post_json("/close", {"eid": eid, "win": key}).code, 200
            )
            self.assertEqual(
                self.post_json("/win_exists", {"eid": eid, "win": key}).body.decode(),
                "false",
            )

    def test_settled_env_restarts_in_canonical_lock_order_without_deadlock(self):
        """settled_env(eid, None) releases higher-order locks if a lower-order key appears."""
        import asyncio
        import types
        from visdom.server import scalar_history
        from visdom.server.handlers.web_handlers import PostHandler

        eid = "lock_order_env"
        self._app.state[eid] = {"jsons": {}, "reload": {}}

        async def _run():
            locks = self._app.server_state.history_locks
            lock_str = asyncio.Lock()
            await lock_str.acquire()
            locks[(eid, "19")] = lock_str
            handler = types.SimpleNamespace(
                state=self._app.state,
                storage=self._app.storage,
                subs=self._app.subs,
                sources=self._app.sources,
                env_path=self._app.env_path,
                history_locks=locks,
                deleting_envs={},
                env_delete_watches={},
                storage_executor=None,
                dirty_envs={},
                mark_dirty=lambda _e: None,
                write_text=lambda _t: None,
            )
            settled_task = asyncio.create_task(
                scalar_history.settled_env(handler, eid, None)
            )
            await asyncio.sleep(0.03)
            # Lower-order key (eid, 19) appears before (eid, "19") is released.
            self._app.state[eid]["jsons"][19] = {
                "id": 19,
                "type": "plot",
                "archive_history": True,
                "history_id": "h19",
                "content": {"data": [], "layout": {}},
            }
            post_task = asyncio.create_task(
                PostHandler.dispatch(
                    handler,
                    {
                        "eid": eid,
                        "win": "19",
                        "data": [{"type": "text", "content": "replaced"}],
                    },
                    eid,
                    target_key=19,
                )
            )
            await asyncio.sleep(0.03)
            lock_str.release()
            await asyncio.wait_for(asyncio.gather(settled_task, post_task), timeout=2.0)
            self.assertIn("19", self._app.state[eid]["jsons"])
            self.assertNotIn(19, self._app.state[eid]["jsons"])

        asyncio.run(_run())

    def test_post_append_conflict_when_canonical_key_inserted_during_write(self):
        """Migrating legacy 19.5 returns 409 instead of overwriting concurrent '19.5'."""
        import asyncio
        import types
        from unittest.mock import patch
        from tornado.web import HTTPError
        from visdom.server import scalar_history

        eid = "archive_float_conflict"
        self._app.state[eid] = {
            "jsons": {
                19.5: {
                    "id": 19.5,
                    "type": "plot",
                    "archive_history": True,
                    "history_id": "h195",
                    "i": 1,
                    "content": {"data": [], "layout": {}},
                }
            },
            "reload": {},
        }

        async def _fake_run(handler, fn, *args, **kwargs):
            # Simulate concurrent /win_data inserting string "19.5" during disk await.
            handler.state[eid]["jsons"]["19.5"] = {
                "id": "19.5",
                "type": "text",
                "content": "concurrent",
            }
            return None

        async def _run():
            handler = types.SimpleNamespace(
                state=self._app.state,
                storage=self._app.storage,
                subs=self._app.subs,
                sources=self._app.sources,
                env_path=self._app.env_path,
                history_locks=self._app.server_state.history_locks,
                deleting_envs={},
                env_delete_watches={},
                dirty_envs={},
                mark_dirty=lambda _e: None,
                write_text=lambda _t: None,
            )
            with patch.object(scalar_history, "run_on_storage_executor", _fake_run):
                with self.assertRaises(HTTPError) as ctx:
                    await scalar_history.write_if_archived(
                        handler,
                        {
                            "eid": eid,
                            "win": "19.5",
                            "opts": {"archive_history": True, "max_points": 2},
                            "layout": {},
                            "data": [
                                {"type": "scatter", "x": [1], "y": [2], "name": "s"}
                            ],
                        },
                        eid,
                        target_key=19.5,
                    )
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertIn(19.5, self._app.state[eid]["jsons"])
            self.assertEqual(
                self._app.state[eid]["jsons"]["19.5"]["content"], "concurrent"
            )

        asyncio.run(_run())

    def test_tags_handler_rejects_non_string_eid(self):
        """TagsHandler rejects numeric eids with 400 (matching openapi.yaml)."""
        for payload in (
            {"action": "get", "eid": 123},
            {"action": "get", "eid": 1.0000000000000000001},
            {"action": "set", "eid": 123, "tags": {"k": "v"}},
            {"action": "set", "eid": 1.0000000000000000001, "tags": {"k": "v"}},
        ):
            resp = self.post_json("/experiments/tags", payload)
            self.assertEqual(resp.code, 400, payload)

    def test_float_precision_check_only_parses_top_level_id_literals(self):
        """_check_id_float_precision skips nested arrays/strings instead of full Decimal re-parse."""
        from unittest.mock import patch
        from visdom.server.handlers import web_handlers

        calls = []
        orig = web_handlers._parse_id_decimal

        def _spy(value):
            calls.append(value)
            return orig(value)

        with patch.object(web_handlers, "_parse_id_decimal", _spy):
            resp_ok = self.post_json(
                "/events",
                {
                    "eid": "float_scan_env",
                    "win": 1.0,
                    "data": [
                        {
                            "type": "scatter",
                            "x": [i + 0.5 for i in range(200)],
                            "y": [i + 0.25 for i in range(200)],
                            "name": '{"win": 1.0000000000000000001}',
                        }
                    ],
                },
            )
        self.assertEqual(resp_ok.code, 200)
        self.assertEqual(calls, ["1.0"])

        # Escaped top-level key name is still caught and rejected with 400.
        raw_escaped = (
            b'{"eid": "float_scan_env", "\\u0077in": 1.0000000000000000001,'
            b' "data": [{"type": "text", "content": "x"}]}'
        )
        resp_bad = self.fetch(
            "/events",
            method="POST",
            body=raw_escaped,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp_bad.code, 400)

        # Duplicate keys after -Infinity must not stop scanning early.
        for dup_body, route in (
            (
                b'{"win": -Infinity, "win": 1.00000000000000001, "eid": "float_scan_env", '
                b'"data": [{"type": "text", "content": "hi"}]}',
                "/events",
            ),
            (
                b'{"eid": -Infinity, "eid": 1.00000000000000001, "win": "w1"}',
                "/win_exists",
            ),
        ):
            resp_dup = self.fetch(
                route,
                method="POST",
                body=dup_body,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(resp_dup.code, 400, dup_body)

    def test_close_handler_resettles_when_legacy_key_migrates_concurrently(self):
        """CloseHandler re-settles on the new key if legacy 19 migrates to '19' mid-await."""
        import asyncio
        import types
        from unittest.mock import patch
        from visdom.server import scalar_history
        from visdom.server.handlers.web_handlers import CloseHandler

        eid = "close_resettle_env"
        self._app.state[eid] = {
            "jsons": {19: {"id": 19, "type": "text", "content": "old", "i": 0}},
            "reload": {},
        }
        seen_wins = []
        orig_settled = scalar_history.settled_env

        async def _fake_settled(handler, target_eid, target_win=None):
            seen_wins.append(target_win)
            if len(seen_wins) == 1:
                pane = handler.state[target_eid]["jsons"].pop(19)
                pane["id"] = "19"
                handler.state[target_eid]["jsons"]["19"] = pane
            return await orig_settled(handler, target_eid, target_win)

        async def _fake_push(handler, target_eid, panes):
            return len(panes)

        async def _run():
            handler = types.SimpleNamespace(
                state=self._app.state,
                storage=self._app.storage,
                subs=self._app.subs,
                sources=self._app.sources,
                env_path=self._app.env_path,
                history_locks=self._app.server_state.history_locks,
                deleting_envs={},
                env_delete_watches={},
                dirty_envs={},
                mark_dirty=lambda _e: None,
                write_text=lambda _t: None,
                write_json=lambda _d: None,
            )
            with (
                patch.object(scalar_history, "settled_env", _fake_settled),
                patch(
                    "visdom.server.handlers.web_handlers.push_deleted_many_off_loop",
                    _fake_push,
                ),
            ):
                await CloseHandler.wrap_func(handler, {"eid": eid, "win": 19})

        asyncio.run(_run())
        self.assertEqual(seen_wins, [19, "19"])
        self.assertNotIn("19", self._app.state[eid]["jsons"])
        self.assertNotIn(19, self._app.state[eid]["jsons"])

    def test_archived_noop_append_does_not_migrate_legacy_key(self):
        """Empty-patch archived append leaves legacy int key in place (no silent migration)."""
        from unittest.mock import patch
        from visdom.server.handlers.web_handlers import UpdateHandler

        eid = "noop_arch_legacy"
        resp_create = self.post_json(
            "/events",
            {
                "eid": eid,
                "win": "35",
                "opts": {"archive_history": True, "max_points": 2},
                "data": [{"type": "scatter", "x": [1], "y": [10], "name": "s"}],
            },
        )
        self.assertEqual(resp_create.code, 200)
        pane = self._app.state[eid]["jsons"].pop("35")
        pane["id"] = 35
        self._app.state[eid]["jsons"][35] = pane

        with patch.object(UpdateHandler, "update_packet", lambda p, *a, **kw: (p, [])):
            resp_noop = self.post_json(
                "/update",
                {
                    "eid": eid,
                    "win": "35",
                    "append": True,
                    "data": [
                        {"type": "scatter", "x": [None], "y": [None], "name": "s"}
                    ],
                },
            )
        self.assertEqual(resp_noop.code, 200)
        self.assertIn(35, self.panes(eid))
        self.assertNotIn("35", self.panes(eid))


if __name__ == "__main__":
    unittest.main()
