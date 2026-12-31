#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Matching a labelled scatter append to the traces of its labels.

The client sends the label of each trace as ``trace_labels``, and the pane
keeps them. Only an update that sends labels, to a pane that holds them, is
matched by label; everything else is matched by position, as before.
"""

import numpy as np
import pytest

from visdom import _label_key
from visdom.utils.server_utils import (
    label_base,
    label_trace_name,
    labelled_update,
    later_labels,
    legend_names,
    pair_by_label,
    pane_labels,
    marker_palette_ok,
    palette_places,
    trace_labels_ok,
    update_window,
    window,
)

pytestmark = pytest.mark.unit


def pane(names, labels=None, legend=None):
    args = {
        "win": "w",
        "eid": "main",
        "data": [{"type": "scatter", "x": [0], "y": [0], "name": n} for n in names],
        "layout": {},
        "opts": {} if legend is None else {"legend": legend},
    }
    if labels is not None:
        args["trace_labels"] = labels
    return window(args)


def append(labels, legend=None, name=None):
    args = {
        "data": [{"type": "scatter", "x": [1], "y": [1]} for _ in labels],
        "trace_labels": list(labels),
        "opts": {} if legend is None else {"legend": legend},
    }
    if name is not None:
        args["name"] = name
    return args


def names(p):
    return [d["name"] for d in p["content"]["data"]]


@pytest.mark.parametrize(
    "labels, ok",
    [
        ([1, 2], True),
        (["cat", "1"], True),
        ([3, "dog"], True),
        ([1], False),
        ([1, 2, 3], False),
        ([0, 1], False),
        ([-1, 1], False),
        ([True, 1], False),
        ([1.0, 2], False),
        ([None, 1], False),
        ([1, 1], False),
        (["cat", "cat"], False),
        ([1, "1"], False),
        (["2", 2], False),
        (["1", "01"], True),
        ([1, "1.0"], True),
        ([[1], 2], False),
        ("12", False),
        ({"a": 1, "b": 2}, False),
        (None, False),
    ],
)
def test_trace_labels_give_one_number_or_string_per_entry(labels, ok):
    assert trace_labels_ok(labels, [{}, {}]) is ok


def test_trace_labels_need_a_data_list():
    assert trace_labels_ok([1], None) is False


def test_a_label_joins_the_trace_holding_it():
    assert pair_by_label([1, 2], [2]) == [1]
    assert pair_by_label([1, 2], [2, 1]) == [1, 0]
    assert pair_by_label(["cat", "dog"], ["dog"]) == [1]


def test_a_label_the_pane_lacks_is_a_new_trace():
    assert pair_by_label([1, 2], [3, 1]) == [None, 0]
    assert pair_by_label([], [1]) == [None]


def test_a_label_number_is_the_same_label_as_its_digits():
    """0-based class ids send values while a batch has 0, numbers once it hasn't."""
    assert pair_by_label(["0", "1", "2"], [2]) == [2]
    assert pair_by_label([2], ["2"]) == [0]


def test_a_trace_without_a_label_is_never_matched():
    assert pair_by_label([None, 1], [1, 2]) == [1, None]


@pytest.mark.parametrize("labels", [[1, 2, 1], [1, 2, "1"], ["a", None, "a"]])
def test_a_pane_holding_a_label_twice_is_not_labelled(labels):
    """A saved env edited by hand: matched by position, never a new trace."""
    p = pane(["a", "b", "c"])
    p["trace_labels"] = labels
    assert pane_labels(p) is None


def test_a_pane_may_hold_several_traces_without_labels():
    p = pane(["a", "b", "c"])
    p["trace_labels"] = [None, 1, None]
    assert pane_labels(p) == [None, 1, None]


def test_a_pane_is_not_created_with_a_label_twice():
    assert "trace_labels" not in pane(["a", "b"], [1, 1])
    assert "trace_labels" not in pane(["a", "b"], [1, "1"])


def test_the_pane_keeps_the_labels_it_was_created_with():
    assert pane(["2", "1"], [1, 2])["trace_labels"] == [1, 2]


def test_a_labelled_pane_keeps_its_creation_legend():
    assert pane(["b"], [2], legend=["a", "b"])["legend"] == ["a", "b"]


def test_a_pane_without_labels_doesnt_keep_its_legend():
    """As on dev: only an update writes ``legend`` onto such a pane."""
    assert "legend" not in pane(["a", "b"], legend=["a", "b"])


