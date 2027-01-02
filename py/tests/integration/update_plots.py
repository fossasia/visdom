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

import json
import unittest

import pytest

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
        """Mirror the client: ``append`` is set for every directional update.

        ``Visdom.heatmap`` derives it from ``updateDir`` (``__init__.py:3006``)
        and it is load-bearing -- without it the opts loop at the end of the
        heatmap branch overwrites the labels it just extended.
        """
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


class TestHeatmapMismatch(PlotUpdateTestCase):
    """A shape or label conflict logs and leaves the plot untouched."""

    def test_wrong_column_count_is_a_no_op(self):
        win = self.create_heatmap()
        resp = self.update_heatmap(win, [[5, 6, 7]], "appendRow", y=["e"])
        self.assertEqual(resp.code, 200)
        self.assertEqual(self.heatmap_z(win), [[1, 2], [3, 4]])

    def test_wrong_row_count_is_a_no_op(self):
        win = self.create_heatmap()
        resp = self.update_heatmap(win, [[7]], "appendColumn", x=["e"])
        self.assertEqual(resp.code, 200)
        self.assertEqual(self.heatmap_z(win), [[1, 2], [3, 4]])

    def test_duplicate_labels_are_a_no_op(self):
        win = self.create_heatmap()
        self.update_heatmap(win, [[5, 6]], "appendRow", y=["c"])
        self.assertEqual(self.heatmap_z(win), [[1, 2], [3, 4]])

    def test_missing_labels_are_a_no_op(self):
        win = self.create_heatmap()
        self.update_heatmap(win, [[5, 6]], "appendRow", y=None)
        self.assertEqual(self.heatmap_z(win), [[1, 2], [3, 4]])


class NancolorHeatmapMixin:
    """Shared builders for a plot holding a background + data trace pair.

    A mixin, not a test case: inheriting a ``TestCase`` subclass to reuse its
    helpers would also re-collect and re-run every test method it defines.
    """

    def create_nancolor_heatmap(self, z=None, x=None, y=None):
        z = [[1, 2], [3, 4]] if z is None else z
        return self.create_window(
            [
                {
                    "type": "heatmap",
                    "z": [[0, 0], [0, 0]],
                    "x": ["a", "b"] if x is None else x,
                    "y": ["c", "d"] if y is None else y,
                    "showscale": False,
                    "colorscale": [[0, "gray"], [1, "gray"]],
                },
                {
                    "type": "heatmap",
                    "z": z,
                    "x": ["a", "b"] if x is None else x,
                    "y": ["c", "d"] if y is None else y,
                },
            ],
            layout={"title": "hm"},
        )

    def update_nancolor_heatmap(self, win, z, update_dir, x=None, y=None, name=None):
        bg_z = [[0] * len(row) for row in z]
        return self.update(
            win,
            [
                {
                    "type": "heatmap",
                    "name": None,
                    "z": bg_z,
                    "x": x,
                    "y": y,
                    "showscale": False,
                    "colorscale": [[0, "gray"], [1, "gray"]],
                },
                {"type": "heatmap", "name": None, "z": z, "x": x, "y": y},
            ],
            name=name,
            updateDir=update_dir,
            append=update_dir != "replace",
        )

    def data_z(self, win):
        return self.traces(win)[1]["z"]


