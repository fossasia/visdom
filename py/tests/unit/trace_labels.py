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

from visdom.utils.server_utils import (
    label_base,
    label_trace_name,
    labelled_update,
    legend_names,
    pair_by_label,
    pane_labels,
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
