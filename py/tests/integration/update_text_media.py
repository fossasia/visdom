#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""``POST /update`` for the panes that carry content rather than traces.

``UpdateHandler.update`` dispatches on ``p["type"]`` before it ever looks at
plot data, and the first three branches -- ``text``, ``image_history`` and the
separate ``update_embeddings_packet`` route -- each mutate the pane in a
different shape. Text concatenates, image history appends and moves a cursor,
and embeddings swap ``content["data"]`` while stacking the old value onto
``old_content``. All three are asserted here through a real HTTP round trip.
"""

import unittest

import pytest

from visdom import _opts2layout
from testutils.http import VisdomHTTPTestCase
from testutils.payloads import content_args

pytestmark = pytest.mark.integration


class TestTextUpdate(VisdomHTTPTestCase):
    """Text updates concatenate onto the existing content with ``<br>``."""

    def test_update_appends_after_a_line_break(self):
        win = self.create_text_window(content="hello")
        self.update(win, [{"type": "text", "content": "world"}])
        self.assertEqual(self.get_win_data(win)["content"], "hello<br>world")

    def test_repeated_updates_accumulate(self):
        win = self.create_text_window(content="a")
        self.update(win, [{"content": "b"}])
        self.update(win, [{"content": "c"}])
        self.assertEqual(self.get_win_data(win)["content"], "a<br>b<br>c")

    def test_update_leaves_the_pane_type_alone(self):
        win = self.create_text_window(content="a")
        self.update(win, [{"content": "b"}])
        self.assertEqual(self.get_win_data(win)["type"], "text")


class EmbeddingsTestCase(VisdomHTTPTestCase):
    """Creates a two-point embeddings pane for the selection tests below."""

    def create_embeddings(self, data=None, labels=None):
        content = {
            "data": [[1, 2], [3, 4]] if data is None else data,
            "labels": ["a", "b"] if labels is None else labels,
            "selected": None,
        }
        args = content_args("embeddings", content)
        return self.create_window(args["data"], layout=args["layout"])

    def select_entity(self, win, index):
        return self.update(win, {"update_type": "EntitySelected", "selected": index})

    def select_region(self, win, points):
        return self.update(win, {"update_type": "RegionSelected", "points": points})


class TestEmbeddingsUpdate(EmbeddingsTestCase):
    """``update_embeddings_packet`` handles both selection kinds in place."""

    def test_entity_selection_records_the_index(self):
        win = self.create_embeddings()
        self.select_entity(win, 1)
        self.assertEqual(self.get_win_data(win)["content"]["selected"], 1)

    def test_entity_selection_leaves_the_points_alone(self):
        win = self.create_embeddings()
        self.select_entity(win, 1)
        pane = self.get_win_data(win)
        self.assertEqual(pane["content"]["data"], [[1, 2], [3, 4]])
        self.assertEqual(pane["old_content"], [])

    def test_region_selection_replaces_the_points(self):
        win = self.create_embeddings()
        self.select_region(win, [[5, 6]])
        pane = self.get_win_data(win)
        self.assertEqual(pane["content"]["data"], [[5, 6]])
        self.assertTrue(pane["content"]["has_previous"])

    def test_region_selection_stacks_the_previous_points(self):
        win = self.create_embeddings()
        self.select_region(win, [[5, 6]])
        pane = self.get_win_data(win)
        self.assertEqual(pane["old_content"], [[[1, 2], [3, 4]]])

    def test_region_selection_clears_the_selected_entity(self):
        win = self.create_embeddings()
        self.select_entity(win, 1)
        self.select_region(win, [[5, 6]])
        self.assertIsNone(self.get_win_data(win)["content"]["selected"])

    def test_entity_selection_survives_a_preceding_region_selection(self):
        win = self.create_embeddings()
        self.select_region(win, [[5, 6]])
        self.select_entity(win, 0)
        pane = self.get_win_data(win)
        self.assertEqual(pane["content"]["selected"], 0)
        self.assertTrue(pane["content"]["has_previous"])

    def test_unknown_update_type_is_a_no_op(self):
        win = self.create_embeddings()
        resp = self.update(win, {"update_type": "NothingLikeThis"})
        self.assertEqual(resp.code, 200)
        self.assertEqual(self.get_win_data(win)["content"]["data"], [[1, 2], [3, 4]])


class ImageHistoryTestCase(VisdomHTTPTestCase):
    """Creates a single-frame image history pane and appends frames to it."""

    def create_image_history(self, caption="c0"):
        args = content_args(
            "image_history",
            {"src": "data:image/png;base64,{}".format(caption), "caption": caption},
        )
        return self.create_window(args["data"], layout=args["layout"])

    def append_image(self, win, caption):
        return self.update(
            win,
            [
                {
                    "type": "image_history",
                    "content": {
                        "src": "data:image/png;base64,{}".format(caption),
                        "caption": caption,
                    },
                }
            ],
        )

    def select_image(self, win, index):
        return self.update(win, [{"type": "image_update_selected", "selected": index}])


class TestImageHistoryUpdate(ImageHistoryTestCase):
    """Appends grow ``content`` and drag ``selected`` along with them."""

    def test_append_grows_the_history(self):
        win = self.create_image_history()
        self.append_image(win, "c1")
        pane = self.get_win_data(win)
        self.assertEqual(len(pane["content"]), 2)
        self.assertEqual(pane["content"][1]["caption"], "c1")

    def test_append_selects_the_newest_frame(self):
        win = self.create_image_history()
        self.append_image(win, "c1")
        self.append_image(win, "c2")
        pane = self.get_win_data(win)
        self.assertEqual(len(pane["content"]), 3)
        self.assertEqual(pane["selected"], 2)


class TestImageHistorySelection(ImageHistoryTestCase):
    """``image_update_selected`` clamps the requested index into range.

    The original of this file asserted only that ``selected`` was 0 or 1 after
    an append, which no implementation could fail. The real contract is the
    clamp in ``UpdateHandler.update``.
    """

    def test_selection_moves_the_cursor(self):
        win = self.create_image_history()
        self.append_image(win, "c1")
        self.select_image(win, 0)
        self.assertEqual(self.get_win_data(win)["selected"], 0)

    def test_selection_past_the_end_clamps_to_the_last_frame(self):
        win = self.create_image_history()
        self.append_image(win, "c1")
        self.select_image(win, 99)
        self.assertEqual(self.get_win_data(win)["selected"], 1)

    def test_negative_selection_clamps_to_the_first_frame(self):
        win = self.create_image_history()
        self.append_image(win, "c1")
        self.select_image(win, -5)
        self.assertEqual(self.get_win_data(win)["selected"], 0)

    def test_selection_does_not_change_the_history(self):
        win = self.create_image_history()
        self.append_image(win, "c1")
        self.select_image(win, 0)
        self.assertEqual(len(self.get_win_data(win)["content"]), 2)

    def test_selection_on_a_text_pane_is_rejected(self):
        win = self.create_text_window(content="not an image")
        resp = self.select_image(win, 0)
        self.assertEqual(resp.code, 400)
        self.assertIn(b"win is not image_history", resp.body)

    def test_selection_without_an_index_is_rejected(self):
        win = self.create_image_history()
        resp = self.update(win, [{"type": "image_update_selected"}])
        self.assertEqual(resp.code, 400)
        self.assertIn(b"image slider index must be an integer", resp.body)


class PlotHistoryTestCase(VisdomHTTPTestCase):
    """Creates a plot history pane with ``frames`` frames."""

    @staticmethod
    def frame(title):
        return {
            "data": [{"type": "scatter", "x": [1], "y": [1]}],
            "layout": {"title": title},
        }

    def create_plot_history(self, frames=2):
        win = self.create_window(
            [{"type": "plot_history", "content": self.frame("f0")}]
        )
        for i in range(1, frames):
            self.update(win, [{"type": "plot_history", "content": self.frame(f"f{i}")}])
        return win

    def select_plot(self, win, index):
        return self.update(win, [{"type": "plot_update_selected", "selected": index}])


class TestPlotHistorySelection(PlotHistoryTestCase):
    """``plot_update_selected`` validates and clamps like the image slider."""

    def test_selection_moves_the_cursor(self):
        win = self.create_plot_history()
        self.assertEqual(self.select_plot(win, 0).code, 200)
        self.assertEqual(self.get_win_data(win)["selected"], 0)

    def test_selection_is_clamped_into_range(self):
        win = self.create_plot_history()
        self.select_plot(win, 99)
        self.assertEqual(self.get_win_data(win)["selected"], 1)
        self.select_plot(win, -5)
        self.assertEqual(self.get_win_data(win)["selected"], 0)

    def test_integral_float_index_is_accepted(self):
        win = self.create_plot_history()
        self.assertEqual(self.select_plot(win, 0.0).code, 200)
        self.assertEqual(self.get_win_data(win)["selected"], 0)

    def test_string_index_is_rejected(self):
        win = self.create_plot_history()
        resp = self.select_plot(win, "1")
        self.assertEqual(resp.code, 400)
        self.assertIn(b"plot slider index must be an integer", resp.body)
        self.assertEqual(self.get_win_data(win)["selected"], 1)

    def test_fractional_index_is_rejected(self):
        win = self.create_plot_history()
        self.assertEqual(self.select_plot(win, 0.5).code, 400)

    def test_missing_index_is_rejected(self):
        win = self.create_plot_history()
        resp = self.update(win, [{"type": "plot_update_selected"}])
        self.assertEqual(resp.code, 400)
        self.assertIn(b"plot slider index must be an integer", resp.body)

    def test_selection_on_a_text_pane_is_rejected(self):
        win = self.create_text_window(content="not a plot")
        resp = self.select_plot(win, 0)
        self.assertEqual(resp.code, 400)
        self.assertIn(b"win is not plot_history", resp.body)
        self.assertEqual(self.get_win_data(win)["content"], "not a plot")


class OptsOnlyUpdateTestCase(VisdomHTTPTestCase):
    """``Visdom.update_window_opts`` sends ``layout``/``opts`` and no ``data``.

    ``UpdateHandler`` used to assume every pane's stored content is shaped
    like a plot's (``{"data": [...], "layout": {...}}``), so a title-only
    push crashed for any pane whose content isn't: ``image``/``network``/
    ``hparams`` store a plain dict with no ``data`` key (``KeyError``), and
    ``properties`` stores a plain list (``TypeError``). Text, image_history
    and embeddings crashed one layer deeper, in ``UpdateHandler.update``,
    which indexed ``args["data"]`` unconditionally.
    """

    def push_title(self, win, title):
        return self.update(win, None, opts={"title": title})

    def assert_title_applied(self, win, title):
        resp = self.push_title(win, title)
        self.assertEqual(resp.code, 200, resp.body)
        self.assertEqual(self.get_win_data(win)["title"], title)


class TestPlotLayoutOptions(VisdomHTTPTestCase):
    def test_raw_none_only_title_updates_preserve_legacy_title(self):
        win = self.create_window(
            [{"type": "scatter", "x": [0, 1], "y": [1, 2]}],
            layout={"title": "old", "showlegend": True},
        )
        for title_update in (
            {"text": None},
            {"font": {"size": None}},
            {"text": None, "font": {"size": None}},
        ):
            with self.subTest(title_update=title_update):
                response = self.update(win, None, layout={"title": title_update})
                self.assertEqual(response.code, 200, response.body)
                self.assertEqual(
                    self.get_win_data(win)["content"]["layout"],
                    {"title": "old", "showlegend": True},
                )
        response = self.update(win, None, layout={"title": {}})
        self.assertEqual(response.code, 200, response.body)
        self.assertEqual(self.get_win_data(win)["content"]["layout"]["title"], {})

    def test_raw_layout_replacement_discards_nested_null_fields(self):
        win = self.create_window(
            [{"type": "scatter", "x": [0, 1], "y": [1, 2]}],
            layout={"title": "old"},
        )
        response = self.update(
            win,
            None,
            layout={
                "title": {"text": None, "font": {"size": 18, "color": None}},
                "xaxis": {"title": {"text": None}, "range": [0, 5]},
            },
        )
        self.assertEqual(response.code, 200, response.body)
        self.assertEqual(
            self.get_win_data(win)["content"]["layout"],
            {"title": {"font": {"size": 18}}, "xaxis": {"range": [0, 5]}},
        )

    def test_empty_axis_update_clears_existing_settings(self):
        win = self.create_window(
            [{"type": "scatter", "x": [0, 1], "y": [1, 2]}],
            layout={"xaxis": {"range": [0, 5]}, "showlegend": True},
        )
        response = self.update(win, None, layout={"xaxis": {}})
        assert response.code == 200, response.body
        assert self.get_win_data(win)["content"]["layout"] == {
            "xaxis": {},
            "showlegend": True,
        }

    def test_tight_layout_can_be_disabled_without_dropping_axis_range(self):
        win = self.create_window(
            [{"type": "scatter", "x": [0, 1], "y": [1, 2]}],
            layout=_opts2layout(
                {
                    "tight_layout": True,
                    "xlabel": "epoch",
                    "ylabel": "score",
                    "xtickmin": 0,
                    "xtickmax": 5,
                }
            ),
        )
        for tight in (False, True, False):
            response = self.update(
                win, None, layout=_opts2layout({"tight_layout": tight}, partial=True)
            )
            assert response.code == 200, response.body
            layout = self.get_win_data(win)["content"]["layout"]
            assert layout["xaxis"]["automargin"] is tight
            assert layout["yaxis"]["automargin"] is tight
            assert layout["xaxis"]["range"] == [0, 5]
            assert layout["xaxis"]["title"] == {"text": "epoch"}
            assert layout["margin"] == (
                {"l": 0, "r": 0, "t": 30, "b": 0}
                if tight
                else {"l": 60, "r": 60, "t": 60, "b": 60}
            )

    def test_tick_step_replaces_custom_ticks_and_keeps_axis_range(self):
        custom_ticks = {"tickvals": [0, 3], "ticktext": ["start", "end"]}
        for step in (0, 2):
            with self.subTest(step=step):
                win = self.create_window(
                    [{"type": "scatter", "x": [0, 3], "y": [0, 3]}],
                    layout={
                        "xaxis": {**custom_ticks, "range": [0, 5], "tickmode": "array"},
                        "yaxis": custom_ticks,
                    },
                )
                response = self.update(
                    win, None, layout=_opts2layout({"xtickstep": step}, partial=True)
                )
                assert response.code == 200, response.body
                layout = self.get_win_data(win)["content"]["layout"]
                assert layout["xaxis"] == {"range": [0, 5], "dtick": step}
                assert layout["yaxis"] == custom_ticks

    def test_tight_layout_can_be_disabled_with_a_plotly_axis_override(self):
        win = self.create_window(
            [{"type": "scatter", "x": [0, 1], "y": [1, 2]}],
            layout={"xaxis": {"range": [0, 5], "automargin": True}},
        )
        override = {"title": {"text": "epoch"}}
        opts = {"tight_layout": False, "layoutopts": {"plotly": {"xaxis": override}}}
        response = self.update(win, None, layout=_opts2layout(opts, partial=True))
        assert response.code == 200, response.body
        layout = self.get_win_data(win)["content"]["layout"]
        assert layout["xaxis"] == {
            "range": [0, 5],
            "title": {"text": "epoch"},
            "automargin": False,
        }
        assert layout["yaxis"] == {"automargin": False}
        assert override == {"title": {"text": "epoch"}}

    def test_data_update_reaches_layout_replacement_branch(self):
        win = self.create_window(
            [{"type": "scatter", "x": [0, 1], "y": [1, 2]}],
            layout={"xaxis": {"range": [0, 5]}},
        )
        response = self.update(
            win,
            [{"type": "scatter", "x": [2, 3], "y": [3, 4]}],
            layout={"xaxis": {"title": {"text": "epoch"}}},
            append=False,
        )
        assert response.code == 200, response.body
        content = self.get_win_data(win)["content"]
        assert content["layout"]["xaxis"] == {"title": {"text": "epoch"}}
        assert content["data"][0]["x"] == [2, 3]

    def test_axis_label_update_keeps_range_and_title_font(self):
        win = self.create_window(
            [{"type": "scatter", "x": [0, 1], "y": [1, 2]}],
            layout={
                "showlegend": True,
                "xaxis": {
                    "range": [0, 5],
                    "title": {"text": "step", "font": {"size": 18}},
                },
                "margin": {"l": 5, "r": 10, "t": 15, "b": 20},
            },
        )
        response = self.update(
            win, None, layout={"xaxis": {"title": {"text": "epoch"}}}
        )
        assert response.code == 200, response.body
        layout = self.get_win_data(win)["content"]["layout"]
        assert layout == {
            "showlegend": True,
            "xaxis": {
                "range": [0, 5],
                "title": {"text": "epoch", "font": {"size": 18}},
            },
            "margin": {"l": 5, "r": 10, "t": 15, "b": 20},
        }

    def test_margin_update_keeps_other_sides(self):
        win = self.create_window(
            [{"type": "scatter", "x": [0, 1], "y": [1, 2]}],
            layout={"margin": {"l": 5, "r": 10, "t": 15, "b": 20}},
        )
        response = self.update(win, None, layout={"margin": {"l": 7}})
        assert response.code == 200, response.body
        assert self.get_win_data(win)["content"]["layout"]["margin"] == {
            "l": 7,
            "r": 10,
            "t": 15,
            "b": 20,
        }


class TestOptsOnlyUpdate(
    ImageHistoryTestCase, EmbeddingsTestCase, OptsOnlyUpdateTestCase
):
    def test_text_pane(self):
        win = self.create_text_window(content="hello")
        self.assert_title_applied(win, "new title")

    def test_image_history_pane(self):
        win = self.create_image_history()
        self.assert_title_applied(win, "new title")

    def test_embeddings_pane(self):
        win = self.create_embeddings()
        self.assert_title_applied(win, "new title")

    def test_embeddings_legend_opt_does_not_crash(self):
        """``content["data"]`` is a list for embeddings too, but of raw
        coordinate pairs rather than trace dicts, so the legend-rename loop
        (built for plot traces) must not run against it."""
        win = self.create_embeddings()
        resp = self.update(win, None, opts={"legend": ["renamed"]})
        self.assertEqual(resp.code, 200, resp.body)

    def test_image_pane(self):
        args = content_args("image", {"src": "data:image/png;base64,", "caption": ""})
        win = self.create_window(args["data"], layout=args["layout"])
        self.assert_title_applied(win, "new title")

    def test_properties_pane(self):
        args = content_args(
            "properties", [{"type": "text", "name": "prop", "value": "1"}]
        )
        win = self.create_window(args["data"], layout=args["layout"])
        self.assert_title_applied(win, "new title")

    def test_network_pane(self):
        args = content_args("network", {"nodes": [], "edges": []})
        win = self.create_window(args["data"], layout=args["layout"])
        self.assert_title_applied(win, "new title")

    def test_hparams_pane(self):
        args = content_args("hparams", {"columns": [], "rows": []})
        win = self.create_window(args["data"], layout=args["layout"])
        self.assert_title_applied(win, "new title")

    def test_table_pane(self):
        """Table never crashed here -- its branch in ``update`` never reads
        ``args["data"]`` -- but it silently ignored opts-only updates instead
        of applying them, since it returned before ``update_window`` ran."""
        args = content_args("table", {"headers": ["a", "b"], "rows": [["1", "2"]]})
        win = self.create_window(args["data"], layout=args["layout"])
        self.assert_title_applied(win, "new title")


if __name__ == "__main__":
    unittest.main()