class TestHeatmapNancolorUpdates(NancolorHeatmapMixin, PlotUpdateTestCase):
    """``opts.nancolor`` adds a second, background heatmap trace -- the real
    data trace (``showscale`` unset) plus a flat-color one (``showscale:
    False``) -- which used to make ``len(idxs) == 1`` fail and fall through
    to the trace-positional branch that only ever touches ``x``/``y``."""

    def test_append_row_updates_the_data_trace(self):
        win = self.create_nancolor_heatmap()
        self.update_nancolor_heatmap(win, [[5, 6]], "appendRow", y=["e"])
        z = self.data_z(win)
        self.assertEqual(len(z), 3)
        self.assertEqual(z[2], [5, 6])

    def test_append_row_extends_the_row_labels_once(self):
        """Append each row label once."""
        win = self.create_nancolor_heatmap()
        self.update_nancolor_heatmap(win, [[5, 6]], "appendRow", y=["e"])
        self.assertEqual(self.traces(win)[1]["y"], ["c", "d", "e"])

    def test_append_row_updates_the_background_trace_too(self):
        win = self.create_nancolor_heatmap()
        self.update_nancolor_heatmap(win, [[5, 6]], "appendRow", y=["e"])
        bg_z = self.traces(win)[0]["z"]
        self.assertEqual(len(bg_z), 3)
        self.assertEqual(bg_z[2], [0, 0])

    def test_replace_swaps_the_data_trace(self):
        win = self.create_nancolor_heatmap()
        self.update_nancolor_heatmap(win, [[9]], "replace", x=["only"], y=["one"])
        background, data = self.traces(win)
        self.assertEqual(data["z"], [[9]])
        self.assertEqual(background["z"], [[0]])
        for trace in (background, data):
            self.assertEqual(trace["x"], ["only"])
            self.assertEqual(trace["y"], ["one"])


class TestHeatmapNancolorToggled(NancolorHeatmapMixin, PlotUpdateTestCase):
    """``nancolor`` can differ between a plot's creation and its update.

    Pairing the two traces up and dropping whichever side has no match used
    to leave a stale background (toggled off) or never create one at all
    (toggled on), even though the data trace itself updated correctly.
    """

    def test_update_without_nancolor_still_grows_the_existing_background(self):
        """An update that drops nancolor still has to keep the existing
        background trace in sync, or it goes stale relative to the data."""
        win = self.create_nancolor_heatmap()
        self.update_heatmap(win, [[5, 6]], "appendRow", y=["e"])
        bg_z = self.traces(win)[0]["z"]
        data_z = self.traces(win)[1]["z"]
        self.assertEqual(len(bg_z), len(data_z))
        self.assertEqual(bg_z[2], [0, 0])

    def test_update_adding_nancolor_creates_the_background(self):
        """An update that turns nancolor on for a plot that was created
        without it has to create the background trace, not drop it."""
        win = self.create_heatmap()
        self.update_nancolor_heatmap(win, [[5, 6]], "appendRow", y=["e"])
        traces = self.traces(win)
        self.assertEqual(len(traces), 2)
        background = next(t for t in traces if t.get("showscale") is False)
        data = next(t for t in traces if t.get("showscale") is not False)
        self.assertEqual(data["z"], [[1, 2], [3, 4], [5, 6]])
        self.assertEqual(background["z"], [[0, 0], [0, 0], [0, 0]])

    def test_update_adding_nancolor_inserts_the_background_first(self):
        """Draw the background underneath the data trace."""
        win = self.create_heatmap()
        self.update_nancolor_heatmap(win, [[5, 6]], "appendRow", y=["e"])
        self.assertIs(self.traces(win)[0].get("showscale"), False)

    def test_plain_replace_then_append_preserves_labels(self):
        """A plain replacement leaves one trace with the new axis labels."""
        win = self.create_nancolor_heatmap()
        self.update_heatmap(win, [[9, 10]], "replace", x=["c1", "c2"], y=["one"])
        self.update_heatmap(win, [[5, 6]], "appendRow", y=["e"])
        traces = self.traces(win)
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]["y"], ["one", "e"])

    def test_replace_without_nancolor_removes_the_background_trace(self):
        """A plain 'replace' on a nancolor heatmap drops the background
        entirely instead of keeping it around as a stale all-zero layer --
        'replace' means the caller wants exactly what they just sent."""
        win = self.create_nancolor_heatmap()
        self.update_heatmap(win, [[9, 10]], "replace", x=["c1", "c2"], y=["one"])
        traces = self.traces(win)
        self.assertEqual(len(traces), 1)
        self.assertIsNot(traces[0].get("showscale"), False)
        self.assertEqual(traces[0]["z"], [[9, 10]])


