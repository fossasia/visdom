# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Metadata-only updates exercise the actual HTTP route and saved pane."""

from unittest.mock import patch

import pytest

from testutils.http import VisdomHTTPTestCase
from visdom.server.handlers import web_handlers

pytestmark = pytest.mark.integration


class TestMetadataUpdateWork(VisdomHTTPTestCase):
    def test_title_update_keeps_points_without_diffing_them(self):
        trace = {"type": "scatter", "x": list(range(4096)), "y": list(range(4096))}
        win = self.create_window(
            [trace], opts={"title": "old"}, layout={"title": {"text": "old"}}
        )
        before = self.get_win_data(win)
        original = web_handlers.jsonpatch.make_patch
        point_work = []

        def record_patch(old, new, *args, **kwargs):
            point_work.extend(
                len(t.get("x", [])) for t in old.get("content", {}).get("data", [])
            )
            return original(old, new, *args, **kwargs)

        with patch.object(
            web_handlers.jsonpatch, "make_patch", side_effect=record_patch
        ):
            response = self.post_json(
                "/update",
                {
                    "win": win,
                    "eid": "main",
                    "opts": {"title": "new"},
                    "layout": {"title": {"text": "new"}},
                },
            )
        self.assertEqual(response.code, 200)
        after = self.get_win_data(win)
        self.assertEqual(after["title"], "new")
        self.assertEqual(after["content"]["layout"]["title"]["text"], "new")
        self.assertEqual(after["content"]["data"], before["content"]["data"])
        self.assertEqual(after["version"], before["version"] + 1)
        self.assertEqual(sum(point_work), 0)
