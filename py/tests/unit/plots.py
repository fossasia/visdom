#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for the client's plot payload builders.

Each plot method is a pure transform from arrays to the message the browser
receives, so these run on the ``capture_send`` fixture, which intercepts the
payload, and on ``offline_client`` where only the input validation is under
test. Neither opens a socket or reaches a server.
"""

import datetime
import json
from fractions import Fraction
import math
import subprocess
import sys
import unittest
from unittest.mock import patch
import numpy as np
import pytest
from testutils import recording_array
import visdom
from visdom.utils.shared_utils import NanSafeEncoder

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------- line ----


def test_line_y_1d_no_x(capture_send):
    """Basic 1D Y without X auto-generates x-axis."""
    sent = capture_send(lambda v: v.line(np.array([1.0, 2.0, 3.0])))
    assert "data" in sent["payload"]


def test_line_y_0d_raises(offline_client):
    """Scalar Y raises before reaching scatter."""
    with pytest.raises(AssertionError):
        offline_client.line(np.float64(1.0))


def test_line_y_3d_raises(offline_client):
    """3D Y raises on the ndim check."""
    with pytest.raises(AssertionError):
        offline_client.line(np.ones((2, 3, 4)))


def test_line_y_empty_last_dim_raises(offline_client):
    """Zero-column Y raises on the empty check."""
    with pytest.raises(AssertionError):
        offline_client.line(np.empty((5, 0)))


def test_line_x_3d_raises(offline_client):
    """3D X raises on the ndim check."""
    with pytest.raises(AssertionError):
        offline_client.line(np.array([1.0, 2.0]), X=np.ones((2, 1, 1)))


def test_line_x_shape_mismatch_raises(offline_client):
    """X and Y with different lengths raise on the shape check."""
    with pytest.raises(AssertionError):
        offline_client.line(np.array([1.0, 2.0, 3.0]), X=np.array([0.0, 1.0]))


def test_line_single_line_one_trace(capture_send):
    """1D Y produces exactly one trace."""
    sent = capture_send(lambda v: v.line(np.array([1.0, 2.0, 3.0])))
    assert len(sent["payload"]["data"]) == 1


def test_line_multi_line_2d_y(capture_send):
    """2D Y with M columns produces M traces."""
    Y = np.array([[1.0, 4.0], [2.0, 5.0], [3.0, 6.0]])
    sent = capture_send(lambda v: v.line(Y))
    assert len(sent["payload"]["data"]) == 2


def test_line_y_2d_single_col_one_trace(capture_send):
    """(N,1) Y is squeezed to 1D before building linedata."""
    sent = capture_send(lambda v: v.line(np.array([[1.0], [2.0], [3.0]])))
    assert len(sent["payload"]["data"]) == 1


def test_line_y_2d_x_1d_broadcasts(capture_send):
    """1D X is tiled to match the shape of 2D Y."""
    Y = np.array([[1.0, 4.0], [2.0, 5.0], [3.0, 6.0]])
    X = np.array([0.0, 1.0, 2.0])
    sent = capture_send(lambda v: v.line(Y, X=X))
    assert "data" in sent["payload"]


def test_line_update_append_requires_x(offline_client):
    """update='append' without X raises before sending."""
    with pytest.raises(AssertionError):
        offline_client.line(np.array([1.0, 2.0]), win="w", update="append")


def test_line_update_append_sets_append_true(capture_send):
    """Existing window with update='append' sets append=True in payload."""
    Y = np.array([1.0, 2.0])
    X = np.array([0.0, 1.0])
    sent = capture_send(
        lambda v: v.line(Y, X=X, win="w", update="append"), win_exists=True
    )
    assert sent["payload"]["append"]


def test_line_update_replace_sets_append_false(capture_send):
    """update='replace' sets append=False in payload."""
    Y = np.array([1.0, 2.0])
    X = np.array([0.0, 1.0])
    sent = capture_send(lambda v: v.line(Y, X=X, win="w", update="replace"))
    assert not sent["payload"]["append"]


def test_line_update_replace_uses_update_endpoint(capture_send):
    """update='replace' routes to the update endpoint."""
    Y = np.array([1.0, 2.0])
    X = np.array([0.0, 1.0])
    sent = capture_send(lambda v: v.line(Y, X=X, win="w", update="replace"))
    assert sent["endpoint"] == "update"


def test_line_update_append_new_window_no_append_key(capture_send):
    """New window with update='append' falls back to creation, no append key."""
    Y = np.array([1.0, 2.0])
    X = np.array([0.0, 1.0])
    sent = capture_send(
        lambda v: v.line(Y, X=X, win="w", update="append"), win_exists=False
    )
    assert "append" not in sent["payload"]


def test_line_update_append_without_preflight_skips_the_probe(
    capture_send, offline_client
):
    """With the preflight off the append is one POST, not two.

    The layout an append deliberately leaves empty rides along as
    ``layout_create``, which the server reads only if it has to create the
    window this append landed on.
    """
    offline_client.use_preflight_checks = False
    Y = np.array([1.0, 2.0])
    X = np.array([0.0, 1.0])
    with patch.object(offline_client, "win_exists") as probe:
        sent = capture_send(
            lambda v: v.line(Y, X=X, win="w", update="append", opts=dict(title="t"))
        )
    assert not probe.called
    assert sent["endpoint"] == "update"
    assert sent["payload"]["append"]
    assert sent["payload"]["layout"] == {}
    assert sent["payload"]["layout_create"]["title"] == {"text": "t"}


def test_line_update_replace_without_preflight_sends_no_layout_create(
    capture_send, offline_client
):
    """Only an append can create a window, so only an append carries the key."""
    offline_client.use_preflight_checks = False
    sent = capture_send(
        lambda v: v.line(
            np.array([1.0, 2.0]), X=np.array([0.0, 1.0]), win="w", update="replace"
        )
    )
    assert "layout_create" not in sent["payload"]


def test_line_update_remove_sends_delete(capture_send):
    """update='remove' sends delete=True without touching Y."""
    sent = capture_send(lambda v: v.line(None, win="w", name="trace1", update="remove"))
    assert sent["payload"]["delete"]


def test_line_nan_y_passes_through(capture_send):
    """All-NaN Y values survive into the payload for use as update mask."""
    Y = np.array([np.nan, np.nan, np.nan])
    X = np.array([0.0, 1.0, 2.0])
    sent = capture_send(
        lambda v: v.line(Y, X=X, win="w", update="append"), win_exists=True
    )
    assert all(np.isnan(value) for value in sent["payload"]["data"][0]["y"])


def test_line_inf_y_passes_through(capture_send):
    """Inf Y values pass through without raising."""
    Y = np.array([np.inf, 1.0, -np.inf])
    X = np.array([0.0, 1.0, 2.0])
    sent = capture_send(lambda v: v.line(Y, X=X))
    y_vals = sent["payload"]["data"][0]["y"]
    assert np.isinf(y_vals[0])
    assert np.isinf(y_vals[2])


MASKED_LINE = np.ma.array([3.0, 777.0, 5.0], mask=[False, True, False])


@pytest.mark.parametrize(
    "Y, kwargs",
    [
        (MASKED_LINE, {}),
        (MASKED_LINE, {"X": [1, 2, 3], "win": "w", "update": "append"}),
        (np.ma.array(np.matrix([[3.0], [777.0], [5.0]]), mask=[[0], [1], [0]]), {}),
    ],
    ids=["create", "append", "matrix"],
)
def test_line_masked_y_is_sent_as_a_gap(capture_send, Y, kwargs):
    """A masked value breaks the line, as NaN does, instead of being drawn."""
    sent = capture_send(lambda v: v.line(Y, **kwargs))
    assert sent["payload"]["data"][0]["y"] == [3.0, None, 5.0]


def test_line_masked_value_hides_only_its_own_line(capture_send):
    """In a 2D Y, a masked value leaves the other lines complete."""
    Y = np.ma.array([[3.0, 1.0], [777.0, 2.0]], mask=[[0, 0], [1, 0]])
    sent = capture_send(lambda v: v.line(Y, X=[10.0, 20.0]))
    first, second = sent["payload"]["data"]
    assert (first["x"], first["y"]) == ([10.0, 20.0], [3.0, None])
    assert (second["x"], second["y"]) == ([10.0, 20.0], [1.0, 2.0])


@pytest.mark.parametrize("axis", ["X", "Z"])
def test_line_masked_x_and_z_are_sent_as_gaps(capture_send, axis):
    """A mask on X or Z is kept when only that input is masked."""
    sent = capture_send(lambda v: v.line([1, 2, 3], **{axis: MASKED_LINE}))
    assert sent["payload"]["data"][0][axis.lower()] == [3.0, None, 5.0]


@pytest.mark.parametrize("axis", ["X", "Z"])
def test_line_masked_x_or_z_shared_by_all_lines(capture_send, axis):
    """A masked 1D X or Z is repeated for every line with its mask."""
    Y = np.arange(6.0).reshape(3, 2)
    sent = capture_send(lambda v: v.line(Y, **{axis: MASKED_LINE}))
    traces = sent["payload"]["data"]
    assert [t[axis.lower()] for t in traces] == [[3.0, None, 5.0]] * 2


def test_line_fully_masked_y_is_all_gaps(capture_send):
    """A line with every value masked is sent as gaps only."""
    sent = capture_send(lambda v: v.line(np.ma.masked_all(3)))
    assert sent["payload"]["data"][0]["y"] == [None, None, None]


# ------------------------------------------------------------------- scatter ----


def test_scatter_nx2_input(capture_send):
    """Nx2 X produces a scatter trace."""
    X = np.array([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]])
    sent = capture_send(lambda v: v.scatter(X))
    assert sent["payload"]["data"][0]["type"] == "scatter"


def test_scatter_nx3_input_produces_scatter3d(capture_send):
    """Nx3 X produces a scatter3d trace."""
    X = np.array([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]])
    sent = capture_send(lambda v: v.scatter(X))
    assert sent["payload"]["data"][0]["type"] == "scatter3d"


def test_scatter_x_1d_raises(offline_client):
    """1D X raises on the ndim check."""
    with pytest.raises(AssertionError):
        offline_client.scatter(np.array([1.0, 2.0, 3.0]))


def test_scatter_x_wrong_cols_raises(offline_client):
    """X with column count other than 2 or 3 raises."""
    with pytest.raises(AssertionError):
        offline_client.scatter(np.ones((3, 4)))


def test_scatter_y_size_mismatch_raises(offline_client):
    """Y length not matching X row count raises."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    with pytest.raises(AssertionError):
        offline_client.scatter(X, Y=np.array([1, 2, 3]))


@pytest.mark.parametrize("bad", [np.nan, np.inf], ids=["nan", "inf"])
def test_scatter_non_finite_label_raises(offline_client, bad):
    """A non-finite Y label raises via the isfinite check in _normalize_labels."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    with pytest.raises(AssertionError):
        offline_client.scatter(X, Y=np.array([1.0, bad]))


def test_scatter_multiple_labels_produce_multiple_traces(capture_send):
    """Distinct Y label values produce one trace each."""
    X = np.array([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]])
    sent = capture_send(lambda v: v.scatter(X, Y=np.array([1, 1, 2])))
    assert len(sent["payload"]["data"]) == 2


def test_scatter_name_with_multiple_labels_raises(offline_client):
    """name= combined with multiple label groups raises."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    with pytest.raises(AssertionError):
        offline_client.scatter(X, Y=np.array([1, 2]), name="trace1")


def test_scatter_legend_none_uses_default_name(capture_send):
    """legend=None does not raise TypeError, falls back to default name and hides legend."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    sent = capture_send(lambda v: v.scatter(X, opts={"legend": None}))
    assert sent["payload"]["data"][0]["name"] == "1"
    assert sent["payload"]["layout"]["showlegend"] is False


def test_scatter_legend_empty_sequence_raises(offline_client):
    """legend=[] raises AssertionError rather than IndexError."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    with pytest.raises(
        AssertionError, match="largest label should not be greater than size"
    ):
        offline_client.scatter(X, opts={"legend": []})