@pytest.mark.parametrize(
    "first, base",
    [
        ([1, 2], 1),
        ([2, 5], 1),
        (["1", "2"], 1),
        (["0", "1", "2"], 0),
        (["0"], 0),
        (["0", "2"], None),
        (["0", "1", "10"], None),
        (["1", "5"], None),
        (["-1", "0"], None),
        (["cat", "dog"], None),
        ([2, 3, "cat"], None),
    ],
)
def test_the_first_call_says_where_the_legend_starts(first, base):
    assert label_base(first) == base
    assert pane([str(label) for label in first], first)["first_labels"] == first


LEGEND = ["a", "b", "c", "d"]


@pytest.mark.parametrize(
    "first, labels, expected",
    [
        ([1, 2], [2, "2", 4, 5, "0"], ["b", "b", "d", None, None]),
        ([2, 5], [1, 3], ["a", "c"]),
        (["0", "1", "2"], [3, "3", "0", 1], ["d", "d", "a", "b"]),
        (["1", "2"], ["3", 3], ["c", "c"]),
        (["0", "2"], [2, "2", 1, 3], ["b", "b", None, None]),
        (["cat", "dog"], ["dog", "fish"], ["b", None]),
        (["0", "1"], ["03", "-1", "1.0", "1_0", "٣", True, None], [None] * 7),
        ([1, 2], ["+1", " 1", "01", "", "1" * 400, 2.0], [None] * 6),
    ],
    ids=[
        "label numbers",
        "label numbers with gaps",
        "class ids from 0",
        "digits from 1",
        "ids with gaps",
        "strings",
        "not class ids",
        "not label numbers",
    ],
)
def test_a_label_is_named_by_the_entry_its_plot_gave_it(first, labels, expected):
    p = pane([str(label) for label in first], first)
    assert legend_names(p, labels, LEGEND) == expected


def test_a_pane_without_first_labels_places_nothing():
    """A pane saved before the plot kept them, or edited by hand."""
    p = pane(["1", "2"], [1, 2])
    del p["first_labels"]
    assert legend_names(p, [1, 2], LEGEND) == [None, None]


def test_no_legend_places_nothing():
    assert legend_names(pane(["1"], [1]), [1], None) == [None]


@pytest.mark.parametrize(
    "legend_name, sent, name",
    [
        ("b", True, "b"),
        ("b", False, "b"),
        (None, True, "3"),
        (None, False, "client"),
    ],
)
def test_a_new_trace_is_named_by_its_legend_entry_or_its_value(legend_name, sent, name):
    """A client sending a legend names a trace by its place in that call only."""
    assert label_trace_name(3, {"name": "client"}, legend_name, sent) == name


def test_a_new_label_joins_a_trace_added_by_name_with_its_name():
    """Rather than add a second trace of that name."""
    idxs = pair_by_label([1, None], [2], ["a", "b"], ["b"])
    assert idxs == [1]


def test_a_trace_with_a_label_is_not_joined_by_name():
    assert pair_by_label([1, 2], [3], ["a", "b"], ["b"]) == [None]


def test_a_trace_added_by_name_is_joined_once():
    assert pair_by_label([None], [2, 3], ["b"], ["b", "b"]) == [0, None]


@pytest.mark.parametrize("name", [["b"], {"b": 1}, None, 2])
def test_only_string_names_are_matched(name):
    """A raw request may name a trace or a legend entry with a list or object."""
    assert pair_by_label([None, 1], [2], [name, "a"], [name]) == [None]


@pytest.mark.parametrize("labels", [None, [1], [0, 1], "12"])
def test_a_pane_keeps_no_labels_unless_one_per_trace_was_sent(labels):
    assert "trace_labels" not in pane(["a", "b"], labels)


def test_a_labelled_update_reads_the_panes_labels():
    p = pane(["2", "1"], [1, 2])
    assert labelled_update(p, append([1])) == [1, 2]


@pytest.mark.parametrize(
    "p, args",
    [
        (pane(["a", "b"]), append([1])),
        (pane(["a", "b"], [1, 2]), {"data": [{"x": [1]}]}),
        (pane(["a", "b"], [1, 2]), append([1, 2], name="a")),
        (pane(["a", "b"], [1, 2]), dict(append([1]), trace_labels=[1, 2])),
    ],
    ids=["pane without labels", "update without", "named update", "bad labels"],
)
def test_anything_else_is_not_a_labelled_update(p, args):
    assert labelled_update(p, args) is None


def test_a_pane_whose_labels_fell_out_of_step_is_not_labelled():
    p = pane(["a", "b"], [1, 2])
    p["content"]["data"].append({"name": "c"})
    assert labelled_update(p, append([1])) is None


