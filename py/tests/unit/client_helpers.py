#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for the client's layout, marker and option helpers.

Everything here sits between a user's ``opts`` dict and the Plotly payload the
browser receives. Almost every public plot method calls three or four of them,
and none had a direct test, so a change to any one of them would surface as a
subtly wrong plot rather than as a failure.

Several of these functions are unusual enough to trip up a reader:

* ``_title2str`` and ``_assert_opts`` **mutate their argument** and their return
  value is meaningless. ``_title2str`` returns ``None`` outright when ``opts``
  carries no title, so ``opts = _title2str(opts)`` would silently erase the
  caller's options. All 20+ call sites correctly ignore the result; the tests
  below pin that so a future refactor cannot quietly break it.
* ``_axisformat`` is gated: if none of the listed fields are present it returns
  ``None`` and the whole axis is dropped from the layout.
* The four ``*Check`` helpers validate with bare ``assert``, so their tests are
  skipped under ``python -O``.
"""

import base64
import binascii
import builtins
import datetime
import json
import sys
import tracemalloc
import types
from unittest import mock

import numpy as np
import pytest

import visdom
from testutils import recording_array
from visdom import (
    _assert_opts,
    _axisformat,
    _axisformat3d,
    _dashCheck,
    _decode_binary_arrays,
    _finite_range,
    _lineColorCheck,
    _markerColorCheck,
    _markerSizeCheck,
    _normalize_labels,
    _normalize_title_strings,
    _opts2layout,
    _scrub_dict,
    _tick_opts,
    _title2str,
    _to_numpy,
)
from visdom.utils.shared_utils import NanSafeEncoder

pytestmark = pytest.mark.unit

requires_assertions = pytest.mark.skipif(
    not __debug__, reason="assert-based validation is stripped under python -O"
)


@pytest.mark.parametrize("title", [5, 5.5, np.int64(7), np.float64(1.25)])
def test_title2str_casts_a_numeric_title_in_place(title):
    """A number is stringified on the caller's dict, not on a copy."""
    opts = {"title": title}
    _title2str(opts)
    assert opts["title"] == str(title)
    assert isinstance(opts["title"], str)


def test_title2str_warns_when_it_casts(caplog):
    """The cast is silent otherwise, so it is logged."""
    with caplog.at_level("WARNING", logger="visdom"):
        _title2str({"title": 42})
    assert "Numerical title 42 has been cast to a string" in caplog.text


def test_title2str_leaves_a_string_title_alone():
    """A string title is already valid and must not be touched."""
    opts = {"title": "loss"}
    assert _title2str(opts) is opts
    assert opts["title"] == "loss"


def test_title2str_does_not_cast_a_boolean():
    """isnum excludes bool, so True stays a bool rather than becoming 'True'."""
    opts = {"title": True}
    _title2str(opts)
    assert opts["title"] is True


@pytest.mark.parametrize("opts", [{}, {"title": None}, {"xlabel": "x"}])
def test_title2str_returns_none_without_a_title(opts):
    """The return value is unusable and every caller ignores it.

    Pinned deliberately: rewriting a call site as ``opts = _title2str(opts)``
    would throw the caller's whole options dict away for the common case of a
    plot with no title.
    """
    assert _title2str(opts) is None


def test_scrub_dict_drops_none_values():
    """None is what Plotly treats as 'unset', so it is stripped."""
    assert _scrub_dict({"a": 1, "b": None}) == {"a": 1}


@pytest.mark.parametrize("value", [0, 0.0, False, "", [], {}])
def test_scrub_dict_keeps_falsy_values(value):
    """Only None goes; a zero margin or an empty label is a real setting."""
    assert _scrub_dict({"a": value}) == {"a": value}


def test_scrub_dict_recurses():
    """Nested layouts are scrubbed at every depth."""
    scrubbed = _scrub_dict({"axis": {"title": None, "range": [0, 1]}, "b": None})
    assert scrubbed == {"axis": {"range": [0, 1]}}


def test_scrub_dict_keeps_an_emptied_dict():
    """A sub-dict whose values were all None becomes {}, not None."""
    assert _scrub_dict({"axis": {"title": None}}) == {"axis": {}}


@pytest.mark.parametrize("value", [5, "text", [1, None, 2], None])
def test_scrub_dict_passes_non_dicts_through(value):
    """Lists are not descended into, so a None inside one survives."""
    assert _scrub_dict(value) == value


def test_scrub_dict_visits_each_value_once():
    """The scrub is a single pass, not one pass per nesting level.

    The surviving-key test used to be ``v is not None and _scrub_dict(v) is not
    None``, so every value was scrubbed twice -- once to answer the condition
    and once to produce the result -- and because each of those two passes
    scrubbed the children twice in turn, the cost doubled at every level. The
    second test could never fail, so counting the calls pins the cheap shape
    without changing what comes out.
    """
    seen = []

    class Counted(dict):
        def items(self):
            seen.append(self)
            return super().items()

    nested = Counted(b=Counted(c=Counted(d=1)))
    assert _scrub_dict(Counted(a=nested)) == {"a": {"b": {"c": {"d": 1}}}}
    assert len(seen) == 4


def _layout_helper_calls(capture_send, depth):
    """Calls into the two layout helpers for one line() with nested layoutopts."""
    nested = {"leaf": 1}
    for _ in range(depth):
        nested = {"k": nested}
    opts = {"layoutopts": {"plotly": {"nested": nested}}}
    with mock.patch.object(
        visdom, "_scrub_dict", wraps=visdom._scrub_dict
    ) as scrub, mock.patch.object(
        visdom, "_normalize_title_strings", wraps=visdom._normalize_title_strings
    ) as normalize:
        sent = capture_send(
            lambda v: v.line(X=np.array([1, 2]), Y=np.array([1.0, 2.0]), opts=opts)
        )
    shown = sent["payload"]["layout"]["nested"]
    for _ in range(depth):
        shown = shown["k"]
    assert shown == {"leaf": 1}
    return scrub.call_count, normalize.call_count


def test_nested_layoutopts_cost_grows_linearly_with_depth(capture_send):
    """#1908: one line() call walked 2**depth nodes of a nested layoutopts.

    Both helpers on that path are counted, and each level of nesting has to
    add the same number of calls.
    """
    calls = {depth: _layout_helper_calls(capture_send, depth) for depth in (3, 6, 12)}
    for helper in range(2):
        first = calls[6][helper] - calls[3][helper]
        second = calls[12][helper] - calls[6][helper]
        assert second == 2 * first


def test_normalize_title_strings_wraps_a_bare_string():
    """plotly.js v3 rejects a bare string, so it becomes {'text': ...}."""
    assert _normalize_title_strings({"title": "Loss"}) == {"title": {"text": "Loss"}}


def test_normalize_title_strings_leaves_an_object_title_alone():
    """Visdom's own layouts already emit the object form; it must pass through."""
    layout = {"title": {"text": "Loss", "font": {"size": 14}}}
    assert _normalize_title_strings(layout) == layout


@pytest.mark.parametrize("value", [5, 5.0, True, None, ["a"], {"text": "t"}])
def test_normalize_title_strings_only_wraps_strings(value):
    """Only a ``str`` is the deprecated form; anything else is left as it is."""
    assert _normalize_title_strings({"title": value}) == {"title": value}


def test_normalize_title_strings_reaches_every_depth():
    """A raw figure from plotlyplot() can hide a title at any depth."""
    layout = {"scene": {"xaxis": {"title": "epoch"}}}
    assert _normalize_title_strings(layout) == {
        "scene": {"xaxis": {"title": {"text": "epoch"}}}
    }


def test_normalize_title_strings_descends_into_lists_of_dicts():
    """Why it walks lists at all: layout['annotations'] is a list of dicts.

    This is also why it must be kept away from a trace, whose coordinate arrays
    are lists of numbers that can hold no title and cost one call apiece.
    """
    layout = {"annotations": [{"title": "note"}, {"title": {"text": "kept"}}]}
    assert _normalize_title_strings(layout) == {
        "annotations": [{"title": {"text": "note"}}, {"title": {"text": "kept"}}]
    }


@pytest.mark.parametrize("value", [5, "text", None, [1.0, 2.0]])
def test_normalize_title_strings_passes_scalars_and_plain_lists_through(value):
    """Nothing outside a dict can carry a title key, so nothing changes."""
    assert _normalize_title_strings(value) == value


def test_normalize_title_strings_does_not_mutate_its_argument():
    """It returns a new structure; plotlyplot() hands it a user's own figure."""
    layout = {"xaxis": {"title": "epoch"}}
    _normalize_title_strings(layout)
    assert layout == {"xaxis": {"title": "epoch"}}