class TestHeatmapHiddenScale(NancolorHeatmapMixin, PlotUpdateTestCase):
    def create_hidden_scale_heatmap(self):
        return self.create_window(
            [
                {
                    "type": "heatmap",
                    "showscale": False,
                    "z": [[1, 2], [3, 4]],
                    "x": ["a", "b"],
                    "y": ["c", "d"],
                }
            ]
        )

    def test_append_preserves_data_when_color_scale_is_hidden(self):
        win = self.create_hidden_scale_heatmap()
        resp = self.update_heatmap(win, [[5, 6]], "appendRow", y=["e"])
        self.assertEqual(resp.code, 200)
        (trace,) = self.traces(win)
        self.assertEqual(trace["z"], [[1, 2], [3, 4], [5, 6]])
        self.assertEqual(trace["y"], ["c", "d", "e"])
        self.assertIs(trace["showscale"], False)

    def test_replace_preserves_data_when_color_scale_is_hidden(self):
        win = self.create_hidden_scale_heatmap()
        resp = self.update_heatmap(win, [[9]], "replace", x=["only"], y=["one"])
        self.assertEqual(resp.code, 200)
        (trace,) = self.traces(win)
        self.assertEqual(trace["z"], [[9]])
        self.assertEqual(trace["x"], ["only"])
        self.assertEqual(trace["y"], ["one"])

    def test_nancolor_updates_when_the_data_scale_is_hidden(self):
        win = self.create_hidden_scale_heatmap()
        for z, y in (([[5, 6]], ["e"]), ([[7, 8]], ["f"])):
            resp = self.update_nancolor_heatmap(win, z, "appendRow", x=["a", "b"], y=y)
            self.assertEqual(resp.code, 200)
        background, data = self.traces(win)
        self.assertEqual(data["z"], [[1, 2], [3, 4], [5, 6], [7, 8]])
        self.assertEqual(background["z"], [[0, 0]] * 4)
        for trace in (background, data):
            self.assertEqual(trace["y"], ["c", "d", "e", "f"])

    def test_line_update_is_rejected_without_changing_heatmap(self):
        import numpy as np
        from unittest.mock import patch
        from visdom import Visdom

        win = self.create_hidden_scale_heatmap()
        before = self.get_win_data(win)
        client = Visdom.__new__(Visdom)
        client.use_preflight_checks = False
        client.offline = False
        with patch.object(client, "_send") as send:
            client.line(
                X=np.array([1, 2]),
                Y=np.array([3, 4]),
                win=win,
                env="main",
                update="append",
                opts={"title": "not a heatmap"},
            )
            self.assertEqual(send.call_args.kwargs["endpoint"], "update")
            payload = send.call_args.args[0]
        resp = self.post_json("/update", payload)
        self.assertEqual(resp.code, 400)
        self.assertEqual(self.get_win_data(win), before)


