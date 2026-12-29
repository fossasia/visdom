#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Bodies the window routes have to refuse rather than crash on.

``/win_exists``, ``/close`` and ``/win_data`` decoded their bodies with a bare
``json_decode`` and used whatever the result held without checking it, so a
malformed body, a body that was not an object, a non-string ``eid``, a window
id that cannot be a dict key, a missing ``win``, or a ``data`` field that is
not a JSON-encoded string all escaped as the exception they raised and an HTTP
500. These tests hold every one of those shapes to a 400 with a reason, and
the side-effect guarantees that come with the fix: a refused request closes
nothing and creates no environment.
"""

import json
import unittest

import pytest

from testutils.http import VisdomHTTPTestCase

pytestmark = pytest.mark.integration


def post_raw(case, path, body):
    """POST a body exactly as given, so a test can send JSON that is not."""
    return case.fetch(
        path,
        method="POST",
        body=body,
        headers={"Content-Type": "application/json"},
    )


class TestWinExistsValidation(VisdomHTTPTestCase):
    """POST ``/win_exists`` answers 400 for a body it cannot read."""

    def test_a_body_that_is_not_json_is_a_bad_request(self):
        resp = post_raw(self, "/win_exists", "{not json")
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)

    def test_a_body_that_is_not_an_object_is_a_bad_request(self):
        resp = post_raw(self, "/win_exists", "[1, 2, 3]")
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be an object", resp.reason)

    def test_an_empty_body_names_no_window(self):
        resp = post_raw(self, "/win_exists", "")
        self.assertEqual(resp.code, 400)
        self.assertIn("missing required field: win", resp.reason)

    def test_an_unhashable_window_id_is_a_bad_request(self):
        for win in ([], {"pane": "w1"}):
            resp = self.post_json("/win_exists", {"eid": "main", "win": win})
            self.assertEqual(resp.code, 400)
            self.assertIn("invalid required field: win", resp.reason)

    def test_a_non_string_eid_is_a_bad_request(self):
        for eid in (5, ["main"], True):
            resp = self.post_json("/win_exists", {"eid": eid, "win": "w1"})
            self.assertEqual(resp.code, 400)
            self.assertIn("invalid required field: eid", resp.reason)

    def test_an_empty_string_window_id_is_answered_not_refused(self):
        """``check_connection`` asks exactly this, so it has to stay valid."""
        resp = self.post_json("/win_exists", {"eid": "main", "win": ""})
        self.assertEqual(resp.code, 200)
        self.assertEqual(resp.body, b"false")

    def test_the_requests_the_client_actually_sends_still_answer(self):
        win = self.create_text_window(content="present")
        self.assertTrue(self.win_exists(win))
        self.assertFalse(self.win_exists("never-created"))


class TestCloseValidation(VisdomHTTPTestCase):
    """POST ``/close`` answers 400 for a body it cannot read."""

    def _two_panes(self):
        self.create_text_window(win="w1", content="one")
        self.create_text_window(win="w2", content="two")

    def test_a_body_that_is_not_json_is_a_bad_request(self):
        resp = post_raw(self, "/close", "{not json")
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)

    def test_a_blank_body_is_not_a_close(self):
        """Decoded as an empty object, a blank body would read as every pane.

        U+00A0 included: it is blank as text but not as bytes, so a check on
        the raw bytes alone would let it through to a close-all. The zero-width
        space is the opposite: blank as neither, and refused as the invalid
        JSON it is. Refusing the body where it is decoded closes both gaps.
        """
        self._two_panes()
        for body in (b"", "   ", "\n\t", b"\xc2\xa0", "\u200b"):
            resp = post_raw(self, "/close", body)
            self.assertEqual(resp.code, 400)
            self.assertIn("request body must be valid JSON", resp.reason)
        self.assertEqual(set(self.panes()), {"w1", "w2"})

    def test_a_body_that_is_not_utf8_is_a_bad_request(self):
        """The blank check runs on the raw bytes, so bytes that cannot be
        decoded reach the shared decoder, which answers for them."""
        self._two_panes()
        resp = post_raw(self, "/close", b"\xff\xfe")
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)
        self.assertEqual(set(self.panes()), {"w1", "w2"})

    def test_a_body_that_is_not_an_object_is_a_bad_request(self):
        resp = post_raw(self, "/close", "[1, 2, 3]")
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be an object", resp.reason)

    def test_a_non_string_eid_closes_nothing(self):
        self._two_panes()
        resp = self.post_json("/close", {"eid": 5, "win": "w1"})
        self.assertEqual(resp.code, 400)
        self.assertIn("invalid required field: eid", resp.reason)
        self.assertEqual(set(self.panes()), {"w1", "w2"})

    def test_an_unhashable_window_id_closes_nothing(self):
        self._two_panes()
        for win in ([], {"pane": "w1"}):
            resp = self.post_json("/close", {"eid": "main", "win": win})
            self.assertEqual(resp.code, 400)
            self.assertIn("invalid required field: win", resp.reason)
        self.assertEqual(set(self.panes()), {"w1", "w2"})

    def test_a_missing_window_id_still_closes_the_whole_env(self):
        """``win=None`` has always meant every pane; omitting the key is the same."""
        self._two_panes()
        resp = self.post_json("/close", {"eid": "main"})
        self.assertEqual(resp.code, 200)
        self.assertEqual(self.panes(), {})

    def test_a_single_window_close_still_works(self):
        self._two_panes()
        self.close_window("w1")
        self.assertEqual(set(self.panes()), {"w2"})


class TestWinDataValidation(VisdomHTTPTestCase):
    """POST ``/win_data`` answers 400 for a body it cannot read."""

    def test_a_body_that_is_not_json_is_a_bad_request(self):
        resp = post_raw(self, "/win_data", "{not json")
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)

    def test_a_body_that_is_not_an_object_is_a_bad_request(self):
        resp = post_raw(self, "/win_data", "[1, 2, 3]")
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be an object", resp.reason)

    def test_reading_without_a_window_is_a_bad_request(self):
        resp = self.post_json("/win_data", {"eid": "main"})
        self.assertEqual(resp.code, 400)
        self.assertIn("missing required field: win", resp.reason)

    def test_an_unhashable_window_id_is_a_bad_request(self):
        self.create_text_window(win="w1", content="kept")
        for win in ([], {"pane": "w1"}):
            resp = self.post_json("/win_data", {"eid": "main", "win": win})
            self.assertEqual(resp.code, 400)
            self.assertIn("invalid required field: win", resp.reason)

    def test_a_non_string_eid_is_a_bad_request(self):
        resp = self.post_json("/win_data", {"eid": 5, "win": "w1"})
        self.assertEqual(resp.code, 400)
        self.assertIn("invalid required field: eid", resp.reason)

    def test_writing_without_a_window_creates_no_environment(self):
        """The old code created the env, then lost its way to the ``KeyError``."""
        resp = self.post_json(
            "/win_data", {"eid": "never_seen", "data": '{"id": "w1"}'}
        )
        self.assertEqual(resp.code, 400)
        self.assertIn("missing required field: win", resp.reason)
        self.assertNotIn("never_seen", self._app.state)

    def test_writing_data_that_is_not_a_json_string_creates_no_environment(self):
        for data in (5, "not json", {"already": "decoded"}):
            resp = self.post_json(
                "/win_data", {"eid": "never_seen", "win": "w1", "data": data}
            )
            self.assertEqual(resp.code, 400)
            self.assertIn("invalid required field: data", resp.reason)
            self.assertNotIn("never_seen", self._app.state)

    def test_writing_pane_data_that_is_not_an_object_creates_no_environment(self):
        """``"null"`` decodes fine but corrupts ``jsons`` for every later read."""
        for data in ("null", "[1]", "5", '"text"'):
            resp = self.post_json(
                "/win_data", {"eid": "never_seen", "win": "w1", "data": data}
            )
            self.assertEqual(resp.code, 400)
            self.assertIn("invalid required field: data", resp.reason)
            self.assertNotIn("never_seen", self._app.state)

    def test_a_whole_env_write_of_anything_but_panes_is_a_bad_request(self):
        for data in ("null", "[1]", "5", '{"w1": 5}'):
            resp = self.post_json(
                "/win_data", {"eid": "never_seen", "win": None, "data": data}
            )
            self.assertEqual(resp.code, 400)
            self.assertIn("invalid required field: data", resp.reason)
            self.assertNotIn("never_seen", self._app.state)

    def test_a_whole_env_write_of_panes_still_lands(self):
        panes = {
            "w1": {"content": "one", "id": "w1"},
            "w2": {"content": "two", "id": "w2"},
        }
        resp = self.post_json(
            "/win_data", {"eid": "main", "win": None, "data": json.dumps(panes)}
        )
        self.assertEqual(resp.code, 200)
        self.assertEqual(self.get_win_data()["w1"]["content"], "one")

    def test_the_reads_the_client_actually_sends_still_answer(self):
        win = self.create_text_window(content="intact")
        self.assertEqual(self.get_win_data(win)["content"], "intact")
        self.assertEqual(len(self.get_win_data()), 1)


class TestDeeplyNestedBodies(VisdomHTTPTestCase):
    """A body nested past the recursion limit is bad JSON, not a crash."""

    def test_every_window_route_answers_400_not_500(self):
        # Unterminated, so the parse fails on every Python: where the
        # recursion limit ends it early the failure is the depth, and
        # where it does not, there is no closing bracket to find. Either
        # way it is the decoder that refuses the body, deterministically.
        body = "[" * 100000
        for path in ("/win_exists", "/close", "/win_data"):
            resp = post_raw(self, path, body)
            self.assertEqual(resp.code, 400)
            self.assertIn("request body must be valid JSON", resp.reason)

    def test_a_deep_balanced_body_is_still_never_a_500(self):
        # A balanced body this deep decodes on Pythons whose parser reads
        # past it, and the object rule then refuses the array -- on the
        # others the decoder refuses the depth first. Which of the two
        # rules fires depends on the Python, so only the code is
        # version-independent.
        body = "[" * 100000 + "]" * 100000
        for path in ("/win_exists", "/close", "/win_data"):
            resp = post_raw(self, path, body)
            self.assertEqual(resp.code, 400)

    def test_a_body_that_decodes_to_a_non_object_is_refused_as_one(self):
        # The object rule itself, asserted on a body every Python decodes.
        for path in ("/win_exists", "/close", "/win_data"):
            resp = post_raw(self, path, "[1, 2, 3]")
            self.assertEqual(resp.code, 400)
            self.assertIn("request body must be an object", resp.reason)


class TestEventsValidation(VisdomHTTPTestCase):
    """POST ``/events`` answers 400 for invalid visualization payloads."""

    def test_a_body_that_is_not_json_is_a_bad_request(self):
        for body in ("", "{not json", b"\xff\xfe"):
            resp = post_raw(self, "/events", body)
            self.assertEqual(resp.code, 400)
            self.assertIn("request body must be valid JSON", resp.reason)

    def test_a_body_that_is_not_an_object_is_a_bad_request(self):
        resp = post_raw(self, "/events", "[1, 2, 3]")
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be an object", resp.reason)

    def test_a_non_string_eid_creates_no_environment(self):
        resp = self.post_json(
            "/events", {"eid": 5, "data": [{"type": "text", "content": "hi"}]}
        )
        self.assertEqual(resp.code, 400)
        self.assertIn("invalid required field: eid", resp.reason)

    def test_invalid_data_shapes_create_no_environment(self):
        bad_payloads = [
            {"eid": "never_seen"},
            {"eid": "never_seen", "data": []},
            {"eid": "never_seen", "data": "not-a-list"},
            {"eid": "never_seen", "data": [123]},
            {"eid": "never_seen", "data": [{}]},
            {"eid": "never_seen", "data": [{"type": []}]},
        ]
        for payload in bad_payloads:
            resp = self.post_json("/events", payload)
            self.assertEqual(resp.code, 400)
            self.assertIn("invalid required field: data", resp.reason)
            self.assertNotIn("never_seen", self._app.state)

    def test_non_mapping_opts_is_a_bad_request(self):
        for opts in (None, [], "bad"):
            resp = self.post_json(
                "/events",
                {
                    "eid": "never_seen",
                    "data": [{"type": "text", "content": "hi"}],
                    "opts": opts,
                },
            )
            self.assertEqual(resp.code, 400)
            self.assertIn("invalid field: opts", resp.reason)
            self.assertNotIn("never_seen", self._app.state)

    def test_non_mapping_embeddings_content_is_a_bad_request(self):
        resp = self.post_json(
            "/events",
            {"eid": "never_seen", "data": [{"type": "embeddings", "content": "bad"}]},
        )
        self.assertEqual(resp.code, 400)
        self.assertIn("invalid required field: content", resp.reason)
        self.assertNotIn("never_seen", self._app.state)

    def test_plot_without_layout_is_a_bad_request(self):
        resp = self.post_json(
            "/events",
            {"eid": "never_seen", "data": [{"type": "scatter", "x": [1], "y": [2]}]},
        )
        self.assertEqual(resp.code, 400)
        self.assertIn("missing required field: layout", resp.reason)
        self.assertNotIn("never_seen", self._app.state)


class TestValidationLeavesNoDamage(VisdomHTTPTestCase):
    def test_the_server_survives_every_refused_body(self):
        for path in ("/win_exists", "/close", "/win_data"):
            post_raw(self, path, "{not json")
            post_raw(self, path, "[1, 2, 3]")
        self.assertEqual(self.fetch("/health").code, 200)


if __name__ == "__main__":
    unittest.main()