def test_scatter_legend_invalid_type_raises(offline_client):
    """legend with a non-sequence type raises AssertionError."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    with pytest.raises(AssertionError, match=r"opts\.legend must be a list or tuple"):
        offline_client.scatter(X, opts={"legend": "not-a-list"})


def test_line_legend_none_uses_default_name(capture_send):
    """line with legend=None does not raise TypeError and does not enable legend."""
    Y = np.array([1.0, 2.0, 3.0])
    sent = capture_send(lambda v: v.line(Y, opts={"legend": None}))
    assert sent["payload"]["data"][0]["name"] == "1"
    assert sent["payload"]["layout"]["showlegend"] is False


def test_line_legend_empty_sequence_raises(offline_client):
    """line with legend=[] raises AssertionError rather than IndexError."""
    Y = np.array([1.0, 2.0, 3.0])
    with pytest.raises(
        AssertionError, match="largest label should not be greater than size"
    ):
        offline_client.line(Y, opts={"legend": []})


def test_scatter_store_history_without_preflight_always_updates(
    capture_send, offline_client
):
    """One POST either way: /update appends the frame, or builds the pane."""
    offline_client.use_preflight_checks = False
    with patch.object(offline_client, "win_exists") as probe:
        sent = capture_send(
            lambda v: v.scatter(
                np.array([[1.0, 2.0]]), win="w", opts=dict(store_history=True)
            )
        )
    assert not probe.called
    assert sent["endpoint"] == "update"
    assert sent["payload"]["append"]


def test_scatter_store_history_with_update_raises(offline_client):
    """store_history=True combined with update raises ValueError."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    with pytest.raises(ValueError):
        offline_client.scatter(
            X, opts={"store_history": True}, update="append", win="w"
        )


def test_scatter_update_without_win_raises(offline_client):
    """update without a win raises ValueError."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    with pytest.raises(ValueError):
        offline_client.scatter(X, update="replace")


def test_scatter_update_remove_requires_name(offline_client):
    """update='remove' without name raises."""
    with pytest.raises(AssertionError):
        offline_client.scatter(None, win="w", update="remove")


def test_scatter_update_remove_sends_delete(capture_send):
    """update='remove' sends delete=True in payload."""
    sent = capture_send(
        lambda v: v.scatter(None, win="w", name="trace1", update="remove")
    )
    assert sent["payload"]["delete"]


def test_scatter_update_append_sets_append_true(capture_send):
    """Existing window with update='append' sets append=True."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    sent = capture_send(
        lambda v: v.scatter(X, win="w", update="append"), win_exists=True
    )
    assert sent["payload"]["append"]


def test_scatter_update_replace_sets_append_false(capture_send):
    """update='replace' sets append=False in payload."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    sent = capture_send(lambda v: v.scatter(X, win="w", update="replace"))
    assert not sent["payload"]["append"]


def test_scatter_name_based_update_1d_x_1d_y(capture_send):
    """Name-based update stacks 1D X and Y into Nx2 before sending."""
    X = np.array([1.0, 2.0, 3.0])
    Y = np.array([4.0, 5.0, 6.0])
    sent = capture_send(
        lambda v: v.scatter(X, Y=Y, win="w", update="append", name="t1"),
        win_exists=True,
    )
    data = sent["payload"]["data"][0]
    assert data["x"] == [1.0, 2.0, 3.0]
    assert data["y"] == [4.0, 5.0, 6.0]


@pytest.mark.parametrize("update", ["append", "replace"])
@pytest.mark.parametrize("axis", ["x", "y"])
def test_scatter_named_update_preserves_masked_coordinates(capture_send, update, axis):
    masked = np.ma.array([4, 999, 6], mask=[False, True, False])
    plain = np.arange(3)
    x, y = (masked, plain) if axis == "x" else (plain, masked)
    sent = capture_send(
        lambda v: v.scatter(x, Y=y, win="w", name="loss", update=update),
        win_exists=True,
    )
    trace = sent["payload"]["data"][0]
    assert trace[axis] == [4, None, 6]
    assert trace["y" if axis == "x" else "x"] == [0, 1, 2]


def test_scatter_3d_aspectmode_forwarded_to_scene(capture_send):
    """aspectmode opt reaches layout.scene for a 3D scatter."""
    X = np.array([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]])
    sent = capture_send(lambda v: v.scatter(X, opts={"aspectmode": "data"}))
    assert sent["payload"]["layout"]["scene"]["aspectmode"] == "data"


def test_scatter_3d_aspectmode_absent_by_default(capture_send):
    """No aspectmode key is emitted when the opt is not set."""
    X = np.array([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]])
    sent = capture_send(lambda v: v.scatter(X))
    assert "aspectmode" not in sent["payload"]["layout"]["scene"]


def test_scatter_2d_ignores_aspectmode(capture_send):
    """A 2D scatter builds no scene, so aspectmode has nowhere to land."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    sent = capture_send(lambda v: v.scatter(X, opts={"aspectmode": "data"}))
    assert "scene" not in sent["payload"]["layout"]


@pytest.mark.parametrize("bad", ["bogus", ""], ids=["unknown", "empty"])
def test_scatter_invalid_aspectmode_raises(offline_client, bad):
    """A non-enum aspectmode value raises in _assert_opts, falsy included."""
    X = np.array([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]])
    with pytest.raises(AssertionError):
        offline_client.scatter(X, opts={"aspectmode": bad})


def test_scatter_3d_aspectratio_forwarded_to_scene(capture_send):
    """aspectratio opt reaches layout.scene for manual mode."""
    X = np.array([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]])
    ratio = {"x": 1, "y": 1, "z": 0.5}
    sent = capture_send(
        lambda v: v.scatter(X, opts={"aspectmode": "manual", "aspectratio": ratio})
    )
    scene = sent["payload"]["layout"]["scene"]
    assert scene["aspectmode"] == "manual"
    assert scene["aspectratio"] == ratio


def test_scatter_aspectratio_missing_axis_raises(offline_client):
    """An aspectratio dict without all of x, y, z raises."""
    X = np.array([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]])
    with pytest.raises(AssertionError):
        offline_client.scatter(X, opts={"aspectratio": {"x": 1, "y": 1}})