class TestIndependentHeatmaps(PlotUpdateTestCase):
    def create_independent_heatmaps(self, left_scale, left_z):
        win = self.create_window(
            [
                {
                    "type": "heatmap",
                    "name": "left",
                    "showscale": False,
                    "colorscale": left_scale,
                    "z": left_z,
                    "x": ["a", "b"],
                    "y": ["c", "d"],
                }
            ],
            layout={"title": "independent heatmaps"},
        )
        resp = self.update(
            win,
            [
                {
                    "type": "heatmap",
                    "showscale": True,
                    "colorscale": "Viridis",
                    "z": [[5, 6], [7, 8]],
                    "x": ["a", "b"],
                    "y": ["c", "d"],
                }
            ],
            name="right",
            updateDir="replace",
            append=False,
        )
        self.assertEqual(resp.code, 200)
        return win

    def assert_ambiguous_replace_is_rejected(self, win):
        before = self.get_win_data(win)
        for extra in (
            {},
            {
                "layout": {"title": "must not change"},
                "opts": {"legend": ["same", "same"]},
            },
        ):
            with self.subTest(extra=extra):
                resp = self.update(
                    win,
                    [{"type": "heatmap", "z": [[9]], "x": ["e"], "y": ["f"]}],
                    updateDir="replace",
                    append=False,
                    **extra,
                )
                self.assertEqual(resp.code, 400)
                self.assertEqual(self.get_win_data(win), before)

    def test_hidden_viridis_scale_does_not_make_a_background(self):
        win = self.create_independent_heatmaps("Viridis", [[1, 2], [3, 4]])
        self.assert_ambiguous_replace_is_rejected(win)

        # A named update still selects just the intended independent heatmap.
        left, right = self.traces(win)
        resp = self.update(
            win,
            [{"type": "heatmap", "z": [[9]], "x": ["e"], "y": ["f"]}],
            name="right",
            updateDir="replace",
            append=False,
        )
        self.assertEqual(resp.code, 200)
        traces = self.traces(win)
        self.assertEqual(traces[0], left)
        self.assertEqual(traces[1]["name"], right["name"])
        self.assertEqual(traces[1]["z"], [[9]])

    def test_flat_zero_heatmap_with_different_name_is_not_a_background(self):
        win = self.create_independent_heatmaps(
            [[0, "gray"], [1, "gray"]], [[0, 0], [0, 0]]
        )
        self.assert_ambiguous_replace_is_rejected(win)

    def test_flat_nonzero_heatmap_is_not_a_background_even_with_matching_name(self):
        win = self.create_independent_heatmaps(
            [[0, "gray"], [1, "gray"]], [[1, 2], [3, 4]]
        )
        # The legend may assign the same name to independent traces.
        self.update(win, [], opts={"legend": ["same", "same"]})
        self.assert_ambiguous_replace_is_rejected(win)

    def test_ambiguous_append_does_not_change_either_heatmap(self):
        win = self.create_independent_heatmaps("Viridis", [[1, 2], [3, 4]])
        before = self.get_win_data(win)
        resp = self.update_heatmap(win, [[9, 10]], "appendRow", y=["e"])
        self.assertEqual(resp.code, 400)
        self.assertEqual(self.get_win_data(win), before)

    def test_two_background_like_traces_are_ambiguous(self):
        trace = {
            "type": "heatmap",
            "name": "same",
            "showscale": False,
            "colorscale": [[0, "gray"], [1, "gray"]],
            "z": [[0, 0], [0, 0]],
            "x": ["a", "b"],
            "y": ["c", "d"],
        }
        win = self.create_window([trace, dict(trace)])
        self.assert_ambiguous_replace_is_rejected(win)

    def test_flat_zero_heatmap_with_different_axes_is_not_a_background(self):
        win = self.create_independent_heatmaps(
            [[0, "gray"], [1, "gray"]], [[0, 0], [0, 0]]
        )
        self.update(
            win,
            [{"type": "heatmap", "z": [[1]], "x": ["e"], "y": ["f"]}],
            name="right",
            updateDir="replace",
            append=False,
        )
        self.update(win, [], opts={"legend": ["same", "same"]})
        self.assert_ambiguous_replace_is_rejected(win)


