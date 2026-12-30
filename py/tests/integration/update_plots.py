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
``updateDir`` path, and anything else falls through to the trace update, which
matches a labelled scatter's traces by label and any other update's by
position. Every one of those branches is driven here over HTTP.
"""

import unittest
from unittest import mock

import numpy as np
import pytest

import visdom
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


class TestAppendByLabel(PlotUpdateTestCase):
    """A labelled scatter append, sent by the real client.

    A batch only carries the labels in it, so pairing its traces with the
    plot's by position sent a batch holding only "dog" into "cat".
    """

    def client(self, use_preflight_checks=True):
        with (
            mock.patch.object(visdom.Visdom, "_handle_post", return_value=True),
            mock.patch.object(visdom.Visdom, "_start_session_reaper"),
            mock.patch.object(visdom.logger, "warning"),
        ):
            vis = visdom.Visdom(
                use_incoming_socket=False,
                raise_exceptions=True,
                use_preflight_checks=use_preflight_checks,
            )

        def post(url, data=None):
            resp = self.fetch("/" + url.rsplit("/", 1)[1], method="POST", body=data)
            self.assertEqual(resp.code, 200, resp.body)
            return resp.body.decode()

        vis._handle_post = post
        return vis

    def scatter(self, vis, win, labels, x0=0, **kwargs):
        X = np.array([[x0 + i, x0 + i] for i in range(len(labels))], dtype=float)
        return vis.scatter(X, Y=labels, win=win, env="main", **kwargs)

    def xs(self, win):
        return [(t["name"], t["x"]) for t in self.traces(win)]

    def looks(self, win):
        """``name: [(x, color, size) of each point]`` for each trace."""
        looks = {}
        for t in self.traces(win):
            marker = t["marker"]
            colors = marker.get("color") or [None] * len(t["x"])
            columns = (t["x"], colors, marker["size"])
            self.assertEqual(len({len(c) for c in columns}), 1, columns)
            looks[t["name"]] = list(zip(*columns))
        return looks

    RED, GREEN, BLUE = "#ff0000", "#00ff00", "#0000ff"

    def styles(self, k=3, **opts):
        colors = np.array([[255, 0, 0], [0, 255, 0], [0, 0, 255]])[:k]
        return dict(opts, markercolor=colors, markersize=[4, 9, 16][:k])

    def test_a_batch_with_one_class_keeps_the_style_of_that_class(self):
        """Class 1 alone is sent as label number 1, which took class 0's style."""
        for preflight in (True, False):
            for labels in ([0, 1, 1], [0.0, 1.0, 1.0], ["a", "b", "b"]):
                with self.subTest(preflight=preflight, labels=labels):
                    vis = self.client(preflight)
                    win = "style_%s_%s" % (preflight, labels)
                    self.scatter(vis, win, labels, opts=self.styles(2))
                    for x0 in (8, 9):
                        self.scatter(
                            vis,
                            win,
                            labels[2:],
                            x0=x0,
                            update="append",
                            opts=self.styles(2),
                        )
                    first, last = str(labels[0]), str(labels[1])
                    self.assertEqual(
                        self.looks(win),
                        {
                            first: [(0.0, self.RED, 4.0)],
                            last: [(x, self.GREEN, 9.0) for x in (1.0, 2.0, 8.0, 9.0)],
                        },
                    )

    def test_a_longdouble_class_stays_in_one_trace_with_its_style(self):
        vis = self.client()
        labels = np.array([0, 1, 1], dtype=np.longdouble)
        self.scatter(vis, "long", labels, opts=self.styles(2))
        self.scatter(
            vis, "long", labels[2:], x0=9, update="append", opts=self.styles(2)
        )
        self.assertEqual(self.xs("long"), [("0.0", [0.0]), ("1.0", [1.0, 2.0, 9.0])])
        self.assertEqual(self.looks("long")["1.0"][-1], (9.0, self.GREEN, 9.0))

    def test_a_new_class_takes_its_own_style_and_keeps_it(self):
        for labels, new in (([0, 1, 1], 2), (["a", "b", "b"], "c")):
            with self.subTest(new=new):
                vis, win = self.client(), "new_%s" % new
                self.scatter(vis, win, labels, opts=self.styles(2))
                for x0 in (8, 9):
                    self.scatter(
                        vis, win, [new], x0=x0, update="append", opts=self.styles()
                    )
                self.assertEqual(
                    self.looks(win)[str(new)],
                    [(8.0, self.BLUE, 16.0), (9.0, self.BLUE, 16.0)],
                )

    def test_a_class_the_palette_misses_keeps_its_own_style(self):
        vis = self.client()
        self.scatter(vis, "short", [0, 1, 2, 2], opts=self.styles())
        self.scatter(vis, "short", [2], x0=9, update="append", opts=self.styles(2))
        self.assertEqual(self.looks("short")["2"][-1], (9.0, self.BLUE, 16.0))

    def test_a_new_class_the_order_cant_place_takes_the_next_entry(self):
        """These had no color, as only a plot of strings kept their place."""
        for first, new in (
            ([0, 1, 1], 0.5),
            ([0, 1, 1], -1),
            (["0", "1", "1"], "x"),
            ([1, 2, 2], 0),
        ):
            with self.subTest(first=first, new=new):
                vis, win = self.client(), "place_%s_%s" % (first[0], new)
                self.scatter(vis, win, first, opts=self.styles(2))
                batch = [*first, new]
                for x0, labels in ((5, batch), (15, [new, new])):
                    self.scatter(
                        vis, win, labels, x0=x0, update="append", opts=self.styles()
                    )
                self.assertEqual(
                    self.looks(win),
                    {
                        str(first[0]): [(x, self.RED, 4.0) for x in (0.0, 5.0)],
                        str(first[1]): [
                            (x, self.GREEN, 9.0) for x in (1.0, 2.0, 6.0, 7.0)
                        ],
                        str(new): [(x, self.BLUE, 16.0) for x in (8.0, 15.0, 16.0)],
                    },
                )

    def test_the_same_append_twice_gives_the_same_styles(self):
        """The class it added made the palette look too short for the plot."""
        vis = self.client()
        self.scatter(vis, "twice", ["a", "b", "b"], opts=self.styles(2))
        for x0 in (5, 8):
            self.scatter(
                vis,
                "twice",
                ["b", "c", "c"],
                x0=x0,
                update="append",
                opts=self.styles(2),
            )
        looks = self.looks("twice")
        self.assertEqual(looks["b"][2:], [(x, self.GREEN, 9.0) for x in (5.0, 8.0)])
        self.assertEqual(looks["c"], [(x, None, 10) for x in (6.0, 7.0, 9.0, 10.0)])

    def test_a_class_without_an_entry_takes_one_from_a_longer_palette(self):
        for labels, new in (([0, 1, 1], 2), (["a", "b", "b"], "c")):
            with self.subTest(new=new):
                vis, win = self.client(), "grown_%s" % new
                self.scatter(vis, win, labels, opts=self.styles(2))
                for x0, k in ((8, 2), (9, 3)):
                    self.scatter(
                        vis, win, [new], x0=x0, update="append", opts=self.styles(k)
                    )
                self.assertEqual(
                    self.looks(win)[str(new)],
                    [(8.0, None, 10), (9.0, self.BLUE, 16.0)],
                )

    def test_a_class_whose_points_are_all_missing_takes_no_entry(self):
        vis = self.client()
        self.scatter(vis, "nan", ["a", "b", "b"], opts=self.styles(2))
        X = np.array([[np.nan, 1], [8, 8], [9, 9], [9, 9]])
        opts = self.styles()
        vis.scatter(
            X, Y=["c", "d", "d", "d"], win="nan", env="main", update="append", opts=opts
        )
        self.scatter(vis, "nan", ["d"], x0=10, update="append", opts=opts)
        looks = self.looks("nan")
        self.assertEqual(
            looks["d"], [(x, self.BLUE, 16.0) for x in (8.0, 9.0, 9.0, 10.0)]
        )
        self.assertNotIn("c", looks)

    def test_colors_stay_on_their_points_after_an_append_without_colors(self):
        vis = self.client()
        self.scatter(vis, "plain", [1, 2, 2], opts=self.styles(2))
        self.scatter(vis, "plain", [2], x0=8, update="append")
        self.scatter(vis, "plain", [2], x0=9, update="append", opts=self.styles(2))
        self.assertEqual(
            self.looks("plain")["2"],
            [
                (1.0, self.GREEN, 9.0),
                (2.0, self.GREEN, 9.0),
                (8.0, None, 10),
                (9.0, self.GREEN, 9.0),
            ],
        )

    def test_a_marker_from_traceopts_leaves_the_other_classes_alone(self):
        vis = self.client()
        self.scatter(vis, "own", [0, 1, 2, 2], opts=self.styles())
        own = {"plotly": {"1": {"marker": {"color": "red", "size": 33}}}}
        self.scatter(
            vis,
            "own",
            [1, 2, 2, 2],
            x0=6,
            update="append",
            opts=self.styles(traceopts=own),
        )
        looks = self.looks("own")
        self.assertEqual(looks["1"], [(1.0, self.GREEN, 9.0), (6.0, "red", 33)])
        self.assertEqual(
            looks["2"], [(x, self.BLUE, 16.0) for x in (2.0, 3.0, 7.0, 8.0, 9.0)]
        )

    def test_a_size_that_is_not_finite_is_no_entry(self):
        vis = self.client()
        self.scatter(vis, "inf", [0, 1, 2, 2], opts=self.styles())
        for label, sizes in ((1, [np.inf, 5, 7]), (2, [4, 5, np.inf])):
            self.scatter(
                vis,
                "inf",
                [label],
                x0=9,
                update="append",
                opts={"markersize": np.array(sizes)},
            )
        sizes = [t["marker"]["size"] for t in self.traces("inf")]
        self.assertEqual(sizes, [[4.0], [9.0, 5.0], [16.0, 16.0, 16.0]])

    def test_a_malformed_marker_palette_is_refused(self):
        vis = self.client()
        self.scatter(vis, "bad", [1, 2])
        for palette in (
            None,
            [],
            {"color": [1]},
            {"size": [0]},
            {"size": [10**400]},
            {"dash": ["dot"]},
            {"size": [4], "skip": [1]},
        ):
            with self.subTest(palette=palette):
                resp = self.update(
                    "bad",
                    [{"type": "scatter", "x": [5], "y": [6]}],
                    trace_labels=[1],
                    marker_palette=palette,
                )
                self.assertEqual(resp.code, 400)
        self.assertEqual(self.xs("bad"), [("1", [0.0]), ("2", [1.0])])

    def test_a_label_joins_its_trace_whatever_the_legend_named_it(self):
        """With a legend of ["2", "1"], class 1 is the trace named "2"."""
        for preflight in (True, False):
            with self.subTest(preflight=preflight):
                vis, win = self.client(preflight), "swapped_%s" % preflight
                legend = {"legend": ["2", "1"]}
                self.scatter(vis, win, [1, 2], opts=legend)
                self.scatter(vis, win, [1], x0=9, update="append")
                self.scatter(vis, win, [2, 1], x0=7, update="append", opts=legend)
                self.assertEqual(
                    self.xs(win), [("2", [0.0, 9.0, 8.0]), ("1", [1.0, 7.0])]
                )

    def test_a_batch_with_one_class_joins_that_class(self):
        vis = self.client()
        self.scatter(vis, "one", ["cat", "dog"])
        self.scatter(vis, "one", ["dog"], x0=9, update="append")
        self.assertEqual(self.xs("one"), [("cat", [0.0]), ("dog", [1.0, 9.0])])

    def test_a_new_class_becomes_its_own_trace(self):
        vis = self.client()
        self.scatter(vis, "new", ["cat", "dog"])
        self.scatter(vis, "new", ["dog", "bird"], x0=8, update="append")
        self.assertEqual(
            self.xs("new"),
            [("cat", [0.0]), ("dog", [1.0, 8.0]), ("bird", [9.0])],
        )
        self.scatter(vis, "new", ["bird"], x0=5, update="append")
        self.assertEqual(self.xs("new")[2], ("bird", [9.0, 5.0]))

    def test_a_plot_made_with_a_legend_takes_appends_without_it(self):
        vis = self.client()
        self.scatter(vis, "legend", [1, 2], opts={"legend": ["cat", "dog"]})
        self.scatter(vis, "legend", [2], x0=9, update="append")
        self.assertEqual(self.xs("legend"), [("cat", [0.0]), ("dog", [1.0, 9.0])])

    def test_a_legend_sent_with_an_append_names_each_trace_by_its_label(self):
        vis = self.client()
        self.scatter(vis, "sparse", [2, 3])
        self.scatter(
            vis, "sparse", [3], x0=9, update="append", opts={"legend": ["a", "b", "c"]}
        )
        self.assertEqual(self.xs("sparse"), [("b", [0.0]), ("c", [1.0, 9.0])])

    def test_0_based_class_ids_keep_their_traces_in_a_batch_without_0(self):
        vis = self.client()
        self.scatter(vis, "zero", [0, 1, 2])
        self.scatter(vis, "zero", [2], x0=9, update="append")
        self.assertEqual(
            self.xs("zero"), [("0", [0.0]), ("1", [1.0]), ("2", [2.0, 9.0])]
        )

    def test_a_new_class_id_in_a_batch_without_0_gets_its_own_legend_entry(self):
        """The batch is sent as label numbers, which gave class 3 "two"."""
        legend = {"legend": ["zero", "one", "two", "three"]}
        for sent in (True, False):
            with self.subTest(legend_sent=sent):
                vis, win = self.client(), "ids_%s" % sent
                self.scatter(vis, win, [0, 1, 2], opts=legend)
                again = legend if sent else None
                self.scatter(vis, win, [1, 3], x0=8, update="append", opts=again)
                self.assertEqual(
                    self.xs(win),
                    [
                        ("zero", [0.0]),
                        ("one", [1.0, 8.0]),
                        ("two", [2.0]),
                        ("three", [9.0]),
                    ],
                )

    def test_a_new_class_id_in_a_batch_with_0_gets_its_own_legend_entry(self):
        """Not the entry of its place in the batch, which gave class 3 "one"."""
        legend = {"legend": ["zero", "one", "two", "three"]}
        vis = self.client()
        self.scatter(vis, "with_0", [0, 1, 2], opts=legend)
        self.scatter(vis, "with_0", [0, 3], x0=8, update="append", opts=legend)
        self.assertEqual(
            self.xs("with_0"),
            [("zero", [0.0, 8.0]), ("one", [1.0]), ("two", [2.0]), ("three", [9.0])],
        )

    def test_class_0_added_to_a_plot_of_label_numbers_is_named_by_its_value(self):
        """Label number 1 already has legend[0]."""
        legend = {"legend": ["a", "b", "c"]}
        vis = self.client()
        self.scatter(vis, "numbers", [1, 2], opts=legend)
        self.scatter(vis, "numbers", [0, 3], x0=8, update="append", opts=legend)
        self.assertEqual(
            self.xs("numbers"),
            [("a", [0.0]), ("b", [1.0]), ("0", [8.0]), ("c", [9.0])],
        )

    def test_a_new_label_the_legend_cant_place_is_named_by_its_value(self):
        vis = self.client()
        self.scatter(vis, "strings", ["cat", "dog"], opts={"legend": ["Cat", "Dog"]})
        self.scatter(
            vis,
            "strings",
            ["fish"],
            x0=9,
            update="append",
            opts={"legend": ["Cat", "Dog", "Fish"]},
        )
        self.assertEqual(
            self.xs("strings"), [("Cat", [0.0]), ("Dog", [1.0]), ("fish", [9.0])]
        )

    def test_a_legend_set_later_names_class_ids_by_their_ids(self):
        vis = self.client()
        self.scatter(vis, "later", [0, 1])
        self.scatter(vis, "later", [2], x0=9, update="append")
        vis.update_window_opts(
            win="later", env="main", opts={"legend": ["zero", "one", "two"]}
        )
        self.assertEqual(
            self.xs("later"), [("zero", [0.0]), ("one", [1.0]), ("two", [9.0])]
        )

    def test_a_class_after_0_and_1_takes_its_own_legend_entry(self):
        """Class 2 alone is sent as label number 2, which named it "one"."""
        vis = self.client()
        legend = {"legend": ["zero", "one", "two"]}
        self.scatter(vis, "after_1", [0, 1], opts=legend)
        self.scatter(vis, "after_1", [2], x0=9, update="append")
        self.assertEqual(
            self.xs("after_1"), [("zero", [0.0]), ("one", [1.0]), ("two", [9.0])]
        )

    def test_a_legend_set_later_renames_string_labels_as_on_dev(self):
        vis = self.client()
        self.scatter(vis, "renamed", ["cat", "dog"])
        vis.update_window_opts(win="renamed", env="main", opts={"legend": ["C", "D"]})
        self.assertEqual(self.xs("renamed"), [("C", [0.0]), ("D", [1.0])])
        self.scatter(vis, "renamed", ["dog", "eel"], x0=8, update="append")
        self.assertEqual(
            self.xs("renamed"), [("C", [0.0]), ("D", [1.0, 8.0]), ("eel", [9.0])]
        )

    def test_an_append_that_creates_the_plot_keeps_its_labels(self):
        vis = self.client(use_preflight_checks=False)
        self.scatter(vis, "created", [2], update="append")
        self.scatter(vis, "created", [1, 2], x0=8, update="append")
        self.assertEqual(self.xs("created"), [("2", [0.0, 9.0]), ("1", [8.0])])

    def test_a_removed_trace_takes_its_label_with_it(self):
        vis = self.client()
        self.scatter(vis, "removed", [1, 2, 3])
        vis.scatter(None, win="removed", env="main", update="remove", name="2")
        self.scatter(vis, "removed", [3], x0=9, update="append")
        self.assertEqual(self.xs("removed"), [("1", [0.0]), ("3", [2.0, 9.0])])
        self.assertEqual(self.get_win_data("removed")["trace_labels"], [1, 3])

    def test_a_label_joins_a_trace_added_by_name_with_its_name(self):
        vis = self.client()
        self.scatter(vis, "named", [1])
        vis.scatter(
            np.array([[5.0, 5.0]]), win="named", env="main", update="append", name="2"
        )
        self.scatter(vis, "named", [2], x0=9, update="append")
        self.assertEqual(self.xs("named"), [("1", [0.0]), ("2", [5.0, 9.0])])
        self.assertEqual(self.get_win_data("named")["trace_labels"], [1, 2])

    def test_a_new_label_is_named_by_the_legend_the_plot_was_made_with(self):
        """Not "2", which the legend gave label 1."""
        vis = self.client()
        self.scatter(vis, "unsent", [3, 1], opts={"legend": ["2", "1", "3"]})
        self.scatter(vis, "unsent", [1, 2], x0=8, update="append")
        self.assertEqual(
            self.xs("unsent"), [("2", [1.0, 8.0]), ("3", [0.0]), ("1", [9.0])]
        )

    def test_a_label_appended_after_its_trace_was_removed_gets_one_trace(self):
        vis = self.client()
        self.scatter(vis, "gone", [1, 3], opts={"legend": ["2", "1", "3"]})
        vis.scatter(None, win="gone", env="main", update="remove", name="3")
        self.scatter(vis, "gone", [2, 3], x0=8, update="append")
        self.assertEqual(self.xs("gone"), [("2", [0.0]), ("1", [8.0]), ("3", [9.0])])

    def test_a_legend_set_with_update_window_opts_names_traces_by_label(self):
        vis = self.client()
        self.scatter(vis, "opts", [3])
        vis.update_window_opts(win="opts", env="main", opts={"legend": ["2", "1", "3"]})
        self.assertEqual(self.xs("opts"), [("3", [0.0])])
        self.scatter(vis, "opts", [2], x0=9, update="append")
        self.assertEqual(self.xs("opts"), [("3", [0.0]), ("1", [9.0])])

    def test_a_line_appends_to_its_lines(self):
        vis = self.client()
        opts = {"legend": ["train", "val"]}
        vis.line(Y=np.array([[1, 10]]), X=[0], win="line", env="main", opts=opts)
        vis.line(Y=np.array([[2, 20]]), X=[1], win="line", env="main", update="append")
        traces = self.traces("line")
        self.assertEqual([t["name"] for t in traces], ["train", "val"])
        self.assertEqual([t["y"] for t in traces], [[1, 2], [10, 20]])