def test_line_3d_aspectmode_forwarded_to_scene(capture_send):
    """aspectmode reaches layout.scene and x/y/z stay on their own axes."""
    Y = np.array([1.0, 2.0, 3.0])
    X = np.array([10.0, 20.0, 30.0])
    Z = np.array([100.0, 200.0, 300.0])
    sent = capture_send(
        lambda v: v.line(Y, X=X, Z=Z, is3d=True, opts={"aspectmode": "cube"})
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"] == [10.0, 20.0, 30.0]
    assert trace["y"] == [1.0, 2.0, 3.0]
    assert trace["z"] == [100.0, 200.0, 300.0]
    assert sent["payload"]["layout"]["scene"]["aspectmode"] == "cube"


# ----------------------------------------------------------------- traceopts ----
#
# ``scatter`` merges ``opts["traceopts"]["plotly"][<trace name>]`` into the
# trace it built, and that merge is the only way a title can reach a trace.
# The title normalization runs on it alone for that reason: the helper descends
# into lists, so running it over the finished trace cost one call per plotted
# coordinate and could rewrite nothing. These tests hold both halves -- the
# normalization still happens, and the coordinates are not walked.


def _normalize_spy():
    """``_normalize_title_strings`` wrapped so the tests can see its arguments.

    The helper recurses through the module global, so patching it records every
    node it visits, not just the top-level call.
    """
    real = visdom._normalize_title_strings
    seen = []

    def spy(value):
        seen.append(value)
        return real(value)

    return spy, seen


def _traceopts(**plotly):
    return {"traceopts": {"plotly": plotly}}


def test_scatter_traceopts_title_string_is_normalized(capture_send):
    """A bare string title in a user's trace options is still rewritten."""
    sent = capture_send(
        lambda v: v.line(np.array([1.0, 2.0]), opts=_traceopts(**{"1": {"title": "s"}}))
    )
    assert sent["payload"]["data"][0]["title"] == {"text": "s"}


def test_scatter_traceopts_nested_title_is_normalized(capture_send):
    """marker.colorbar.title is the one title plotly really allows on a trace."""
    sent = capture_send(
        lambda v: v.line(
            np.array([1.0, 2.0]),
            opts=_traceopts(**{"1": {"marker": {"colorbar": {"title": "scale"}}}}),
        )
    )
    marker = sent["payload"]["data"][0]["marker"]
    assert marker["colorbar"]["title"] == {"text": "scale"}


def test_scatter_traceopts_without_a_title_are_merged_unchanged(capture_send):
    """Normalizing the merged subtree must not disturb the rest of it."""
    sent = capture_send(
        lambda v: v.line(
            np.array([1.0, 2.0]),
            opts=_traceopts(**{"1": {"hovertemplate": "%{y}", "opacity": 0.5}}),
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["hovertemplate"] == "%{y}"
    assert trace["opacity"] == 0.5


def test_scatter_traceopts_are_not_mutated(capture_send):
    """The caller keeps their own options dict; the helper returns a new one."""
    given = {"1": {"title": "s"}}
    capture_send(lambda v: v.line(np.array([1.0, 2.0]), opts=_traceopts(**given)))
    assert given == {"1": {"title": "s"}}


def test_scatter_does_not_normalize_titles_over_the_trace(capture_send):
    """The finished trace is never handed to the title helper.

    Asserting on what the helper is called with rather than on how long the
    call takes: a wall-clock budget is not safe on a shared CI runner, and the
    cost here is one call per plotted point, which is a shape, not a duration.
    """
    spy, seen = _normalize_spy()
    with patch("visdom._normalize_title_strings", side_effect=spy):
        sent = capture_send(lambda v: v.line(np.array([1.0, 2.0, 3.0])))

    trace = sent["payload"]["data"][0]
    assert not any(isinstance(node, dict) and "type" in node for node in seen)
    assert trace["y"] not in seen
    assert trace["x"] not in seen
    assert trace["y"] == [1.0, 2.0, 3.0]


def test_scatter_normalizes_titles_over_the_merged_trace_options(capture_send):
    """The other half: the subtree that can carry a title is still visited."""
    spy, seen = _normalize_spy()
    with patch("visdom._normalize_title_strings", side_effect=spy):
        capture_send(
            lambda v: v.line(
                np.array([1.0, 2.0]), opts=_traceopts(**{"1": {"title": "s"}})
            )
        )
    assert {"title": "s"} in seen


# ------------------------------------------------------------------- heatmap ----


def test_heatmap_nx_m_input(capture_send):
    """NxM X produces a heatmap trace."""
    X = np.array([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]])
    sent = capture_send(lambda v: v.heatmap(X))
    assert sent["payload"]["data"][0]["type"] == "heatmap"


def test_heatmap_x_not_2d_raises(offline_client):
    """1D X raises on the 2D check."""
    with pytest.raises(AssertionError):
        offline_client.heatmap(np.array([1.0, 2.0, 3.0]))


def test_heatmap_invalid_update_raises(offline_client):
    """Unknown update value raises before building data."""
    with pytest.raises(AssertionError):
        offline_client.heatmap(np.ones((3, 3)), update="badvalue")


_UPDATE_CALLS = {
    "line": lambda v, u: v.line(X=np.array([1]), Y=np.array([1.0]), win="w", update=u),
    "scatter": lambda v, u: v.scatter(X=np.ones((1, 2)), win="w", update=u),
    "learning_curve": lambda v, u: v.learning_curve(
        {"loss": [0.5]}, step=[1], win="w", update=u
    ),
}


@pytest.mark.parametrize(
    "update",
    ["apend", "Append", "APPEND", True, ["append"]],
    ids=["apend", "Append", "APPEND", "True", "list"],
)
@pytest.mark.parametrize("method", sorted(_UPDATE_CALLS))
def test_misspelled_update_raises_instead_of_replacing(offline_client, method, update):
    """Anything that isn't 'append' replaces the data, so a typo used to
    silently wipe the plot. It must raise before anything is sent."""
    with patch.object(offline_client, "_send") as send:
        with pytest.raises(ValueError, match="update must be one of"):
            _UPDATE_CALLS[method](offline_client, update)
    send.assert_not_called()


@pytest.mark.parametrize("update", ["append", "replace", "insert", "new"])
@pytest.mark.parametrize("method", sorted(_UPDATE_CALLS))
def test_known_update_values_are_still_accepted(offline_client, method, update):
    """'insert' and 'new' stay valid: the examples use them to add a trace."""
    with patch.object(offline_client, "_send", return_value="w") as send:
        _UPDATE_CALLS[method](offline_client, update)
    send.assert_called()


@pytest.mark.parametrize(
    "call",
    [
        lambda v: v.line(X=None, Y=np.array([1.0]), win="w", update="apend"),
        lambda v: v.learning_curve({"loss": [0.5]}, step=[1, 2], update="apend"),
        lambda v: v.learning_curve([0.5], update="apend"),
    ],
    ids=["line_without_X", "learning_curve_bad_step", "learning_curve_bad_metrics"],
)
def test_update_is_checked_before_the_other_arguments(offline_client, call):
    """A typo in update is reported as such, not as whatever argument check
    happens to run first."""
    with pytest.raises(ValueError, match="update must be one of"):
        call(offline_client)


def test_heatmap_colormap_defaults_to_viridis(capture_send):
    """colormap defaults to Viridis when not specified."""
    sent = capture_send(lambda v: v.heatmap(np.ones((2, 2))))
    assert sent["payload"]["opts"]["colormap"] == "Viridis"


def test_heatmap_append_row_sets_update_dir(capture_send):
    """appendRow sets updateDir and append=True on the update endpoint."""
    sent = capture_send(
        lambda v: v.heatmap(np.ones((2, 2)), update="appendRow", win="w")
    )
    assert sent["payload"]["updateDir"] == "appendRow"
    assert sent["payload"]["append"]
    assert sent["endpoint"] == "update"


def test_heatmap_append_column_sets_update_dir(capture_send):
    """appendColumn sets updateDir and append=True."""
    sent = capture_send(
        lambda v: v.heatmap(np.ones((2, 2)), update="appendColumn", win="w")
    )
    assert sent["payload"]["updateDir"] == "appendColumn"
    assert sent["payload"]["append"]


def test_heatmap_replace_sets_append_false(capture_send):
    """replace sets append=False on the update endpoint."""
    sent = capture_send(lambda v: v.heatmap(np.ones((2, 2)), update="replace", win="w"))
    assert not sent["payload"]["append"]


@pytest.mark.parametrize(
    "update", ["appendRow", "appendColumn", "prependRow", "prependColumn"]
)
def test_heatmap_append_sends_creation_only_layout(capture_send, update):
    opts = dict(title="Heat", xlabel="epoch", ylabel="sample", marginleft=7)
    normal = capture_send(lambda v: v.heatmap(np.ones((2, 2)), opts=dict(opts)))
    appended = capture_send(
        lambda v: v.heatmap(np.ones((2, 2)), win="w", update=update, opts=dict(opts))
    )
    assert appended["payload"]["layout"] == {}
    assert appended["payload"]["layout_create"] == normal["payload"]["layout"]


@pytest.mark.parametrize(
    "update", ["appendRow", "appendColumn", "prependRow", "prependColumn"]
)
def test_heatmap_append_only_sends_a_colormap_that_was_given(capture_send, update):
    default = capture_send(lambda v: v.heatmap(np.ones((2, 2)), win="w", update=update))
    assert default["payload"]["data"][0]["colorscale"] is None
    assert "colormap" not in default["payload"]["opts"]

    explicit = capture_send(
        lambda v: v.heatmap(
            np.ones((2, 2)), win="w", update=update, opts=dict(colormap="Hot")
        )
    )
    assert explicit["payload"]["data"][0]["colorscale"] == "Hot"


@pytest.mark.parametrize("update", [None, "replace", "remove"])
def test_heatmap_non_append_does_not_send_creation_layout(capture_send, update):
    sent = capture_send(lambda v: v.heatmap(np.ones((2, 2)), win="w", update=update))
    assert "layout_create" not in sent["payload"]


def test_heatmap_nan_values_pass_through(capture_send):
    """NaN values in X pass through to the payload without raising."""
    X = np.array([[1.0, np.nan], [np.nan, 4.0]])
    sent = capture_send(lambda v: v.heatmap(X))
    z = sent["payload"]["data"][0]["z"]
    assert np.isnan(z[0][1])
    assert np.isnan(z[1][0])


# ----------------------------------------------------------------------- bar ----


def test_bar_1d_x_one_trace(capture_send):
    """1D X produces a single bar trace."""
    sent = capture_send(lambda v: v.bar(np.array([1.0, 2.0, 3.0])))
    assert len(sent["payload"]["data"]) == 1
    assert sent["payload"]["data"][0]["type"] == "bar"


def test_bar_2d_x_one_trace_per_column(capture_send):
    """NxM X produces M bar traces."""
    X = np.array([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]])
    sent = capture_send(lambda v: v.bar(X))
    assert len(sent["payload"]["data"]) == 2


def test_bar_3d_x_raises(offline_client):
    """3D X raises on the ndim check."""
    with pytest.raises(AssertionError):
        offline_client.bar(np.ones((2, 3, 4)))


def test_bar_x_y_length_mismatch_raises(offline_client):
    """Y with a different length than X raises."""
    with pytest.raises(AssertionError):
        offline_client.bar(np.array([1.0, 2.0, 3.0]), Y=np.array([1.0, 2.0]))


def test_bar_default_x_axis_is_one_based(capture_send):
    """Without Y the x-axis is 1..N."""
    sent = capture_send(lambda v: v.bar(np.array([1.0, 2.0, 3.0])))
    assert sent["payload"]["data"][0]["x"] == [1, 2, 3]


def test_bar_y_sets_x_axis_values(capture_send):
    """Y supplies the x-axis values."""
    sent = capture_send(lambda v: v.bar(np.array([1.0, 2.0]), Y=np.array([10.0, 20.0])))
    assert sent["payload"]["data"][0]["x"] == [10.0, 20.0]


def test_bar_column_values_go_to_y(capture_send):
    """Each trace carries its own column of X as bar heights."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    sent = capture_send(lambda v: v.bar(X))
    assert sent["payload"]["data"][0]["y"] == [1.0, 3.0]
    assert sent["payload"]["data"][1]["y"] == [2.0, 4.0]


def test_bar_rownames_replace_x_axis(capture_send):
    """rownames are used as x-axis labels instead of Y."""
    sent = capture_send(
        lambda v: v.bar(np.array([1.0, 2.0, 3.0]), opts={"rownames": ["a", "b", "c"]})
    )
    assert sent["payload"]["data"][0]["x"] == ["a", "b", "c"]


def test_bar_rownames_length_mismatch_raises(offline_client):
    """rownames shorter than the number of rows raises."""
    with pytest.raises(AssertionError):
        offline_client.bar(np.array([1.0, 2.0, 3.0]), opts={"rownames": ["a", "b"]})


def test_bar_legend_sets_trace_names(capture_send):
    """legend labels name each column trace."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    sent = capture_send(lambda v: v.bar(X, opts={"legend": ["first", "second"]}))
    assert [trace["name"] for trace in sent["payload"]["data"]] == ["first", "second"]


def test_bar_legend_length_mismatch_raises(offline_client):
    """legend length not matching the column count raises."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    with pytest.raises(AssertionError):
        offline_client.bar(X, opts={"legend": ["only_one"]})


def test_bar_legend_on_1d_x_transposes(capture_send):
    """1D X with a legend is treated as one row of grouped bars."""
    sent = capture_send(
        lambda v: v.bar(np.array([1.0, 2.0, 3.0]), opts={"legend": ["a", "b", "c"]})
    )
    assert len(sent["payload"]["data"]) == 3


def test_bar_legend_with_rownames_on_1d_raises(offline_client):
    """legend and rownames together on 1D X raise."""
    opts = {"legend": ["a", "b", "c"], "rownames": ["x", "y", "z"]}
    with pytest.raises(AssertionError):
        offline_client.bar(np.array([1.0, 2.0, 3.0]), opts=opts)


def test_bar_size_one_x_renders(capture_send):
    """Regression test for #1787: a single-value X used to collapse to a
    0-d array via an unconditional np.squeeze() and fail the ndim assert."""
    sent = capture_send(lambda v: v.bar(np.array([5.0])))
    assert sent["payload"]["data"][0]["y"] == [5.0]


def test_bar_size_one_y_renders(capture_send):
    """Regression test for #1787: a single-value Y hit the same unconditional
    np.squeeze() bug as X, one call deeper in bar()."""
    sent = capture_send(lambda v: v.bar(np.array([5.0]), Y=np.array([10.0])))
    assert sent["payload"]["data"][0]["x"] == [10.0]


def test_bar_2d_row_vector_still_squeezes(capture_send):
    """A 2D row vector must still collapse to a single 1D trace, matching
    np.squeeze()'s original behavior -- only the size-1 case should be
    guarded, not squeezing in general."""
    sent = capture_send(lambda v: v.bar(np.array([[1.0, 2.0, 3.0, 4.0, 5.0]])))
    assert len(sent["payload"]["data"]) == 1
    assert sent["payload"]["data"][0]["y"] == [1.0, 2.0, 3.0, 4.0, 5.0]


@pytest.mark.parametrize(
    "kwargs, positions, heights",
    [
        ({"Y": [10]}, [10], [[1], [2]]),
        ({"Y": [10], "opts": {"rownames": None}}, [10], [[1], [2]]),
        ({"opts": {"rownames": ["run"]}}, ["run"], [[1], [2]]),
        ({"Y": [10, 20]}, [10, 20], [[1, 2]]),
        ({"opts": {"rownames": ["a", "b"]}}, ["a", "b"], [[1, 2]]),
    ],
)
def test_bar_row_vector_uses_explicit_row_coordinates(
    capture_send, kwargs, positions, heights
):
    sent = capture_send(lambda v: v.bar(np.array([[1, 2]]), **kwargs))
    traces = sent["payload"]["data"]
    assert [trace["y"] for trace in traces] == heights
    assert all(trace["x"] == positions for trace in traces)


def test_bar_stacked_sets_barmode(capture_send):
    """stacked=True stacks the columns instead of grouping them."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    sent = capture_send(lambda v: v.bar(X, opts={"stacked": True}))
    assert sent["payload"]["layout"]["barmode"] == "stack"


@pytest.mark.parametrize(
    "positions, expected",
    [
        *[
            (
                np.array(["2026-01-01", "2026-01-02"], dtype=f"datetime64[{unit}]"),
                [f"2026-01-01{suffix}", f"2026-01-02{suffix}"],
            )
            for unit, suffix in zip(
                ["D", "s", "ms", "ns"],
                ["", "T00:00:00", "T00:00:00.000", "T00:00:00.000000000"],
            )
        ],
        *[
            pytest.param(
                np.array(
                    [-(2**63 - 1), -1, 0, 1, 2**63 - 1], dtype=f"timedelta64[{unit}]"
                ),
                [
                    float(Fraction(count) * Fraction(seconds))
                    for count in [-(2**63 - 1), -1, 0, 1, 2**63 - 1]
                ],
                id=f"duration-{unit}",
            )
            for unit, seconds in [
                ("W", "604800"),
                ("D", "86400"),
                ("h", "3600"),
                ("m", "60"),
                ("s", "1"),
                ("ms", ".001"),
                ("us", ".000001"),
                ("ns", ".000000001"),
                ("ps", ".000000000001"),
                ("fs", ".000000000000001"),
                ("as", ".000000000000000001"),
                ("3h", "10800"),
                ("2ms", ".002"),
            ]
        ],
        (
            np.array(
                [datetime.timedelta(milliseconds=n) for n in [-1500, 250, 0]],
                dtype=object,
            ),
            [-1.5, 0.25, 0.0],
        ),
        *[
            (
                np.ma.array(
                    ["NaT", 1], dtype=f"timedelta64[{unit}]", mask=[False, True]
                ),
                [None, None],
            )
            for unit in ["M", "Y"]
        ],
        *[
            (np.ma.array([1, 2], dtype=f"timedelta64[{unit}]", mask=True), [None, None])
            for unit in ["M", "Y"]
        ],
        (np.array([1, 2, "NaT"], dtype="timedelta64"), [1, 2, None]),
        (np.ma.array([1, 2], dtype="timedelta64", mask=[0, 1]), [1, None]),
        (np.ma.array([1, 2], dtype="timedelta64", mask=True), [None, None]),
        (np.array([10, 20, 50], dtype="timedelta64[s]"), [10.0, 20.0, 50.0]),
        (np.array([1, 2], dtype="timedelta64[h]"), [3600.0, 7200.0]),
        (np.array([60, 120], dtype="timedelta64[m]"), [3600.0, 7200.0]),
        (np.array([-1500, 250], dtype="timedelta64[ms]"), [-1.5, 0.25]),
        *[
            (np.ma.array([10, 20], dtype="timedelta64[s]", mask=mask), expected)
            for mask, expected in [
                ([False, True], [10.0, None]),
                (False, [10.0, 20.0]),
                (True, [None, None]),
            ]
        ],
        (
            np.array([np.timedelta64(1500, "ms"), np.timedelta64("NaT")], dtype=object),
            [1.5, None],
        ),
        (
            np.array(["2026", "2027"], dtype="datetime64[Y]"),
            ["2026-01-01", "2027-01-01"],
        ),
        (np.array(["2026-01-01", "NaT"], dtype="datetime64[D]"), ["2026-01-01", None]),
        (np.array([10, "NaT"], dtype="timedelta64[s]"), [10.0, None]),
        (np.array(["NaT", "ok"]), ["NaT", "ok"]),
        (
            np.array(
                [np.datetime64("NaT", "D"), np.datetime64("2026", "Y"), "NaT"],
                dtype=object,
            ),
            [None, "2026-01-01", "NaT"],
        ),
        (np.array([b"a", b"b"]), ["a", "b"]),
        (np.array([10, 20], dtype=np.int64), [10, 20]),
        (np.array([1.5, 2.5], dtype=np.float64), [1.5, 2.5]),
    ],
)
@pytest.mark.parametrize("as_object", [False, True])
@pytest.mark.parametrize("stacked", [False, True])
def test_bar_y_serializes_positions_as_json_safe(
    capture_send, positions, expected, as_object, stacked
):
    if as_object:
        positions = np.ma.array(list(positions.flat), dtype=object)
    original = positions.copy()
    heights = np.ma.array(np.ones((len(positions), 2)), mask=False)
    heights[0, 1] = np.ma.masked
    original_heights = heights.copy()
    sent = capture_send(
        lambda v: v.bar(
            heights, Y=positions, opts={"legend": ["A", "B"], "stacked": stacked}
        )
    )
    # Byte comparisons also handle NaT and inspect masked backing values.
    for value, before in [(positions, original), (heights, original_heights)]:
        assert np.ma.getdata(value).tobytes() == np.ma.getdata(before).tobytes()
        np.testing.assert_array_equal(
            np.ma.getmaskarray(value), np.ma.getmaskarray(before)
        )
    assert sent["payload"]["opts"]["stacked"] is stacked
    assert [trace["name"] for trace in sent["payload"]["data"]] == ["A", "B"]
    assert sent["payload"]["data"][1]["y"] == [None] + [1.0] * (len(positions) - 1)
    assert all(trace["x"] == expected for trace in sent["payload"]["data"])
    actual = sent["payload"]["data"][0]["x"]
    assert actual == expected
    assert [type(v) for v in actual] == [type(v) for v in expected]
    encoded = json.loads(json.dumps(sent["payload"], cls=NanSafeEncoder))
    assert encoded["data"][0]["x"] == expected
    assert [type(v) for v in encoded["data"][0]["x"]] == [type(v) for v in expected]


@pytest.mark.parametrize("unit", ["M", "Y", "3M", "2Y"])
@pytest.mark.parametrize("mask", [False, [True, False]])
@pytest.mark.parametrize("as_object", [False, True])
def test_bar_calendar_durations_require_explicit_conversion(
    offline_client, unit, mask, as_object
):
    positions = np.ma.array([1, 2], dtype=f"timedelta64[{unit}]", mask=mask)
    if as_object:
        positions = np.ma.array(list(positions.flat), dtype=object)
    with pytest.raises(ValueError, match="calendar-dependent"):
        offline_client.bar(np.ones(2), Y=positions)


@pytest.mark.parametrize(
    "dtype", ["datetime64[ns]", "timedelta64[s]", "timedelta64[M]"]
)
def test_bar_explicit_rownames_override_temporal_y(capture_send, dtype):
    """Explicit opts.rownames take precedence over Y."""
    Y = np.array([1, 2], dtype=dtype)
    sent = capture_send(
        lambda v: v.bar(np.array([1.0, 2.0]), Y=Y, opts={"rownames": ["r1", "r2"]})
    )
    assert sent["payload"]["data"][0]["x"] == ["r1", "r2"]
    encoded = json.loads(json.dumps(sent["payload"], cls=NanSafeEncoder))
    assert encoded["data"][0]["x"] == ["r1", "r2"]


# ----------------------------------------------------------------- histogram ----


def test_histogram_2d_x_raises(offline_client):
    """2D X raises on the one-dimensional check."""
    with pytest.raises(AssertionError):
        offline_client.histogram(np.ones((3, 3)))


def test_histogram_default_bin_count_capped_at_30(capture_send):
    """A large sample is drawn with 30 bars by default."""
    sent = capture_send(lambda v: v.histogram(np.arange(100.0)))
    assert len(sent["payload"]["data"][0]["y"]) == 30


def test_histogram_default_bin_count_is_sample_count_when_small(capture_send):
    """A sample smaller than 30 gets one bar per value by default."""
    sent = capture_send(lambda v: v.histogram(np.arange(5.0)))
    assert len(sent["payload"]["data"][0]["y"]) == 5


def test_histogram_numbins_opt_sets_bin_count(capture_send):
    """numbins controls how many bars are produced."""
    sent = capture_send(lambda v: v.histogram(np.arange(100.0), opts={"numbins": 10}))
    assert len(sent["payload"]["data"][0]["y"]) == 10


@pytest.mark.parametrize("count,expected", [(0, 1), (5, 5), (100, 30)])
def test_histogram_none_numbins_uses_default(capture_send, count, expected):
    """numbins=None is treated as unset and uses the default bin count."""
    opts = {"numbins": None}
    sent = capture_send(lambda v: v.histogram(np.arange(float(count)), opts=opts))
    assert len(sent["payload"]["data"][0]["y"]) == expected
    assert sent["payload"]["opts"]["numbins"] == expected
    assert opts == {"numbins": None}


def test_histogram_counts_sum_to_sample_count(capture_send):
    """Every sample lands in exactly one bin."""
    sent = capture_send(lambda v: v.histogram(np.arange(100.0), opts={"numbins": 10}))
    assert sum(sent["payload"]["data"][0]["y"]) == 100


def test_histogram_bar_centers_match_data_range(capture_send):
    """Bars are centered inside the counted intervals, not on their boundaries."""
    sent = capture_send(lambda v: v.histogram(np.arange(100.0), opts={"numbins": 10}))
    x = sent["payload"]["data"][0]["x"]
    np.testing.assert_allclose([x[0], x[-1]], [4.95, 94.05])


def test_histogram_size_one_x_renders(capture_send):
    """Regression test for #1787: a single-value X used to collapse to a
    0-d array via an unconditional np.squeeze() and fail the ndim assert."""
    sent = capture_send(lambda v: v.histogram(np.array([42.0])))
    assert sum(sent["payload"]["data"][0]["y"]) == 1


@pytest.mark.parametrize("shape", [(4,), (4, 1), (1, 4)])
def test_histogram_excludes_masked_values(capture_send, shape):
    X = np.ma.masked_equal([1, 2, 3, 999], 999).reshape(shape)
    sent = capture_send(lambda v: v.histogram(X))
    trace = sent["payload"]["data"][0]
    np.testing.assert_allclose(trace["x"], [4 / 3, 2.0, 8 / 3])
    assert trace["y"] == [1, 1, 1]


@pytest.mark.parametrize("values", [[5.0], [5.0, 6.0]])
def test_histogram_with_every_value_masked_is_empty(capture_send, values):
    X = np.ma.array(values, mask=True)
    sent = capture_send(lambda v: v.histogram(X))
    assert sent["payload"]["data"][0]["y"] == [0]


@pytest.mark.parametrize("mask", [np.ma.nomask, [False, False, False]])
def test_histogram_masked_array_without_masked_values(capture_send, mask):
    X = np.ma.array([1.0, 2.0, 3.0], mask=mask)
    sent = capture_send(lambda v: v.histogram(X))
    assert sent["payload"]["data"][0]["y"] == [1, 1, 1]


# ------------------------------------------------------------------- boxplot ----


def test_boxplot_1d_x_one_box(capture_send):
    """1D X produces a single box trace."""
    sent = capture_send(lambda v: v.boxplot(np.array([1.0, 2.0, 3.0])))
    assert len(sent["payload"]["data"]) == 1
    assert sent["payload"]["data"][0]["type"] == "box"


def test_boxplot_2d_x_one_box_per_column(capture_send):
    """NxM X produces M box traces."""
    X = np.array([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]])
    sent = capture_send(lambda v: v.boxplot(X))
    assert len(sent["payload"]["data"]) == 2