@pytest.mark.parametrize(
    "field",
    [
        "type",
        "label",
        "tickmin",
        "tickmax",
        "tickvals",
        "ticklabels",
        "tick",
        "tickstep",
        "tickfont",
    ],
)
def test_axisformat_is_produced_by_any_single_field(field):
    """Any one recognised option is enough to build the axis dict."""
    assert _axisformat("x", {"x" + field: 1}) is not None


def test_axisformat_returns_none_for_unrelated_opts():
    """With no axis option at all the axis is left out of the layout."""
    assert _axisformat("x", {"title": "t", "ytickmin": 0}) is None
    assert _axisformat("x", {}) is None


def test_axisformat_applies_a_lone_tick_step():
    """Regression: xtickstep alone used to be dropped.

    ``tickstep`` was missing from the gate list while the body read it into
    ``dtick``, so the documented ``opts.xtickstep`` only took effect when it
    happened to be passed alongside another axis option.
    """
    assert _axisformat("x", {"xtickstep": 0.5})["dtick"] == 0.5


def test_axisformat_maps_options_onto_plotly_names():
    """label becomes title and ticklabels becomes ticktext.

    Plotly dropped the bare-string form of ``title``, so a label arrives
    wrapped as ``{"text": ...}``.
    """
    axis = _axisformat(
        "y",
        {
            "ytype": "log",
            "ylabel": "loss",
            "ytickvals": [1, 2],
            "yticklabels": ["a", "b"],
            "ytick": True,
            "ytickfont": {"size": 9},
        },
    )
    assert axis["type"] == "log"
    assert axis["title"] == {"text": "loss"}
    assert axis["tickvals"] == [1, 2]
    assert axis["ticktext"] == ["a", "b"]
    assert axis["showticklabels"] is True
    assert axis["tickfont"] == {"size": 9}


def test_axisformat_sets_a_range_only_when_both_bounds_are_given():
    """A half-specified range would pin one end of the axis at None."""
    assert _axisformat("x", {"xtickmin": 0, "xtickmax": 10})["range"] == [0, 10]
    assert _axisformat("x", {"xtickmin": 0})["range"] is None
    assert _axisformat("x", {"xtickmax": 10})["range"] is None


@pytest.mark.parametrize("axisformat", [_axisformat, _axisformat3d])
def test_tick_limits_on_a_log_axis_become_exponents(axisformat):
    """Plotly reads a log axis range as powers of ten, not as data values."""
    opts = {"xtype": "log", "xtickmin": 0.01, "xtickmax": np.int64(1000)}
    assert axisformat("x", opts)["range"] == pytest.approx([-2, 3])
    assert opts == {"xtype": "log", "xtickmin": 0.01, "xtickmax": 1000}


def test_tick_limits_are_converted_only_on_the_log_axis():
    opts = {"xtickmin": 1, "xtickmax": 10, "ytype": "log"}
    opts.update(ytickmin=1, ytickmax=10)
    assert _axisformat("x", opts)["range"] == [1, 10]
    assert _axisformat("y", opts)["range"] == [0, 1]


@pytest.mark.parametrize("axisformat", [_axisformat, _axisformat3d])
@pytest.mark.parametrize("low", [0, -1, float("nan"), "a", True, np.True_])
def test_a_tick_limit_a_log_axis_cannot_show_is_ignored(axisformat, low):
    """It warns and leaves the axis to autorange."""
    opts = {"xtype": "log", "xtickmin": low, "xtickmax": 10}
    with pytest.warns(UserWarning, match="xtickmin and xtickmax"):
        axis = axisformat("x", opts)
    assert axis["range"] is None
    assert axis["type"] == "log"


def test_axisformat_keeps_the_axes_independent():
    """The xy prefix means a y option never leaks onto the x axis."""
    opts = {"xlabel": "epoch", "ylabel": "loss"}
    assert _axisformat("x", opts)["title"] == {"text": "epoch"}
    assert _axisformat("y", opts)["title"] == {"text": "loss"}


def test_axisformat_enables_automargin_for_a_tight_layout():
    """tight_layout trims the margins, so the axis must size itself."""
    assert _axisformat("x", {"xlabel": "e", "tight_layout": True})["automargin"] is True
    assert _axisformat("x", {"xlabel": "e"})["automargin"] is None


def test_axisformat3d_returns_none_without_a_recognised_field():
    """Same gate as the 2d version."""
    assert _axisformat3d("z", {"title": "t"}) is None


def test_axisformat3d_computes_nticks_from_the_step():
    """nticks is the span divided by the step, and comes back as a float."""
    axis = _axisformat3d("z", {"ztickmin": 0, "ztickmax": 10, "ztickstep": 2})
    assert axis["nticks"] == 5.0
    assert isinstance(axis["nticks"], float)


def test_axisformat3d_computes_log_nticks_from_the_exponents():
    """On a log axis the span and the step are both in powers of ten."""
    opts = {"ztype": "log", "ztickmin": 1, "ztickmax": 1000, "ztickstep": 1}
    assert _axisformat3d("z", opts)["nticks"] == pytest.approx(3)


@pytest.mark.parametrize("low", [0, "a"])
def test_axisformat3d_drops_nticks_with_a_rejected_log_range(low):
    opts = {"ztype": "log", "ztickmin": low, "ztickmax": 10, "ztickstep": 1}
    with pytest.warns(UserWarning, match="ztickmin and ztickmax"):
        axis = _axisformat3d("z", opts)
    assert axis["range"] is None
    assert axis["nticks"] is None


@pytest.mark.parametrize(
    "opts",
    [
        {"ztickmin": 0, "ztickmax": 10, "ztickstep": 0},
        {"ztickmin": "2024-01-01", "ztickmax": "2024-02-01", "ztickstep": "D1"},
        {"ztype": "log", "ztickmin": 1, "ztickmax": 1000, "ztickstep": 0},
    ],
)
def test_axisformat3d_drops_nticks_for_a_zero_step_or_date_bounds(opts):
    axis = _axisformat3d("z", opts)
    assert axis["nticks"] is None
    assert axis["dtick"] == opts["ztickstep"]


def test_axisformat3d_needs_bounds_before_it_uses_a_step():
    """Without a range there is nothing to divide, so nticks stays None."""
    assert _axisformat3d("z", {"zlabel": "d", "ztickstep": 2})["nticks"] is None


def test_axisformat3d_applies_a_lone_tick_step():
    """A 3d step alone reaches plotly as ``dtick``.

    It used to feed only ``nticks``, which is gated on both bounds, so a lone
    step built no axis at all. The 3d axis now carries ``dtick`` just like the
    2d one, which is what makes the step meaningful on its own.
    """
    axis = _axisformat3d("z", {"ztickstep": 2})
    assert axis["dtick"] == 2
    assert axis["nticks"] is None


@pytest.mark.parametrize("show", [True, False])
def test_axisformat3d_carries_tick_visibility(show):
    """``opts.xtick`` reaches a 3d axis as ``showticklabels``, as in 2d.

    The option was part of the gate, so it built an axis, but the axis it
    built had no field for it and the ticks stayed visible either way.
    """
    for xyz in "xyz":
        axis = _axisformat3d(xyz, {xyz + "tick": show})
        assert axis["showticklabels"] is show


@pytest.mark.parametrize(
    "plot",
    [
        lambda v, opts: v.scatter(np.random.rand(4, 3), opts=opts),
        lambda v, opts: v.surf(np.random.rand(3, 3), opts=opts),
        lambda v, opts: v.mesh(np.random.rand(4, 3), opts=opts),
    ],
    ids=["scatter3d", "surf", "mesh3d"],
)
def test_3d_plots_hide_tick_labels_on_request(capture_send, plot):
    opts = {"xtick": False, "ytick": False, "ztick": False}
    sent = capture_send(lambda v: plot(v, opts))
    scene = sent["payload"]["layout"]["scene"]
    for axis in ("xaxis", "yaxis", "zaxis"):
        assert scene[axis]["showticklabels"] is False


def test_opts2layout_builds_flat_axes_in_2d():
    """A 2d plot carries xaxis and yaxis at the top level."""
    layout = _opts2layout({"xlabel": "e", "ylabel": "l"})
    assert layout["xaxis"]["title"] == {"text": "e"}
    assert layout["yaxis"]["title"] == {"text": "l"}
    assert "scene" not in layout