def test_a_legend_renames_each_trace_by_its_label_number():
    """A scatter created from labels 2 and 3 holds them out of position."""
    p = pane(["2", "3"], [2, 3])
    update_window(p, append([2, 3], legend=["a", "b", "c"]))
    assert names(p) == ["b", "c"]


def test_a_legend_renames_traces_the_update_has_no_points_for():
    p = pane(["1", "2"], [1, 2])
    update_window(p, append([1], legend=["a", "b"]))
    assert names(p) == ["a", "b"]


def test_a_legend_leaves_traces_past_its_end_and_label_values_alone():
    p = pane(["2", "3"], [2, 3])
    p["content"]["data"].append({"name": "cat"})
    p["trace_labels"] = [2, 3, "cat"]
    update_window(p, append([2], legend=["a", "b"]))
    assert names(p) == ["b", "3", "cat"]


def test_a_legend_renames_class_ids_from_0_by_their_ids():
    """Class 3 came in a batch without 0, so it was sent as label number 3."""
    p = pane(["0", "1", "2"], ["0", "1", "2"])
    p["content"]["data"].append({"name": "3"})
    p["trace_labels"] = ["0", "1", "2", 3]
    update_window(p, {"opts": {"legend": LEGEND}})
    assert names(p) == LEGEND


def test_a_legend_renames_other_labels_in_the_order_they_were_drawn():
    """As on dev, and a label added since keeps its name."""
    p = pane(["cat", "dog"], ["cat", "dog"])
    p["content"]["data"].append({"name": "ant"})
    p["trace_labels"] = ["cat", "dog", "ant"]
    update_window(p, {"opts": {"legend": LEGEND}})
    assert names(p) == ["a", "b", "ant"]


def test_a_legend_alone_renames_a_labelled_pane_by_label():
    """``update_window_opts(legend=...)``: renaming by position put "a" on label 2."""
    p = pane(["2", "3"], [2, 3])
    update_window(p, {"opts": {"legend": ["a", "b", "c"]}})
    assert names(p) == ["b", "c"]


def test_a_legend_leaves_a_trace_added_by_name_alone():
    p = pane(["1", "extra"], [1, 2])
    p["trace_labels"] = [1, None]
    update_window(p, {"opts": {"legend": ["a", "b"]}})
    assert names(p) == ["a", "extra"]


def test_a_legend_on_a_pane_without_labels_still_renames_by_position():
    p = pane(["2", "3"])
    update_window(p, append([2, 3], legend=["a", "b", "c"]))
    assert names(p) == ["a", "b"]


# ---------------------------------------------------------------- client ----


def sent(capture_send, call):
    return capture_send(call)["payload"]


XY = np.array([[0.0, 0.0], [1.0, 1.0], [2.0, 2.0]])


def test_scatter_sends_the_label_number_of_each_trace(capture_send):
    msg = sent(capture_send, lambda v: v.scatter(XY, Y=[3, 1, 3]))
    assert msg["trace_labels"] == [1, 3]
    assert [d["name"] for d in msg["data"]] == ["1", "3"]


def test_scatter_sends_label_numbers_under_a_legend(capture_send):
    msg = sent(
        capture_send, lambda v: v.scatter(XY, Y=[2, 1, 2], opts={"legend": ["2", "1"]})
    )
    assert msg["trace_labels"] == [1, 2]
    assert [d["name"] for d in msg["data"]] == ["2", "1"]


@pytest.mark.parametrize(
    "Y, labels",
    [
        (["dog", "cat", "dog"], ["cat", "dog"]),
        ([0, 1, 2], ["0", "1", "2"]),
        ([0.0, 1.0, 1.5], ["0", "1", "1.5"]),
        ([True, False, True], ["False", "True"]),
    ],
    ids=["strings", "0-based ints", "floats", "bools"],
)
def test_scatter_sends_label_values_as_strings(capture_send, Y, labels):
    msg = sent(capture_send, lambda v: v.scatter(XY, Y=Y))
    assert msg["trace_labels"] == labels


def test_scatter_sends_labels_on_an_append(capture_send):
    msg = sent(
        capture_send,
        lambda v: v.scatter(XY[:1], Y=[2], win="w", update="append"),
    )
    assert msg["trace_labels"] == [2]


@pytest.mark.parametrize(
    "call",
    [
        lambda v: v.scatter(XY),
        lambda v: v.scatter(XY, Y=[1, 1, 1], name="train"),
        lambda v: v.scatter(XY, Y=[1, 2, 1], opts={"store_history": True}),
    ],
    ids=["no labels", "named", "plot history"],
)
def test_scatter_sends_no_labels_without_labelled_traces(capture_send, call):
    msg = sent(capture_send, call)
    assert "trace_labels" not in msg