def test_boxplot_3d_x_raises(offline_client):
    """3D X raises on the ndim check."""
    with pytest.raises(AssertionError):
        offline_client.boxplot(np.ones((2, 3, 4)))


def test_boxplot_column_values_go_to_y(capture_send):
    """Each box carries the values of its own column."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    sent = capture_send(lambda v: v.boxplot(X))
    assert sent["payload"]["data"][0]["y"] == [1.0, 3.0]
    assert sent["payload"]["data"][1]["y"] == [2.0, 4.0]


def test_boxplot_default_names_are_column_indexed(capture_send):
    """Without a legend each box is named after its column index."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    sent = capture_send(lambda v: v.boxplot(X))
    names = [trace["name"] for trace in sent["payload"]["data"]]
    assert names == ["column 0", "column 1"]


def test_boxplot_legend_sets_box_names(capture_send):
    """legend labels replace the default column names."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    sent = capture_send(lambda v: v.boxplot(X, opts={"legend": ["train", "test"]}))
    names = [trace["name"] for trace in sent["payload"]["data"]]
    assert names == ["train", "test"]


def test_boxplot_legend_length_mismatch_raises(offline_client):
    """legend length not matching the column count raises."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    with pytest.raises(AssertionError):
        offline_client.boxplot(X, opts={"legend": ["only_one"]})


def test_boxplot_size_one_x_renders(capture_send):
    """Regression test: a single-value X used to collapse to a
    0-d array via an unconditional np.squeeze() and fail the ndim assert."""
    sent = capture_send(lambda v: v.boxplot(np.array([10.5])))
    assert sent["payload"]["data"][0]["type"] == "box"
    assert sent["payload"]["data"][0]["y"] == [10.5]