def test_opts2layout_nests_three_axes_in_a_scene_in_3d():
    """A 3d plot puts all three axes under scene instead."""
    layout = _opts2layout({"xlabel": "a", "ylabel": "b", "zlabel": "c"}, is3d=True)
    assert set(layout["scene"]) == {"xaxis", "yaxis", "zaxis"}
    assert "xaxis" not in layout


@pytest.mark.parametrize(
    "opts, is3d, expected",
    [
        ({}, False, {"l": 60, "r": 60, "t": 60, "b": 60}),
        ({}, True, {"l": 0, "r": 60, "t": 20, "b": 0}),
        ({"tight_layout": True}, False, {"l": 0, "r": 0, "t": 30, "b": 0}),
        ({"tight_layout": True}, True, {"l": 0, "r": 0, "t": 20, "b": 0}),
    ],
)
def test_opts2layout_margin_defaults(opts, is3d, expected):
    """The margins differ on both is3d and tight_layout; top differs on both."""
    assert _opts2layout(opts, is3d=is3d)["margin"] == expected


@pytest.mark.parametrize(
    "opts",
    [
        {},
        {"xlabel": "epoch"},
        {"layoutopts": {"plotly": {"xaxis": {"type": "log"}}}},
    ],
    ids=["no-axis-opts", "one-label", "plotly-axis"],
)
def test_opts2layout_tight_layout_sizes_both_axes(opts):
    """Zero margins would cut off the tick labels without automargin."""
    layout = _opts2layout({"tight_layout": True, **opts})
    assert layout["xaxis"]["automargin"] is True
    assert layout["yaxis"]["automargin"] is True


def test_opts2layout_tight_layout_keeps_an_explicit_automargin():
    """A Plotly setting from the caller wins, and their dict is not changed."""
    xaxis = {"automargin": False}
    yaxis = {"type": "log"}
    opts = {
        "tight_layout": True,
        "layoutopts": {"plotly": {"xaxis": xaxis, "yaxis": yaxis}},
    }
    layout = _opts2layout(opts)
    assert layout["xaxis"] == {"automargin": False}
    assert layout["yaxis"] == {"type": "log", "automargin": True}
    assert xaxis == {"automargin": False}
    assert yaxis == {"type": "log"}


@pytest.mark.parametrize("partial", [False, True])
def test_opts2layout_tight_layout_sizes_secondary_axes(partial):
    plotly = {
        "xaxis2": {"overlaying": "x", "automargin": False},
        "yaxis2": {"overlaying": "y"},
    }
    opts = {"tight_layout": True, "layoutopts": {"plotly": plotly}}
    layout = _opts2layout(opts, partial=partial)
    assert layout["xaxis2"]["automargin"] is False
    assert layout["yaxis2"] == {"overlaying": "y", "automargin": True}
    assert plotly["yaxis2"] == {"overlaying": "y"}


def test_opts2layout_tight_layout_adds_no_flat_axes_in_3d():
    """A 3d plot has no cartesian axes to size."""
    layout = _opts2layout({"tight_layout": True}, is3d=True)
    assert "xaxis" not in layout
    assert "yaxis" not in layout


def test_opts2layout_margins_can_be_overridden_individually():
    """An explicit margin wins over the default for that side only."""
    margin = _opts2layout({"marginleft": 5, "margintop": 7})["margin"]
    assert margin == {"l": 5, "r": 60, "t": 7, "b": 60}


def test_opts2layout_shows_the_legend_when_one_is_supplied():
    """showlegend defaults to whether a legend was given at all."""
    assert _opts2layout({"legend": ["a", "b"]})["showlegend"] is True
    assert _opts2layout({})["showlegend"] is False
    assert _opts2layout({"legend": ["a"], "showlegend": False})["showlegend"] is False


def test_opts2layout_stacks_bars_on_request():
    """A truthy stacked becomes Plotly's barmode."""
    assert _opts2layout({"stacked": True})["barmode"] == "stack"


@pytest.mark.parametrize("stacked", [False, 0, None])
def test_opts2layout_omits_barmode_when_not_stacked(stacked):
    """The 'group' arm of the ternary is unreachable, which is harmless.

    ``barmode`` is only assigned inside ``if opts.get("stacked")``, so the
    ``else "group"`` branch can never run. Omitting the key entirely leaves
    Plotly on its own default, which is already ``group``.
    """
    assert "barmode" not in _opts2layout({"stacked": stacked})


def test_opts2layout_partial_sets_group_barmode_when_unstacking():
    """Partial updates (update_window_opts) must emit 'group' to undo 'stack'."""
    assert _opts2layout({"stacked": False}, partial=True)["barmode"] == "group"
    assert _opts2layout({"stacked": True}, partial=True)["barmode"] == "stack"
    assert "barmode" not in _opts2layout({}, partial=True)


def test_update_window_opts_unstacking_sends_group_barmode():
    """update_window_opts(win, {'stacked': False}) sends barmode='group'."""
    import visdom as visdom_mod

    sent = []
    client = visdom_mod.Visdom.__new__(visdom_mod.Visdom)
    client._send = lambda data, endpoint="events": sent.append((endpoint, data))
    client.update_window_opts("b1", {"stacked": False})

    assert len(sent) == 1
    endpoint, payload = sent[0]
    assert endpoint == "update"
    assert payload["win"] == "b1"
    assert payload["layout"]["barmode"] == "group"


def test_opts2layout_merges_plotly_layoutopts():
    """layoutopts['plotly'] is the escape hatch for raw Plotly settings.

    What comes through it is still normalized: Plotly 3 rejects a bare string
    title, so a hand-written one is wrapped like the rest.
    """
    layout = _opts2layout(
        {"layoutopts": {"plotly": {"hovermode": "x", "title": "raw"}}}
    )
    assert layout["hovermode"] == "x"
    assert layout["title"] == {"text": "raw"}


def test_opts2layout_ignores_layoutopts_for_another_backend():
    """Only the plotly key is read; anything else is left for its own backend."""
    layout = _opts2layout({"layoutopts": {"matplotlib": {"hovermode": "x"}}})
    assert "hovermode" not in layout
    assert "matplotlib" not in layout


def test_opts2layout_scrubs_unset_values_last():
    """A missing title must not reach the payload as an explicit null."""
    layout = _opts2layout({})
    assert "title" not in layout
    assert "xaxis" not in layout


def test_opts2layout_does_not_mutate_the_caller_opts():
    """Unlike _title2str and _assert_opts, this one is pure."""
    opts = {"title": "t", "xlabel": "e"}
    _opts2layout(opts)
    assert opts == {"title": "t", "xlabel": "e"}


def test_normalize_labels_passes_one_based_integers_through():
    """Already-valid labels are used as-is, signalled by label_values None."""
    Y, values, K = _normalize_labels(np.array([1, 2, 2, 3]))
    np.testing.assert_array_equal(Y, [1, 2, 2, 3])
    assert values is None
    assert K == 3


def test_normalize_labels_counts_up_to_the_maximum_not_the_distinct_count():
    """A gap in the labels still reserves a slot, since K is the max."""
    _, values, K = _normalize_labels(np.array([1, 3]))
    assert values is None
    assert K == 3


@pytest.mark.parametrize(
    "labels, expected, values",
    [
        ([0, 1, 2], [1, 2, 3], [0, 1, 2]),
        ([-1, 5], [1, 2], [-1, 5]),
        ([1.5, 2.5, 1.5], [1, 2, 1], [1.5, 2.5]),
    ],
)
def test_normalize_labels_reindexes_anything_else(labels, expected, values):
    """Zero-based, negative and fractional labels all go through np.unique."""
    Y, label_values, K = _normalize_labels(np.array(labels))
    np.testing.assert_array_equal(Y, expected)
    np.testing.assert_array_equal(label_values, values)
    assert K == len(values)


def test_normalize_labels_orders_strings_by_sorted_value():
    """np.searchsorted ranks by sorted value, not by first appearance."""
    Y, values, K = _normalize_labels(np.array(["b", "a", "b"]))
    np.testing.assert_array_equal(Y, [2, 1, 2])
    np.testing.assert_array_equal(values, ["a", "b"])
    assert K == 2


def test_normalize_labels_handles_an_object_dtype_of_strings():
    """Object arrays skip the numeric check without raising."""
    Y, values, K = _normalize_labels(np.array(["b", "a"], dtype=object))
    np.testing.assert_array_equal(Y, [2, 1])
    assert K == 2


def test_normalize_labels_ravels_a_2d_input():
    """Labels arrive per point, however the caller shaped them."""
    Y, _, _ = _normalize_labels(np.array([[1, 2], [2, 1]]))
    np.testing.assert_array_equal(Y, [1, 2, 2, 1])


