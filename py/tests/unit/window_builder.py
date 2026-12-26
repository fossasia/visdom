#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for the pane construction helpers in ``server_utils``.

``window()`` is the single dispatch point that turns an ``/events`` payload into
the pane dict the frontend renders, and ``update_window()`` is how every
subsequent ``/update`` mutates it. Both are pure, and both were previously
covered only indirectly through HTTP tests.
"""

import pytest

from visdom.server.handlers.web_handlers import UpdateHandler
from visdom.utils.server_utils import update_window, window

from testutils.payloads import content_args, plot_data, window_args

pytestmark = pytest.mark.unit


def test_command_is_window():
    assert window(window_args())["command"] == "window"


def test_version_defaults_to_one():
    assert window(window_args())["version"] == 1


def test_version_is_taken_from_args():
    assert window(window_args(version=7))["version"] == 7


def test_supplied_win_is_used_as_id():
    assert window(window_args(win="my_win"))["id"] == "my_win"


def test_id_is_stringified():
    assert window(window_args(win=42))["id"] == "42"


@pytest.mark.parametrize(
    "set_win_to_none", [False, True], ids=["absent", "explicit-none"]
)
def test_missing_win_generates_an_id(set_win_to_none):
    args = window_args()
    if set_win_to_none:
        args["win"] = None
    assert window(args)["id"].startswith("window_")


def test_generated_ids_are_unique():
    assert window(window_args())["id"] != window(window_args())["id"]


def test_content_id_distinguishes_rebuilds():
    args = window_args(win="stable")
    assert window(args)["contentID"] != window(args)["contentID"]


def test_opts_populate_presentation_fields():
    p = window(
        window_args(
            opts={
                "title": "Loss",
                "width": 300,
                "height": 200,
                "comment": "run 3",
                "inflate": False,
            }
        )
    )
    assert p["title"] == "Loss"
    assert p["width"] == 300
    assert p["height"] == 200
    assert p["comment"] == "run 3"
    assert p["inflate"] is False


@pytest.mark.parametrize(
    "field,expected",
    [
        ("title", ""),
        ("comment", ""),
        ("inflate", True),
        ("width", None),
        ("height", None),
    ],
)
def test_presentation_defaults(field, expected):
    assert window(window_args())[field] == expected


def test_type_is_plot():
    assert window(window_args())["type"] == "plot"


def test_data_and_layout_are_nested_under_content():
    traces = [plot_data(), plot_data(trace_type="bar")]
    layout = {"title": "t", "showlegend": True}
    p = window(window_args(data=traces, layout=layout))
    assert p["content"]["data"] == traces
    assert p["content"]["layout"] == layout


def test_caption_defaults_to_none():
    assert window(window_args())["content"]["caption"] is None


def test_caption_comes_from_opts():
    assert (
        window(window_args(opts={"caption": "fig 1"}))["content"]["caption"] == "fig 1"
    )


def test_unknown_trace_type_is_still_a_plot():
    assert window(window_args(data=[{"type": "sunburst"}]))["type"] == "plot"


def test_named_type_without_content_is_not_special_cased():
    """``is_visdom_type`` keys off ``content``, not off the type name."""
    p = window(window_args(data=[{"type": "text"}]))
    assert p["type"] == "plot"
    assert p["content"]["data"] == [{"type": "text"}]


@pytest.mark.parametrize(
    "ptype,content",
    [
        ("image_history", "img_0"),
        ("plot_history", {"data": [plot_data()], "layout": {}}),
    ],
)
def test_history_content_is_wrapped_in_a_slider_list(ptype, content):
    p = window(content_args(ptype, content))
    assert p["type"] == ptype
    assert p["content"] == [content]
    assert p["selected"] == 0


def test_slider_shown_by_default():
    assert window(content_args("image_history", "i"))["show_slider"] is True


def test_slider_can_be_hidden():
    p = window(content_args("image_history", "i", opts={"show_slider": False}))
    assert p["show_slider"] is False


@pytest.mark.parametrize(
    "ptype,content",
    [
        ("text", "hello"),
        ("text", "<b>bold</b> & <i>italic</i>"),
        ("image", "data:image/png;base64,AAA"),
        ("properties", [{"type": "number", "name": "lr", "value": "0.1"}]),
    ],
)
def test_simple_content_is_stored_verbatim(ptype, content):
    p = window(content_args(ptype, content))
    assert p["type"] == ptype
    assert p["content"] == content


def test_no_slider_keys_on_simple_panes():
    p = window(content_args("text", "hello"))
    assert "selected" not in p
    assert "show_slider" not in p


@pytest.fixture
def network_content():
    return {"nodes": [{"id": 0}], "edges": []}


def test_network_type_and_content(network_content):
    p = window(content_args("network", network_content))
    assert p["type"] == "network"
    assert p["content"] == network_content


def test_network_label_and_direction_defaults(network_content):
    p = window(content_args("network", network_content))
    assert p["directed"] is False
    assert p["showEdgeLabels"] == "hover"
    assert p["showVertexLabels"] == "hover"


def test_network_opts_override_defaults(network_content):
    p = window(
        content_args(
            "network",
            network_content,
            opts={
                "directed": True,
                "showEdgeLabels": True,
                "showVertexLabels": False,
            },
        )
    )
    assert p["directed"] is True
    assert p["showEdgeLabels"] is True
    assert p["showVertexLabels"] is False


@pytest.fixture
def embeddings_content():
    return {"data": [[0.0, 1.0]], "labels": ["a"]}


def test_embeddings_type_and_content(embeddings_content):
    p = window(content_args("embeddings", embeddings_content))
    assert p["type"] == "embeddings"
    assert p["content"]["data"] == [[0.0, 1.0]]


def test_embeddings_history_starts_empty(embeddings_content):
    assert window(content_args("embeddings", embeddings_content))["old_content"] == []


@pytest.mark.parametrize("stale_flag", [False, True])
def test_embeddings_has_previous_is_always_reset(embeddings_content, stale_flag):
    """A stale flag from the client must not survive pane construction."""
    content = dict(embeddings_content, has_previous=stale_flag)
    assert (
        window(content_args("embeddings", content))["content"]["has_previous"] is False
    )


@pytest.fixture
def plot_pane():
    return window(window_args(layout={"title": "old", "showlegend": False}))


def test_layout_keys_are_merged(plot_pane):
    update_window(plot_pane, {"layout": {"title": "new"}})
    assert plot_pane["content"]["layout"]["title"] == "new"


def test_unmentioned_layout_keys_survive(plot_pane):
    update_window(plot_pane, {"layout": {"title": "new"}})
    assert plot_pane["content"]["layout"]["showlegend"] is False


def test_new_layout_keys_are_added(plot_pane):
    update_window(plot_pane, {"layout": {"xaxis": {"type": "log"}}})
    assert plot_pane["content"]["layout"]["xaxis"] == {"type": "log"}


@pytest.fixture
def scene_pane():
    scene = {
        "xaxis": {"title": {"text": "x"}, "range": [0, 10]},
        "zaxis": {"title": {"text": "depth"}},
        "aspectmode": "cube",
    }
    return window(window_args(layout={"title": "3d", "scene": scene}))


def test_scene_update_keeps_the_title_and_range_of_the_axis_it_names(scene_pane):
    update_window(
        scene_pane, {"layout": {"scene": {"xaxis": {"showticklabels": False}}}}
    )
    scene = scene_pane["content"]["layout"]["scene"]
    assert scene["xaxis"] == {
        "title": {"text": "x"},
        "range": [0, 10],
        "showticklabels": False,
    }
    assert scene["zaxis"] == {"title": {"text": "depth"}}
    assert scene["aspectmode"] == "cube"


def test_scene_update_drops_the_tick_count_of_the_step_it_replaces(scene_pane):
    title = scene_pane["content"]["layout"]["scene"]["zaxis"]["title"]
    axis = {"range": [0, 10], "dtick": 5, "nticks": 2}
    update_window(scene_pane, {"layout": {"scene": {"zaxis": axis}}})
    assert scene_pane["content"]["layout"]["scene"]["zaxis"]["nticks"] == 2

    args = {"layout": {"scene": {"zaxis": {"range": [0, 10], "dtick": 0}}}}
    update_window(scene_pane, args)
    assert scene_pane["content"]["layout"]["scene"]["zaxis"] == {
        "title": title,
        "range": [0, 10],
        "dtick": 0,
    }


def test_scene_update_is_ignored_on_a_2d_pane(plot_pane):
    update_window(
        plot_pane, {"layout": {"scene": {"xaxis": {"showticklabels": False}}}}
    )
    assert "scene" not in plot_pane["content"]["layout"]


@pytest.mark.parametrize(
    "scene, noop",
    [
        ({"aspectmode": "cube"}, True),
        ({"zaxis": {"title": {"text": "depth"}}}, True),
        ({"xaxis": {"range": [0, 10]}}, True),
        ({"xaxis": {"showticklabels": False}}, False),
        # a null for a key the scene does not have still adds that key
        ({"camera": None}, False),
    ],
)
def test_noop_check_agrees_with_the_scene_merge(scene_pane, scene, noop):
    args = {"layout": {"scene": scene}}
    assert UpdateHandler.window_args_are_noops(scene_pane, args) is noop


def test_scene_update_on_a_2d_pane_is_a_noop(plot_pane):
    args = {"layout": {"scene": {"xaxis": {"showticklabels": False}}}}
    assert UpdateHandler.window_args_are_noops(plot_pane, args) is True


@pytest.fixture
def bare_3d_pane():
    """A 3D pane made with an empty layout, as ``plotlyplot`` allows."""
    trace = {"type": "scatter3d", "x": [1], "y": [2], "z": [3]}
    return window(window_args(data=[trace], layout={}))


def test_scene_update_creates_the_scene_of_a_bare_3d_pane(bare_3d_pane):
    args = {"layout": {"scene": {"xaxis": {"showticklabels": False}}}}
    assert UpdateHandler.window_args_are_noops(bare_3d_pane, args) is False
    update_window(bare_3d_pane, args)
    scene = bare_3d_pane["content"]["layout"]["scene"]
    assert scene == {"xaxis": {"showticklabels": False}}


@pytest.mark.parametrize("args", [{"layout": {"title": None}}, {}])
def test_layout_is_left_alone(plot_pane, args):
    update_window(plot_pane, args)
    assert plot_pane["content"]["layout"]["title"] == "old"


@pytest.fixture
def titled_pane():
    return window(window_args(opts={"title": "old"}))


def test_opts_are_written_to_the_pane_root(titled_pane):
    update_window(titled_pane, {"opts": {"title": "new", "width": 500}})
    assert titled_pane["title"] == "new"
    assert titled_pane["width"] == 500


def test_none_opt_values_are_ignored(titled_pane):
    update_window(titled_pane, {"opts": {"title": None}})
    assert titled_pane["title"] == "old"


def test_caption_is_routed_into_content(titled_pane):
    """``caption`` lives beside the plot data, not at the pane root."""
    update_window(titled_pane, {"opts": {"caption": "fig 2"}})
    assert titled_pane["content"]["caption"] == "fig 2"
    assert "caption" not in {k: v for k, v in titled_pane.items() if k != "content"}


def test_caption_is_skipped_when_content_is_not_a_dict():
    text_pane = window(content_args("text", "hello"))
    update_window(text_pane, {"opts": {"caption": "ignored"}})
    assert text_pane["content"] == "hello"


@pytest.mark.parametrize("args", [{"opts": {"title": "a"}}, {}])
def test_version_is_left_to_the_caller(titled_pane, args):
    """``update_window`` merges fields; it does not sequence the broadcast.

    Only some updates reach this helper -- ``UpdateHandler.update()`` returns
    before it for text, image_history, plot_history and table panes -- so
    bumping here left those types stuck at version 1 and made the frontend
    reload the whole environment on every update. The counter now moves in
    ``UpdateHandler.update_packet()``; see ``unit/pane_versions.py``.
    """
    update_window(titled_pane, args)
    assert titled_pane["version"] == 1


def test_returns_the_same_pane_object(titled_pane):
    assert update_window(titled_pane, {}) is titled_pane


@pytest.fixture
def two_trace_pane():
    return window(window_args(data=[plot_data(name="train"), plot_data(name="val")]))


def trace_names(pane):
    return [d.get("name") for d in pane["content"]["data"]]


@pytest.mark.parametrize(
    "legend,expected",
    [
        (["a", "b"], ["a", "b"]),
        (["a"], ["a", "val"]),
        (["a", "b", "c"], ["a", "b"]),
    ],
)
def test_legend_renames_traces_positionally(two_trace_pane, legend, expected):
    update_window(two_trace_pane, {"opts": {"legend": legend}})
    assert trace_names(two_trace_pane) == expected


@pytest.mark.parametrize(
    "name,legend,expected",
    [
        ("val", ["renamed"], ["train", "renamed"]),
        ("val", [], ["train", "val"]),
        ("missing", ["x"], ["train", "val"]),
    ],
)
def test_named_update_targets_one_trace(two_trace_pane, name, legend, expected):
    update_window(two_trace_pane, {"name": name, "opts": {"legend": legend}})
    assert trace_names(two_trace_pane) == expected


@pytest.mark.parametrize("name", [None, "val"])
def test_none_legend_leaves_trace_names_alone(two_trace_pane, name):
    update_window(two_trace_pane, {"name": name, "opts": {"legend": None}})
    assert trace_names(two_trace_pane) == ["train", "val"]


@pytest.mark.parametrize("legend", ["ab", 3, {"a": 1}])
def test_non_sequence_legend_is_ignored(two_trace_pane, legend):
    update_window(two_trace_pane, {"opts": {"legend": legend}})
    assert trace_names(two_trace_pane) == ["train", "val"]


def test_none_legend_does_not_block_other_opts(two_trace_pane):
    update_window(two_trace_pane, {"opts": {"legend": None, "title": "t"}})
    assert two_trace_pane["title"] == "t"


@pytest.mark.parametrize("legend", ["ab", 3, True, {"a": 1}])
def test_invalid_legend_is_not_stored_on_the_pane(two_trace_pane, legend):
    update_window(two_trace_pane, {"opts": {"legend": legend, "title": "t"}})
    assert "legend" not in two_trace_pane
    assert two_trace_pane["title"] == "t"


def test_valid_legend_is_stored_on_the_pane(two_trace_pane):
    update_window(two_trace_pane, {"opts": {"legend": ["a", "b"]}})
    assert two_trace_pane["legend"] == ["a", "b"]


@pytest.mark.parametrize("name", [None, "val"])
@pytest.mark.parametrize("legend", ["ab", 3, True, {"a": 1}])
def test_legend_renames_nothing_is_safe_for_invalid_legends(
    two_trace_pane, legend, name
):
    args = {"name": name, "opts": {"legend": legend}}
    assert UpdateHandler.legend_renames_nothing(two_trace_pane, args)
    update_window(two_trace_pane, args)
    assert trace_names(two_trace_pane) == ["train", "val"]


@pytest.mark.parametrize("legend", ["ab", 3, True, {"a": 1}])
def test_invalid_legend_is_a_noop_even_when_already_on_the_pane(two_trace_pane, legend):
    two_trace_pane["legend"] = legend
    assert UpdateHandler.window_args_are_noops(
        two_trace_pane, {"opts": {"legend": legend}}
    )