def test_boxplot_single_row_matrix_one_box_per_column(capture_send):
    """Regression test: an unconditional np.squeeze() used to collapse a
    single-row (1, M) matrix to a 1D vector, merging its columns into one
    box. A single-row matrix should still produce M one-observation boxes."""
    X = np.array([[1.0, 2.0, 3.0]])
    sent = capture_send(lambda v: v.boxplot(X))
    assert len(sent["payload"]["data"]) == 3
    assert [trace["y"] for trace in sent["payload"]["data"]] == [[1.0], [2.0], [3.0]]


def test_boxplot_single_row_matrix_with_legend(capture_send):
    """A single-row matrix with a legend assigns one label per column,
    rather than raising a length mismatch against a collapsed vector."""
    X = np.array([[1.0, 2.0, 3.0]])
    sent = capture_send(
        lambda v: v.boxplot(X, opts={"legend": ["train", "validation", "test"]})
    )
    names = [trace["name"] for trace in sent["payload"]["data"]]
    assert names == ["train", "validation", "test"]


def test_boxplot_single_column_matrix_one_box(capture_send):
    """A single-column (N, 1) matrix still produces one box with all N
    observations."""
    X = np.array([[1.0], [2.0], [3.0]])
    sent = capture_send(lambda v: v.boxplot(X))
    assert len(sent["payload"]["data"]) == 1
    assert sent["payload"]["data"][0]["y"] == [1.0, 2.0, 3.0]


def test_boxplot_scalar_x_one_box(capture_send):
    """A bare scalar still means one series with a single observation."""
    sent = capture_send(lambda v: v.boxplot(np.float64(42.0)))
    assert len(sent["payload"]["data"]) == 1
    assert sent["payload"]["data"][0]["y"] == [42.0]


def test_boxplot_all_singleton_shape_one_box(capture_send):
    """Regression: an all-singleton shape like (1, 1, 1) squeezes straight
    to 0-D, which used to fail the ndim assert instead of rendering one box
    with one observation."""
    sent = capture_send(lambda v: v.boxplot(np.array([[[7.0]]])))
    assert len(sent["payload"]["data"]) == 1
    assert sent["payload"]["data"][0]["y"] == [7.0]


@pytest.mark.parametrize("shape", [(1, 3, 1), (3, 1, 1), (1, 1, 3)])
def test_boxplot_non_singleton_3d_shape_raises(offline_client, shape):
    """Regression: a >2D shape with more than one real value used to be
    silently squeezed down to whichever axis survived, so (1, 3, 1) and
    (3, 1, 1) -- the same three numbers -- disagreed on box count purely
    because of which axes happened to be 1. Only a shape with exactly one
    value is unambiguous enough to collapse automatically; anything else
    with more than two dimensions is rejected instead of guessed at.

    Matching the specific message, not just AssertionError: offline_client
    also raises AssertionError for any call that reaches the network, so a
    bare ``pytest.raises(AssertionError)`` would pass even if the old,
    buggy squeeze let the call through to ``_send``.
    """
    with pytest.raises(AssertionError, match="one or two-dimensional"):
        offline_client.boxplot(np.array([1.0, 2.0, 3.0]).reshape(shape))


def test_boxplot_masked_array_excludes_masked_observations(capture_send):
    """Regression: np.asarray() used to silently drop a masked array's mask,
    so masked-out observations were serialized as if they were real data."""
    X = np.ma.MaskedArray(
        np.array([[1.0, 10.0], [2.0, 20.0], [3.0, 30.0]]),
        mask=[[False, True], [False, False], [True, False]],
    )
    sent = capture_send(lambda v: v.boxplot(X))
    assert sent["payload"]["data"][0]["y"] == [1.0, 2.0]
    assert sent["payload"]["data"][1]["y"] == [20.0, 30.0]


# ---------------------------------------------------------------------- surf ----


def test_surf_1d_x_raises(offline_client):
    """1D X raises on the two-dimensional check."""
    with pytest.raises(AssertionError):
        offline_client.surf(np.array([1.0, 2.0, 3.0]))


@pytest.mark.parametrize("method", ["surf", "contour"])
@pytest.mark.parametrize("shape", [(0, 3), (3, 0)])
@pytest.mark.parametrize("opts", [None, {"xmin": 0.0}])
def test_surface_rejects_empty_matrix(offline_client, method, shape, opts):
    """Empty 2D matrices fail with AssertionError before np.nanmin/nanmax."""
    with pytest.raises(AssertionError, match="X must not be empty"):
        getattr(offline_client, method)(np.zeros(shape), opts=opts)


def test_surface_rejects_empty_matrix_under_optimize():
    """Empty-matrix guard still rejects surf/contour under python -O."""
    script = (
        "import os, numpy as np, visdom\n"
        "sent = []\n"
        "v = visdom.Visdom(offline=True, log_to_filename=os.devnull)\n"
        "v._send = lambda *args, **kwargs: sent.append((args, kwargs))\n"
        "for method in ('surf', 'contour'):\n"
        "    for opts in (None, {'xmin': 0.0}):\n"
        "        try:\n"
        "            getattr(v, method)(np.empty((0, 2)), opts=opts)\n"
        "        except AssertionError as exc:\n"
        "            if 'X must not be empty' not in str(exc):\n"
        "                raise SystemExit(f'{method} raised unexpected message: {exc}')\n"
        "        else:\n"
        "            raise SystemExit(f'{method} did not raise under -O')\n"
        "if sent:\n"
        "    raise SystemExit(f'unexpected requests sent under -O: {len(sent)}')\n"
    )
    subprocess.run(
        [sys.executable, "-O", "-c", script],
        check=True,
        capture_output=True,
        text=True,
    )


def test_surf_type_is_surface(capture_send):
    """surf produces a surface trace."""
    sent = capture_send(lambda v: v.surf(np.ones((3, 3))))
    assert sent["payload"]["data"][0]["type"] == "surface"