def test_normalize_labels_returns_integer_indices():
    """Downstream code uses these to index colour and size palettes."""
    Y, _, _ = _normalize_labels(np.array([1.5, 2.5]))
    assert np.issubdtype(Y.dtype, np.integer)


@requires_assertions
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_normalize_labels_rejects_non_finite_numeric_labels(bad):
    """A NaN label cannot be indexed against, so it is caught early."""
    with pytest.raises(AssertionError, match="labels must be finite"):
        _normalize_labels(np.array([1.0, bad]))


@requires_assertions
@pytest.mark.parametrize("bad", [float("inf"), float("-inf")])
def test_normalize_labels_does_not_warn_on_infinite_input(recwarn, bad):
    """np.mod sees the infinity before the finite check rejects it.

    ``inf % 1`` is an invalid floating-point operation, so this produced an
    'invalid value encountered in remainder' RuntimeWarning pointing at a line
    that is not the problem. (``nan % 1`` merely propagates and never warned.)
    The computation is wrapped in np.errstate, so the AssertionError now
    arrives on its own.
    """
    with pytest.raises(AssertionError, match="labels must be finite"):
        _normalize_labels(np.array([1.0, bad]))
    assert [w for w in recwarn if issubclass(w.category, RuntimeWarning)] == []


def _points(n=3):
    return np.arange(n * 2, dtype=float).reshape(n, 2)


def test_marker_color_check_expands_a_greyscale_palette():
    """A 1d palette becomes rgba strings, one per point, grouped by label."""
    result = _markerColorCheck(np.array([0, 255]), _points(), np.array([1, 2, 1]), 2)
    assert result[1] == ["rgba(0, 0, 255, 0.0)", "rgba(0, 0, 255, 0.0)"]
    assert result[2] == ["rgba(0, 0, 255, 1.0)"]


def test_marker_color_check_expands_an_rgb_palette():
    """A K x 3 palette becomes hex, indexed by label."""
    result = _markerColorCheck(
        np.array([[255, 0, 0], [0, 255, 0]]), _points(), np.array([1, 2, 1]), 2
    )
    assert result[1] == ["#ff0000", "#ff0000"]
    assert result[2] == ["#00ff00"]


def test_marker_color_check_accepts_a_per_point_array():
    """One colour per point is used directly rather than indexed by label."""
    result = _markerColorCheck(
        np.array([0, 128, 255]), _points(), np.array([1, 1, 1]), 1
    )
    assert len(result[1]) == 3
    assert result[1][1] == "rgba(0, 0, 255, %s)" % (128 / 255.0)


def test_marker_color_check_groups_every_point_under_its_label():
    """The returned dict maps each label to that label's colours, in order."""
    result = _markerColorCheck(
        np.array([[1, 1, 1], [2, 2, 2], [3, 3, 3]]),
        _points(),
        np.array([2, 1, 2]),
        2,
    )
    assert sorted(result) == [1, 2]
    assert len(result[2]) == 2 and len(result[1]) == 1


@requires_assertions
@pytest.mark.parametrize(
    "mc, message",
    [
        ([0, 255], "mc should be a numpy ndarray"),
        (np.array([0]), "marker colors have to be of size"),
        (np.array([[0, 0], [1, 1]]), "marker colors have to be of size"),
        (np.zeros((2, 2, 2)), "marker colors have to be of size"),
        (np.array([-1, 255]), "marker colors have to be >= 0"),
        (np.array([0, 256]), "marker colors have to be <= 255"),
        (np.array([0.5, 255.0]), "marker colors are assumed to be ints"),
    ],
)
def test_marker_color_check_rejects_bad_input(mc, message):
    """Type, shape, range and integrality are each asserted separately."""
    with pytest.raises(AssertionError, match=message):
        _markerColorCheck(mc, _points(), np.array([1, 2, 1]), 2)


@pytest.mark.parametrize("sizes", [[5.0, 10.0, 15.0], (5.0, 10.0, 15.0)])
def test_marker_size_check_coerces_sequences(sizes):
    """Lists and tuples are accepted, so callers need not build an array."""
    result = _markerSizeCheck(sizes, _points(), np.array([1, 2, 1]))
    np.testing.assert_array_equal(result, [5.0, 10.0, 15.0])


def test_marker_size_check_expands_a_per_label_array():
    """Fewer sizes than points means one size per label, indexed by Y."""
    result = _markerSizeCheck(np.array([5.0, 10.0]), _points(), np.array([1, 2, 1]))
    np.testing.assert_array_equal(result, [5.0, 10.0, 5.0])


def test_marker_size_check_prefers_per_point_when_the_counts_collide():
    """With as many sizes as points the array is taken point-wise.

    Three points and three labels is ambiguous; the per-point branch is
    checked first, so the sizes are not reindexed through Y.
    """
    result = _markerSizeCheck(
        np.array([5.0, 10.0, 15.0]), _points(), np.array([3, 3, 3])
    )
    np.testing.assert_array_equal(result, [5.0, 10.0, 15.0])


def test_marker_size_check_returns_floats():
    """Integer sizes are cast, so Plotly never sees a numpy int."""
    result = _markerSizeCheck(np.array([5, 10]), _points(), np.array([1, 2, 1]))
    assert result.dtype == float


def test_marker_size_check_accepts_an_empty_label_vector():
    """With no labels K is 0 and every palette is long enough."""
    result = _markerSizeCheck(np.array([5.0]), _points(0), np.array([]))
    assert result.shape == (0,)


@requires_assertions
@pytest.mark.parametrize(
    "ms, message",
    [
        (5.0, "markersize array should be a numpy ndarray"),
        (np.array([[5.0, 10.0]]), "markersize array should be 1-dimensional"),
        (np.array([5.0, 0.0]), "all marker sizes must be positive"),
        (np.array([-1.0, 5.0]), "all marker sizes must be positive"),
        (np.array([5.0]), "markersize should be of size"),
    ],
)
def test_marker_size_check_rejects_bad_input(ms, message):
    """Type, dimensionality, positivity and length are each asserted."""
    with pytest.raises(AssertionError, match=message):
        _markerSizeCheck(ms, _points(), np.array([1, 2, 2]))


def test_line_color_check_returns_hex_strings():
    """One hex colour per line, in the order given."""
    assert _lineColorCheck(np.array([[255, 0, 0], [0, 0, 255]]), 2) == [
        "#ff0000",
        "#0000ff",
    ]


def test_line_color_check_accepts_integer_valued_floats():
    """Integer-valued floats are converted with np.uint8, like the marker colours."""
    assert _lineColorCheck(np.array([[255.0, 0.0, 0.0]]), 1) == ["#ff0000"]
    assert _lineColorCheck(np.array([[0.0, 128.0, 255.0], [1.0, 2.0, 3.0]]), 2) == [
        "#0080ff",
        "#010203",
    ]


@requires_assertions
@pytest.mark.parametrize(
    "lc, K, message",
    [
        ([[255, 0, 0]], 1, "lc should be a numpy ndarray"),
        (np.array([[255, 0, 0]]), 2, "lc should be same shape as K"),
        (np.array([[-1, 0, 0]]), 1, "line colors have to be >= 0"),
        (np.array([[256, 0, 0]]), 1, "line colors have to be <= 255"),
        (np.array([[0.5, 0.0, 0.0]]), 1, "line colors are assumed to be ints"),
        (np.array([255, 0, 0]), 3, "lc should be a 2-D Kx3 ndarray"),
        (np.array([[255, 0]]), 1, "lc should be a 2-D Kx3 ndarray"),
        (np.array([[255, 0, 0, 0]]), 1, "lc should be a 2-D Kx3 ndarray"),
        (np.zeros((1, 3, 1)), 1, "lc should be a 2-D Kx3 ndarray"),
    ],
)
def test_line_color_check_rejects_bad_input(lc, K, message):
    """Same four checks as the marker colours, minus the palette expansion."""
    with pytest.raises(AssertionError, match=message):
        _lineColorCheck(lc, K)


def test_dash_check_returns_the_array_unchanged():
    """The dash styles are only length-checked, then passed straight through."""
    dash = np.array(["solid", "dash"])
    assert _dashCheck(dash, 2) is dash


@requires_assertions
@pytest.mark.parametrize(
    "dash, K, message",
    [
        (["solid"], 1, "dash should be a numpy ndarray"),
        (np.array(["solid"]), 2, "dash should be same shape as K"),
    ],
)
def test_dash_check_rejects_bad_input(dash, K, message):
    """Type and length only; the style strings themselves are not validated."""
    with pytest.raises(AssertionError, match=message):
        _dashCheck(dash, K)


