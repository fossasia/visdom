#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Validation tests for ``POST /fork_env``.

``ForkEnvHandler.post`` catches ``ValueError`` and ``TypeError`` on JSON
decoding, so a deeply nested payload that raises ``RecursionError`` escaped as
an HTTP 500 instead of HTTP 400.
"""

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