class TestAppendWithoutLabels(PlotUpdateTestCase):
    """Updates without labels, or to a plot made without them, go by position."""

    def create_pane(self, names, trace_labels=None):
        payload = {
            "eid": "main",
            "win": "w",
            "layout": {},
            "data": [
                {"type": "scatter", "x": [i], "y": [i], "name": n}
                for i, n in enumerate(names)
            ],
        }
        if trace_labels is not None:
            payload["trace_labels"] = trace_labels
        return self.post_json("/events", payload)

    def append(self, *names, **extra):
        data = [
            {"type": "scatter", "x": [9 - i], "y": [0], "name": n}
            for i, n in enumerate(names)
        ]
        return self.update("w", data, append=True, **extra)

    def xs(self):
        return [(t["name"], t["x"]) for t in self.traces("w")]

    def test_entries_without_labels_fill_the_traces_in_order(self):
        self.create_pane(["2", "1"], trace_labels=[1, 2])
        self.append("1")
        self.assertEqual(self.xs(), [("2", [0, 9]), ("1", [1])])

    def test_labels_sent_to_a_plot_made_without_them_fill_the_traces_in_order(self):
        """A plot saved before the client sent labels."""
        self.create_pane(["cat", "dog"])
        self.append("dog", trace_labels=["dog"])
        self.assertEqual(self.xs(), [("cat", [0, 9]), ("dog", [1])])

    def test_unnamed_traces_fill_in_order(self):
        self.create_pane([None, None])
        self.append("2", trace_labels=[2])
        self.assertEqual(self.xs(), [(None, [0, 9]), (None, [1])])

    def test_a_named_update_goes_to_the_trace_of_that_name(self):
        self.create_pane(["2", "1"], trace_labels=[1, 2])
        self.append("1", name="1", trace_labels=[1])
        self.assertEqual(self.xs(), [("2", [0]), ("1", [1, 9])])

    def test_bad_labels_are_refused(self):
        self.create_pane(["a"], trace_labels=[1])
        for labels in ([1, 2], [0], [None], "1", [True]):
            with self.subTest(labels=labels):
                resp = self.append("1", trace_labels=labels)
                self.assertEqual(resp.code, 400)
                self.assertIn("trace_labels", resp.reason)

    def test_bad_labels_are_refused_on_create(self):
        resp = self.create_pane(["a"], trace_labels=[1, 2])
        self.assertEqual(resp.code, 400)
        self.assertIn("trace_labels", resp.reason)

    def test_a_label_twice_in_one_append_is_refused(self):
        """[1, 1] would have paired the second entry with a new trace of label 1."""
        self.create_pane(["a", "b"], trace_labels=[1, 2])
        for labels in ([1, 1], [1, "1"], ["2", 2]):
            with self.subTest(labels=labels):
                resp = self.append("x", "y", trace_labels=labels)
                self.assertEqual(resp.code, 400)
                self.assertIn("distinct", resp.reason)
        self.assertEqual(self.xs(), [("a", [0]), ("b", [1])])
        self.assertEqual(self.get_win_data("w")["trace_labels"], [1, 2])

    def test_a_label_twice_is_refused_on_create(self):
        for labels in ([1, 1], ["a", "a"], [2, "2"]):
            with self.subTest(labels=labels):
                resp = self.create_pane(["a", "b"], trace_labels=labels)
                self.assertEqual(resp.code, 400)
                self.assertIn("distinct", resp.reason)
        self.assertFalse(self.win_exists("w"))

    def test_a_legend_entry_that_isnt_a_string_names_a_new_trace(self):
        """It used to be looked up as a trace name, which raised a 500."""
        self.create_pane(["a"], trace_labels=[1])
        resp = self.append("x", trace_labels=[2], opts={"legend": ["a", ["b"]]})
        self.assertEqual(resp.code, 200)
        self.assertEqual(self.xs(), [("a", [0]), (["b"], [9])])

    def test_a_pane_saved_with_a_label_twice_is_appended_to_in_order(self):
        """No new trace for a label it already holds, whatever the env says."""
        self.create_pane(["a", "b"], trace_labels=[1, 2])
        self._app.state["main"]["jsons"]["w"]["trace_labels"] = [1, 1]
        self.append("x", trace_labels=[1])
        self.assertEqual(self.xs(), [("a", [0, 9]), ("b", [1])])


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