def test_assert_opts_drops_a_none_title_with_a_warning(caplog):
    """title=None would crash the frontend, so it is removed and reported."""
    opts = {"title": None, "color": None}
    with caplog.at_level("WARNING", logger="visdom"):
        _assert_opts(opts)
    assert "title" not in opts
    assert "None-incompatible opt title" in caplog.text


def test_assert_opts_leaves_other_none_values_alone():
    """Only title is in the remove_nones list."""
    opts = {"color": None, "colormap": None}
    _assert_opts(opts)
    assert opts == {"color": None, "colormap": None}


def test_assert_opts_accepts_a_fully_populated_opts():
    """A realistic opts dict passes every branch at once."""
    _assert_opts(
        {
            "title": "loss",
            "color": "red",
            "colormap": "Viridis",
            "mode": "lines",
            "markersymbol": "dot",
            "markersize": 10,
            "markerborderwidth": 0,
            "columnnames": ["a"],
            "rownames": ["b"],
            "jpgquality": 100,
            "compresslevel": 6,
            "opacity": 1,
            "fps": 30,
        }
    )


@pytest.mark.parametrize("markersize", [1, 2.5, [1, 2], (1, 2), np.array([1.0, 2.0])])
def test_assert_opts_accepts_scalar_and_sequence_marker_sizes(markersize):
    """markersize may be one number or one per point."""
    _assert_opts({"markersize": markersize})


@requires_assertions
@pytest.mark.parametrize(
    "opts, message",
    [
        ({"color": 5}, "color should be a string"),
        ({"colormap": 5}, "colormap should be string"),
        ({"mode": 5}, "mode should be a string"),
        ({"markersymbol": 5}, "marker symbol should be string"),
        ({"title": 5}, "title should be a string"),
        ({"markersize": 0}, "marker size should be a positive number"),
        ({"markersize": -1}, "marker size should be a positive number"),
        ({"markersize": "big"}, "marker size should be a positive number"),
        ({"markersize": [1, 0]}, "all marker sizes must be positive"),
        ({"markerborderwidth": -1}, "marker border width should be a nonnegative"),
        ({"markerborderwidth": "x"}, "marker border width should be a nonnegative"),
        ({"columnnames": "abc"}, "columnnames should be a list"),
        ({"rownames": "abc"}, "rownames should be a list"),
        ({"jpgquality": "high"}, "JPG quality must be an integer between 0 and 100"),
        ({"jpgquality": -1}, "JPG quality must be an integer between 0 and 100"),
        ({"jpgquality": 101}, "JPG quality must be an integer between 0 and 100"),
        ({"compresslevel": 6.5}, "PNG compress level should be an integer"),
        ({"compresslevel": "fast"}, "PNG compress level should be an integer"),
        ({"compresslevel": True}, "PNG compress level should be an integer"),
        (
            {"compresslevel": 10},
            "PNG compress level should be an integer between 0 and 9",
        ),
        (
            {"compresslevel": -1},
            "PNG compress level should be an integer between 0 and 9",
        ),
        ({"opacity": "half"}, "opacity should be a number"),
        ({"opacity": 1.5}, "opacity should be a number between 0 and 1"),
        ({"fps": "fast"}, "fps should be a number"),
        ({"fps": -1}, "fps must be greater than 0"),
    ],
)
def test_assert_opts_rejects_bad_input(opts, message):
    """Every type and range assertion, one case each."""
    with pytest.raises(AssertionError, match=message):
        _assert_opts(opts)


@pytest.mark.parametrize(
    "opts",
    [
        {"jpgquality": 100},
        {"jpgquality": 0},
        {"compresslevel": 0},
        {"compresslevel": 9},
        {"opacity": 0},
        {"opacity": 1},
        {"fps": 1},
    ],
)
def test_assert_opts_accepts_the_boundaries(opts):
    """The inclusive ends of each range are valid.

    ``opacity=0`` reaches no assertion at all, since its guard tests truthiness
    and zero is falsy. ``compresslevel`` is
    guarded on ``is not None`` instead, precisely because 0 is a level there
    rather than an unset value, so its boundary really is validated.
    """
    _assert_opts(opts)


def _encoded(values, dtype="float64"):
    array = np.asarray(values, dtype=dtype)
    return {
        "dtype": dtype,
        "bdata": base64.b64encode(array.tobytes()).decode("ascii"),
    }


def test_decode_binary_arrays_decodes_a_leaf():
    """A dtype/bdata pair becomes a plain list."""
    assert _decode_binary_arrays(_encoded([1.0, 2.0, 3.0])) == [1.0, 2.0, 3.0]


def test_decode_binary_arrays_honours_a_shape():
    """A 2d array is restored rather than flattened."""
    encoded = _encoded([1.0, 2.0, 3.0, 4.0])
    encoded["shape"] = (2, 2)
    assert _decode_binary_arrays(encoded) == [[1.0, 2.0], [3.0, 4.0]]


@pytest.mark.parametrize("dtype", ["int32", "int64", "float32", "uint8"])
def test_decode_binary_arrays_supports_several_dtypes(dtype):
    """Plotly picks the narrowest dtype that fits, so all of them turn up."""
    assert _decode_binary_arrays(_encoded([1, 2, 3], dtype=dtype)) == [1, 2, 3]


def test_decode_binary_arrays_recurses_into_a_figure():
    """The encoded arrays sit inside the traces of a whole figure dict."""
    figure = {"data": [{"x": _encoded([1.0, 2.0]), "type": "scatter"}]}
    assert _decode_binary_arrays(figure) == {
        "data": [{"x": [1.0, 2.0], "type": "scatter"}]
    }


@pytest.mark.parametrize(
    "value",
    [{"a": 1}, [1, 2], "text", 5, None, {"dtype": "float64"}, {"bdata": "AA=="}],
)
def test_decode_binary_arrays_passes_everything_else_through(value):
    """Only a dict carrying both keys is treated as an encoded array."""
    assert _decode_binary_arrays(value) == value


@pytest.mark.parametrize(
    "encoded",
    [
        {"dtype": "float64", "bdata": "AAAAA"},
        {"dtype": "notadtype", "bdata": "AAAAAAAA8D8="},
        {"dtype": "float64", "bdata": "AAAAAAAA8D8=", "shape": (3, 3)},
    ],
)
def test_decode_binary_arrays_returns_the_original_on_failure(encoded):
    """Bad padding, an unknown dtype and an impossible shape are all survivable.

    ``plotlyplot`` runs this over whatever the installed Plotly produced, so an
    encoding it does not understand must leave the figure intact rather than
    raise out of the client.
    """
    assert _decode_binary_arrays(encoded) is encoded


def test_decode_binary_arrays_yields_an_empty_list_for_junk_base64():
    """A wart worth knowing about: junk decodes to nothing rather than failing.

    ``base64.b64decode`` ignores characters outside its alphabet unless
    ``validate=True``, so ``binascii.Error`` is only raised for bad padding.
    Everything else decodes to an empty buffer and the trace silently empties.
    """
    with pytest.raises(binascii.Error):
        base64.b64decode("!!!", validate=True)
    assert _decode_binary_arrays({"dtype": "float64", "bdata": "!!!"}) == []


# ----------------------------------------- vectorised per-point validators ----
#
# These three helpers used to walk their arguments one element at a time in
# Python. The tests below pin the grouping and the expansion they produce, and
# assert that none of them traverses an array element by element any more.


def test_marker_color_check_keeps_each_label_s_points_in_input_order():
    """Grouping by label must not reorder the points inside a label.

    The browser pairs the Nth colour of a trace with the Nth point of that
    trace, so a grouping that sorted the colours would silently recolour every
    multi-label scatter.
    """
    result = _markerColorCheck(
        np.array([0, 51, 102, 153, 204]),
        _points(5),
        np.array([2, 1, 2, 1, 2]),
        2,
    )
    assert result[1] == [
        "rgba(0, 0, 255, %s)" % (51 / 255.0),
        "rgba(0, 0, 255, %s)" % (153 / 255.0),
    ]
    assert result[2] == [
        "rgba(0, 0, 255, 0.0)",
        "rgba(0, 0, 255, %s)" % (102 / 255.0),
        "rgba(0, 0, 255, %s)" % (204 / 255.0),
    ]


