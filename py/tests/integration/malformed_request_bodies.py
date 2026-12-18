#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""``/events`` and ``/update`` answer a malformed body with 400, not 500.

Both handlers used to decode the body with a bare ``json_decode`` and then read
fields off the result. Invalid JSON, a body that is not an object, or an
``/events`` body with no usable ``data`` raised out of the handler and came back
as an HTTP 500, which tells the client the server is broken rather than that its
request was. Each case below is a request the client can get wrong, and a
bad request has to leave the server as it was.

The last tests guard the other direction: panes such as ``table`` and ``image``
carry no ``content``, and a check that asked for one would refuse valid plots.
"""

import pytest

from testutils.http import VisdomHTTPTestCase

pytestmark = pytest.mark.integration

INVALID_JSON = "{invalid"
NOT_OBJECTS = ([1, 2, 3], "text", 7, None)


class TestEventsMalformedBody(VisdomHTTPTestCase):
    def raw(self, path, body):
        return self.fetch(
            path,
            method="POST",
            body=body,
            headers={"Content-Type": "application/json"},
        )

    def test_invalid_json_is_a_bad_request(self):
        resp = self.raw("/events", INVALID_JSON)

        self.assertEqual(resp.code, 400)
        self.assertIn("valid JSON", resp.reason)

    def test_a_body_that_is_not_an_object_is_a_bad_request(self):
        for body in NOT_OBJECTS:
            resp = self.post_json("/events", body)

            self.assertEqual(resp.code, 400, body)
            self.assertIn("must be an object", resp.reason)

    def test_an_empty_body_is_a_bad_request(self):
        self.assertEqual(self.raw("/events", "").code, 400)

    def test_missing_data_is_a_bad_request(self):
        resp = self.post_json("/events", {})

        self.assertEqual(resp.code, 400)
        self.assertIn("'data'", resp.reason)

    def test_empty_data_is_a_bad_request(self):
        self.assertEqual(self.post_json("/events", {"data": []}).code, 400)

    def test_data_that_is_not_a_list_is_a_bad_request(self):
        for data in ("text", 7, {"type": "scatter"}, None):
            resp = self.post_json("/events", {"data": data})

            self.assertEqual(resp.code, 400, data)

    def test_a_first_trace_without_a_type_is_a_bad_request(self):
        for data in ([{}], [{"content": "hi"}], ["scatter"], [7]):
            resp = self.post_json("/events", {"data": data})

            self.assertEqual(resp.code, 400, data)

    def test_a_rejected_request_creates_no_window(self):
        self.post_json("/events", {"data": []})

        self.assertEqual(self._app.state["main"]["jsons"], {})

    def test_non_object_opts_is_a_bad_request(self):
        for opts in ("text", [1, 2], 7, None):
            resp = self.post_json(
                "/events",
                {"data": [{"type": "text", "content": "hello"}], "opts": opts},
            )

            self.assertEqual(resp.code, 400, opts)
            self.assertIn("opts", resp.reason)

    def test_a_trace_without_content_is_still_accepted(self):
        for trace in ({"type": "table"}, {"type": "image"}):
            resp = self.post_json("/events", {"data": [trace], "layout": {}})

            self.assertEqual(resp.code, 200, trace)

    def test_a_text_pane_is_still_accepted(self):
        resp = self.post_json(
            "/events", {"data": [{"type": "text", "content": "hello"}]}
        )

        self.assertEqual(resp.code, 200)


class TestUpdateMalformedBody(VisdomHTTPTestCase):
    def test_invalid_json_is_a_bad_request(self):
        resp = self.fetch(
            "/update",
            method="POST",
            body=INVALID_JSON,
            headers={"Content-Type": "application/json"},
        )

        self.assertEqual(resp.code, 400)
        self.assertIn("valid JSON", resp.reason)

    def test_a_body_that_is_not_an_object_is_a_bad_request(self):
        for body in NOT_OBJECTS:
            resp = self.post_json("/update", body)

            self.assertEqual(resp.code, 400, body)
            self.assertIn("must be an object", resp.reason)

    def test_a_missing_win_is_still_a_bad_request(self):
        resp = self.post_json("/update", {})

        self.assertEqual(resp.code, 400)
        self.assertIn("win", resp.reason)

    def test_unhashable_win_is_a_bad_request(self):
        for win in (["w"], {"id": "w"}):
            resp = self.post_json(
                "/update",
                {"win": win, "data": [{"type": "text", "content": "b"}]},
            )

            self.assertEqual(resp.code, 400, win)
            self.assertIn("win", resp.reason)

    def test_a_valid_update_still_works(self):
        win = self.create_window([{"type": "text", "content": "a"}], win="w")

        resp = self.post_json(
            "/update",
            {"win": win, "data": [{"type": "text", "content": "b"}], "append": True},
        )

        self.assertEqual(resp.code, 200)
