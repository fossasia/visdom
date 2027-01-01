#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for the client's vector, stem, pie, mesh and dual-axis payloads.

These five methods turn a user's arrays into the Plotly traces the browser
draws, and none of them had a direct test. ``quiver`` and ``stem`` are the
awkward pair: neither emits a trace of its own, they reshape their input into a
single flat scatter whose segments are separated by ``NaN`` sentinels, so a
regression shows up as a plot with the wrong number of line breaks rather than
as an exception.

Every test runs through the ``capture_send`` fixture, which patches ``_send``
on an ``offline_client`` — no server, no I/O, no sockets.
"""

import datetime
import json
import math
import os
import subprocess
import sys
from decimal import Decimal
from fractions import Fraction
from unittest.mock import patch

import numpy as np
import pytest
import visdom

from visdom.utils.shared_utils import NanSafeEncoder

pytestmark = pytest.mark.unit

requires_assertions = pytest.mark.skipif(
    not __debug__, reason="assert-based validation is stripped under python -O"
)


def trace(sent, index=0):
    """The n-th trace of a captured payload."""
    return sent["payload"]["data"][index]


def segments(values):
    """Split a flat coordinate list on its NaN separators."""
    out, current = [], []
    for value in values:
        if isinstance(value, float) and math.isnan(value):
            out.append(current)
            current = []
        else:
            current.append(value)
    if current:
        out.append(current)
    return out


# ---------------------------------------------------------------- quiver ----


def test_quiver_is_sent_as_a_line_mode_scatter(capture_send):
    """quiver has no trace type of its own; it delegates to scatter."""
    sent = capture_send(lambda v: v.quiver(X=np.ones((2, 2)), Y=np.ones((2, 2))))
    assert sent["endpoint"] == "events"
    assert trace(sent)["type"] == "scatter"
    assert trace(sent)["mode"] == "lines"


def test_quiver_emits_three_points_per_arrow_without_heads(capture_send):
    """Each arrow is start, tip and a NaN break, so the shaft does not join."""
    sent = capture_send(
        lambda v: v.quiver(
            X=np.ones((2, 3)), Y=np.ones((2, 3)), opts=dict(arrowheads=False)
        )
    )
    assert len(trace(sent)["x"]) == 2 * 3 * 3
    assert all(len(seg) == 2 for seg in segments(trace(sent)["x"]))


def test_quiver_adds_four_more_points_per_arrow_for_the_heads(capture_send):
    """Arrowheads are three more points (left, tip, right) plus a break."""
    sent = capture_send(lambda v: v.quiver(X=np.ones((2, 2)), Y=np.ones((2, 2))))
    assert len(trace(sent)["x"]) == 2 * 2 * 3 + 2 * 2 * 4


def test_quiver_defaults_to_a_regular_grid(capture_send):
    """Without gridX/gridY the arrows start on integer row/column positions."""
    sent = capture_send(
        lambda v: v.quiver(
            X=np.ones((2, 2)), Y=np.ones((2, 2)), opts=dict(arrowheads=False)
        )
    )
    starts = [
        (seg[0], sy[0])
        for seg, sy in zip(*map(segments, (trace(sent)["x"], trace(sent)["y"])))
    ]
    assert starts == [(0.0, 0.0), (0.0, 1.0), (1.0, 0.0), (1.0, 1.0)]


def test_quiver_offsets_the_arrows_onto_a_supplied_grid(capture_send):
    """gridX/gridY move the origin of every arrow; the tip follows it."""
    sent = capture_send(
        lambda v: v.quiver(
            X=np.ones((1, 1)),
            Y=np.ones((1, 1)),
            gridX=np.array([[5.0]]),
            gridY=np.array([[7.0]]),
            opts=dict(arrowheads=False),
        )
    )
    assert trace(sent)["x"][:2] == [5.0, 6.0]
    assert trace(sent)["y"][:2] == [7.0, 8.0]


def test_quiver_normalize_rescales_the_longest_arrow(capture_send):
    """opts.normalize is the length the longest arrow should end up with."""
    sent = capture_send(
        lambda v: v.quiver(
            X=np.array([[3.0, 0.0]]),
            Y=np.array([[4.0, 0.0]]),
            opts=dict(normalize=2.5, arrowheads=False),
        )
    )
    assert trace(sent)["x"][:2] == [0.0, 1.5]
    assert trace(sent)["y"][:2] == [0.0, 2.0]


def test_quiver_normalize_of_zero_is_skipped_silently(capture_send):
    """0 is falsy, so it reads as "no normalization" rather than as an error."""
    sent = capture_send(
        lambda v: v.quiver(
            X=np.ones((1, 1)),
            Y=np.ones((1, 1)),
            opts=dict(normalize=0, arrowheads=False),
        )
    )
    assert trace(sent)["x"][:2] == [0.0, 1.0]


def test_quiver_warns_when_every_magnitude_is_non_finite(capture_send):
    """Normalizing NaN input would scale everything to NaN, so it is skipped."""
    with pytest.warns(RuntimeWarning, match="all magnitudes are non-finite"):
        capture_send(
            lambda v: v.quiver(
                X=np.full((1, 1), np.nan),
                Y=np.full((1, 1), np.nan),
                opts=dict(normalize=2),
            )
        )


def test_quiver_warns_when_the_longest_arrow_has_zero_length(capture_send):
    """A zero maximum would divide by zero, so it is skipped."""
    with pytest.warns(RuntimeWarning, match="max magnitude is zero"):
        capture_send(
            lambda v: v.quiver(
                X=np.zeros((1, 1)), Y=np.zeros((1, 1)), opts=dict(normalize=2)
            )
        )


def test_quiver_writes_its_defaults_onto_the_callers_opts(capture_send):
    """mode and arrowheads are set in place, and travel with the payload."""
    opts = {}
    sent = capture_send(
        lambda v: v.quiver(X=np.ones((1, 1)), Y=np.ones((1, 1)), opts=opts)
    )
    assert opts["mode"] == "lines"
    assert opts["arrowheads"] is True
    assert sent["payload"]["opts"]["arrowheads"] is True


def test_quiver_passes_win_and_env_through(capture_send):
    sent = capture_send(
        lambda v: v.quiver(X=np.ones((1, 1)), Y=np.ones((1, 1)), win="w1", env="e1")
    )
    assert sent["payload"]["win"] == "w1"
    assert sent["payload"]["eid"] == "e1"


@requires_assertions
@pytest.mark.parametrize(
    "kwargs, message",
    [
        (dict(X=np.ones(2), Y=np.ones((1, 2))), "X should be two-dimensional"),
        (dict(X=np.ones((1, 2)), Y=np.ones(2)), "Y should be two-dimensional"),
        (
            dict(X=np.ones((1, 2)), Y=np.ones((2, 1))),
            "X and Y should have the same size",
        ),
        (
            dict(X=np.ones((1, 2)), Y=np.ones((1, 2)), gridX=np.ones((2, 2))),
            "X and gridX should have the same size",
        ),
        (
            dict(X=np.ones((1, 2)), Y=np.ones((1, 2)), gridY=np.ones((2, 2))),
            "Y and gridY should have the same size",
        ),
        (
            dict(X=np.ones((1, 1)), Y=np.ones((1, 1)), opts=dict(normalize=-1)),
            "opts.normalize should be a finite positive number",
        ),
        (
            dict(X=np.ones((1, 1)), Y=np.ones((1, 1)), opts=dict(normalize=np.inf)),
            "opts.normalize should be a finite positive number",
        ),
    ],
)
def test_quiver_rejects_malformed_input(offline_client, kwargs, message):
    with pytest.raises(AssertionError, match=message):
        offline_client.quiver(**kwargs)


# ------------------------------------------------------------------ stem ----


def test_stem_draws_each_point_as_a_line_to_the_baseline(capture_send):
    """A stem is baseline, value, NaN break — three points per sample."""
    sent = capture_send(lambda v: v.stem(X=np.array([1.0, 2.0, 3.0])))
    assert len(trace(sent)["x"]) == 9
    assert segments(trace(sent)["y"]) == [[0.0, 1.0], [0.0, 2.0], [0.0, 3.0]]


def test_stem_numbers_the_samples_from_one_when_no_y_is_given(capture_send):
    """The default timestamps are 1..N, not 0..N-1."""
    sent = capture_send(lambda v: v.stem(X=np.array([1.0, 2.0])))
    assert segments(trace(sent)["x"]) == [[1.0, 1.0], [2.0, 2.0]]


def test_stem_uses_supplied_timestamps(capture_send):
    sent = capture_send(
        lambda v: v.stem(X=np.array([1.0, 2.0]), Y=np.array([10.0, 20.0]))
    )
    assert segments(trace(sent)["x"]) == [[10.0, 10.0], [20.0, 20.0]]


def test_stem_splits_columns_into_separate_traces(capture_send):
    """Each column of X is a series, labelled 1..M for scatter to group on."""
    sent = capture_send(lambda v: v.stem(X=np.array([[1.0, 2.0], [3.0, 4.0]])))
    assert len(sent["payload"]["data"]) == 2
    assert [t["name"] for t in sent["payload"]["data"]] == ["1", "2"]


def test_stem_tiles_a_single_timestamp_column_across_every_series(capture_send):
    """One Y column means all M series share those timestamps."""
    sent = capture_send(
        lambda v: v.stem(
            X=np.array([[1.0, 2.0], [3.0, 4.0]]), Y=np.array([[7.0], [8.0]])
        )
    )
    for column in sent["payload"]["data"]:
        assert segments(column["x"]) == [[7.0, 7.0], [8.0, 8.0]]


def test_stem_is_sent_as_a_line_mode_scatter(capture_send):
    sent = capture_send(lambda v: v.stem(X=np.array([1.0, 2.0])))
    assert sent["endpoint"] == "events"
    assert trace(sent)["type"] == "scatter"
    assert sent["payload"]["opts"]["mode"] == "lines"


def test_stem_handles_single_timestamp_multi_series_matrix(capture_send):
    """A (1, M) matrix with a single-value Y plots M series at that timestamp (#2051)."""
    sent = capture_send(
        lambda v: v.stem(
            X=np.array([[10.0, 20.0]]),
            Y=np.array([100.0]),
            opts={"title": "Test Stem"},
        )
    )
    assert len(sent["payload"]["data"]) == 2
    traces = sent["payload"]["data"]
    assert traces[0]["name"] == "1"
    assert traces[1]["name"] == "2"
    assert segments(traces[0]["x"]) == [[100.0, 100.0]]
    assert segments(traces[1]["x"]) == [[100.0, 100.0]]
    assert segments(traces[0]["y"]) == [[0.0, 10.0]]
    assert segments(traces[1]["y"]) == [[0.0, 20.0]]


def test_stem_does_not_infer_multi_series_from_legend_length(capture_send):
    """Legend length alone preserves legacy single-series behavior for row-vector X."""
    sent = capture_send(
        lambda v: v.stem(
            X=np.array([[10.0, 20.0]]),
            opts={"legend": ["Alpha", "Beta"]},
        )
    )
    assert len(sent["payload"]["data"]) == 1
    assert sent["payload"]["data"][0]["name"] == "Alpha"
    assert segments(trace(sent)["y"]) == [[0.0, 10.0], [0.0, 20.0]]


def test_stem_does_not_mutate_caller_opts(capture_send):
    opts = {"title": "Custom Stem Plot"}
    capture_send(lambda v: v.stem(X=np.array([1.0, 2.0]), opts=opts))
    assert opts == {"title": "Custom Stem Plot"}


def test_stem_handles_single_row_2d_y_input(capture_send):
    """Single-value 2D Y (1, 1) plots M series; (1, M) preserves 1D point sequence."""
    sent1 = capture_send(
        lambda v: v.stem(
            X=np.array([[10.0, 20.0]]),
            Y=np.array([[100.0]]),
        )
    )
    assert len(sent1["payload"]["data"]) == 2
    assert segments(sent1["payload"]["data"][0]["x"]) == [[100.0, 100.0]]
    assert segments(sent1["payload"]["data"][1]["x"]) == [[100.0, 100.0]]
    assert segments(sent1["payload"]["data"][0]["y"]) == [[0.0, 10.0]]
    assert segments(sent1["payload"]["data"][1]["y"]) == [[0.0, 20.0]]

    sent2 = capture_send(
        lambda v: v.stem(
            X=np.array([[10.0, 20.0]]),
            Y=np.array([[100.0, 200.0]]),
        )
    )
    assert len(sent2["payload"]["data"]) == 1
    assert segments(trace(sent2)["x"]) == [[100.0, 100.0], [200.0, 200.0]]
    assert segments(trace(sent2)["y"]) == [[0.0, 10.0], [0.0, 20.0]]

    # 0D scalar Y with (1, M) X also plots M series at that timestamp
    sent_scalar = capture_send(
        lambda v: v.stem(
            X=np.array([[10.0, 20.0]]),
            Y=100.0,
            opts={"legend": ("Series A", "Series B")},
        )
    )
    assert len(sent_scalar["payload"]["data"]) == 2
    assert sent_scalar["payload"]["data"][0]["name"] == "Series A"
    assert sent_scalar["payload"]["data"][1]["name"] == "Series B"
    assert segments(sent_scalar["payload"]["data"][0]["x"]) == [[100.0, 100.0]]
    assert segments(sent_scalar["payload"]["data"][1]["x"]) == [[100.0, 100.0]]


def test_stem_handles_row_vector_x_inputs(capture_send):
    """Row-vector X inputs (1, N) preserve existing behavior as 1D series of N points."""
    # Row-vector X without Y defaults to 1..N timestamps in 1 series
    sent = capture_send(lambda v: v.stem(X=np.array([[10.0, 20.0, 30.0]])))
    assert len(sent["payload"]["data"]) == 1
    t = trace(sent)
    assert segments(t["x"]) == [[1.0, 1.0], [2.0, 2.0], [3.0, 3.0]]
    assert segments(t["y"]) == [[0.0, 10.0], [0.0, 20.0], [0.0, 30.0]]

    # Row-vector X with 1D sequential Y (N,)
    sent_with_y = capture_send(
        lambda v: v.stem(
            X=np.array([[10.0, 20.0, 30.0]]),
            Y=np.array([1.0, 2.0, 3.0]),
        )
    )
    assert len(sent_with_y["payload"]["data"]) == 1
    t_y = trace(sent_with_y)
    assert segments(t_y["x"]) == [[1.0, 1.0], [2.0, 2.0], [3.0, 3.0]]
    assert segments(t_y["y"]) == [[0.0, 10.0], [0.0, 20.0], [0.0, 30.0]]


def test_stem_handles_1d_x_with_row_vector_y(capture_send):
    """1D X inputs with row-vector Y (1, N) preserve timestamps and produce stems to baseline."""
    # 1D X with (1, N) row-vector Y
    sent = capture_send(
        lambda v: v.stem(
            X=np.array([10.0, 20.0, 30.0]),
            Y=np.array([[1.0, 2.0, 3.0]]),
        )
    )
    assert len(sent["payload"]["data"]) == 1
    assert segments(trace(sent)["x"]) == [[1.0, 1.0], [2.0, 2.0], [3.0, 3.0]]
    assert segments(trace(sent)["y"]) == [[0.0, 10.0], [0.0, 20.0], [0.0, 30.0]]

    # 2D X (N, M) with (1, N) row-vector Y
    sent_multi = capture_send(
        lambda v: v.stem(
            X=np.array([[10.0, 20.0], [30.0, 40.0]]),
            Y=np.array([[1.0, 2.0]]),
        )
    )
    assert len(sent_multi["payload"]["data"]) == 2
    assert segments(sent_multi["payload"]["data"][0]["x"]) == [[1.0, 1.0], [2.0, 2.0]]
    assert segments(sent_multi["payload"]["data"][1]["x"]) == [[1.0, 1.0], [2.0, 2.0]]
    assert segments(sent_multi["payload"]["data"][0]["y"]) == [[0.0, 10.0], [0.0, 30.0]]
    assert segments(sent_multi["payload"]["data"][1]["y"]) == [[0.0, 20.0], [0.0, 40.0]]


def test_stem_squeezes_multidimensional_inputs_with_singleton_dims(capture_send):
    """Inputs with ndim > 2 containing singleton dimensions are squeezed."""
    # 3D X with leading singleton dimension (1, 2, 2)
    sent_3d_x = capture_send(
        lambda v: v.stem(
            X=np.ones((1, 2, 2)),
            opts={"legend": ["Series A", "Series B"]},
        )
    )
    assert len(sent_3d_x["payload"]["data"]) == 2

    # 3D X with trailing singleton dimension (2, 1, 1) squeezes to 1D
    sent_3d_1d = capture_send(
        lambda v: v.stem(
            X=np.array([[[10.0]], [[20.0]]]),
        )
    )
    assert len(sent_3d_1d["payload"]["data"]) == 1

    # 3D Y with singleton dimension (1, 2, 1) squeezes to match 2x1 X
    sent_3d_y = capture_send(
        lambda v: v.stem(
            X=np.array([[10.0], [20.0]]),
            Y=np.array([[[1.0]], [[2.0]]]),
        )
    )
    assert len(sent_3d_y["payload"]["data"]) == 1
    assert segments(trace(sent_3d_y)["x"]) == [[1.0, 1.0], [2.0, 2.0]]
    assert segments(trace(sent_3d_y)["y"]) == [[0.0, 10.0], [0.0, 20.0]]


@requires_assertions
@pytest.mark.parametrize(
    "kwargs, message",
    [
        (dict(X=np.ones((2, 2, 2))), "X should be one or two-dimensional"),
        (dict(X=np.ones((1, 2, 2, 2))), "X should be one or two-dimensional"),
        (
            dict(X=np.ones((2, 2)), Y=np.ones((2, 2, 2))),
            "Y should be one or two-dimensional",
        ),
        (
            dict(X=np.ones((2, 2)), Y=np.ones((1, 2, 2, 2))),
            "Y should be one or two-dimensional",
        ),
        (
            dict(X=np.ones((3, 1)), Y=np.ones((2, 1))),
            "number of rows in X and Y must match",
        ),
        (
            dict(X=np.ones((2, 3)), Y=np.ones((2, 2))),
            "Y should be a single column or the same number of columns as X",
        ),
        (
            dict(X=np.ones((2, 2)), opts=dict(legend="string_legend")),
            "opts.legend must be a list or tuple",
        ),
        (
            dict(X=np.ones((2, 2)), opts=dict(legend=123)),
            "opts.legend must be a list or tuple",
        ),
        (
            dict(X=np.ones((1, 4)), Y=np.ones((2, 2))),
            "number of rows in X and Y must match",
        ),
        (
            dict(X=np.empty((1, 0))),
            "X should have at least one point",
        ),
    ],
)
def test_stem_rejects_malformed_input(offline_client, kwargs, message):
    with pytest.raises(AssertionError, match=message):
        offline_client.stem(**kwargs)


# ------------------------------------------------------------------- pie ----


def test_pie_sends_values_and_legend_labels(capture_send):
    sent = capture_send(
        lambda v: v.pie(X=np.array([1, 2, 3]), opts=dict(legend=["a", "b", "c"]))
    )
    assert trace(sent)["type"] == "pie"
    assert trace(sent)["values"] == [1, 2, 3]
    assert trace(sent)["labels"] == ["a", "b", "c"]


@pytest.mark.parametrize("dtype", [np.float32, np.float64, object])
@pytest.mark.parametrize(
    "value, message",
    [
        (np.nan, "X cannot contain negative values"),
        (-np.inf, "X cannot contain negative values"),
        (np.inf, "X must contain finite values"),
    ],
)
def test_pie_rejects_nonfinite_slice_value(offline_client, dtype, value, message):
    with np.errstate(invalid="ignore"), pytest.raises(AssertionError, match=message):
        offline_client.pie(np.array([1, value], dtype=dtype))


def test_pie_accepts_zero_and_finite_object_values(capture_send):
    sent = capture_send(lambda v: v.pie(np.array([0, 1.5], dtype=object)))
    assert trace(sent)["values"] == [0, 1.5]


@pytest.mark.parametrize(
    "dtype, scalar",
    [
        (np.complex64, complex),
        (np.complex128, complex),
        (object, complex),
        (object, np.complex64),
        (object, np.complex128),
    ],
)
@pytest.mark.parametrize("imaginary", [0, 2])
@pytest.mark.parametrize("masked", [False, True])
def test_pie_rejects_unmasked_complex_weights(
    offline_client, dtype, scalar, imaginary, masked
):
    weights = np.array([scalar(complex(1, imaginary)), 3], dtype=dtype)
    if masked:
        weights = np.ma.array(weights, mask=[False, True])
    original = weights.copy()

    with patch.object(offline_client, "_send") as send:
        with pytest.raises(AssertionError, match="X must be real numbers"):
            offline_client.pie(weights)
        send.assert_not_called()

    np.testing.assert_array_equal(np.ma.getdata(weights), np.ma.getdata(original))
    np.testing.assert_array_equal(
        np.ma.getmaskarray(weights), np.ma.getmaskarray(original)
    )


@pytest.mark.parametrize("dtype", [np.complex64, np.complex128, object])
def test_pie_preserves_fully_masked_complex_weights(capture_send, dtype):
    weights = np.ma.array([1 + 2j, 3 + 0j], dtype=dtype, mask=True)
    sent = capture_send(lambda v: v.pie(weights))
    assert trace(sent)["values"] == [None, None]
    assert json.loads(json.dumps(sent["payload"], cls=NanSafeEncoder))["data"][0][
        "values"
    ] == [None, None]
    np.testing.assert_array_equal(weights.data, [1 + 2j, 3 + 0j])
    assert weights.mask.all()


@pytest.mark.parametrize("dtype", [np.float32, np.float64, object])
def test_pie_preserves_real_weights(capture_send, dtype):
    weights = np.array([0, 1.5, 3], dtype=dtype)
    original = weights.copy()
    sent = capture_send(lambda v: v.pie(weights))
    assert trace(sent)["values"] == [0, 1.5, 3]
    json.dumps(sent["payload"], cls=NanSafeEncoder)
    np.testing.assert_array_equal(weights, original)


def test_pie_preserves_existing_masked_values(capture_send):
    weights = np.ma.array([1.0, np.inf], mask=[False, True])
    sent = capture_send(lambda v: v.pie(weights))
    assert trace(sent)["values"] == [1.0, None]


@pytest.mark.parametrize("dtype", [np.float32, np.float64, object])
@pytest.mark.parametrize("values", [[np.inf], [np.inf, np.nan, -np.inf]])
def test_pie_accepts_all_masked_values(capture_send, dtype, values):
    weights = np.ma.array(values, dtype=dtype, mask=True)
    sent = capture_send(lambda v: v.pie(weights))
    assert trace(sent)["values"] == [None] * len(values)


def test_pie_ignores_masked_nonnumeric_object(capture_send):
    weights = np.ma.array([1, "hidden"], dtype=object, mask=[False, True])
    sent = capture_send(lambda v: v.pie(weights))
    assert trace(sent)["values"] == [1, None]


@pytest.mark.parametrize(
    "invalid, message",
    [
        (-1, "X cannot contain negative values"),
        (np.nan, "X cannot contain negative values"),
        (-np.inf, "X cannot contain negative values"),
        (np.inf, "X must contain finite values"),
    ],
)
def test_pie_rejects_invalid_unmasked_values(offline_client, invalid, message):
    weights = np.ma.array([np.inf, invalid], mask=[True, False])
    with pytest.raises(AssertionError, match=message):
        offline_client.pie(weights)


def test_pie_sends_validated_slice_snapshot(capture_send):
    weights = np.array([1.0, 2.0])
    assert_opts = visdom._assert_opts

    def mutate_after_validation(opts):
        weights[1] = np.inf
        return assert_opts(opts)

    with patch.object(visdom, "_assert_opts", side_effect=mutate_after_validation):
        sent = capture_send(lambda v: v.pie(weights))
    assert weights[1] == np.inf
    assert trace(sent)["values"] == [1.0, 2.0]


def test_pie_rejects_nonfinite_slices_with_python_optimization():
    script = """
import json
from unittest.mock import patch
import numpy as np
from visdom import Visdom

if __debug__:
    raise RuntimeError('expected an optimized Python interpreter')

with patch.object(Visdom, '_handle_post', return_value=True) as post:
    with patch.object(Visdom, '_start_session_reaper'):
        client = Visdom(use_incoming_socket=False)
    invalid_values = [
        (np.nan, 'X cannot contain negative values'),
        (-np.inf, 'X cannot contain negative values'),
        (np.inf, 'X must contain finite values'),
    ]
    for dtype in (np.float32, np.float64, object):
        for value, message in invalid_values:
            weights = np.array([1, value], dtype=dtype)
            post.reset_mock()
            try:
                with np.errstate(invalid='ignore'):
                    client.pie(weights)
            except AssertionError as error:
                if message not in str(error):
                    raise
            else:
                raise RuntimeError(f'{value} ({dtype}) was accepted')
            if post.called:
                raise RuntimeError(f'{value} ({dtype}) reached the transport')

    valid_cases = [
        (np.array([0, 1.5], dtype=object), [0, 1.5]),
        (np.ma.array([1.0, np.inf], mask=[False, True]), [1.0, None]),
        (np.ma.array([np.inf, np.nan, -np.inf], mask=True), [None, None, None]),
    ]
    for weights, expected in valid_cases:
        post.reset_mock()
        client.pie(weights)
        payload = json.loads(post.call_args.kwargs['data'])
        if payload['data'][0]['values'] != expected:
            raise RuntimeError('valid pie weights changed during serialization')
"""
    env = dict(os.environ)
    package_root = os.path.dirname(os.path.dirname(os.path.abspath(visdom.__file__)))
    env["PYTHONPATH"] = os.pathsep.join(
        [package_root] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
    )
    result = subprocess.run(
        [sys.executable, "-O", "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    assert result.returncode == 0, result.stderr


def test_pie_sends_an_ndarray_legend_as_a_list(capture_send):
    sent = capture_send(
        lambda v: v.pie(X=np.array([1, 2]), opts=dict(legend=np.array(["a", "b"])))
    )
    assert trace(sent)["labels"] == ["a", "b"]
    assert sent["payload"]["opts"]["legend"] == ["a", "b"]
    # _send encodes the whole message, opts included.
    json.dumps(sent["payload"], cls=NanSafeEncoder)


@pytest.mark.parametrize("legend", [np.array([b"one", b"two"]), [b"one", b"two"]])
def test_pie_decodes_byte_string_labels(capture_send, legend):
    sent = capture_send(lambda v: v.pie(X=np.array([1, 2]), opts=dict(legend=legend)))
    assert trace(sent)["labels"] == ["one", "two"]
    assert sent["payload"]["opts"]["legend"] == ["one", "two"]
    # The whole outgoing message must encode, trace and opts alike.
    json.loads(json.dumps(sent["payload"], cls=NanSafeEncoder))


def test_pie_leaves_the_callers_legend_untouched(capture_send):
    legend = np.array(["a", "b"])
    opts = dict(legend=legend)
    capture_send(lambda v: v.pie(X=np.array([1, 2]), opts=opts))
    assert opts["legend"] is legend


def test_pie_leaves_labels_unset_without_a_legend(capture_send):
    """Plotly falls back to numbering the slices itself."""
    sent = capture_send(lambda v: v.pie(X=np.array([1, 2])))
    assert trace(sent)["labels"] is None


def test_pie_squeezes_a_column_vector(capture_send):
    sent = capture_send(lambda v: v.pie(X=np.array([[1], [2], [3]])))
    assert trace(sent)["values"] == [1, 2, 3]


def test_pie_carries_the_layout_built_from_opts(capture_send):
    sent = capture_send(lambda v: v.pie(X=np.array([1, 2]), opts=dict(title="share")))
    assert sent["payload"]["layout"]["title"] == {"text": "share"}


@requires_assertions
@pytest.mark.parametrize(
    "X, message",
    [
        (np.ones((2, 2)), "X should be one-dimensional"),
        (np.array([1, -2]), "X cannot contain negative values"),
    ],
)
def test_pie_rejects_malformed_input(offline_client, X, message):
    with pytest.raises(AssertionError, match=message):
        offline_client.pie(X=X)


@requires_assertions
@pytest.mark.parametrize("legend", [["a"], ["a", "b", "c"], "ab"])
def test_pie_rejects_a_legend_that_does_not_fit_the_slices(offline_client, legend):
    with pytest.raises(AssertionError, match="legend"):
        offline_client.pie(X=np.array([1, 2]), opts=dict(legend=legend))


# ------------------------------------------------------------------ mesh ----


def test_mesh_two_column_vertices_draw_a_closed_filled_polygon(capture_send):
    """Plotly has no 2D mesh trace, so the outline is a filled scatter."""
    sent = capture_send(lambda v: v.mesh(X=np.array([[0, 0], [1, 0], [1, 1]])))
    assert trace(sent)["type"] == "scatter"
    assert trace(sent)["fill"] == "toself"
    assert trace(sent)["x"] == [0, 1, 1, 0]
    assert trace(sent)["y"] == [0, 0, 1, 0]
    assert "z" not in trace(sent) and "i" not in trace(sent)


def test_mesh_three_column_vertices_become_mesh3d(capture_send):
    sent = capture_send(lambda v: v.mesh(X=np.array([[0, 0, 0], [1, 0, 0], [1, 1, 0]])))
    assert trace(sent)["type"] == "mesh3d"
    assert trace(sent)["z"] == [0, 0, 0]


def test_mesh_polygons_populate_the_vertex_indices(capture_send):
    sent = capture_send(
        lambda v: v.mesh(
            X=np.array([[0, 0, 0], [1, 0, 0], [1, 1, 0]]), Y=np.array([[0, 1, 2]])
        )
    )
    assert (trace(sent)["i"], trace(sent)["j"], trace(sent)["k"]) == ([0], [1], [2])


def test_mesh_two_dimensional_rows_of_y_are_drawn_as_edges(capture_send):
    sent = capture_send(
        lambda v: v.mesh(
            X=np.array([[0, 0], [1, 0], [1, 1]]), Y=np.array([[0, 1], [1.0, 2.0]])
        )
    )
    assert trace(sent)["type"] == "scatter"
    assert trace(sent)["mode"] == "lines"
    assert "fill" not in trace(sent)
    assert trace(sent)["x"] == [0, 1, None, 1, 1, None]
    assert trace(sent)["y"] == [0, 0, None, 0, 1, None]


def test_mesh_edges_accept_object_dtype_vertices(capture_send):
    X = np.array([[0, 0], [1, 2.5]], dtype=object)
    sent = capture_send(lambda v: v.mesh(X=X, Y=np.array([[0, 1]])))
    assert trace(sent)["x"] == [0, 1, None]
    assert trace(sent)["y"] == [0, 2.5, None]


def test_mesh_accepts_whole_decimal_and_fraction_object_indices(capture_send):
    from decimal import Decimal
    from fractions import Fraction

    X = np.array([[0, 0], [1, 0], [1, 1]])
    for values in ([[Decimal(0), Decimal(1)]], [[Fraction(0), Fraction(1)]]):
        sent = capture_send(lambda v: v.mesh(X=X, Y=np.array(values, dtype=object)))
        assert trace(sent)["x"] == [0, 1, None]
        assert trace(sent)["y"] == [0, 0, None]


def test_mesh_reads_color_and_opacity_from_opts(capture_send):
    sent = capture_send(
        lambda v: v.mesh(
            X=np.array([[0, 0], [1, 0]]), opts=dict(color="red", opacity=0.25)
        )
    )
    assert trace(sent)["line"] == {"color": "red"}
    assert trace(sent)["fillcolor"] == "red"
    assert trace(sent)["opacity"] == 0.25


def test_mesh_3d_reads_color_and_opacity_from_opts(capture_send):
    sent = capture_send(
        lambda v: v.mesh(
            X=np.array([[0, 0, 0], [1, 0, 0], [1, 1, 0]]),
            opts=dict(color="red", opacity=0.25),
        )
    )
    assert trace(sent)["color"] == "red"
    assert trace(sent)["opacity"] == 0.25


@requires_assertions
@pytest.mark.parametrize(
    "kwargs, message",
    [
        (dict(X=np.ones(3)), "X must have 2 dimensions"),
        (dict(X=np.ones((3, 4))), "X must have 2 or 3 columns"),
        (dict(X=np.ones((3, 2)), Y=np.ones(3)), "Y must have 2 dimensions"),
        (
            dict(X=np.ones((3, 2)), Y=np.ones((1, 3))),
            "X and Y must have same number of columns",
        ),
        (dict(X=np.ones((3, 2)), Y=np.array([[0, 3]])), "Y indexes a missing vertex"),
        (dict(X=np.ones((3, 2)), Y=np.array([[-1, 0]])), "Y indexes a missing vertex"),
        (dict(X=np.ones((3, 2)), Y=np.array([[-0.5, 1.9]])), "whole vertex indices"),
        (dict(X=np.ones((3, 2)), Y=np.array([[0, np.nan]])), "whole vertex indices"),
        (
            dict(X=np.ones((3, 3)), Y=np.array([[0, 1, 3]])),
            "Y indexes a missing vertex",
        ),
        (
            dict(X=np.ones((3, 3)), Y=np.array([[-1, 0, 1]])),
            "Y indexes a missing vertex",
        ),
        (
            dict(X=np.ones((3, 3)), Y=np.array([[0.5, 1, 2]])),
            "whole vertex indices",
        ),
        (
            dict(X=np.ones((3, 3)), Y=np.array([[0, 1, np.nan]])),
            "whole vertex indices",
        ),
        (
            dict(X=np.ones((3, 3)), Y=np.array([[0, 1, np.nan]], dtype=object)),
            "whole vertex indices",
        ),
        (
            dict(X=np.ones((3, 3)), Y=np.array([[0, 1, np.inf]], dtype=object)),
            "whole vertex indices",
        ),
        (
            dict(X=np.ones((3, 3)), Y=np.array([[0, 1, 10**400]], dtype=object)),
            "whole vertex indices",
        ),
        (
            dict(X=np.ones((3, 3)), Y=np.array([[0, 1, 2**64 - 1]], dtype=np.uint64)),
            "Y indexes a missing vertex",
        ),
    ],
)
def test_mesh_rejects_malformed_input(offline_client, kwargs, message):
    with pytest.raises(AssertionError, match=message):
        offline_client.mesh(**kwargs)


# -------------------------------------------------------- dual_axis_lines ----


def test_dual_axis_lines_sends_two_traces_on_separate_axes(capture_send):
    sent = capture_send(
        lambda v: v.dual_axis_lines(
            X=np.arange(3), Y1=np.arange(3), Y2=np.arange(3) * 2
        )
    )
    first, second = sent["payload"]["data"]
    assert (first["type"], second["type"]) == ("scatter", "scatter")
    assert "yaxis" not in first
    assert second["yaxis"] == "y2"
    assert second["y"] == [0.0, 2.0, 4.0]


def test_dual_axis_lines_coerces_the_input_to_floats(capture_send):
    """Integer arrays would otherwise reach json as numpy scalars."""
    sent = capture_send(
        lambda v: v.dual_axis_lines(X=np.arange(2), Y1=np.arange(2), Y2=np.arange(2))
    )
    assert all(isinstance(x, float) for x in trace(sent)["x"])


def test_dual_axis_lines_has_a_full_set_of_defaults(capture_send):
    """Every layout field falls back to a value rather than being dropped."""
    sent = capture_send(
        lambda v: v.dual_axis_lines(X=np.arange(2), Y1=np.arange(2), Y2=np.arange(2))
    )
    layout = sent["payload"]["layout"]
    assert layout["title"] == {"text": "Example Double Y axis"}
    assert layout["yaxis"]["title"] == {
        "text": "Y1 axis",
        "font": {"color": "black"},
    }
    assert layout["yaxis2"]["title"] == {
        "text": "Y2 axis",
        "font": {"color": "rgb(148, 103, 189)"},
    }
    assert layout["yaxis2"]["overlaying"] == "y"
    assert layout["yaxis2"]["side"] == "right"
    assert layout["showlegend"] is True
    assert layout["margin"] == {"b": 60, "r": 60, "t": 60, "l": 60}


def test_dual_axis_lines_takes_names_colors_and_side_from_opts(capture_send):
    sent = capture_send(
        lambda v: v.dual_axis_lines(
            X=np.arange(2),
            Y1=np.arange(2),
            Y2=np.arange(2),
            opts=dict(
                title="two scales",
                name_y1="loss",
                name_y2="accuracy",
                color_title_y1="blue",
                color_tick_y1="navy",
                color_title_y2="green",
                color_tick_y2="olive",
                side="left",
                showlegend=False,
            ),
        )
    )
    layout = sent["payload"]["layout"]
    assert layout["title"] == {"text": "two scales"}
    assert layout["yaxis"]["title"] == {"text": "loss", "font": {"color": "blue"}}
    assert layout["yaxis"]["tickfont"]["color"] == "navy"
    assert layout["yaxis2"]["title"] == {
        "text": "accuracy",
        "font": {"color": "green"},
    }
    assert layout["yaxis2"]["tickfont"]["color"] == "olive"
    assert layout["yaxis2"]["side"] == "left"
    assert layout["showlegend"] is False


def test_dual_axis_lines_takes_the_margins_from_opts(capture_send):
    sent = capture_send(
        lambda v: v.dual_axis_lines(
            X=np.arange(2),
            Y1=np.arange(2),
            Y2=np.arange(2),
            opts=dict(top=1, bottom=2, left=3, right=4),
        )
    )
    assert sent["payload"]["layout"]["margin"] == {"t": 1, "b": 2, "l": 3, "r": 4}


def test_dual_axis_lines_fills_in_a_pane_size(capture_send):
    """Opts that omit height/width still get one, so the pane is not collapsed."""
    sent = capture_send(
        lambda v: v.dual_axis_lines(
            X=np.arange(2), Y1=np.arange(2), Y2=np.arange(2), opts=dict(title="t")
        )
    )
    assert sent["payload"]["opts"]["height"] == 300
    assert sent["payload"]["opts"]["width"] == 500


def test_dual_axis_lines_resolves_the_environment_itself(capture_send, offline_client):
    """The odd one out: every other method leaves eid None for the server."""
    sent = capture_send(
        lambda v: v.dual_axis_lines(X=np.arange(2), Y1=np.arange(2), Y2=np.arange(2))
    )
    assert sent["payload"]["eid"] == offline_client.env


@requires_assertions
@pytest.mark.parametrize(
    "kwargs, message",
    [
        (dict(Y1=np.arange(2), Y2=np.arange(2)), "X Cannot be None"),
        (dict(X=np.arange(2), Y2=np.arange(2)), "Y1 Cannot be None"),
        (dict(X=np.arange(2), Y1=np.arange(2)), "Y2 Cannot be None"),
        (
            dict(X=np.arange(3), Y1=np.arange(2), Y2=np.arange(3)),
            "values of X and Y1 are not in proper shape",
        ),
        (
            dict(X=np.arange(3), Y1=np.arange(3), Y2=np.arange(2)),
            "values of X and Y2 are not in proper shape",
        ),
        (
            dict(X=np.zeros((3, 1)), Y1=np.zeros(3), Y2=np.zeros((3, 1))),
            "values of X and Y1 are not in proper shape",
        ),
        (
            dict(X=np.zeros(3), Y1=np.zeros((3, 1)), Y2=np.zeros(3)),
            "values of X and Y1 are not in proper shape",
        ),
        (
            dict(X=np.zeros(3), Y1=np.zeros(3), Y2=np.zeros((3, 1))),
            "values of X and Y2 are not in proper shape",
        ),
        (
            dict(X=np.zeros((3, 2)), Y1=np.zeros((3, 2)), Y2=np.zeros((3, 2))),
            "values of X should be one-dimensional",
        ),
        (
            dict(X=np.zeros((3, 2, 2)), Y1=np.zeros((3, 2, 2)), Y2=np.zeros((3, 2, 2))),
            "values of X should be one-dimensional",
        ),
        (
            dict(
                X=np.arange(2), Y1=np.arange(2), Y2=np.arange(2), opts=dict(xtype=123)
            ),
            "xtype should be a string",
        ),
        (
            dict(
                X=np.arange(2),
                Y1=np.arange(2),
                Y2=np.arange(2),
                opts=dict(xtype="invalid"),
            ),
            "xtype should be one of 'linear', 'log', 'date', 'category'",
        ),
        (
            dict(
                X=np.arange(2),
                Y1=np.arange(2),
                Y2=np.arange(2),
                opts=dict(xtype=""),
            ),
            "xtype should be one of 'linear', 'log', 'date', 'category'",
        ),
    ],
)
def test_dual_axis_lines_rejects_malformed_input(offline_client, kwargs, message):
    with pytest.raises(AssertionError, match=message):
        offline_client.dual_axis_lines(**kwargs)


def test_dual_axis_lines_accepts_column_vectors(capture_send):
    sent = capture_send(
        lambda v: v.dual_axis_lines(
            X=np.array([[10.0], [20.0]]),
            Y1=np.array([[1.0], [2.0]]),
            Y2=np.array([[3.0], [4.0]]),
        )
    )
    first, second = sent["payload"]["data"]
    assert first["x"] == [10.0, 20.0]
    assert first["y"] == [1.0, 2.0]
    assert second["x"] == [10.0, 20.0]
    assert second["y"] == [3.0, 4.0]


def test_dual_axis_lines_does_not_mutate_caller_opts(capture_send):
    opts = {"title": "Immutable Options"}
    capture_send(
        lambda v: v.dual_axis_lines(
            X=np.arange(2), Y1=np.arange(2), Y2=np.arange(2), opts=opts
        )
    )
    assert opts == {"title": "Immutable Options"}


def test_dual_axis_lines_accepts_categorical_x(capture_send):
    sent = capture_send(
        lambda v: v.dual_axis_lines(
            X=["Jan", "Feb"], Y1=np.array([10, 20]), Y2=np.array([100, 200])
        )
    )
    first, second = sent["payload"]["data"]
    assert first["x"] == ["Jan", "Feb"]
    assert first["y"] == [10.0, 20.0]
    assert second["x"] == ["Jan", "Feb"]
    assert second["y"] == [100.0, 200.0]
    assert sent["payload"]["layout"]["xaxis"] == {"type": "category"}


def test_dual_axis_lines_preserves_numeric_string_labels(capture_send):
    sent = capture_send(
        lambda v: v.dual_axis_lines(
            X=["001", "002"], Y1=np.array([10, 20]), Y2=np.array([100, 200])
        )
    )
    first, second = sent["payload"]["data"]
    assert first["x"] == ["001", "002"]
    assert first["y"] == [10.0, 20.0]
    assert second["x"] == ["001", "002"]
    assert second["y"] == [100.0, 200.0]
    assert sent["payload"]["layout"]["xaxis"] == {"type": "category"}


def test_dual_axis_lines_accepts_mixed_categorical_x(capture_send):
    sent = capture_send(
        lambda v: v.dual_axis_lines(
            X=["Jan", 1], Y1=np.array([10, 20]), Y2=np.array([100, 200])
        )
    )
    first, second = sent["payload"]["data"]
    assert first["x"] == ["Jan", "1"]
    assert first["y"] == [10.0, 20.0]
    assert second["x"] == ["Jan", "1"]
    assert second["y"] == [100.0, 200.0]
    assert sent["payload"]["layout"]["xaxis"] == {"type": "category"}


@pytest.mark.parametrize("xtype", ["linear", "log", "date", "category"])
def test_dual_axis_lines_explicit_xtype(capture_send, xtype):
    sent = capture_send(
        lambda v: v.dual_axis_lines(
            X=np.arange(1, 3),
            Y1=np.arange(2),
            Y2=np.arange(2),
            opts={"xtype": xtype},
        )
    )
    assert sent["payload"]["layout"]["xaxis"] == {"type": xtype}


def test_dual_axis_lines_none_xtype_allows_categorical_fallback(capture_send):
    sent = capture_send(
        lambda v: v.dual_axis_lines(
            X=["Jan", "Feb"],
            Y1=np.array([10, 20]),
            Y2=np.array([100, 200]),
            opts={"xtype": None},
        )
    )
    assert sent["payload"]["layout"]["xaxis"] == {"type": "category"}


def test_dual_axis_lines_none_xtype_numeric_omits_xaxis(capture_send):
    sent = capture_send(
        lambda v: v.dual_axis_lines(
            X=np.arange(2),
            Y1=np.arange(2),
            Y2=np.arange(2),
            opts={"xtype": None},
        )
    )
    assert "xaxis" not in sent["payload"]["layout"]


def test_dual_axis_lines_accepts_datetime64_x(capture_send):
    sent = capture_send(
        lambda v: v.dual_axis_lines(
            X=np.array(["2023-01-01", "2023-01-02"], dtype="datetime64[D]"),
            Y1=np.array([10.0, 20.0]),
            Y2=np.array([100.0, 200.0]),
        )
    )
    first, second = sent["payload"]["data"]
    assert first["x"] == ["2023-01-01", "2023-01-02"]
    assert first["y"] == [10.0, 20.0]
    assert second["x"] == ["2023-01-01", "2023-01-02"]
    assert second["y"] == [100.0, 200.0]
    assert sent["payload"]["layout"]["xaxis"] == {"type": "date"}


def test_dual_axis_lines_accepts_python_date_and_datetime_x(capture_send):
    sent_date = capture_send(
        lambda v: v.dual_axis_lines(
            X=[datetime.date(2023, 1, 1), datetime.date(2023, 1, 2)],
            Y1=np.array([10.0, 20.0]),
            Y2=np.array([100.0, 200.0]),
        )
    )
    assert sent_date["payload"]["data"][0]["x"] == ["2023-01-01", "2023-01-02"]
    assert sent_date["payload"]["layout"]["xaxis"] == {"type": "date"}

    sent_dt = capture_send(
        lambda v: v.dual_axis_lines(
            X=[
                datetime.datetime(2023, 1, 1, 10, 0),
                datetime.datetime(2023, 1, 2, 12, 30),
            ],
            Y1=np.array([10.0, 20.0]),
            Y2=np.array([100.0, 200.0]),
        )
    )
    assert sent_dt["payload"]["data"][0]["x"] == [
        "2023-01-01T10:00:00",
        "2023-01-02T12:30:00",
    ]
    assert sent_dt["payload"]["layout"]["xaxis"] == {"type": "date"}


def test_dual_axis_lines_explicit_xtype_overrides_date(capture_send):
    sent = capture_send(
        lambda v: v.dual_axis_lines(
            X=[datetime.date(2023, 1, 1), datetime.date(2023, 1, 2)],
            Y1=np.array([10.0, 20.0]),
            Y2=np.array([100.0, 200.0]),
            opts={"xtype": "category"},
        )
    )
    assert sent["payload"]["layout"]["xaxis"] == {"type": "category"}


@pytest.mark.parametrize(
    "invalid_x",
    [
        [object(), object()],
        [{"a": 1}, {"b": 2}],
        [None, None],
        [True, False],
        [datetime.date(2023, 1, 1), object()],
    ],
)
def test_dual_axis_lines_rejects_invalid_x_element_types(offline_client, invalid_x):
    with pytest.raises(
        TypeError,
        match="values of X must be numeric, datetime, or string categories",
    ):
        offline_client.dual_axis_lines(
            X=invalid_x,
            Y1=np.array([10.0, 20.0]),
            Y2=np.array([100.0, 200.0]),
        )


def test_dual_axis_lines_accepts_object_array_of_numbers(capture_send):
    sent = capture_send(
        lambda v: v.dual_axis_lines(
            X=np.array([1, 2], dtype=object),
            Y1=np.array([10.0, 20.0]),
            Y2=np.array([100.0, 200.0]),
        )
    )
    assert sent["payload"]["data"][0]["x"] == [1.0, 2.0]
    assert "xaxis" not in sent["payload"]["layout"]


@pytest.mark.parametrize(
    "bad_x",
    [
        [1, True],
        ["Jan", True],
        [[1], [True]],
    ],
)
def test_dual_axis_lines_rejects_booleans_in_lists(capture_send, bad_x):
    y1 = (
        np.array([[10.0], [20.0]])
        if isinstance(bad_x[0], list)
        else np.array([10.0, 20.0])
    )
    y2 = (
        np.array([[100.0], [200.0]])
        if isinstance(bad_x[0], list)
        else np.array([100.0, 200.0])
    )
    with pytest.raises(TypeError, match="numeric, datetime, or string categories"):
        capture_send(lambda vis: vis.dual_axis_lines(X=bad_x, Y1=y1, Y2=y2))


@pytest.mark.parametrize(
    "x_values",
    [
        [Decimal("1.5"), Fraction(5, 2)],
        np.array([Decimal("1.5"), Fraction(5, 2)], dtype=object),
    ],
)
def test_dual_axis_lines_accepts_decimal_and_fraction_x(capture_send, x_values):
    sent = capture_send(
        lambda vis: vis.dual_axis_lines(
            X=x_values,
            Y1=[10.0, 20.0],
            Y2=[100.0, 200.0],
        )
    )
    assert sent["payload"]["data"][0]["x"] == [1.5, 2.5]
    assert "xaxis" not in sent["payload"]["layout"]


@pytest.mark.parametrize(
    "x_values",
    [
        ["Jan", Decimal("2.5")],
        np.array(["Jan", Decimal("2.5")], dtype=object),
    ],
)
def test_dual_axis_lines_accepts_decimal_in_mixed_categories(capture_send, x_values):
    sent = capture_send(
        lambda vis: vis.dual_axis_lines(
            X=x_values,
            Y1=[10.0, 20.0],
            Y2=[100.0, 200.0],
        )
    )
    assert sent["payload"]["data"][0]["x"] == ["Jan", "2.5"]
    assert sent["payload"]["layout"]["xaxis"] == {"type": "category"}


def test_dual_axis_lines_date_then_numeric_omits_stale_xaxis_type(capture_send):
    date_sent = capture_send(
        lambda vis: vis.dual_axis_lines(
            X=[datetime.date(2023, 1, 1), datetime.date(2023, 1, 2)],
            Y1=[1.0, 2.0],
            Y2=[3.0, 4.0],
            win="shared-win",
        )
    )
    assert date_sent["payload"]["layout"]["xaxis"] == {"type": "date"}

    numeric_sent = capture_send(
        lambda vis: vis.dual_axis_lines(
            X=[1.0, 2.0],
            Y1=[5.0, 6.0],
            Y2=[7.0, 8.0],
            win="shared-win",
        )
    )
    assert numeric_sent["payload"]["data"][0]["x"] == [1.0, 2.0]
    assert "xaxis" not in numeric_sent["payload"]["layout"]