def test_marker_color_check_groups_a_long_single_label_run():
    """One label holding every point is the worst case for the grouping.

    Appending to the label's list is linear; rebuilding it per point, as the
    helper used to, is quadratic -- 20k points took 0.8 s. Correctness is the
    assertion here, the cost is covered by ``example/benchmarks``.
    """
    n = 2000
    result = _markerColorCheck(
        np.zeros(n, dtype=int), _points(n), np.ones(n, dtype=int), 1
    )
    assert list(result) == [1]
    assert result[1] == ["rgba(0, 0, 255, 0.0)"] * n


def test_marker_color_check_indexes_a_palette_by_label_not_by_position():
    """A palette shorter than the point count is indexed by ``Y``.

    Label ``k`` takes the ``k - 1``th palette entry for every one of its
    points, which is what makes a palette distinguishable from a per-point
    array of the same length.
    """
    result = _markerColorCheck(
        np.array([[255, 0, 0], [0, 255, 0]]),
        _points(4),
        np.array([2, 2, 1, 2]),
        2,
    )
    assert result[1] == ["#ff0000"]
    assert result[2] == ["#00ff00"] * 3


def test_marker_color_check_groups_without_indexing_the_label_vector():
    """The label vector is read once, not once per point per lookup.

    The grouping used to index ``Y`` three times for every point -- once to
    expand the palette and twice to key the result dict.
    """
    labels = recording_array([2, 1, 2], dtype=int)
    result = _markerColorCheck(np.array([0, 255]), _points(), labels, 2)
    assert sorted(result) == [1, 2]
    assert labels.counts == {"iter": 0, "getitem": 0, "take": 0}


def test_marker_size_check_expands_a_palette_without_indexing_point_by_point():
    """The per-label expansion is one numpy gather, not a loop over ``Y``."""
    labels = recording_array([2, 1, 2, 1], dtype=int)
    result = _markerSizeCheck(np.array([5.0, 10.0]), _points(4), labels)
    assert result.tolist() == [10.0, 5.0, 10.0, 5.0]
    assert labels.counts == {"iter": 0, "getitem": 0, "take": 0}


def test_assert_opts_validates_a_marker_size_array_without_iterating_it():
    """``_markerSizeCheck`` already scans the array in numpy; this was a second,
    slower scan in Python, paid by every plot call that passes per-point sizes.
    """
    sizes = recording_array([1.0, 2.0, 3.0])
    _assert_opts({"markersize": sizes})
    assert sizes.counts["iter"] == 0


# -- tensor unwrapping, without importing torch ------------------------------


class _FakeTensor:
    """Stands in for ``torch.Tensor``: unwraps through detach/cpu/numpy."""

    def __init__(self, array):
        self._array = array

    def detach(self):
        return self

    def cpu(self):
        return self

    def numpy(self):
        return self._array


class _FakeParameter(_FakeTensor):
    """Stands in for ``torch.nn.Parameter``, which is not a ``Tensor`` here."""


def _tensor_class(name):
    """Build another tensor-like class, unrelated to the ones above.

    It has to be unrelated: a subclass of ``_FakeTensor`` would satisfy an
    isinstance check against the stale types too, so a test built on one would
    pass whether or not the rebinding was noticed.
    """
    return type(
        name,
        (),
        {
            "__init__": _FakeTensor.__init__,
            "detach": _FakeTensor.detach,
            "cpu": _FakeTensor.cpu,
            "numpy": _FakeTensor.numpy,
        },
    )


@pytest.fixture
def fake_torch(monkeypatch):
    """Install a torch stand-in in ``sys.modules`` and hand it back.

    ``_to_numpy`` finds torch through ``sys.modules`` rather than importing it,
    so a module object with the two attributes it reads is enough -- and the
    suite does not have to depend on torch being installed to cover the path.
    """
    module = types.ModuleType("torch")
    module.Tensor = _FakeTensor
    module.nn = types.SimpleNamespace(Parameter=_FakeParameter)
    monkeypatch.setitem(sys.modules, "torch", module)
    return module


def test_to_numpy_coerces_a_list():
    assert isinstance(_to_numpy([1, 2, 3]), np.ndarray)


@pytest.mark.parametrize("value", [np.arange(3), 5, "text", None, {"a": 1}])
def test_to_numpy_passes_everything_else_through(value):
    """Anything that is not a list or a tensor is handed back untouched."""
    assert _to_numpy(value) is value


def test_to_numpy_does_not_import_torch(monkeypatch):
    """The lookup is a ``sys.modules`` read, never an import.

    This is what lets ``import visdom`` skip torch entirely: a caller cannot
    be holding a tensor without having imported torch themselves, so torch
    being absent is proof there is nothing to unwrap.
    """
    monkeypatch.delitem(sys.modules, "torch", raising=False)

    def fail(name, *args, **kwargs):
        raise AssertionError("_to_numpy imported {0!r}".format(name))

    monkeypatch.setattr(builtins, "__import__", fail)
    value = np.arange(3)
    assert _to_numpy(value) is value


@pytest.mark.parametrize("kind", ["Tensor", "Parameter"])
def test_to_numpy_unwraps_a_tensor_once_torch_is_imported(fake_torch, kind):
    """Both of the types the old module-scope list held are still unwrapped."""
    array = np.arange(4).reshape(2, 2)
    cls = fake_torch.Tensor if kind == "Tensor" else fake_torch.nn.Parameter
    assert _to_numpy(cls(array)) is array


def test_to_numpy_picks_up_a_torch_that_finishes_initialising(monkeypatch):
    """A torch that had no ``nn`` on the first call must not stay unusable.

    Holding on to the first answer would be silent: every later tensor would
    be passed through unconverted and reach the server as an object it cannot
    serialise.
    """
    half = types.ModuleType("torch")
    half.Tensor = _FakeTensor
    monkeypatch.setitem(sys.modules, "torch", half)
    untouched = np.arange(2)
    assert _to_numpy(untouched) is untouched

    half.nn = types.SimpleNamespace(Parameter=_FakeParameter)
    array = np.arange(4)
    assert _to_numpy(_FakeParameter(array)) is array


def test_to_numpy_follows_a_torch_reloaded_in_place(fake_torch, monkeypatch):
    """A reload keeps the module object but rebinds the classes."""
    _to_numpy(fake_torch.Tensor(np.arange(2)))

    reloaded = _tensor_class("ReloadedTensor")
    monkeypatch.setattr(fake_torch, "Tensor", reloaded)
    array = np.arange(3)
    assert _to_numpy(reloaded(array)) is array


def test_to_numpy_follows_a_swapped_torch_module(fake_torch, monkeypatch):
    """Replacing the module in ``sys.modules`` is picked up just as well."""
    _to_numpy(fake_torch.Tensor(np.arange(2)))

    swapped = _tensor_class("SwappedTensor")
    replacement = types.ModuleType("torch")
    replacement.Tensor = swapped
    replacement.nn = types.SimpleNamespace(Parameter=_FakeParameter)
    monkeypatch.setitem(sys.modules, "torch", replacement)
    array = np.arange(3)
    assert _to_numpy(swapped(array)) is array


def test_to_numpy_survives_a_half_initialised_torch(monkeypatch):
    """A torch without ``nn`` yet must not raise out of a plot call.

    ``import visdom`` from inside torch's own import leaves a partially
    initialised module in ``sys.modules``; the old code caught the same
    ``AttributeError`` at import time.
    """
    half = types.ModuleType("torch")
    half.Tensor = _FakeTensor
    monkeypatch.setitem(sys.modules, "torch", half)
    value = np.arange(3)
    assert _to_numpy(value) is value


def test_to_numpy_unwraps_a_tensor_while_torch_nn_is_absent(monkeypatch):
    """The missing ``nn`` must not cost the ``Tensor`` that is there.

    Resolving the pair together would discard both the moment one of them is
    missing, and that failure is silent: the tensor is handed back as it came
    in and reaches the server as an object it cannot serialise.
    """
    half = types.ModuleType("torch")
    half.Tensor = _FakeTensor
    monkeypatch.setitem(sys.modules, "torch", half)
    array = np.arange(4)
    assert _to_numpy(_FakeTensor(array)) is array


def test_to_numpy_unwraps_a_parameter_while_torch_tensor_is_absent(monkeypatch):
    """And the other way round, for the same reason."""
    half = types.ModuleType("torch")
    half.nn = types.SimpleNamespace(Parameter=_FakeParameter)
    monkeypatch.setitem(sys.modules, "torch", half)
    array = np.arange(4)
    assert _to_numpy(_FakeParameter(array)) is array


