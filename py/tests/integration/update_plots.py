#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""``POST /update`` for plot panes -- heatmaps, traces, layout and opts.

Once ``UpdateHandler.update`` is past the content panes it works on
``p["content"]["data"]``, and which branch runs depends on how many traces the
``name`` argument selects: none injects a trace, exactly one heatmap takes the
``updateDir`` path, and anything else falls through to the positional trace
update. Every one of those branches is driven here over HTTP.
"""

import unittest
from unittest.mock import patch

import numpy as np
import pytest
from visdom import Visdom

from testutils.http import VisdomHTTPTestCase

pytestmark = pytest.mark.integration


class PlotUpdateTestCase(VisdomHTTPTestCase):
    """Creates the two plot shapes the update paths distinguish between."""

    def create_heatmap(self, z=None, x=None, y=None):
        return self.create_window(
            [
                {
                    "type": "heatmap",
                    "z": [[1, 2], [3, 4]] if z is None else z,
                    "x": ["a", "b"] if x is None else x,
                    "y": ["c", "d"] if y is None else y,
                }
            ],
            layout={"title": "hm"},
        )

    def create_scatter(self, name="t1", x=None, y=None):
        return self.create_window(
            [
                {
                    "type": "scatter",
                    "x": [1, 2] if x is None else x,
                    "y": [3, 4] if y is None else y,
                    "name": name,
                }
            ],
            layout={"title": "scatter"},
        )

    def update_heatmap(self, win, z, update_dir, x=None, y=None):
        """Mirror the client: ``append`` is set for every directional update."""
        return self.update(
            win,
            [{"type": "heatmap", "z": z, "x": x, "y": y}],
            name=None,
            updateDir=update_dir,
            append=update_dir != "replace",
        )

    def traces(self, win):
        return self.get_win_data(win)["content"]["data"]

    def heatmap_z(self, win):
        return self.traces(win)[0]["z"]


class TestHeatmapRowUpdates(PlotUpdateTestCase):
    """``appendRow`` and ``prependRow`` grow ``z`` along the y axis."""

    def test_append_row_adds_to_the_bottom(self):
        win = self.create_heatmap()
        self.update_heatmap(win, [[5, 6]], "appendRow", y=["e"])
        z = self.heatmap_z(win)
        self.assertEqual(len(z), 3)
        self.assertEqual(z[2], [5, 6])

    def test_append_row_extends_the_row_labels(self):
        win = self.create_heatmap()
        self.update_heatmap(win, [[5, 6]], "appendRow", y=["e"])
        self.assertEqual(self.traces(win)[0]["y"], ["c", "d", "e"])

    def test_prepend_row_adds_to_the_top(self):
        win = self.create_heatmap()
        self.update_heatmap(win, [[5, 6]], "prependRow", y=["e"])
        z = self.heatmap_z(win)
        self.assertEqual(len(z), 3)
        self.assertEqual(z[0], [5, 6])

    def test_prepend_row_extends_the_row_labels(self):
        win = self.create_heatmap()
        self.update_heatmap(win, [[5, 6]], "prependRow", y=["e"])
        self.assertEqual(self.traces(win)[0]["y"], ["e", "c", "d"])


class TestHeatmapColumnUpdates(PlotUpdateTestCase):
    """``appendColumn`` and ``prependColumn`` grow every row of ``z``."""

    def test_append_column_adds_to_the_right(self):
        win = self.create_heatmap()
        self.update_heatmap(win, [[7], [8]], "appendColumn", x=["e"])
        z = self.heatmap_z(win)
        self.assertEqual(len(z[0]), 3)
        self.assertEqual([row[2] for row in z], [7, 8])

    def test_prepend_column_adds_to_the_left(self):
        win = self.create_heatmap()
        self.update_heatmap(win, [[7], [8]], "prependColumn", x=["e"])
        z = self.heatmap_z(win)
        self.assertEqual(len(z[0]), 3)
        self.assertEqual([row[0] for row in z], [7, 8])

    def test_column_update_extends_the_column_labels(self):
        win = self.create_heatmap()
        self.update_heatmap(win, [[7], [8]], "appendColumn", x=["e"])
        self.assertEqual(self.traces(win)[0]["x"], ["a", "b", "e"])


class TestHeatmapReplace(PlotUpdateTestCase):
    """``replace`` swaps the matrix outright, dimensions and all."""

    def test_replace_swaps_the_matrix(self):
        win = self.create_heatmap()
        self.update_heatmap(win, [[9]], "replace", x=["only"], y=["one"])
        self.assertEqual(self.heatmap_z(win), [[9]])

    def test_replace_swaps_the_labels(self):
        win = self.create_heatmap()
        self.update_heatmap(win, [[9]], "replace", x=["only"], y=["one"])
        trace = self.traces(win)[0]
        self.assertEqual(trace["x"], ["only"])
        self.assertEqual(trace["y"], ["one"])


class TestHeatmapLegacyUpdates(PlotUpdateTestCase):
    def test_directional_updates_keep_labels_without_append_flag(self):
        for direction, z, x, y, expected_z, expected_x, expected_y in (
            (
                "appendRow",
                [[5, 6]],
                ["a", "b"],
                ["e"],
                [[1, 2], [3, 4], [5, 6]],
                ["a", "b"],
                ["c", "d", "e"],
            ),
            (
                "prependRow",
                [[5, 6]],
                ["a", "b"],
                ["e"],
                [[5, 6], [1, 2], [3, 4]],
                ["a", "b"],
                ["e", "c", "d"],
            ),
            (
                "appendColumn",
                [[5], [6]],
                ["e"],
                ["c", "d"],
                [[1, 2, 5], [3, 4, 6]],
                ["a", "b", "e"],
                ["c", "d"],
            ),
            (
                "prependColumn",
                [[5], [6]],
                ["e"],
                ["c", "d"],
                [[5, 1, 2], [6, 3, 4]],
                ["e", "a", "b"],
                ["c", "d"],
            ),
        ):
            with self.subTest(direction=direction):
                win = self.create_heatmap()
                resp = self.update(
                    win,
                    [{"type": "heatmap", "z": z, "x": x, "y": y}],
                    updateDir=direction,
                )
                self.assertEqual(resp.code, 200)
                trace = self.traces(win)[0]
                self.assertEqual(
                    (trace["z"], trace["x"], trace["y"]),
                    (expected_z, expected_x, expected_y),
                )


class TestHeatmapMismatch(PlotUpdateTestCase):
    """A shape or label conflict returns an error and leaves the plot untouched."""

    def test_wrong_column_count_is_rejected(self):
        win = self.create_heatmap()
        resp = self.update_heatmap(win, [[5, 6, 7]], "appendRow", y=["e"])
        self.assertEqual(resp.code, 400)
        self.assertEqual(self.heatmap_z(win), [[1, 2], [3, 4]])

    def test_wrong_row_count_is_rejected(self):
        win = self.create_heatmap()
        resp = self.update_heatmap(win, [[7]], "appendColumn", x=["e"])
        self.assertEqual(resp.code, 400)
        self.assertEqual(self.heatmap_z(win), [[1, 2], [3, 4]])

    def test_duplicate_labels_are_rejected(self):
        win = self.create_heatmap()
        resp = self.update_heatmap(win, [[5, 6]], "appendRow", y=["c"])
        self.assertEqual(resp.code, 400)
        self.assertEqual(self.heatmap_z(win), [[1, 2], [3, 4]])

    def test_missing_labels_are_rejected(self):
        win = self.create_heatmap()
        resp = self.update_heatmap(win, [[5, 6]], "appendRow", y=None)
        self.assertEqual(resp.code, 400)
        self.assertEqual(self.heatmap_z(win), [[1, 2], [3, 4]])

    def test_invalid_directional_updates_do_not_change_options_or_layout(self):
        for direction in ("appendRow", "prependRow", "appendColumn", "prependColumn"):
            row_update = direction.endswith("Row")
            invalid_matrices = (
                ([[5, 6, 7]] if row_update else [[5]]),
                [[5, 6], [7]],
                [],
                [[], []],
                [5, 6],
                None,
            )
            for z in invalid_matrices:
                with self.subTest(direction=direction, z=z):
                    win = self.create_heatmap()
                    before = self.get_win_data(win)
                    resp = self.update(
                        win,
                        [
                            {
                                "type": "heatmap",
                                "z": z,
                                "x": None if row_update else ["e"],
                                "y": ["e"] if row_update else None,
                            }
                        ],
                        updateDir=direction,
                        append=True,
                        opts={"caption": "must not change"},
                        layout={"title": "must not change"},
                    )
                    self.assertEqual(resp.code, 400)
                    self.assertEqual(self.get_win_data(win), before)

    def test_invalid_growing_axis_labels_do_not_change_options(self):
        for direction in ("appendRow", "prependRow", "appendColumn", "prependColumn"):
            row_update = direction.endswith("Row")
            for labels in (None, [], ["c" if row_update else "a"], ["e", "f"]):
                with self.subTest(direction=direction, labels=labels):
                    win = self.create_heatmap()
                    before = self.get_win_data(win)
                    resp = self.update(
                        win,
                        [
                            {
                                "type": "heatmap",
                                "z": [[5, 6]] if row_update else [[5], [6]],
                                "x": None if row_update else labels,
                                "y": labels if row_update else None,
                            }
                        ],
                        updateDir=direction,
                        append=True,
                        opts={"caption": "must not change"},
                    )
                    self.assertEqual(resp.code, 400)
                    self.assertEqual(self.get_win_data(win), before)

    def test_duplicate_labels_within_new_rows_are_rejected(self):
        win = self.create_heatmap()
        before = self.get_win_data(win)
        resp = self.update_heatmap(win, [[5, 6], [7, 8]], "appendRow", y=["e", "e"])
        self.assertEqual(resp.code, 400)
        self.assertEqual(self.get_win_data(win), before)

    def test_valid_directional_update_can_change_options_and_layout(self):
        for direction in ("appendRow", "prependRow", "appendColumn", "prependColumn"):
            with self.subTest(direction=direction):
                win = self.create_heatmap()
                row_update = direction.endswith("Row")
                resp = self.update(
                    win,
                    [
                        {
                            "type": "heatmap",
                            "z": [[5, 6]] if row_update else [[5], [6]],
                            "x": ["a", "b"] if row_update else ["e"],
                            "y": ["e"] if row_update else ["c", "d"],
                        }
                    ],
                    updateDir=direction,
                    append=True,
                    opts={"caption": "accepted"},
                    layout={"title": "accepted"},
                )
                self.assertEqual(resp.code, 200)
                pane = self.get_win_data(win)
                self.assertEqual(pane["content"]["caption"], "accepted")
                self.assertEqual(pane["content"]["layout"]["title"], "accepted")

    def test_row_updates_reject_conflicting_column_labels(self):
        for direction in ("appendRow", "prependRow"):
            with self.subTest(direction=direction):
                win = self.create_heatmap()
                before = self.get_win_data(win)
                resp = self.update_heatmap(
                    win, [[90, 10]], direction, x=["b", "a"], y=["e"]
                )
                self.assertEqual(resp.code, 400)
                self.assertEqual(self.get_win_data(win), before)

    def test_column_updates_reject_conflicting_row_labels(self):
        for direction in ("appendColumn", "prependColumn"):
            with self.subTest(direction=direction):
                win = self.create_heatmap()
                before = self.get_win_data(win)
                resp = self.update_heatmap(
                    win, [[90], [10]], direction, x=["e"], y=["d", "c"]
                )
                self.assertEqual(resp.code, 400)
                self.assertEqual(self.get_win_data(win), before)

    def test_matching_column_labels_allow_row_update(self):
        win = self.create_heatmap()
        resp = self.update_heatmap(win, [[5, 6]], "appendRow", x=["a", "b"], y=["e"])
        self.assertEqual(resp.code, 200)
        self.assertEqual(self.heatmap_z(win), [[1, 2], [3, 4], [5, 6]])

    def test_matching_row_labels_allow_column_update(self):
        win = self.create_heatmap()
        resp = self.update_heatmap(
            win, [[5], [6]], "appendColumn", x=["e"], y=["c", "d"]
        )
        self.assertEqual(resp.code, 200)
        self.assertEqual(self.heatmap_z(win), [[1, 2, 5], [3, 4, 6]])

    def test_rejected_update_does_not_change_layout_or_options(self):
        win = self.create_heatmap()
        before = self.get_win_data(win)
        resp = self.update(
            win,
            [{"type": "heatmap", "z": [[5, 6]], "x": ["b", "a"], "y": ["e"]}],
            updateDir="appendRow",
            append=True,
            layout={"title": "new title"},
            opts={"caption": "new caption"},
        )
        self.assertEqual(resp.code, 400)
        self.assertEqual(self.get_win_data(win), before)

    def test_multi_trace_update_rejects_conflicting_labels_on_second_trace(self):
        trace = {
            "type": "heatmap",
            "z": [[1, 2], [3, 4]],
            "x": ["a", "b"],
            "y": ["c", "d"],
        }
        win = self.create_window([trace, trace])
        before = self.get_win_data(win)
        resp = self.update(
            win,
            [
                {"type": "heatmap", "z": [[5, 6]], "x": ["a", "b"], "y": ["e"]},
                {"type": "heatmap", "z": [[5, 6]], "x": ["b", "a"], "y": ["e"]},
            ],
            append=True,
            updateDir="appendRow",
        )
        self.assertEqual(resp.code, 400)
        self.assertEqual(self.get_win_data(win), before)

    def test_multi_heatmap_directional_updates_rejected_even_with_matching_labels(self):
        trace = {
            "type": "heatmap",
            "z": [[1, 2], [3, 4]],
            "x": ["a", "b"],
            "y": ["c", "d"],
        }
        for direction in ("appendRow", "prependRow", "appendColumn", "prependColumn"):
            with self.subTest(direction=direction):
                win = self.create_window([trace, trace])
                before = self.get_win_data(win)
                if direction.endswith("Row"):
                    data = {
                        "type": "heatmap",
                        "z": [[5, 6]],
                        "x": ["a", "b"],
                        "y": ["e"],
                    }
                else:
                    data = {
                        "type": "heatmap",
                        "z": [[5], [6]],
                        "x": ["e"],
                        "y": ["c", "d"],
                    }
                resp = self.update(win, [data, data], append=True, updateDir=direction)
                self.assertEqual(resp.code, 400)
                self.assertEqual(self.get_win_data(win), before)

    def test_named_heatmap_update_in_multi_trace_pane_remains_supported(self):
        trace = {
            "type": "heatmap",
            "z": [[1, 2], [3, 4]],
            "x": ["a", "b"],
            "y": ["c", "d"],
        }
        win = self.create_window([dict(trace, name="one"), dict(trace, name="two")])
        resp = self.update(
            win,
            [{"type": "heatmap", "z": [[5, 6]], "x": ["a", "b"], "y": ["e"]}],
            name="two",
            append=True,
            updateDir="appendRow",
        )
        self.assertEqual(resp.code, 200)
        self.assertEqual(self.traces(win)[0]["z"], [[1, 2], [3, 4]])
        self.assertEqual(self.traces(win)[1]["z"], [[1, 2], [3, 4], [5, 6]])

    def test_named_second_trace_rejects_conflicting_labels(self):
        trace = {"type": "heatmap", "z": [[1, 2], [3, 4]], "y": ["c", "d"]}
        win = self.create_window(
            [
                dict(trace, name="one", x=["b", "a"]),
                dict(trace, name="two", x=["a", "b"]),
            ]
        )
        before = self.get_win_data(win)
        resp = self.update(
            win,
            [{"type": "heatmap", "z": [[5, 6]], "x": ["b", "a"], "y": ["e"]}],
            name="two",
            append=True,
            updateDir="appendRow",
        )
        self.assertEqual(resp.code, 400)
        self.assertEqual(self.get_win_data(win), before)

    def test_directional_update_rejects_non_heatmap_target(self):
        scatter = {"type": "scatter", "name": "scatter", "x": [1, 2], "y": [3, 4]}
        heatmap = {
            "type": "heatmap",
            "name": "hm",
            "z": [[1, 2], [3, 4]],
            "x": ["a", "b"],
            "y": ["c", "d"],
        }
        for traces in ([scatter], [scatter, heatmap]):
            for name in (None, "scatter"):
                with self.subTest(traces=len(traces), name=name):
                    win = self.create_window(traces)
                    before = self.get_win_data(win)
                    resp = self.update(
                        win,
                        [
                            {
                                "type": "heatmap",
                                "z": [[5, 6]],
                                "x": ["a", "b"],
                                "y": ["e"],
                            }
                        ],
                        name=name,
                        append=True,
                        updateDir="appendRow",
                    )
                    self.assertEqual(resp.code, 400)
                    self.assertEqual(self.get_win_data(win), before)

    def test_named_heatmap_in_mixed_pane_can_still_be_updated(self):
        scatter = {"type": "scatter", "name": "scatter", "x": [1, 2], "y": [3, 4]}
        heatmap = {
            "type": "heatmap",
            "name": "hm",
            "z": [[1, 2], [3, 4]],
            "x": ["a", "b"],
            "y": ["c", "d"],
        }
        win = self.create_window([scatter, heatmap])
        before = self.traces(win)[0]
        resp = self.update(
            win,
            [{"type": "heatmap", "z": [[5, 6]], "x": ["a", "b"], "y": ["e"]}],
            name="hm",
            append=True,
            updateDir="appendRow",
        )
        self.assertEqual(resp.code, 200)
        self.assertEqual(self.traces(win)[0], before)
        self.assertEqual(self.traces(win)[1]["z"], [[1, 2], [3, 4], [5, 6]])

    def test_client_rejection_returns_window_id_and_warns(self):
        win = self.create_heatmap()
        before = self.get_win_data(win)
        with patch.object(Visdom, "_handle_post", return_value=True), patch.object(
            Visdom, "_start_session_reaper"
        ):
            vis = Visdom(use_incoming_socket=False, raise_exceptions=True)

        def post(url, data=None):
            resp = self.fetch("/update", method="POST", body=data)
            self.assertEqual(resp.code, 400)
            self.assertEqual(
                resp.body,
                b"heatmap update rejected: labels must match the existing x axis",
            )
            return resp.body.decode()

        vis._handle_post = post
        with self.assertLogs("visdom", level="WARNING") as logs:
            result = vis.heatmap(
                np.array([[5, 6]]),
                win=win,
                update="appendRow",
                opts={"columnnames": ["b", "a"], "rownames": ["e"]},
            )
        self.assertEqual(result, win)
        self.assertIn("heatmap update rejected", logs.output[0])
        self.assertEqual(self.get_win_data(win), before)

    def test_equivalent_integer_and_float_labels_match(self):
        for direction in ("appendRow", "prependRow", "appendColumn", "prependColumn"):
            for stored, incoming in (([0.0, 1.0], [0, 1]), ([0, 1], [0.0, 1.0])):
                with self.subTest(direction=direction, stored=stored):
                    if direction.endswith("Row"):
                        win = self.create_heatmap(x=stored)
                        resp = self.update_heatmap(
                            win, [[5, 6]], direction, x=incoming, y=["e"]
                        )
                        expected = (
                            [[1, 2], [3, 4], [5, 6]]
                            if direction.startswith("append")
                            else [[5, 6], [1, 2], [3, 4]]
                        )
                        axis = "x"
                    else:
                        win = self.create_heatmap(y=stored)
                        resp = self.update_heatmap(
                            win, [[5], [6]], direction, x=["e"], y=incoming
                        )
                        expected = (
                            [[1, 2, 5], [3, 4, 6]]
                            if direction.startswith("append")
                            else [[5, 1, 2], [6, 3, 4]]
                        )
                        axis = "y"
                    self.assertEqual(resp.code, 200)
                    self.assertEqual(self.heatmap_z(win), expected)
                    self.assertEqual(self.traces(win)[0][axis], stored)

    def test_boolean_labels_do_not_match_numeric_labels(self):
        for stored, incoming in (([0, 1], [False, True]), ([False, True], [0, 1])):
            with self.subTest(stored=stored, incoming=incoming):
                win = self.create_heatmap(x=stored)
                before = self.get_win_data(win)
                resp = self.update_heatmap(
                    win, [[5, 6]], "appendRow", x=incoming, y=["e"]
                )
                self.assertEqual(resp.code, 400)
                self.assertEqual(self.get_win_data(win), before)

    def test_conflicting_labels_rejected_when_payload_omits_type(self):
        win = self.create_heatmap()
        before = self.get_win_data(win)
        resp = self.update(
            win,
            [{"z": [[5, 6]], "x": ["b", "a"], "y": ["e"]}],
            append=True,
            updateDir="appendRow",
        )
        self.assertEqual(resp.code, 400)
        self.assertEqual(self.get_win_data(win), before)

    def test_legend_rename_allows_new_named_heatmap(self):
        win = self.create_window(
            [
                {
                    "type": "heatmap",
                    "name": "old",
                    "z": [[1, 2]],
                    "x": ["a", "b"],
                    "y": ["c"],
                }
            ]
        )
        resp = self.update(
            win,
            [{"type": "heatmap", "z": [[5, 6]], "x": ["b", "a"], "y": ["e"]}],
            name="old",
            append=True,
            updateDir="appendRow",
            opts={"legend": ["renamed"]},
        )
        self.assertEqual(resp.code, 200)
        traces = self.traces(win)
        self.assertEqual([t["name"] for t in traces], ["renamed", "old"])
        self.assertEqual(traces[0]["z"], [[1, 2]])
        self.assertEqual(traces[1]["x"], ["b", "a"])

    def test_explicit_labels_on_unlabeled_unchanged_axis_are_ignored(self):
        win = self.create_window(
            [{"type": "heatmap", "z": [[1, 2], [3, 4]], "x": None, "y": ["c", "d"]}]
        )
        resp = self.update_heatmap(win, [[5, 6]], "appendRow", x=["a", "b"], y=["e"])
        self.assertEqual(resp.code, 200)
        self.assertEqual(self.heatmap_z(win), [[1, 2], [3, 4], [5, 6]])
        self.assertIsNone(self.traces(win)[0]["x"])


class TestTraceUpdates(PlotUpdateTestCase):
    """A ``name`` selects which traces the update applies to."""

    def create_two_traces(self):
        return self.create_window(
            [
                {"type": "scatter", "x": [1], "y": [2], "name": "t1"},
                {"type": "scatter", "x": [3], "y": [4], "name": "t2"},
            ],
            layout={"title": "multi"},
        )

    def test_named_update_replaces_the_trace(self):
        win = self.create_scatter()
        self.update(
            win,
            [{"type": "scatter", "x": [10, 20], "y": [30, 40], "name": "t1"}],
            name="t1",
            append=False,
        )
        self.assertEqual(self.traces(win)[0]["x"], [10, 20])

    def test_named_update_appends_to_the_trace(self):
        win = self.create_scatter()
        self.update(
            win,
            [{"type": "scatter", "x": [5], "y": [6], "name": "t1"}],
            name="t1",
            append=True,
        )
        trace = self.traces(win)[0]
        self.assertEqual(trace["x"], [1, 2, 5])
        self.assertEqual(trace["y"], [3, 4, 6])

    def test_delete_removes_only_the_named_trace(self):
        win = self.create_two_traces()
        self.update(win, [{}], name="t1", delete=True)
        remaining = self.traces(win)
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["name"], "t2")

    def test_an_unknown_name_injects_a_new_trace(self):
        win = self.create_scatter()
        self.update(
            win,
            [{"type": "scatter", "x": [10], "y": [20], "name": "new_trace"}],
            name="new_trace",
        )
        traces = self.traces(win)
        self.assertEqual(len(traces), 2)
        self.assertEqual(traces[1]["name"], "new_trace")
        self.assertEqual(traces[1]["x"], [10])

    def test_a_named_update_carrying_several_entries_is_rejected(self):
        win = self.create_scatter()
        resp = self.update(
            win,
            [
                {"type": "scatter", "x": [5], "y": [6], "name": "t1"},
                {"type": "scatter", "x": [7], "y": [8], "name": "t1"},
            ],
            name="t1",
        )
        self.assertEqual(resp.code, 400)


class TestNamedUpdateWithUnnamedTraces(PlotUpdateTestCase):
    """A pane may hold traces with no ``name`` -- ``plotlyplot`` stores Plotly
    traces as they are, and Plotly omits ``name`` unless it is set. A named
    update never matches such a trace, and must not fail on it either (#2349).
    """

    def create_mixed(self):
        """One trace named ``a`` and one without a name."""
        return self.create_window(
            [
                {"type": "scatter", "x": [1], "y": [1], "name": "a"},
                {"type": "scatter", "x": [1, 2], "y": [1, 2]},
            ],
            layout={"title": "mixed"},
        )

    def test_a_named_append_adds_a_new_trace(self):
        win = self.create_mixed()
        resp = self.update(
            win,
            [{"type": "scatter", "x": [3], "y": [3]}],
            name="b",
            append=True,
            opts={"markers": False},
        )
        self.assertEqual(resp.code, 200)
        traces = self.traces(win)
        self.assertEqual([t.get("name") for t in traces], ["a", None, "b"])
        self.assertEqual(traces[1]["x"], [1, 2])
        self.assertEqual(traces[2]["x"], [3])

    def test_a_named_append_updates_only_the_trace_it_names(self):
        win = self.create_mixed()
        resp = self.update(
            win,
            [{"type": "scatter", "x": [3], "y": [3]}],
            name="a",
            append=True,
            opts={"markers": False},
        )
        self.assertEqual(resp.code, 200)
        traces = self.traces(win)
        self.assertEqual(traces[0]["x"], [1, 3])
        self.assertEqual(traces[1]["x"], [1, 2])

    def test_removing_a_missing_name_is_a_no_op(self):
        win = self.create_mixed()
        before = self.get_win_data(win)
        resp = self.update(win, [], name="b", delete=True)
        self.assertEqual(resp.code, 200)
        self.assertEqual(resp.body.decode(), win)
        after = self.get_win_data(win)
        self.assertEqual(after["version"], before["version"])
        self.assertEqual(after["content"]["data"], before["content"]["data"])

    def test_a_named_heatmap_update_adds_one_trace_with_that_name(self):
        """The heatmap added for a new name carries it, so the next update with
        that name finds the trace instead of adding another one.
        """
        win = self.create_heatmap()
        for z in ([[5, 6], [7, 8]], [[9, 9], [9, 9]]):
            resp = self.update(
                win,
                [{"type": "heatmap", "z": z, "x": None, "y": None}],
                name="b",
                updateDir="replace",
                append=False,
            )
            self.assertEqual(resp.code, 200)
        traces = self.traces(win)
        self.assertEqual([t.get("name") for t in traces], [None, "b"])
        self.assertEqual(traces[1]["z"], [[9, 9], [9, 9]])

        resp = self.update(win, [], name="b", delete=True)
        self.assertEqual(resp.code, 200)
        self.assertEqual([t.get("name") for t in self.traces(win)], [None])

    def test_a_named_heatmap_replace_keeps_the_requested_name(self):
        """A replace copies every payload key onto the trace. A payload with
        ``"name": None`` must not unname the trace, or the next update with
        that name finds nothing and adds a duplicate heatmap.
        """
        win = self.create_heatmap()

        def replace_b(z, **extra):
            resp = self.update(
                win,
                [{"type": "heatmap", "z": z, "x": None, "y": None, **extra}],
                name="b",
                updateDir="replace",
                append=False,
            )
            self.assertEqual(resp.code, 200)

        replace_b([[5, 6], [7, 8]])
        replace_b([[1, 1], [1, 1]], name=None)
        names = [t.get("name") for t in self.traces(win)]
        self.assertEqual(names.count("b"), 1, names)

        replace_b([[2, 2], [2, 2]])
        traces = self.traces(win)
        names = [t.get("name") for t in traces]
        self.assertEqual(names, [None, "b"])
        self.assertEqual(traces[1]["z"], [[2, 2], [2, 2]])

    def test_a_named_append_without_opts_takes_the_fast_path(self):
        """With no ``opts`` the append is checked by ``appendable`` first."""
        win = self.create_mixed()
        resp = self.update(
            win, [{"type": "scatter", "x": [3], "y": [3]}], name="a", append=True
        )
        self.assertEqual(resp.code, 200)
        self.assertEqual(self.traces(win)[0]["x"], [1, 3])


class TestMarkerUpdates(PlotUpdateTestCase):
    """Marker colours concatenate alongside the points they belong to."""

    def create_coloured_scatter(self, colors):
        return self.create_window(
            [
                {
                    "type": "scatter",
                    "x": [1],
                    "y": [2],
                    "name": "t1",
                    "marker": {"color": colors},
                }
            ],
            layout={"title": "markers"},
        )

    def append_colour(self, win, color, append=True):
        return self.update(
            win,
            [
                {
                    "type": "scatter",
                    "x": [3],
                    "y": [4],
                    "name": "t1",
                    "marker": {"color": [color]},
                }
            ],
            name="t1",
            append=append,
        )

    def test_append_concatenates_the_colours(self):
        win = self.create_coloured_scatter(["red"])
        self.append_colour(win, "blue")
        self.assertEqual(self.traces(win)[0]["marker"]["color"], ["red", "blue"])

    def test_replace_swaps_the_colours(self):
        win = self.create_coloured_scatter(["red"])
        self.append_colour(win, "blue", append=False)
        self.assertEqual(self.traces(win)[0]["marker"]["color"], ["blue"])


class TestLayoutAndOptsUpdates(PlotUpdateTestCase):
    """An update with no ``data`` still applies the layout and opts."""

    def test_layout_only_update_changes_the_title(self):
        win = self.create_scatter()
        self.update(win, None, layout={"title": "new title"})
        pane = self.get_win_data(win)
        self.assertEqual(pane["content"]["layout"]["title"], "new title")

    def test_layout_only_update_bumps_the_version(self):
        win = self.create_scatter()
        self.assertEqual(self.get_win_data(win)["version"], 1)
        self.update(win, None, layout={"title": "new title"})
        self.assertEqual(self.get_win_data(win)["version"], 2)

    def test_opts_legend_renames_the_trace(self):
        win = self.create_scatter()
        self.update(win, None, opts={"legend": ["renamed_trace"]})
        self.assertEqual(self.traces(win)[0]["name"], "renamed_trace")


class TestInvalidLegendOnRepeatedAppends(PlotUpdateTestCase):
    """A legend that is not a list never breaks a later append.

    The client resends the same ``opts`` on every append. A bad legend used to
    be stored on the pane by the first one; the next compared equal to it and
    ``legend_renames_nothing`` then raised on ``len()`` or indexing, so every
    append after the first answered 500.
    """

    INVALID_LEGENDS = (3, True, {"a": 1}, "ab")

    def append(self, win, x, legend, name=None):
        extra = {"name": name} if name is not None else {}
        return self.update(
            win,
            [{"type": "scatter", "x": [x], "y": [x], "name": "t1"}],
            append=True,
            opts={"legend": legend},
            **extra,
        )

    def test_repeated_appends_succeed(self):
        for legend in self.INVALID_LEGENDS:
            for name in (None, "t1"):
                with self.subTest(legend=legend, name=name):
                    win = self.create_scatter()
                    for x in (3, 4, 5):
                        resp = self.append(win, x, legend, name=name)
                        self.assertEqual(resp.code, 200, resp.body)
                    trace = self.traces(win)[0]
                    self.assertEqual(trace["x"], [1, 2, 3, 4, 5])
                    self.assertEqual(trace["name"], "t1")

    def test_an_invalid_legend_is_not_stored_on_the_pane(self):
        for legend in self.INVALID_LEGENDS:
            with self.subTest(legend=legend):
                win = self.create_scatter()
                self.append(win, 3, legend)
                self.assertNotIn("legend", self.get_win_data(win))

    def test_a_pane_already_holding_an_invalid_legend_still_appends(self):
        """An env saved before the fix may hold a bad legend already."""
        for legend in self.INVALID_LEGENDS:
            with self.subTest(legend=legend):
                win = self.create_scatter()
                self._app.state["main"]["jsons"][win]["legend"] = legend
                for x in (3, 4):
                    resp = self.append(win, x, legend)
                    self.assertEqual(resp.code, 200, resp.body)
                self.assertEqual(self.traces(win)[0]["x"], [1, 2, 3, 4])

    def test_a_valid_legend_still_renames_on_repeated_appends(self):
        win = self.create_scatter()
        for x in (3, 4):
            resp = self.append(win, x, ["renamed"])
            self.assertEqual(resp.code, 200, resp.body)
        self.assertEqual(self.traces(win)[0]["name"], "renamed")
        self.assertEqual(self.get_win_data(win)["legend"], ["renamed"])


class TestCategoricalXUpdate(PlotUpdateTestCase):
    """A categorical x axis must survive the all-missing-points check.

    That check exists to skip a trace whose points are all None/NaN/Inf. Only
    numbers can be either, so handing a label to ``math.isnan`` used to raise
    ``TypeError`` and answer 500.
    """

    def create_categorical(self):
        return self.create_scatter(x=["a", "b"], y=[1, 2])

    def test_appending_to_a_categorical_axis_succeeds(self):
        win = self.create_categorical()
        resp = self.update(
            win,
            [{"type": "scatter", "x": ["c"], "y": [3], "name": "t1"}],
            name="t1",
            append=True,
        )
        self.assertEqual(resp.code, 200, resp.body)

    def test_appending_to_a_categorical_axis_keeps_the_labels(self):
        win = self.create_categorical()
        self.update(
            win,
            [{"type": "scatter", "x": ["c"], "y": [3], "name": "t1"}],
            name="t1",
            append=True,
        )
        trace = self.traces(win)[0]
        self.assertEqual(trace["x"], ["a", "b", "c"])
        self.assertEqual(trace["y"], [1, 2, 3])

    def test_a_wholly_missing_numeric_update_is_still_skipped(self):
        win = self.create_scatter()
        self.update(
            win,
            [{"type": "scatter", "x": [None, None], "y": [9, 9], "name": "t1"}],
            name="t1",
            append=False,
        )
        self.assertEqual(self.traces(win)[0]["x"], [1, 2])


class TestEmptyDataUpdate(PlotUpdateTestCase):
    """Updates carrying fewer data entries than the plot has traces.

    Each of these indexed into ``data`` without checking its length first and
    answered 500 with an ``IndexError``.
    """

    def test_an_empty_data_list_applies_the_layout(self):
        win = self.create_scatter()
        resp = self.update(win, [], layout={"title": "new title"})
        self.assertEqual(resp.code, 200, resp.body)
        pane = self.get_win_data(win)
        self.assertEqual(pane["content"]["layout"]["title"], "new title")

    def test_an_empty_data_list_leaves_the_traces_alone(self):
        win = self.create_scatter()
        self.update(win, [], layout={"title": "new title"})
        self.assertEqual(self.traces(win)[0]["x"], [1, 2])

    def test_a_trace_can_be_injected_into_an_emptied_plot(self):
        win = self.create_scatter()
        self.update(win, [{}], name="t1", delete=True)
        self.assertEqual(self.traces(win), [])

        resp = self.update(
            win,
            [{"type": "scatter", "x": [7], "y": [8], "name": "t2"}],
            name="t2",
        )
        self.assertEqual(resp.code, 200, resp.body)
        traces = self.traces(win)
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]["name"], "t2")
        self.assertEqual(traces[0]["x"], [7])

    def test_an_unnamed_delete_still_empties_the_plot(self):
        """``Visdom.heatmap(update="remove")`` names no trace.

        It posts ``data: []`` with ``delete`` set (``__init__.py:3008``), which
        the empty-data shortcut above must not mistake for an opts-only update.
        """
        win = self.create_heatmap()
        resp = self.update(win, [], name=None, delete=True)
        self.assertEqual(resp.code, 200, resp.body)
        self.assertEqual(self.traces(win), [])

    def test_an_unnamed_update_may_cover_only_the_first_traces(self):
        win = self.create_window(
            [
                {"type": "scatter", "x": [1], "y": [2], "name": "t1"},
                {"type": "scatter", "x": [3], "y": [4], "name": "t2"},
            ],
            layout={"title": "multi"},
        )
        resp = self.update(
            win,
            [{"type": "scatter", "x": [9], "y": [9]}],
            append=True,
        )
        self.assertEqual(resp.code, 200, resp.body)
        traces = self.traces(win)
        self.assertEqual(traces[0]["x"], [1, 9])
        self.assertEqual(traces[1]["x"], [3])


class TestUnsupportedUpdate(PlotUpdateTestCase):
    """Only a handful of pane types accept ``/update`` at all."""

    def test_a_bar_pane_reports_the_type_it_is(self):
        win = self.create_window(
            [{"type": "bar", "x": ["a"], "y": [1], "name": "b1"}],
            layout={"title": "bar"},
        )
        resp = self.update(
            win,
            [{"type": "bar", "x": ["b"], "y": [2], "name": "b1"}],
            name="b1",
        )
        self.assertIn(b"win is not scatter", resp.body)
        self.assertIn(b"was bar", resp.body)

    def test_an_update_to_a_missing_window_is_reported(self):
        resp = self.update("no_such_win", [{"type": "scatter", "x": [1], "y": [2]}])
        self.assertEqual(resp.body, b"win does not exist")


if __name__ == "__main__":
    unittest.main()