def test_surf_z_matches_input(capture_send):
    """X is sent verbatim as the z values."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    sent = capture_send(lambda v: v.surf(X))
    assert sent["payload"]["data"][0]["z"] == [[1.0, 2.0], [3.0, 4.0]]


def test_surf_colormap_defaults_to_viridis(capture_send):
    """colormap defaults to Viridis when not specified."""
    sent = capture_send(lambda v: v.surf(np.ones((2, 2))))
    assert sent["payload"]["data"][0]["colorscale"] == "Viridis"


def test_surf_colormap_opt_forwarded(capture_send):
    """An explicit colormap reaches the trace."""
    sent = capture_send(lambda v: v.surf(np.ones((2, 2)), opts={"colormap": "Hot"}))
    assert sent["payload"]["data"][0]["colorscale"] == "Hot"


def test_surf_range_defaults_to_data_range(capture_send):
    """xmin and xmax default to the minimum and maximum of X."""
    X = np.array([[1.0, 5.0], [3.0, 9.0]])
    sent = capture_send(lambda v: v.surf(X))
    assert sent["payload"]["data"][0]["cmin"] == 1.0
    assert sent["payload"]["data"][0]["cmax"] == 9.0


def test_surf_range_opts_override_data_range(capture_send):
    """xmin and xmax opts clip the color range."""
    X = np.array([[1.0, 5.0], [3.0, 9.0]])
    sent = capture_send(lambda v: v.surf(X, opts={"xmin": 2.0, "xmax": 4.0}))
    assert sent["payload"]["data"][0]["cmin"] == 2.0
    assert sent["payload"]["data"][0]["cmax"] == 4.0


def test_surf_nan_ignored_in_range(capture_send):
    """NaN values do not leak into the default color range."""
    X = np.array([[1.0, np.nan], [3.0, 9.0]])
    sent = capture_send(lambda v: v.surf(X))
    assert sent["payload"]["data"][0]["cmin"] == 1.0
    assert sent["payload"]["data"][0]["cmax"] == 9.0


def test_surf_layout_is_3d(capture_send):
    """surf builds a 3D scene layout."""
    sent = capture_send(lambda v: v.surf(np.ones((2, 2))))
    assert "scene" in sent["payload"]["layout"]


def test_surf_single_row_matrix_renders(capture_send):
    """Regression test: a single-row (1xN) matrix used to
    collapse via np.squeeze() to 1D and fail the ndim==2 assert.
    The fix guards with 'if X.ndim > 2' so valid 2D matrices are preserved."""
    sent = capture_send(lambda v: v.surf(np.ones((1, 5))))
    assert sent["payload"]["data"][0]["type"] == "surface"
    assert sent["payload"]["data"][0]["z"] == [[1.0, 1.0, 1.0, 1.0, 1.0]]


def test_surf_single_col_matrix_renders(capture_send):
    """Regression test: single-column (Nx1) matrix also collapsed to 1D."""
    sent = capture_send(lambda v: v.surf(np.ones((5, 1))))
    assert sent["payload"]["data"][0]["type"] == "surface"
    assert sent["payload"]["data"][0]["z"] == [[1.0], [1.0], [1.0], [1.0], [1.0]]


def test_surf_tuple_input_renders(capture_send):
    """Regression test: tuple input should be accepted."""
    sent = capture_send(lambda v: v.surf(((1, 2), (3, 4))))
    assert sent["payload"]["data"][0]["type"] == "surface"
    assert sent["payload"]["data"][0]["z"] == [[1, 2], [3, 4]]


def test_surf_aspectmode_forwarded_to_scene(capture_send):
    """aspectmode opt reaches layout.scene for surf."""
    sent = capture_send(lambda v: v.surf(np.ones((2, 2)), opts={"aspectmode": "data"}))
    assert sent["payload"]["layout"]["scene"]["aspectmode"] == "data"


# ------------------------------------------------------------------- contour ----


def test_contour_type_is_contour(capture_send):
    """contour produces a contour trace."""
    sent = capture_send(lambda v: v.contour(np.ones((3, 3))))
    assert sent["payload"]["data"][0]["type"] == "contour"


def test_contour_layout_is_flat(capture_send):
    """contour renders flat, without the 3D scene surf builds."""
    sent = capture_send(lambda v: v.contour(np.ones((2, 2))))
    assert "scene" not in sent["payload"]["layout"]


@pytest.mark.parametrize("method", ["surf", "contour"])
def test_surface_masked_values_are_sent_as_gaps(capture_send, method):
    """Regression: np.asarray() used to drop a masked array's mask, so the
    hidden values were drawn as if they were real data."""
    X = np.ma.array([[1.0, 999.0], [3.0, 4.0]], mask=[[False, True], [False, False]])
    sent = capture_send(lambda v: getattr(v, method)(X))
    assert sent["payload"]["data"][0]["z"] == [[1.0, None], [3.0, 4.0]]


class UnitArray(np.ndarray):
    """Acts like an Astropy array, which refuses to drop its unit silently."""

    def __float__(self):
        raise TypeError("cannot drop the unit")

    def tolist(self):
        raise NotImplementedError("cannot drop the unit")


@pytest.mark.parametrize("method", ["surf", "contour"])
def test_surface_accepts_other_array_subclasses(capture_send, method):
    """Only a mask is kept; any other subclass is sent as a plain array."""
    X = np.array([[1.0, 2.0], [3.0, 4.0]]).view(UnitArray)
    sent = capture_send(lambda v: getattr(v, method)(X, opts={"xmin": 0.0}))
    trace = sent["payload"]["data"][0]
    assert trace["z"] == [[1.0, 2.0], [3.0, 4.0]]
    assert trace["cmax" if method == "surf" else "zmax"] == 4.0


def test_surf_masked_values_ignored_in_range(capture_send):
    """Masked values do not leak into the default color range."""
    X = np.ma.array([[1.0, 999.0], [3.0, 4.0]], mask=[[False, True], [False, False]])
    sent = capture_send(lambda v: v.surf(X))
    assert sent["payload"]["data"][0]["cmin"] == 1.0
    assert sent["payload"]["data"][0]["cmax"] == 4.0


def test_contour_masked_values_ignored_in_missing_bound(capture_send):
    """A bound filled in from the data skips masked values too."""
    X = np.ma.array([[1.0, 999.0], [3.0, 4.0]], mask=[[False, True], [False, False]])
    sent = capture_send(lambda v: v.contour(X, opts={"xmin": 0.0}))
    assert sent["payload"]["data"][0]["zmin"] == 0.0
    assert sent["payload"]["data"][0]["zmax"] == 4.0


@pytest.mark.filterwarnings("error")
@pytest.mark.parametrize("method, opts", [("surf", {}), ("contour", {"xmin": 0.0})])
def test_surface_fully_masked_input_is_all_gaps(capture_send, method, opts):
    """Input with every value masked is sent as gaps, without a warning."""
    X = np.ma.masked_all((2, 2))
    sent = capture_send(lambda v: getattr(v, method)(X, opts=opts))
    assert sent["payload"]["data"][0]["z"] == [[None, None], [None, None]]


@pytest.mark.filterwarnings("error")
@pytest.mark.parametrize("method, opts", [("surf", {}), ("contour", {"xmin": 0.0})])
def test_surface_masked_input_with_only_nan_visible(capture_send, method, opts):
    """A masked array whose visible values are all NaN is sent without a warning."""
    X = np.ma.array([[np.nan, 999.0]], mask=[[False, True]])
    sent = capture_send(lambda v: getattr(v, method)(X, opts=opts))
    nan_cell, masked_cell = sent["payload"]["data"][0]["z"][0]
    assert np.isnan(nan_cell)
    assert masked_cell is None


@pytest.mark.parametrize(
    "X, z",
    [
        (np.array([[1, 2], [3, 4]], dtype=object), [[1, 2], [3, 4]]),
        (
            np.ma.array([[1, 999], [3, 4]], mask=[[0, 1], [0, 0]], dtype=object),
            [[1, None], [3, 4]],
        ),
    ],
    ids=["plain", "masked"],
)
def test_surf_object_array_renders(capture_send, X, z):
    """Numbers stored with dtype=object still get a color range."""
    sent = capture_send(lambda v: v.surf(X))
    assert sent["payload"]["data"][0]["z"] == z
    assert sent["payload"]["data"][0]["cmin"] == 1.0
    assert sent["payload"]["data"][0]["cmax"] == 4.0


def test_surf_ignores_infinities_in_auto_bounds(capture_send):
    """Infinite values do not replace finite color bounds in surf()."""
    X = np.array([[1.0, np.inf], [-np.inf, 3.0]])
    sent = capture_send(lambda v: v.surf(X))
    assert sent["payload"]["data"][0]["cmin"] == 1.0
    assert sent["payload"]["data"][0]["cmax"] == 3.0


def test_contour_ignores_infinities_in_missing_bound(capture_send):
    """A missing contour bound filled from data ignores infinite entries."""
    X = np.array([[1.0, np.inf], [2.0, 3.0]])
    sent = capture_send(lambda v: v.contour(X, opts={"xmin": 0.0}))
    assert sent["payload"]["data"][0]["zmin"] == 0.0
    assert sent["payload"]["data"][0]["zmax"] == 3.0


@pytest.mark.filterwarnings("error")
@pytest.mark.parametrize(
    "X",
    [
        np.full((2, 2), np.nan),
        np.full((2, 2), np.inf),
        np.array([[np.inf, -np.inf], [np.nan, np.inf]]),
    ],
    ids=["all-nan", "all-inf", "mixed-nonfinite"],
)
@pytest.mark.parametrize("method, opts", [("surf", {}), ("contour", {"xmin": 0.0})])
def test_surface_all_nonfinite_input_has_no_warning(capture_send, X, method, opts):
    """Unmasked matrices with no finite values fall back to NaN without warning."""
    sent = capture_send(lambda v: getattr(v, method)(X, opts=opts))
    trace = sent["payload"]["data"][0]
    upper_key = "cmax" if method == "surf" else "zmax"
    assert np.isnan(trace[upper_key])
    if method == "surf":
        assert np.isnan(trace["cmin"])
    else:
        assert trace["zmin"] == 0.0


def test_surf_masked_and_object_arrays_ignore_infinities(capture_send):
    """Masked and object-dtype matrices also compute finite bounds."""
    masked = np.ma.array(
        [[1.0, np.inf], [999.0, 3.0]],
        mask=[[False, False], [True, False]],
    )
    sent_masked = capture_send(lambda v: v.surf(masked))
    assert sent_masked["payload"]["data"][0]["cmin"] == 1.0
    assert sent_masked["payload"]["data"][0]["cmax"] == 3.0

    obj = np.array([[1.0, np.inf], [np.nan, 3.0]], dtype=object)
    sent_obj = capture_send(lambda v: v.surf(obj))
    assert sent_obj["payload"]["data"][0]["cmin"] == 1.0
    assert sent_obj["payload"]["data"][0]["cmax"] == 3.0


# ---------------------------------------------------------------------- mesh ----


def test_mesh_3d_builds_scene_layout(capture_send):
    """An Nx3 mesh renders as mesh3d with a 3D scene layout."""
    X = np.array([[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]])
    sent = capture_send(lambda v: v.mesh(X))
    assert sent["payload"]["data"][0]["type"] == "mesh3d"
    assert "scene" in sent["payload"]["layout"]


def test_mesh_masked_coordinates_are_missing(capture_send):
    """Regression: np.asarray() dropped the mask, so a masked vertex
    coordinate was serialized as its hidden value."""
    X = np.ma.masked_array(
        [[0.0, 0.0, 0.0], [1.0, 100.0, 0.0], [0.0, 1.0, 0.0]],
        mask=[[False, False, False], [False, True, False], [False, False, False]],
    )
    sent = capture_send(lambda v: v.mesh(X))
    trace = sent["payload"]["data"][0]
    # Without polygons Plotly triangulates from x/y, so a point with a
    # masked x or y is dropped instead of sent as null.
    assert trace["x"] == [0.0, 0.0]
    assert trace["y"] == [0.0, 1.0]
    assert trace["z"] == [0.0, 0.0]

    # A masked z stays null, which leaves a hole in the mesh.
    X = np.ma.masked_array(
        [[0.0, 0.0, 0.0], [1.0, 0.0, 100.0], [0.0, 1.0, 0.0]],
        mask=[[False, False, False], [False, False, True], [False, False, False]],
    )
    sent = capture_send(lambda v: v.mesh(X))
    trace = sent["payload"]["data"][0]
    assert trace["x"] == [0.0, 1.0, 0.0]
    assert trace["y"] == [0.0, 0.0, 1.0]
    assert trace["z"] == [0.0, None, 0.0]


@pytest.mark.parametrize("with_edges", [False, True])
def test_mesh_2d_masked_coordinates_are_missing(capture_send, with_edges):
    X = np.ma.array(
        [[0.0, 0.0], [1.0, 100.0], [0.0, 1.0]],
        mask=[[False, False], [False, True], [False, False]],
    )
    Y = np.array([[0, 1], [1, 2]]) if with_edges else None
    sent = capture_send(lambda v: v.mesh(X, Y))
    trace = sent["payload"]["data"][0]
    if with_edges:
        assert trace["x"] == [0.0, 1.0, None, 1.0, 0.0, None]
        assert trace["y"] == [0.0, None, None, None, 1.0, None]
    else:
        assert trace["x"] == [0.0, 1.0, 0.0, 0.0]
        assert trace["y"] == [0.0, None, 1.0, 0.0]


@pytest.mark.parametrize("dimensions", [2, 3])
def test_mesh_rejects_masked_vertex_indices(capture_send, dimensions):
    X = np.zeros((3, dimensions))
    Y = np.ma.array([list(range(dimensions))])
    Y[0, 1] = np.ma.masked
    with pytest.raises(AssertionError, match="masked vertex indices"):
        capture_send(lambda v: v.mesh(X, Y))


@pytest.mark.parametrize("dimensions", [2, 3])
@pytest.mark.parametrize("with_polygons", [False, True])
@pytest.mark.parametrize("mask_middle", [False, True])
def test_mesh_matrix_payload_is_flat(
    capture_send, dimensions, with_polygons, mask_middle
):
    X = np.matrix([[0, 0, 0], [1, 100, 0], [0, 1, 0]])[:, :dimensions]
    if mask_middle:
        mask = np.zeros(X.shape, dtype=bool)
        mask[1, 1] = True
        X = np.ma.array(X, mask=mask)
    Y = np.matrix([list(range(dimensions))]) if with_polygons else None
    sent = capture_send(lambda v: v.mesh(X, Y))
    trace = sent["payload"]["data"][0]
    middle = None if mask_middle else 100
    if dimensions == 3 and mask_middle and not with_polygons:
        # Masked y without polygons: the point is dropped (see above).
        assert trace["x"] == [0, 0]
        assert trace["y"] == [0, 1]
        assert trace["z"] == [0, 0]
    elif dimensions == 3:
        assert trace["x"] == [0, 1, 0]
        assert trace["y"] == [0, middle, 1]
        assert trace["z"] == [0, 0, 0]
        if with_polygons:
            assert (trace["i"], trace["j"], trace["k"]) == ([0], [1], [2])
    elif with_polygons:
        assert trace["x"] == [0, 1, None]
        assert trace["y"] == [0, middle, None]
    else:
        assert trace["x"] == [0, 1, 0, 0]
        assert trace["y"] == [0, middle, 1, 0]


def test_mesh_3d_aspectmode_forwarded_to_scene(capture_send):
    """aspectmode opt reaches layout.scene for a 3D mesh."""
    X = np.array([[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]])
    sent = capture_send(lambda v: v.mesh(X, opts={"aspectmode": "data"}))
    assert sent["payload"]["layout"]["scene"]["aspectmode"] == "data"


def test_mesh_2d_layout_is_flat(capture_send):
    """An Nx2 mesh builds no 3D scene."""
    X = np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0]])
    sent = capture_send(lambda v: v.mesh(X))
    assert "scene" not in sent["payload"]["layout"]


# --------------------------------------------------------- matplot resizable ----


class _FakePlot:
    """Minimal stand-in for a matplotlib figure.

    ``matplot()`` only ever calls ``savefig(buffer, format="svg")`` on the plot
    object, so we just emit an SVG string carrying the given point dimensions
    and ignore everything else. This lets us test the pt-stripping math without
    importing matplotlib or opening a socket.
    """

    def __init__(self, width_pt, height_pt):
        self._svg = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            f'<svg width="{width_pt}pt" height="{height_pt}pt" '
            'xmlns="http://www.w3.org/2000/svg" '
            'xmlns:xlink="http://www.w3.org/1999/xlink">'
            "<g></g></svg>"
        )

    def savefig(self, buffer, format=None):
        buffer.write(self._svg)


@pytest.mark.skipif(not visdom.BS4_AVAILABLE, reason="requires bs4/lxml")
class TestMatplotResizable(unittest.TestCase):
    def setUp(self):
        self.viz = visdom.Visdom(use_incoming_socket=False)

    def _matplot(self, plot, **extra_opts):
        """Run matplot(resizable=True) and capture the opts handed to svg()."""
        captured = {}

        def fake_svg(svgstr=None, opts=None, env=None, win=None):
            captured["opts"] = opts
            return "win"

        with patch.object(self.viz, "svg", side_effect=fake_svg):
            self.viz.matplot(plot, opts=dict(resizable=True, **extra_opts))
        return captured["opts"]

    def test_whole_number_pt_not_inflated(self):
        # 432pt must strip to "432", not "43200". ceil(432) * 1.4 == 604.8
        opts = self._matplot(_FakePlot(width_pt="432", height_pt="432"))
        self.assertEqual(opts["height"], 1.4 * math.ceil(432))  # 604.8
        self.assertEqual(opts["width"], 1.35 * math.ceil(432))  # 583.2

    def test_decimal_pt_still_correct(self):
        # decimal points still round up via ceil after stripping "pt"
        opts = self._matplot(_FakePlot(width_pt="100.5", height_pt="200.5"))
        self.assertEqual(opts["height"], 1.4 * math.ceil(200.5))  # 1.4 * 201
        self.assertEqual(opts["width"], 1.35 * math.ceil(100.5))  # 1.35 * 101


# -------------------------------------------------------------------- pie ----


def test_pie_size_one_x_renders(capture_send):
    """Regression test: a single-value X used to collapse to a
    0-d array via an unconditional np.squeeze() and fail the ndim assert."""
    sent = capture_send(lambda v: v.pie(np.array([100.0])))
    assert sent["payload"]["data"][0]["type"] == "pie"
    assert sent["payload"]["data"][0]["values"] == [100.0]


def test_pie_multi_value_x_renders(capture_send):
    """Normal multi-slice pie chart still works after the fix."""
    sent = capture_send(lambda v: v.pie(np.array([30.0, 70.0])))
    assert sent["payload"]["data"][0]["values"] == [30.0, 70.0]


# ------------------------------------------------------------------- stem ----


def test_stem_size_one_x_renders(capture_send):
    """Regression test for #1787/#1821: a single-value X used to collapse to a
    0-d array via an unconditional np.squeeze() and fail the ndim assert.
    stem() delegates to scatter(); y column carries the original values."""
    sent = capture_send(lambda v: v.stem(np.array([5.0])))
    data = sent["payload"]["data"][0]
    assert data["type"] == "scatter"
    # y column: [0.0 (zero baseline), 5.0 (the value), nan] — value must appear
    y_vals = [v for v in data["y"] if not np.isnan(v)]
    assert 5.0 in y_vals


def test_stem_multi_value_x_renders(capture_send):
    """Normal multi-value stem plot still works after the fix."""
    sent = capture_send(lambda v: v.stem(np.array([1.0, 2.0, 3.0])))
    assert sent["payload"]["data"] is not None


def test_stem_preserves_masked_x_and_y(capture_send):
    """Regression test for #2545: masked X and Y entries must serialize as null."""
    X_data = np.array([1.0, 999.0, 3.0])
    X_mask = np.array([False, True, False])
    Y_data = np.array([10.0, 999.0, 30.0])
    Y_mask = np.array([False, True, False])
    X = np.ma.masked_array(X_data.copy(), mask=X_mask.copy())
    Y = np.ma.masked_array(Y_data.copy(), mask=Y_mask.copy())

    sent = capture_send(lambda v: v.stem(X=X, Y=Y))
    payload = json.loads(json.dumps(sent["payload"], cls=visdom.NanSafeEncoder))
    trace = payload["data"][0]

    assert trace["x"] == [10.0, 10.0, None, None, None, None, 30.0, 30.0, None]
    assert trace["y"] == [0.0, 1.0, None, 0.0, None, None, 0.0, 3.0, None]
    np.testing.assert_array_equal(X.data, X_data)
    np.testing.assert_array_equal(X.mask, X_mask)
    np.testing.assert_array_equal(Y.data, Y_data)
    np.testing.assert_array_equal(Y.mask, Y_mask)