def test_to_numpy_ignores_torch_attributes_that_are_not_types(monkeypatch):
    """A stub whose ``Tensor`` is not a class must not break ``isinstance``.

    Passing a non-type into the isinstance tuple raises ``TypeError`` out of
    the plot call, which is worse than the conversion being skipped.
    """
    stub = types.ModuleType("torch")
    stub.Tensor = object()
    stub.nn = types.SimpleNamespace(Parameter=_FakeParameter)
    monkeypatch.setitem(sys.modules, "torch", stub)
    array = np.arange(4)
    assert _to_numpy(_FakeParameter(array)) is array


def test_torch_types_is_still_an_extension_point(monkeypatch):
    """The module-scope list stays honoured, so an added type still unwraps."""
    monkeypatch.delitem(sys.modules, "torch", raising=False)
    monkeypatch.setattr(visdom, "torch_types", [_FakeTensor])
    array = np.arange(3)
    assert _to_numpy(_FakeTensor(array)) is array


# ------------------------------------------------------------ _finite_range ----


def _reference_finite_range(ar):
    """What the call sites did before ``_finite_range`` existed."""
    finite = ar[np.isfinite(ar)]
    if finite.size > 0:
        return float(finite.min()), float(finite.max())
    return None


@pytest.mark.parametrize(
    "values",
    [
        [1.0, 2.0, 3.0],
        [-5.0, 0.0, 5.0],
        [0.0],
        [np.nan, 3.0, 1.0],
        [np.nan],
        [np.nan, np.nan],
        [np.inf, 2.0, 1.0],
        [-np.inf, 2.0, 1.0],
        [-np.inf, np.inf],
        [-np.inf, np.inf, 4.0],
        [np.inf, np.nan],
        [-np.inf, np.nan],
        [np.inf, np.nan, -np.inf],
        [np.inf],
        [-np.inf],
        [],
        [1, 2, 3],
    ],
)
def test_finite_range_matches_the_mask_it_replaces(values):
    """Every combination of NaN, infinities and emptiness agrees with the mask.

    ``fmin``/``fmax`` skip NaN but *propagate* infinities, which is the one
    case the fast path cannot answer on its own -- so the interesting rows here
    are the ones mixing an infinity with a finite value, and the ones holding
    nothing finite at all.
    """
    ar = np.asarray(values, dtype=np.float64)
    assert _finite_range(ar) == _reference_finite_range(ar)


def test_finite_range_reads_a_multidimensional_array_whole():
    """The reduction is over every axis, as the mask was."""
    ar = np.arange(24, dtype=np.float64).reshape(2, 3, 4)
    assert _finite_range(ar) == (0.0, 23.0)


def test_finite_range_handles_an_integer_array():
    """``histogram`` may be handed ints, which have no NaN to skip."""
    assert _finite_range(np.array([3, -1, 7])) == (-1.0, 7.0)


def test_finite_range_returns_floats_not_numpy_scalars():
    """The call sites compare against Python floats and put them in payloads."""
    low, high = _finite_range(np.array([1.5, 2.5], dtype=np.float32))
    assert type(low) is float and type(high) is float


def _peak_bytes(call):
    """Peak allocation during ``call``, numpy's own buffers included."""
    call()  # first call pays for any one-off import or cache
    tracemalloc.start()
    try:
        call()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize(
    "spelling",
    [
        lambda ar: ar[np.isfinite(ar)],
        lambda ar: ar[~np.isnan(ar)],
    ],
    ids=["isfinite", "isnan"],
)
def test_finite_range_allocates_nothing_without_an_infinity(spelling):
    """The whole point is that the common case allocates nothing.

    The thing to protect is the *allocation*, not the absence of one named
    function: asserting that ``np.isfinite`` goes uncalled would pin a single
    spelling of the mask, and ``ar[~np.isnan(ar)]`` costs exactly as much while
    slipping past it. So the budget is measured instead, and each mask spelling
    is run against the same budget in the same test -- which is what proves the
    budget is tight enough to catch one rather than merely generous.
    """
    ar = np.linspace(0.0, 1.0, 1 << 18)
    ar[0] = np.nan
    budget = ar.nbytes // 64  # a bare bool mask is eight times this, uncompacted

    assert _finite_range(ar) == (ar[1], 1.0)
    assert _peak_bytes(lambda: _finite_range(ar)) < budget
    assert _peak_bytes(lambda: spelling(ar)) > budget


def test_finite_range_falls_back_to_the_mask_for_an_infinity():
    """The slow path is the only way to get the finite extremes past an inf."""
    assert _finite_range(np.array([-np.inf, 1.0, 4.0, np.inf])) == (1.0, 4.0)


# ------------------------------------------------- ndarray tick options ----
#
# ``xtickvals``/``xticklabels`` and their y/z twins are sent to the server
# inside ``opts`` and copied into the layout, so an ndarray there used to make
# ``json.dumps`` raise "Object of type ndarray is not JSON serializable".

TICK_KEYS = [axis + kind for axis in "xyz" for kind in ("tickvals", "ticklabels")]


def test_tick_opts_turns_each_tick_array_into_a_list():
    out = _tick_opts({key: np.array([1, 2]) for key in TICK_KEYS})
    for key in TICK_KEYS:
        assert type(out[key]) is list and out[key] == [1, 2]


def test_tick_opts_flattens_a_2d_array():
    out = _tick_opts({"xtickvals": np.array([[1, 2], [3, 4]])})
    assert out["xtickvals"] == [1, 2, 3, 4]


def test_tick_opts_makes_numpy_scalar_elements_plain_python_values():
    """``tolist()`` keeps NumPy scalars inside an object array, and bytes
    labels stay bytes; neither is JSON serializable."""
    out = _tick_opts(
        {
            "xtickvals": np.array([np.float32(0.5), np.int64(3)], dtype=object),
            "xticklabels": np.array([b"a", b"b"]),
        }
    )
    assert out["xtickvals"] == [0.5, 3]
    assert [type(v) for v in out["xtickvals"]] == [float, int]
    assert out["xticklabels"] == ["a", "b"]


def test_tick_opts_leaves_the_callers_dict_alone():
    ticks = np.array([1, 2])
    opts = {"xtickvals": ticks, "title": "t"}
    out = _tick_opts(opts)
    assert out is not opts
    assert opts == {"xtickvals": ticks, "title": "t"}
    assert opts["xtickvals"] is ticks


@pytest.mark.parametrize(
    "opts",
    [{}, {"title": "t"}, {"xtickvals": [1, 2], "yticklabels": ["a", "b"]}],
    ids=["empty", "no-tick-keys", "lists"],
)
def test_tick_opts_passes_lists_and_missing_keys_through(opts):
    assert _tick_opts(opts) is opts


def test_tick_opts_turns_none_into_an_empty_dict():
    assert _tick_opts(None) == {}


def test_tick_opts_flattens_a_matrix():
    """``np.matrix.ravel()`` stays 2D, which would send a nested list."""
    assert _tick_opts({"xtickvals": np.matrix([[1, 2]])})["xtickvals"] == [1, 2]


def test_tick_opts_decodes_bytes_in_a_matrix():
    out = _tick_opts({"xticklabels": np.matrix([[b"a", b"b"]])})
    assert out["xticklabels"] == ["a", "b"]


def test_tick_opts_turns_masked_entries_into_none():
    ticks = np.ma.masked_array([1, 2, 3], mask=[False, True, False])
    assert _tick_opts({"xtickvals": ticks})["xtickvals"] == [1, None, 3]


@pytest.mark.parametrize(
    "unit, expected",
    [
        ("ns", "2024-01-02T03:04:05.000000000"),
        ("s", "2024-01-02T03:04:05"),
        ("D", "2024-01-02"),
    ],
)
def test_tick_opts_turns_datetime64_into_iso_strings(unit, expected):
    """``tolist()`` gives ints for ns and datetime/date objects otherwise."""
    ticks = np.array(["2024-01-02T03:04:05"], dtype="datetime64[%s]" % unit)
    out = _tick_opts({"xtickvals": ticks})
    assert out["xtickvals"] == [expected]
    json.dumps(out, cls=NanSafeEncoder)


def test_tick_opts_turns_date_objects_into_iso_strings():
    """An object array of ``date``/``datetime`` objects is not JSON serializable."""
    ticks = np.array(
        [datetime.date(2024, 1, 2), datetime.datetime(2024, 1, 2, 3, 4, 5)],
        dtype=object,
    )
    out = _tick_opts({"xtickvals": ticks})
    assert out["xtickvals"] == ["2024-01-02", "2024-01-02T03:04:05"]
    json.dumps(out, cls=NanSafeEncoder)