def test_line_sends_the_number_of_each_line(capture_send):
    msg = sent(capture_send, lambda v: v.line(Y=np.array([[1, 2], [3, 4]])))
    assert msg["trace_labels"] == [1, 2]


@pytest.mark.parametrize("dtype", [np.float16, np.float32, np.float64, np.longdouble])
def test_a_whole_float_label_is_the_same_label_in_any_dtype(capture_send, dtype):
    """``np.longdouble.item()`` stays a NumPy scalar, which gave "1.0"."""
    Y = np.array([0, 1, 1], dtype=dtype)
    msg = sent(capture_send, lambda v: v.scatter(XY, Y=Y))
    assert msg["trace_labels"] == ["0", "1"]


def test_a_fractional_label_is_the_same_label_as_a_longdouble(capture_send):
    Y = np.array([0.1, 0.25, 0.1])
    for labels in (Y, Y.astype(np.longdouble)):
        msg = sent(capture_send, lambda v: v.scatter(XY, Y=labels))
        assert msg["trace_labels"] == ["0.1", "0.25"]


def test_a_longdouble_no_float_equals_has_a_label_of_its_own():
    """Both print "0.1" where a longdouble holds more digits than a float."""
    tenth = np.longdouble(1) / 10
    same = bool(tenth == np.longdouble(0.1))
    assert _label_key(np.longdouble(0.1)) == _label_key(0.1) == "0.1"
    assert (_label_key(tenth) == "0.1") is same


@pytest.mark.skipif(
    np.finfo(np.longdouble).max == np.finfo(float).max, reason="longdouble is a float"
)
def test_a_longdouble_too_large_for_a_float_has_a_label():
    big = np.longdouble("1e4900")
    assert _label_key(big) != _label_key(big * 2)
    assert _label_key(np.longdouble(2) ** 63 + 1) == str(2**63 + 1)


@pytest.mark.parametrize("value", [float("inf"), float("nan")])
def test_a_label_that_is_not_finite_is_its_own_name(value):
    assert _label_key(value) == str(value)


COLORS = np.array([[255, 0, 0], [0, 255, 0]])
PALETTE = {"color": ["#ff0000", "#00ff00"], "size": [4.0, 9.0]}


def test_an_append_sends_the_palette_it_was_given(capture_send):
    opts = {"markercolor": COLORS, "markersize": [4, 9]}
    msg = sent(
        capture_send,
        lambda v: v.scatter(XY[:1], Y=[1], win="w", update="append", opts=opts),
    )
    assert msg["marker_palette"] == PALETTE


@pytest.mark.parametrize(
    "Y, kwargs",
    [
        ([1, 1, 1], {}),
        ([1, 1], {"update": "append"}),
        ([1, 1, 1], {"update": "append", "name": "a"}),
        (None, {"update": "append"}),
        (
            [1, 1, 1],
            {"update": "append", "traceopts": {"1": {"marker": {"size": 3}}}},
        ),
    ],
    ids=["create", "per point", "named", "no labels", "only traceopts"],
)
def test_no_palette_is_sent_when_it_is_not_per_label(capture_send, Y, kwargs):
    opts = {"markercolor": COLORS, "markersize": [4, 9]}
    if "traceopts" in kwargs:
        kwargs = dict(kwargs)
        opts["traceopts"] = {"plotly": kwargs.pop("traceopts")}
    X = XY if Y is None else XY[: len(Y)]
    msg = sent(capture_send, lambda v: v.scatter(X, Y=Y, win="w", opts=opts, **kwargs))
    assert "marker_palette" not in msg


def test_a_trace_with_a_marker_from_traceopts_skips_the_palette(capture_send):
    opts = {"markercolor": np.vstack([COLORS, COLORS]), "markersize": [4, 9, 4, 9]}
    opts["traceopts"] = {"plotly": {"2": {"marker": {"size": 3}}}}
    msg = sent(
        capture_send,
        lambda v: v.scatter(XY, Y=[1, 2, 3], win="w", update="append", opts=opts),
    )
    assert msg["marker_palette"]["skip"] == [1]
    assert msg["marker_palette"]["size"] == [4.0, 9.0, 4.0, 9.0]
    assert msg["data"][1]["marker"] == {"size": 3}


