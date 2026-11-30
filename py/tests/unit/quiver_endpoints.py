#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Custom quiver grids must not wrap integer arrow endpoints."""

import warnings

import numpy as np
import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("arrowheads", [False, True])
@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize(
    "dtype,start,step",
    [
        (np.int8, 120, 20),
        (np.int8, -120, -20),
        (np.uint8, 250, 10),
        (np.int16, 30000, 10000),
        (np.uint16, 65000, 1000),
        (np.int32, 2_000_000_000, 1_000_000_000),
        (np.uint32, 4_000_000_000, 1_000_000_000),
        (np.int64, 2**62, 2**62),
        (np.uint64, 2**63, 2**63),
        (np.int64, 2**63 - 1, -(2**63 - 2)),
        (np.int64, -(2**63), 2**63 - 1),
        (np.int64, 2**63 - 1, 1025),
        (np.uint64, 2**64 - 1, 2049),
        (np.float32, 1.25, 0.5),
        (np.float64, 1.25, 0.5),
    ],
)
def test_custom_grid_endpoints_preserve_displacement(
    capture_send, dtype, start, step, axis, arrowheads
):
    """The shaft and head must meet at origin + displacement on either axis."""
    zero = np.zeros((1, 1), dtype=dtype)
    vector = np.array([[step]], dtype=dtype)
    origin = np.array([[start]], dtype=dtype)
    x, y = (vector, zero) if axis == "x" else (zero, vector)
    grid_x, grid_y = (origin, zero) if axis == "x" else (zero, origin)
    inputs = (x, y, grid_x, grid_y)
    originals = [array.copy() for array in inputs]

    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        sent = capture_send(
            lambda client: client.quiver(
                x,
                y,
                gridX=grid_x,
                gridY=grid_y,
                opts={"arrowheads": arrowheads},
            )
        )

    trace = sent["payload"]["data"][0]
    expected_tip = float(start + step)
    assert trace[axis][:2] == [float(start), expected_tip]
    other_axis = "y" if axis == "x" else "x"
    assert trace[other_axis][:2] == [0.0, 0.0]
    if arrowheads:
        assert trace[axis][4] == expected_tip
        assert trace[other_axis][4] == 0.0
    for original, array in zip(originals, inputs):
        np.testing.assert_array_equal(array, original)


def test_custom_grid_preserves_extended_precision(capture_send):
    """Handling integer overflow must not narrow an existing floating dtype."""
    eps = np.finfo(np.longdouble).eps
    origin = np.array([[1 + eps]], dtype=np.longdouble)
    sent = capture_send(
        lambda client: client.quiver(
            np.array([[-1]], dtype=np.longdouble),
            np.zeros((1, 1)),
            gridX=origin,
            gridY=np.zeros((1, 1)),
            opts={"arrowheads": False},
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"][1] == eps


@pytest.mark.parametrize("arrowheads", [False, True])
@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize(
    "grid_dtype,vector_dtype,grid_value,vector_value",
    [
        (np.uint64, np.int64, 2**63 + 1, -(2**63)),
        (np.int64, np.uint64, -(2**63), 2**63 + 1),
    ],
)
def test_mixed_signed_unsigned_endpoints_preserve_cancellation(
    capture_send, grid_dtype, vector_dtype, grid_value, vector_value, axis, arrowheads
):
    """Mixed uint64/int64 operands must be added exactly before float conversion."""
    zero_grid = np.zeros((1, 1), dtype=grid_dtype)
    zero_vector = np.zeros((1, 1), dtype=vector_dtype)
    origin = np.array([[grid_value]], dtype=grid_dtype)
    vector = np.array([[vector_value]], dtype=vector_dtype)
    x, y = (vector, zero_vector) if axis == "x" else (zero_vector, vector)
    grid_x, grid_y = (origin, zero_grid) if axis == "x" else (zero_grid, origin)

    sent = capture_send(
        lambda client: client.quiver(
            x,
            y,
            gridX=grid_x,
            gridY=grid_y,
            opts={"arrowheads": arrowheads},
        )
    )

    trace = sent["payload"]["data"][0]
    other_axis = "y" if axis == "x" else "x"
    assert trace[axis][:2] == [float(grid_value), 1.0]
    assert trace[other_axis][:2] == [0.0, 0.0]
    if arrowheads:
        assert trace[axis][4] == 1.0
        assert trace[other_axis][4] == 0.0