def test_tick_opts_turns_datetime64_objects_into_iso_strings():
    """``np.datetime64`` scalars in an object array, NaT included."""
    ticks = np.array([np.datetime64("2024-01-02"), np.datetime64("NaT")], dtype=object)
    out = _tick_opts({"xtickvals": ticks})
    assert out["xtickvals"] == ["2024-01-02", None]
    json.dumps(out, cls=NanSafeEncoder)


def test_tick_opts_turns_masked_datetime64_into_none():
    ticks = np.ma.masked_array(
        np.array(["2024-01-02", "2024-01-03"], dtype="datetime64[D]"),
        mask=[False, True],
    )
    assert _tick_opts({"xtickvals": ticks})["xtickvals"] == ["2024-01-02", None]


def test_tick_opts_turns_nat_into_none():
    ticks = np.array(["2024-01-02", "NaT"], dtype="datetime64[D]")
    assert _tick_opts({"xtickvals": ticks})["xtickvals"] == ["2024-01-02", None]


def test_line_sends_datetime64_ticks_as_strings(capture_send):
    ticks = np.array(["2024-01-01", "2024-01-02"], dtype="datetime64[D]")
    sent = capture_send(
        lambda v: v.line(Y=np.array([1.0, 2.0]), opts={"xtickvals": ticks})
    )
    payload = sent["payload"]
    json.dumps(payload, cls=NanSafeEncoder)  # what _send does
    assert payload["layout"]["xaxis"]["tickvals"] == ["2024-01-01", "2024-01-02"]
    assert payload["opts"]["xtickvals"] == ["2024-01-01", "2024-01-02"]


TICKS_2D = {
    "xtickvals": np.array([0, 1, 2]),
    "xticklabels": np.array(["a", "b", "c"]),
    "ytickvals": np.array([0.0, 0.5]),
    "yticklabels": np.array(["lo", "hi"]),
}
TICKS_3D = dict(
    TICKS_2D, ztickvals=np.array([0.0, 1.0]), zticklabels=np.array(["z0", "z1"])
)


@pytest.mark.parametrize(
    "call, axes",
    [
        (lambda v: v.line(Y=np.array([1.0, 2.0, 3.0]), opts=TICKS_2D), "2d"),
        (
            lambda v: v.scatter(X=np.array([[0.0, 1.0], [1.0, 2.0]]), opts=TICKS_2D),
            "2d",
        ),
        (lambda v: v.bar(X=np.array([1.0, 2.0, 3.0]), opts=TICKS_2D), "2d"),
        (lambda v: v.histogram(X=np.array([1.0, 2.0, 2.0]), opts=TICKS_2D), "2d"),
        (lambda v: v.heatmap(X=np.eye(3), opts=dict(TICKS_2D)), "2d"),
        (lambda v: v.contour(X=np.eye(3), opts=TICKS_2D), "2d"),
        (lambda v: v.surf(X=np.eye(3), opts=TICKS_3D), "3d"),
        (lambda v: v.update_window_opts(win="w", opts=TICKS_2D), "2d"),
        # Builds its own layout without tick options, but still sends opts.
        (
            lambda v: v.dual_axis_lines(
                X=np.array([0.0, 1.0]),
                Y1=np.array([1.0, 2.0]),
                Y2=np.array([3.0, 4.0]),
                opts=dict(TICKS_2D),
            ),
            None,
        ),
    ],
    ids=[
        "line",
        "scatter",
        "bar",
        "histogram",
        "heatmap",
        "contour",
        "surf",
        "update_window_opts",
        "dual_axis_lines",
    ],
)
def test_plot_methods_send_array_ticks_as_lists(capture_send, call, axes):
    payload = capture_send(call)["payload"]
    json.dumps(payload, cls=NanSafeEncoder)  # what _send does; raised before the fix

    assert payload["opts"]["xtickvals"] == [0, 1, 2]
    assert type(payload["opts"]["xtickvals"]) is list
    if axes is None:
        return
    layout = payload["layout"]
    scene = layout["scene"] if axes == "3d" else layout
    assert scene["xaxis"]["tickvals"] == [0, 1, 2]
    assert scene["xaxis"]["ticktext"] == ["a", "b", "c"]
    assert scene["yaxis"]["tickvals"] == [0.0, 0.5]
    assert scene["yaxis"]["ticktext"] == ["lo", "hi"]
    if axes == "3d":
        assert scene["zaxis"]["tickvals"] == [0.0, 1.0]
        assert scene["zaxis"]["ticktext"] == ["z0", "z1"]


def test_heatmap_sends_array_names_and_ticks_as_lists(capture_send):
    """Names and ticks go through separate helpers; both must reach JSON."""
    rownames = np.array(["r0", "r1"])
    columnnames = np.array(["c0", "c1", "c2"])
    xtickvals = np.array([0, 1, 2])
    xticklabels = np.array(["a", "b", "c"])
    ytickvals = np.array([0, 1])
    yticklabels = np.array(["lo", "hi"])
    opts = {
        "rownames": rownames,
        "columnnames": columnnames,
        "xtickvals": xtickvals,
        "xticklabels": xticklabels,
        "ytickvals": ytickvals,
        "yticklabels": yticklabels,
    }
    before = dict(opts)
    arrays = {key: value.copy() for key, value in opts.items()}

    payload = capture_send(lambda v: v.heatmap(X=np.eye(2, 3), opts=opts))["payload"]
    json.dumps(payload, cls=NanSafeEncoder)  # what _send does

    sent = payload["opts"]
    expected = {
        "rownames": ["r0", "r1"],
        "columnnames": ["c0", "c1", "c2"],
        "xtickvals": [0, 1, 2],
        "xticklabels": ["a", "b", "c"],
        "ytickvals": [0, 1],
        "yticklabels": ["lo", "hi"],
    }
    for key, value in expected.items():
        assert type(sent[key]) is list and sent[key] == value
    assert payload["data"][0]["x"] == ["c0", "c1", "c2"]
    assert payload["data"][0]["y"] == ["r0", "r1"]
    layout = payload["layout"]
    assert layout["xaxis"]["tickvals"] == [0, 1, 2]
    assert layout["xaxis"]["ticktext"] == ["a", "b", "c"]
    assert layout["yaxis"]["tickvals"] == [0, 1]
    assert layout["yaxis"]["ticktext"] == ["lo", "hi"]

    # The caller's dict keeps its keys and the very same, unchanged arrays.
    assert opts.keys() == before.keys()
    for key, value in before.items():
        assert opts[key] is value
        np.testing.assert_array_equal(opts[key], arrays[key])
        assert opts[key].dtype == arrays[key].dtype


def test_update_window_opts_sends_array_ticks_to_the_3d_scene(capture_send):
    """A 3D window reads its axes from ``scene``, so all three need lists."""
    opts = {
        "xtickvals": np.array([0, 1]),
        "xticklabels": np.array(["x0", "x1"]),
        "ytickvals": np.array([0.0, 0.5]),
        "yticklabels": np.array(["y0", "y1"]),
        "ztickvals": np.array([1, 2, 3]),
        "zticklabels": np.array(["z0", "z1", "z2"]),
    }
    payload = capture_send(lambda v: v.update_window_opts(win="w", opts=opts))[
        "payload"
    ]
    json.dumps(payload, cls=NanSafeEncoder)

    scene = payload["layout"]["scene"]
    expected = {
        "xaxis": ([0, 1], ["x0", "x1"]),
        "yaxis": ([0.0, 0.5], ["y0", "y1"]),
        "zaxis": ([1, 2, 3], ["z0", "z1", "z2"]),
    }
    for axis, (vals, text) in expected.items():
        assert type(scene[axis]["tickvals"]) is list
        assert scene[axis]["tickvals"] == vals
        assert type(scene[axis]["ticktext"]) is list
        assert scene[axis]["ticktext"] == text


def test_tick_opts_keeps_a_nat_string_label_but_drops_a_nat_datetime():
    """NaT is checked on the raw element, not on the text it turns into."""
    out = _tick_opts(
        {
            "xticklabels": np.array(["NaT", "ok"]),
            "xtickvals": np.array(["NaT", "2024-01-02"], dtype="datetime64[D]"),
            "yticklabels": np.array(["NaT", np.datetime64("NaT", "D")], dtype=object),
        }
    )
    assert out["xticklabels"] == ["NaT", "ok"]
    assert out["xtickvals"] == [None, "2024-01-02"]
    assert out["yticklabels"] == ["NaT", None]