def test_a_size_that_is_not_finite_is_sent_as_null(capture_send):
    opts = {"markersize": np.array([np.inf, 9])}
    msg = sent(
        capture_send,
        lambda v: v.scatter(XY[:1], Y=[2], win="w", update="append", opts=opts),
    )
    assert msg["marker_palette"] == {"size": [None, 9.0]}


@pytest.mark.parametrize(
    "first, later, labels, size, places",
    [
        (["0", "1"], [], [1], 2, [1]),
        (["0", "1"], [], [2], 2, [None]),
        (["0", "1"], [], [1, 2], 3, [1, 2]),
        ([1, 2], [], ["0", "1", "2"], 3, [2, 0, 1]),
        ([2, 3], [], ["x"], 4, [3]),
        (["0", "1"], [], ["-1", "0", "0.5"], 4, [2, 0, 3]),
        (["0", "1"], ["0.5"], ["0.5", "2"], 3, [2, 2]),
        (["a", "b"], [], ["b"], 2, [1]),
        (["a", "b"], [], ["b"], 1, [0]),
        (["a", "c"], [], ["a", "b", "c"], 3, [0, 2, 1]),
        (["a", "b"], ["d"], ["d"], 3, [2]),
        (["a", "b"], ["d"], ["c"], 4, [3]),
        (["a", "b", "c"], [], ["b", "c"], 2, [0, 1]),
        (["a", "b"], [], ["c", "d"], 2, [0, 1]),
        (["a"], [], ["b", "c"], 2, [1, None]),
        (["a", "b"], ["c", "d"], ["a", "c"], 2, [0, None]),
        (["a", "b"], ["c", "d"], ["c", "d"], 2, [None, None]),
        (["0", "1"], [], [1, 2, 3], 3, [1, 2, None]),
        (None, [], ["a", "b"], 3, [0, 1]),
    ],
    ids=[
        "class id sent as a number",
        "class id past the palette",
        "new class id",
        "class 0 after label numbers",
        "string after sparse label numbers",
        "new labels between class ids",
        "class id sharing the place of a later label",
        "string",
        "one entry for one label",
        "new string sorted between",
        "string added before",
        "next string",
        "fewer entries than the plot has labels",
        "only new labels",
        "only new labels, past the first call",
        "some labels, after the plot grew",
        "later labels, after the plot grew",
        "class ids, one of them new",
        "no first labels",
    ],
)
def test_a_palette_follows_the_labels_of_the_plot(first, later, labels, size, places):
    p = pane(["x"])
    p["first_labels"], p["later_labels"] = first, later
    assert palette_places(p, labels, range(len(labels)), size) == places


def test_a_palette_on_a_pane_with_damaged_labels_doesnt_fail():
    p = pane(["x"])
    p["first_labels"], p["later_labels"] = [None, {}, True], "x"
    assert len(palette_places(p, ["a", 2], [0, 1], 3)) == 2


def test_a_label_without_points_takes_no_place():
    p = pane(["a", "b"], ["a", "b"])
    assert palette_places(p, ["c", "d"], [1], 4) == [2]
    assert palette_places(p, ["c", "d"], [1], 2) == [1]
    assert later_labels(p, ["d", "a"]) == ["d"]


@pytest.mark.parametrize(
    "palette, ok",
    [
        (PALETTE, True),
        ({"color": ["red"]}, True),
        ({"size": [1]}, True),
        (None, False),
        ([], False),
        ({"color": []}, False),
        ({"color": [1]}, False),
        ({"size": [0]}, False),
        ({"size": [True]}, False),
        ({"size": [float("inf")]}, False),
        ({"size": [float("nan")]}, False),
        ({"size": [10**400]}, False),
        ({"size": [None, 4]}, True),
        ({"color": [None]}, False),
        ({"size": [4], "skip": [1, 0]}, True),
        ({"size": [4], "skip": []}, True),
        ({"size": [4], "skip": [2]}, False),
        ({"size": [4], "skip": [-1]}, False),
        ({"size": [4], "skip": [0, 0]}, False),
        ({"size": [4], "skip": [True]}, False),
        ({"size": [4], "skip": [0.0]}, False),
        ({"size": [4], "skip": [[0]]}, False),
        ({"size": [4], "skip": 0}, False),
        ({"dash": ["dot"]}, False),
    ],
)
def test_marker_palette_holds_colors_and_sizes(palette, ok):
    assert marker_palette_ok(palette, [{}, {}]) is ok


def test_a_marker_palette_cant_skip_without_data():
    assert marker_palette_ok({"size": [4]}, None) is True
    assert marker_palette_ok({"size": [4], "skip": [0]}, None) is False