class TestNamedNancolorUpdates(NancolorHeatmapMixin, PlotUpdateTestCase):
    def assert_named_layers(self, win, z, y):
        background, data = self.traces(win)
        self.assertIs(background.get("showscale"), False)
        self.assertEqual(data["z"], z)
        self.assertEqual(background["z"], [[0] * len(row) for row in z])
        for trace in (background, data):
            self.assertEqual(trace["name"], "named")
            self.assertEqual(trace["x"], ["a", "b"])
            self.assertEqual(trace["y"], y)

    def test_two_updates_reuse_named_layers_in_new_window(self):
        win = "named-heatmap"
        for z, y in (([[1, 2]], ["c"]), ([[3, 4]], ["d"])):
            resp = self.update_nancolor_heatmap(
                win, z, "appendRow", x=["a", "b"], y=y, name="named"
            )
            self.assertEqual(resp.code, 200)
        self.assert_named_layers(win, [[1, 2], [3, 4]], ["c", "d"])

    def test_two_updates_reuse_named_layers_after_delete(self):
        win = self.create_heatmap()
        self.assertEqual(self.update(win, [], delete=True).code, 200)
        for z, y in (([[1, 2]], ["c"]), ([[3, 4]], ["d"])):
            resp = self.update_nancolor_heatmap(
                win, z, "appendRow", x=["a", "b"], y=y, name="named"
            )
            self.assertEqual(resp.code, 200)
        self.assert_named_layers(win, [[1, 2], [3, 4]], ["c", "d"])

    def test_two_updates_reuse_named_layers_after_background_insertion(self):
        win = self.create_window(
            [
                {
                    "type": "heatmap",
                    "name": "named",
                    "z": [[1, 2]],
                    "x": ["a", "b"],
                    "y": ["c"],
                }
            ]
        )
        for z, y in (([[3, 4]], ["d"]), ([[5, 6]], ["e"])):
            resp = self.update_nancolor_heatmap(
                win, z, "appendRow", x=["a", "b"], y=y, name="named"
            )
            self.assertEqual(resp.code, 200)
        self.assert_named_layers(win, [[1, 2], [3, 4], [5, 6]], ["c", "d", "e"])

    def test_named_pair_rejects_scatter_target_without_mutating_pane(self):
        win = self.create_scatter(name="s")
        before = self.get_win_data(win)
        for append, direction, opts in (
            (True, "appendRow", {}),
            (False, "replace", {}),
            (True, "appendRow", {"legend": ["renamed"]}),
        ):
            with self.subTest(direction=direction, opts=opts):
                response = self.update(
                    win,
                    [
                        {
                            "type": "heatmap",
                            "z": [[0, 0]],
                            "x": ["a", "b"],
                            "y": ["e"],
                            "showscale": False,
                            "colorscale": [[0, "gray"], [1, "gray"]],
                        },
                        {
                            "type": "heatmap",
                            "z": [[5, 6]],
                            "x": ["a", "b"],
                            "y": ["e"],
                        },
                    ],
                    name="s",
                    append=append,
                    updateDir=direction,
                    layout={"title": "must not change"},
                    opts=opts,
                )
                self.assertEqual(response.code, 400, response.body)
                self.assertEqual(self.get_win_data(win), before)

    def test_new_named_pair_can_be_inserted_beside_scatter(self):
        win = self.create_scatter(name="s")
        original = self.traces(win)[0]
        for z, y in (([[1, 2]], ["c"]), ([[3, 4]], ["d"])):
            response = self.update_nancolor_heatmap(
                win, z, "appendRow", x=["a", "b"], y=y, name="named"
            )
            self.assertEqual(response.code, 200)
        scatter, background, data = self.traces(win)
        self.assertEqual(scatter, original)
        self.assertEqual(background["name"], "named")
        self.assertEqual(data["name"], "named")
        self.assertEqual(background["z"], [[0, 0], [0, 0]])
        self.assertEqual(data["z"], [[1, 2], [3, 4]])

    def test_new_named_pair_does_not_update_unrelated_heatmap(self):
        win = self.create_window(
            [
                {
                    "type": "heatmap",
                    "name": "other",
                    "z": [[9, 9]],
                    "x": ["a", "b"],
                    "y": ["c"],
                }
            ]
        )
        original = self.traces(win)[0]
        for z, y in (([[1, 2]], ["c"]), ([[3, 4]], ["d"])):
            resp = self.update_nancolor_heatmap(
                win, z, "appendRow", x=["a", "b"], y=y, name="named"
            )
            self.assertEqual(resp.code, 200)
        other, background, data = self.traces(win)
        self.assertEqual(other, original)
        self.assertEqual(background["name"], "named")
        self.assertEqual(data["name"], "named")
        self.assertEqual(background["z"], [[0, 0], [0, 0]])
        self.assertEqual(data["z"], [[1, 2], [3, 4]])
        for trace in (background, data):
            self.assertEqual(trace["x"], ["a", "b"])
            self.assertEqual(trace["y"], ["c", "d"])

    def test_new_named_pair_defaults_and_preserves_colorscale(self):
        """An append with no colormap uses the default only for a new trace."""
        win = self.create_heatmap()
        for row, scale, expected in (
            ([1, 2], None, "Viridis"),
            ([3, 4], "Plasma", "Plasma"),
            ([5, 6], None, "Plasma"),
        ):
            response = self.update(
                win,
                [
                    {
                        "type": "heatmap",
                        "z": [[0, 0]],
                        "x": None,
                        "y": None,
                        "showscale": False,
                        "colorscale": [[0, "gray"], [1, "gray"]],
                    },
                    {
                        "type": "heatmap",
                        "z": [row],
                        "x": None,
                        "y": None,
                        "colorscale": scale,
                    },
                ],
                name="named",
                updateDir="appendRow",
                append=True,
            )
            self.assertEqual(response.code, 200, response.body)
            _, background, data = self.traces(win)
            self.assertEqual(data["name"], "named")
            self.assertEqual(data["colorscale"], expected)
            self.assertEqual(background["name"], "named")
            self.assertEqual(background["colorscale"], [[0, "gray"], [1, "gray"]])
        self.assertEqual(data["z"], [[1, 2], [3, 4], [5, 6]])
        self.assertEqual(background["z"], [[0, 0], [0, 0], [0, 0]])

    def test_unnamed_updates_keep_new_background_in_existing_named_group(self):
        win = self.create_window(
            [
                {
                    "type": "heatmap",
                    "name": "named",
                    "z": [[1, 2]],
                    "x": ["a", "b"],
                    "y": ["c"],
                }
            ]
        )
        for z, y in (([[3, 4]], ["d"]), ([[5, 6]], ["e"])):
            resp = self.update_nancolor_heatmap(win, z, "appendRow", x=["a", "b"], y=y)
            self.assertEqual(resp.code, 200)
        self.assert_named_layers(win, [[1, 2], [3, 4], [5, 6]], ["c", "d", "e"])

        self.assertEqual(
            self.update_heatmap(win, [[9]], "replace", x=["only"], y=["one"]).code,
            200,
        )
        (data,) = self.traces(win)
        self.assertEqual(data["name"], "named")
        self.assertEqual(data["z"], [[9]])

    def test_unnamed_update_rejects_mixed_heatmap_and_scatter_selection(self):
        win = self.create_nancolor_heatmap()
        self.assertEqual(
            self.update(
                win,
                [{"type": "scatter", "x": [1], "y": [2]}],
                name="overlay",
                append=True,
            ).code,
            200,
        )
        before = self.get_win_data(win)
        resp = self.update_heatmap(win, [[9]], "replace", x=["e"], y=["f"])
        self.assertEqual(resp.code, 400)
        self.assertEqual(self.get_win_data(win), before)

    def test_named_line_overlay_can_be_added_and_updated(self):
        import numpy as np
        from unittest.mock import patch
        from visdom import Visdom

        win = self.create_nancolor_heatmap()
        original = self.traces(win)
        client = Visdom.__new__(Visdom)
        client.use_preflight_checks = False
        client.offline = False
        with patch.object(client, "_send") as send:
            for x, y in (([1, 2], [3, 4]), ([5], [6])):
                client.line(
                    X=np.array(x),
                    Y=np.array(y),
                    win=win,
                    env="main",
                    update="append",
                    name="overlay",
                )
                self.assertEqual(send.call_args.kwargs["endpoint"], "update")
                payload = send.call_args.args[0]
                self.assertEqual(self.post_json("/update", payload).code, 200)
                self.assertEqual(self.traces(win)[:2], original)

        traces = self.traces(win)
        self.assertEqual(len(traces), 3)
        overlay = traces[2]
        self.assertEqual(overlay["type"], "scatter")
        self.assertEqual(overlay["name"], "overlay")
        self.assertEqual(overlay["x"], [1, 2, 5])
        self.assertEqual(overlay["y"], [3, 4, 6])

    def test_named_replace_keeps_both_layer_names(self):
        win = self.create_heatmap()
        self.assertEqual(self.update(win, [], delete=True).code, 200)
        for z in ([[1, 2]], [[3, 4]]):
            resp = self.update_nancolor_heatmap(
                win, z, "replace", x=["a", "b"], y=["c"], name="named"
            )
            self.assertEqual(resp.code, 200)
        self.assert_named_layers(win, [[3, 4]], ["c"])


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

    def test_a_named_heatmap_recreated_by_an_append_keeps_its_name(self):
        """Every trace was removed, so the append draws the heatmap again. A
        second append under the name has to find it."""
        values = {"type": "heatmap", "x": None, "y": None, "colorscale": None}
        win = self.create_heatmap()
        self.update(win, [], delete=True)
        self.assertEqual(self.traces(win), [])
        for z in ([[1, 2]], [[3, 4]]):
            data = [dict(values, z=z)]
            resp = self.update(win, data, name="b", updateDir="appendRow", append=True)
            self.assertEqual(resp.code, 200)
        [trace] = self.traces(win)
        self.assertEqual(trace["name"], "b")
        self.assertEqual(trace["z"], [[1, 2], [3, 4]])
        self.assertEqual(trace["colorscale"], "Viridis")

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

    def test_first_colour_belongs_to_the_appended_point(self):
        win = self.create_scatter()
        self.assertEqual(self.append_colour(win, "blue").code, 200)
        trace = self.traces(win)[0]
        self.assertEqual(trace["x"], [1, 2, 3])
        self.assertEqual(trace["marker"]["color"], ["#1f77b4", "#1f77b4", "blue"])

    def test_append_rejects_a_null_color_without_changing_the_plot(self):
        win = self.create_coloured_scatter(["red"])
        before = self.get_win_data(win)
        trace = {"type": "scatter", "x": [3], "y": [4], "marker": {"color": None}}
        response = self.update(win, [trace], append=True)
        self.assertEqual(response.code, 400)
        self.assertEqual(self.get_win_data(win), before)

    def test_replace_swaps_the_colours(self):
        win = self.create_coloured_scatter(["red"])
        self.append_colour(win, "blue", append=False)
        self.assertEqual(self.traces(win)[0]["marker"]["color"], ["blue"])

    def test_replace_can_still_clear_the_colour(self):
        win = self.create_coloured_scatter(["red"])
        trace = {"type": "scatter", "x": [3], "y": [4], "marker": {"color": None}}
        self.assertEqual(self.update(win, [trace], append=False).code, 200)
        self.assertIsNone(self.traces(win)[0]["marker"]["color"])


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

    def test_update_accepts_integer_window_id_without_overwriting(self):
        """window() stores win=42 under '42'; /update must match it."""
        win = self.create_window(
            [{"type": "scatter", "x": [1, 2], "y": [10, 20], "name": "t1"}],
            win=42,
            layout={"title": "int_win"},
        )
        self.assertEqual(win, "42")

        append_resp = self.update(
            42,
            [{"type": "scatter", "x": [3], "y": [30], "name": "t1"}],
            append=True,
        )
        self.assertEqual(append_resp.code, 200)
        self.assertEqual(append_resp.body, b"42")
        self.assertEqual(self.traces("42")[0]["x"], [1, 2, 3])

        replace_resp = self.update(
            42,
            [{"type": "scatter", "x": [9], "y": [90], "name": "t1"}],
            append=False,
        )
        self.assertEqual(replace_resp.code, 200)
        self.assertEqual(replace_resp.body, b"42")
        self.assertEqual(self.traces("42")[0]["x"], [9])

    def test_update_rejects_invalid_window_id_types(self):
        for bad_win in ([], {}, True, False, 42.0, 1.5):
            with self.subTest(win=bad_win):
                resp = self.update(bad_win, [{"type": "scatter", "x": [1], "y": [2]}])
                self.assertEqual(resp.code, 400)

    def test_win_data_import_update_and_read_with_integer_window_id(self):
        """/win_data must normalize win=42 so /update and reads share key '42'."""
        pane = {
            "id": "42",
            "type": "plot",
            "title": "imported",
            "content": {
                "data": [{"type": "scatter", "x": [1, 2], "y": [10, 20], "name": "t1"}],
                "layout": {},
            },
        }
        import_resp = self.post_json(
            "/win_data", {"eid": "main", "win": 42, "data": json.dumps(pane)}
        )
        self.assertEqual(import_resp.code, 200)
        self.assertIn("42", self.panes("main"))
        self.assertNotIn(42, self.panes("main"))

        update_resp = self.update(
            42,
            [{"type": "scatter", "x": [3], "y": [30], "name": "t1"}],
            append=True,
        )
        self.assertEqual(update_resp.code, 200)
        self.assertEqual(update_resp.body, b"42")

        for win in (42, "42"):
            read_resp = self.post_json("/win_data", {"eid": "main", "win": win})
            self.assertEqual(read_resp.code, 200)
            loaded = json.loads(read_resp.body)
            self.assertEqual(loaded["content"]["data"][0]["x"], [1, 2, 3])

        self.assertTrue(self.win_exists(42, eid="main"))
        self.assertTrue(self.win_exists("42", eid="main"))

        close_resp = self.close_window(42, eid="main")
        self.assertEqual(close_resp.code, 200)
        self.assertFalse(self.win_exists(42, eid="main"))
        self.assertNotIn("42", self.panes("main"))