def test_stem_all_masked_uses_finite_sentinels(capture_send):
    """All-masked inputs with finite sentinels serialize masked tips as null."""
    all_masked = np.ma.masked_array([999.0, 999.0, 999.0], mask=[True, True, True])
    sent_all = capture_send(lambda v: v.stem(X=all_masked))
    trace_all = json.loads(json.dumps(sent_all["payload"], cls=visdom.NanSafeEncoder))[
        "data"
    ][0]
    assert trace_all["y"] == [0.0, None, None, 0.0, None, None, 0.0, None, None]


def test_stem_masked_nonfinite_values_serialize_as_null(capture_send):
    """Masked NaN/inf values do not raise or leak and serialize as null."""
    hidden_nonfinite = np.ma.masked_array(
        [1.0, np.inf, np.nan], mask=[False, True, True]
    )
    sent_nf = capture_send(lambda v: v.stem(X=hidden_nonfinite))
    trace_nf = json.loads(json.dumps(sent_nf["payload"], cls=visdom.NanSafeEncoder))[
        "data"
    ][0]
    assert trace_nf["y"] == [0.0, 1.0, None, 0.0, None, None, 0.0, None, None]


def test_stem_multi_series_masked_x_and_shared_masked_y(capture_send):
    """2D masked X and shared 1D masked Y preserve independent masks per series."""
    X = np.ma.masked_array(
        [[1.0, 2.0], [999.0, 4.0]], mask=[[False, False], [True, False]]
    )
    Y = np.ma.masked_array([10.0, 999.0], mask=[False, True])

    sent = capture_send(lambda v: v.stem(X=X, Y=Y))
    traces = json.loads(json.dumps(sent["payload"], cls=visdom.NanSafeEncoder))["data"]

    assert traces[0]["x"] == [10.0, 10.0, None, None, None, None]
    assert traces[0]["y"] == [0.0, 1.0, None, 0.0, None, None]
    assert traces[1]["x"] == [10.0, 10.0, None, None, None, None]
    assert traces[1]["y"] == [0.0, 2.0, None, 0.0, 4.0, None]


# --------------------------------------------------------------- histogram2d ----


def test_histogram2d_size_one_xy_renders(capture_send):
    """Regression test for #1787/#1821: single-value X and Y both collapsed to
    0-d arrays via unconditional np.squeeze() and failed the ndim assert."""
    sent = capture_send(lambda v: v.histogram2d(np.array([1.0]), np.array([2.0])))
    data = sent["payload"]["data"][0]
    assert data["type"] == "histogram2d"
    assert data["x"] == [1.0]
    assert data["y"] == [2.0]


def test_histogram2d_multi_value_xy_renders(capture_send):
    """Normal multi-value histogram2d still works after the fix."""
    sent = capture_send(
        lambda v: v.histogram2d(np.array([1.0, 2.0, 3.0]), np.array([4.0, 5.0, 6.0]))
    )
    assert sent["payload"]["data"][0]["type"] == "histogram2d"


@pytest.mark.parametrize("mask_middle", [False, True])
def test_histogram2d_accepts_matrix_vectors(capture_send, mask_middle):
    X = np.matrix([[1], [2], [3]])
    Y = np.matrix([[10, 20, 30]])
    if mask_middle:
        X = np.ma.array(X, mask=[[False], [True], [False]])

    sent = capture_send(lambda v: v.histogram2d(X, Y))

    data = sent["payload"]["data"][0]
    expected = ([1, 3], [10, 30]) if mask_middle else ([1, 2, 3], [10, 20, 30])
    assert (data["x"], data["y"]) == expected


def test_histogram2d_omits_pairs_masked_on_either_axis(capture_send):
    X = np.ma.array([1, 999, 3, 4], mask=[False, True, False, False])
    Y = np.ma.array([10, 20, 888, 40], mask=[False, False, True, False])

    sent = capture_send(lambda v: v.histogram2d(X, Y))

    data = sent["payload"]["data"][0]
    assert (data["x"], data["y"]) == ([1, 4], [10, 40])


def test_histogram2d_sends_empty_coordinates_when_all_pairs_are_masked(capture_send):
    X = np.array([1, 2])
    Y = np.ma.array([10, 20], mask=True)

    sent = capture_send(lambda v: v.histogram2d(X, Y))

    data = sent["payload"]["data"][0]
    assert (data["x"], data["y"]) == ([], [])


# --------------------------------------------------- parallel_coordinates ----


def test_parallel_coordinates_size1_list_y(capture_send):
    """Size-1 Python list Y is preserved as a 1D vector and plots successfully."""
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=[[1.0, 2.0, 3.0]],
            Y=[0.5],
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["type"] == "parcoords"
    assert trace["line"]["color"] == [0.5]


def test_parallel_coordinates_numpy_1d_size1_y(capture_send):
    """NumPy 1D array of shape (1,) succeeds for size-1 Y."""
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.array([[1.0, 2.0]]),
            Y=np.array([0.7]),
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["type"] == "parcoords"
    assert trace["line"]["color"] == [0.7]


def test_parallel_coordinates_numpy_2d_size1_y(capture_send):
    """NumPy 2D array of shape (1, 1) is squeezed and preserved as a 1D vector."""
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.array([[1.0, 2.0]]),
            Y=np.array([[0.7]]),
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["type"] == "parcoords"
    assert trace["line"]["color"] == [0.7]


def test_parallel_coordinates_scalar_y(capture_send):
    """Pure numeric scalar Y is normalized to a 1D vector for N=1 experiment."""
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=[[1.0, 2.0]],
            Y=0.7,
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["type"] == "parcoords"
    assert trace["line"]["color"] == [0.7]


def test_parallel_coordinates_multi_experiment(capture_send):
    """Multi-experiment input with Y vector works as expected."""
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=[[1.0, 2.0], [3.0, 4.0]],
            Y=[0.1, 0.9],
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["type"] == "parcoords"
    assert trace["line"]["color"] == [0.1, 0.9]


@pytest.mark.parametrize(
    "opts, expected",
    [
        ({}, (-2.0, 9.0)),
        ({"xmin": 0.0, "xmax": 4.0}, (0.0, 4.0)),
        ({"xmin": 0.0}, (0.0, 9.0)),
        ({"xmax": 4.0}, (-2.0, 4.0)),
    ],
)
@pytest.mark.parametrize("missing", [False, True])
def test_contour_color_bounds_use_z_properties(capture_send, opts, expected, missing):
    X = np.array([[-2.0, 5.0], [3.0, 9.0]])
    if missing:
        X[0, 1] = np.nan
    original = X.copy()
    sent = capture_send(lambda v: v.contour(X, opts=opts.copy()))
    trace = sent["payload"]["data"][0]
    if opts:
        assert (trace["zmin"], trace["zmax"]) == expected
    else:
        assert "zmin" not in trace
        assert "zmax" not in trace
    assert "cmin" not in trace
    assert "cmax" not in trace
    assert trace["colorscale"] == "Viridis"
    np.testing.assert_equal(trace["z"], original)
    np.testing.assert_equal(X, original)


@pytest.mark.parametrize("method", ["contour", "surf"])
@pytest.mark.parametrize(
    "opts",
    [
        {},
        {"title": 42, "colormap": "Blues", "custom": "keep"},
        {"xmin": 0, "xmax": 4, "title": 42, "colormap": "Blues", "custom": "keep"},
    ],
)
def test_surface_preserves_reused_options(capture_send, method, opts):
    opts = opts.copy()
    original = opts.copy()
    first = np.array([[-2.0, 5.0], [3.0, 9.0]])
    second = first + 20.0
    bounds = ("zmin", "zmax") if method == "contour" else ("cmin", "cmax")
    for values in (first, second):
        sent = capture_send(lambda v: getattr(v, method)(values, opts=opts))
        trace = sent["payload"]["data"][0]
        if method == "surf" or "xmin" in original or "xmax" in original:
            assert trace[bounds[0]] == original.get("xmin", values.min())
            assert trace[bounds[1]] == original.get("xmax", values.max())
        else:
            assert bounds[0] not in trace
            assert bounds[1] not in trace
        assert opts == original
        if "custom" in original:
            assert sent["payload"]["opts"]["custom"] == "keep"


@pytest.mark.parametrize("opts", [{}, {"xmin": 0, "xmax": 4}])
def test_contour_skips_unused_data_bounds(capture_send, opts):
    X = np.full((2, 2), np.nan)
    with patch.object(
        np, "nanmin", side_effect=AssertionError("unused minimum")
    ), patch.object(np, "nanmax", side_effect=AssertionError("unused maximum")):
        sent = capture_send(lambda v: v.contour(X, opts=opts))
    trace = sent["payload"]["data"][0]
    if opts:
        assert (trace["zmin"], trace["zmax"]) == (0, 4)
    else:
        assert "zmin" not in trace
        assert "zmax" not in trace
    np.testing.assert_equal(trace["z"], X)