if __name__ == "__main__":
    unittest.main()


@pytest.mark.parametrize(
    "direction, update_z, update_x, update_y, expected_z, expected_x, expected_y",
    [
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
            [[7], [8]],
            ["e"],
            ["c", "d"],
            [[1, 2, 7], [3, 4, 8]],
            ["a", "b", "e"],
            ["c", "d"],
        ),
        (
            "prependColumn",
            [[7], [8]],
            ["e"],
            ["c", "d"],
            [[7, 1, 2], [8, 3, 4]],
            ["e", "a", "b"],
            ["c", "d"],
        ),
    ],
)
def test_client_nancolor_directional_updates(
    direction, update_z, update_x, update_y, expected_z, expected_x, expected_y
):
    """Exercise actual client payloads through the HTTP application."""
    import numpy as np
    from unittest.mock import patch
    from visdom import Visdom

    case = PlotUpdateTestCase()
    case.setUp()
    try:
        client = Visdom.__new__(Visdom)
        with patch.object(client, "_send") as send:
            client.heatmap(
                np.array([[1, 2], [3, 4]]),
                env="main",
                opts={
                    "nancolor": "gray",
                    "columnnames": ["a", "b"],
                    "rownames": ["c", "d"],
                },
            )
            payload = send.call_args.args[0]
            assert send.call_args.kwargs["endpoint"] == "events"
            win = case.post_json("/events", payload).body.decode()
            client.heatmap(
                np.array(update_z),
                win=win,
                env="main",
                update=direction,
                opts={
                    "nancolor": "gray",
                    "columnnames": update_x,
                    "rownames": update_y,
                },
            )
            payload = send.call_args.args[0]
            assert send.call_args.kwargs["endpoint"] == "update"
            assert case.post_json("/update", payload).code == 200
        background, data = case.traces(win)
        assert data["z"] == expected_z
        assert background["z"] == [[0] * len(row) for row in expected_z]
        for trace in (background, data):
            assert trace["x"] == expected_x
            assert trace["y"] == expected_y
    finally:
        case.tearDown()


class TestNancolorRecoveryAndValidation(NancolorHeatmapMixin, PlotUpdateTestCase):
    def test_remove_then_append_restores_both_traces(self):
        win = self.create_nancolor_heatmap()
        self.update(win, [], name=None, delete=True)
        self.update_nancolor_heatmap(win, [[5, 6]], "appendRow", y=["e"])
        background, data = self.traces(win)
        self.assertEqual(background["z"], [[0, 0]])
        self.assertEqual(data["z"], [[5, 6]])

    def test_mismatched_update_leaves_both_traces_unchanged(self):
        win = self.create_nancolor_heatmap()
        before = self.traces(win)
        self.update_nancolor_heatmap(win, [[5, 6, 7]], "appendRow", y=["e"])
        self.assertEqual(self.traces(win), before)