@pytest.mark.parametrize(
    "opts,expected",
    [
        ({"xmin": None}, (-2.0, 9.0)),
        ({"xmax": None}, (-2.0, 9.0)),
        ({"xmin": None, "xmax": None}, (-2.0, 9.0)),
        ({"xmin": None, "xmax": 4.0}, (-2.0, 4.0)),
        ({"xmin": 0.0, "xmax": None}, (0.0, 9.0)),
    ],
)
def test_surface_treats_none_bounds_as_unset(capture_send, opts, expected):
    X = np.array([[-2.0, 5.0], [3.0, 9.0]])
    original = opts.copy()

    sent_surf = capture_send(lambda v: v.surf(X, opts=opts))
    surf_trace = sent_surf["payload"]["data"][0]
    assert (surf_trace["cmin"], surf_trace["cmax"]) == expected
    assert opts == original

    sent_contour = capture_send(lambda v: v.contour(X, opts=opts))
    contour_trace = sent_contour["payload"]["data"][0]
    if any(value is not None for value in original.values()):
        assert (contour_trace["zmin"], contour_trace["zmax"]) == expected
    else:
        assert "zmin" not in contour_trace
        assert "zmax" not in contour_trace
    assert opts == original


@pytest.mark.parametrize(
    "opts", [{"xmin": None}, {"xmax": None}, {"xmin": None, "xmax": None}]
)
def test_contour_none_bounds_skip_unused_data_bounds(capture_send, opts):
    X = np.full((2, 2), np.nan)
    with patch.object(
        np, "nanmin", side_effect=AssertionError("unused minimum")
    ), patch.object(np, "nanmax", side_effect=AssertionError("unused maximum")):
        sent = capture_send(lambda v: v.contour(X, opts=opts))
    trace = sent["payload"]["data"][0]
    assert "zmin" not in trace
    assert "zmax" not in trace
    np.testing.assert_equal(trace["z"], X)


# ------------------------------------------------- per-label trace grouping ----


def _traces_by_label_mask(X, Y):
    """The x/y/z lists a boolean mask per label produces, for cross-checking."""
    traces = []
    for k in np.unique(Y):
        ind = np.equal(Y, k)
        trace = {
            "x": X.take(0, 1)[ind].tolist(),
            "y": X.take(1, 1)[ind].tolist(),
        }
        if X.shape[1] == 3:
            trace["z"] = X.take(2, 1)[ind].tolist()
        traces.append(trace)
    return traces


@pytest.mark.parametrize("n_cols", [2, 3])
@pytest.mark.parametrize("n_labels", [1, 2, 5])
def test_scatter_groups_points_by_label_like_a_per_label_mask(
    capture_send, n_cols, n_labels
):
    """One sort replaces one full pass over Y per label; the traces must match.

    Grouping is now a single stable argsort sliced per label rather than
    ``np.equal(Y, k)`` for every k, so this pins the result against the mask it
    replaced -- trace for trace, point for point, in order.
    """
    rng = np.random.default_rng(n_cols * 10 + n_labels)
    n = 60
    X = rng.random((n, n_cols))
    Y = rng.integers(0, n_labels, n) + 1
    Y[:n_labels] = np.arange(1, n_labels + 1)

    sent = capture_send(lambda v: v.scatter(X, Y=Y))

    expected = _traces_by_label_mask(X, Y)
    assert len(sent["payload"]["data"]) == len(expected)
    for trace, want in zip(sent["payload"]["data"], expected):
        for axis, values in want.items():
            assert trace[axis] == values


def test_scatter_extracts_each_coordinate_column_once(capture_send):
    """Columns are pulled out of X before the loop, not inside it.

    ``X.take(axis, 1)`` used to run once per axis *per trace*, so a 200-trace
    scatter copied the whole coordinate array 400 times.
    """
    X = recording_array(np.arange(24, dtype=float).reshape(8, 3))
    Y = np.array([1, 2, 3, 4, 1, 2, 3, 4])

    capture_send(lambda v: v.scatter(X, Y=Y))

    assert X.counts["take"] == 3


def test_scatter_with_a_single_label_skips_the_grouping_sort(capture_send):
    """Every unlabelled plot -- ``line`` included -- lands on the fast path.

    With one trace the sort would be pure overhead: the trace is the whole
    array, so the column is handed over as-is.
    """
    X = np.arange(12, dtype=float).reshape(6, 2)
    with patch.object(visdom.np, "argsort", wraps=np.argsort) as argsort:
        sent = capture_send(lambda v: v.scatter(X))
    assert argsort.call_count == 0
    assert sent["payload"]["data"][0]["x"] == X.take(0, 1).tolist()


def test_scatter_multi_label_groups_with_one_sort(capture_send):
    """The grouping costs exactly one sort regardless of the label count."""
    X = np.arange(20, dtype=float).reshape(10, 2)
    Y = np.array([1, 2, 3, 4, 5, 1, 2, 3, 4, 5])
    with patch.object(visdom.np, "argsort", wraps=np.argsort) as argsort:
        capture_send(lambda v: v.scatter(X, Y=Y))
    assert argsort.call_count == 1


def test_dual_axis_lines_rejects_a_two_dimensional_x(offline_client):
    """``.tolist()`` would nest a 2-D input instead of failing on it.

    The ``float()`` loop this replaced raised a numpy TypeError for anything
    that was not a scalar, so the dimensionality is now asserted outright,
    alongside the two shape assertions it belongs with.
    """
    square = np.zeros((2, 2))
    with pytest.raises(AssertionError, match="values of X should be one-dimensional"):
        offline_client.dual_axis_lines(X=square, Y1=square, Y2=square)


def test_dual_axis_lines_accepts_matching_column_vectors(capture_send):
    """A set of (N, 1) columns plots flat, as the ``float()`` loop had it."""
    column = np.arange(3).reshape(3, 1)
    sent = capture_send(lambda v: v.dual_axis_lines(X=column, Y1=column, Y2=column * 2))
    first, second = sent["payload"]["data"]
    assert first["x"] == [0.0, 1.0, 2.0]
    assert first["y"] == [0.0, 1.0, 2.0]
    assert second["y"] == [0.0, 2.0, 4.0]


@pytest.mark.parametrize("shape", [(3,), (3, 1)])
def test_dual_axis_lines_keeps_independent_gaps_for_masked_values(capture_send, shape):
    X = np.arange(3).reshape(shape)
    Y1 = np.ma.array([1, 999, 3], mask=[False, True, False]).reshape(shape)
    Y2 = np.ma.array([888, 5, 6], mask=[True, False, False]).reshape(shape)

    sent = capture_send(lambda v: v.dual_axis_lines(X=X, Y1=Y1, Y2=Y2))

    first, second = sent["payload"]["data"]
    assert first["x"] == second["x"] == [0.0, 1.0, 2.0]
    assert first["y"] == [1.0, None, 3.0]
    assert second["y"] == [None, 5.0, 6.0]


def test_dual_axis_lines_skips_conversion_of_masked_sample(capture_send):
    Y1 = np.ma.array(["1", "missing", "3"], mask=[False, True, False])

    sent = capture_send(
        lambda v: v.dual_axis_lines(X=np.arange(3), Y1=Y1, Y2=[4, 5, 6])
    )

    assert sent["payload"]["data"][0]["y"] == [1.0, None, 3.0]


@pytest.mark.parametrize(
    "values, expected, xtype",
    [
        ([1.0, 999.0, 3.0], [1.0, None, 3.0], None),
        (["a", "hidden", "c"], ["a", None, "c"], "category"),
        (
            np.array(["2024-01-01", "1999-01-01", "2024-01-03"], dtype="M8[D]"),
            ["2024-01-01", None, "2024-01-03"],
            "date",
        ),
        (np.array([1, "hidden", 3], dtype=object), [1.0, None, 3.0], None),
    ],
)
@pytest.mark.parametrize("shape", [(3,), (3, 1)])
def test_dual_axis_lines_leaves_a_gap_for_masked_x(
    capture_send, shape, values, expected, xtype
):
    X = np.ma.array(values, mask=[False, True, False]).reshape(shape)
    Y = np.arange(3).reshape(shape)

    sent = capture_send(lambda v: v.dual_axis_lines(X=X, Y1=Y, Y2=Y))

    first, second = sent["payload"]["data"]
    assert first["x"] == second["x"] == expected
    assert first["y"] == second["y"] == [0.0, 1.0, 2.0]
    assert sent["payload"]["layout"].get("xaxis", {}).get("type") == xtype


def test_dual_axis_lines_accepts_a_fully_masked_x(capture_send):
    X = np.ma.masked_all(3)

    sent = capture_send(lambda v: v.dual_axis_lines(X=X, Y1=[1, 2, 3], Y2=[4, 5, 6]))

    assert sent["payload"]["data"][0]["x"] == [None, None, None]


def test_confusion_matrix_puts_numeric_labels_on_category_axes(capture_send):
    sent = capture_send(
        lambda v: v.confusion_matrix(y_true=[3, 7, 9], y_pred=[3, 9, 9])
    )
    layout = sent["payload"]["layout"]
    assert sent["payload"]["data"][0]["x"] == ["3", "7", "9"]
    assert layout["xaxis"]["type"] == "category"
    assert layout["yaxis"]["type"] == "category"


def test_confusion_matrix_keeps_an_explicit_axis_type(capture_send):
    sent = capture_send(
        lambda v: v.confusion_matrix(cm=[[1, 0], [0, 1]], opts={"xtype": "linear"})
    )
    assert sent["payload"]["layout"]["xaxis"]["type"] == "linear"
    assert sent["payload"]["layout"]["yaxis"]["type"] == "category"


def test_confusion_matrix_keeps_an_axis_type_given_beside_layoutopts(capture_send):
    axis = {"tickangle": 45}
    opts = {
        "xtype": "linear",
        "ytype": "linear",
        "layoutopts": {"plotly": {"xaxis": dict(axis), "yaxis": dict(axis)}},
    }
    sent = capture_send(lambda v: v.confusion_matrix(cm=[[1, 0], [0, 1]], opts=opts))
    for name in ("xaxis", "yaxis"):
        assert sent["payload"]["layout"][name]["type"] == "linear"
        assert sent["payload"]["layout"][name]["tickangle"] == 45


def test_confusion_matrix_leaves_the_type_of_a_ranged_x_axis_to_plotly(capture_send):
    # on a category axis the range 3..9 would be positions, past the three cells
    sent = capture_send(
        lambda v: v.confusion_matrix(
            y_true=[3, 7, 9], y_pred=[3, 9, 9], opts={"xtickmin": 3, "xtickmax": 9}
        )
    )
    layout = sent["payload"]["layout"]
    assert layout["xaxis"]["range"] == [3, 9]
    assert "type" not in layout["xaxis"]
    assert layout["yaxis"]["type"] == "category"


@pytest.mark.parametrize(
    "plot, opts, explicit",
    [
        ("scatter", {}, None),
        ("scatter", {"markersize": 10}, ["markersize"]),
        ("scatter", {"mode": "text", "markersize": 3}, ["mode", "markersize"]),
        ("scatter", {"mode": "text", "markers": False}, ["mode"]),
        ("line", {"markers": True}, None),
        ("line", {"mode": "markers"}, None),
        ("line", {"markersize": 3}, ["markersize"]),
    ],
)
def test_an_update_names_the_opts_the_caller_chose(capture_send, plot, opts, explicit):
    points = np.ones((2, 2)) if plot == "scatter" else np.ones(2)
    extra = {} if plot == "scatter" else {"X": np.arange(2)}
    sent = capture_send(
        lambda v: getattr(v, plot)(
            points, win="w", update="replace", opts=opts, **extra
        )
    )
    assert sent["payload"].get("explicit_opts") == explicit
