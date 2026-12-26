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

import visdom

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
        (">i8", 2**63 - 1, 1025),
        ("<i8", 2**63 - 1, 1025),
        (">u8", 2**64 - 1, 2049),
        ("<u8", 2**64 - 1, 2049),
        (np.int64, -(2**63), -1025),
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
        (">u8", np.int64, 2**63 + 5, -(2**63)),
        ("<u8", np.int64, 2**63 + 5, -(2**63)),
        (">i8", np.uint64, -(2**63), 2**63 + 5),
        ("<i8", np.uint64, -(2**63), 2**63 + 5),
        (">u8", ">i8", 2**63 + 5, -(2**63)),
        ("<u8", "<i8", 2**63 + 5, -(2**63)),
        (">i8", ">u8", -(2**63), 2**63 + 5),
        ("<i8", "<u8", -(2**63), 2**63 + 5),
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
    expected_tip = float(grid_value + vector_value)
    assert trace[axis][:2] == [float(grid_value), expected_tip]
    assert trace[other_axis][:2] == [0.0, 0.0]
    if arrowheads:
        assert trace[axis][4] == expected_tip
        assert trace[other_axis][4] == 0.0


@pytest.mark.parametrize("grid_dtype", [np.int32, np.int64])
def test_nonoverflowing_integer_tips_keep_native_sum(monkeypatch, grid_dtype):
    def unexpected_split(*args):
        pytest.fail("ordinary integer inputs must not use the splitting helper")

    monkeypatch.setattr(visdom, "_exact_64bit_sum_to_f64", unexpected_split)
    grid = np.arange(12, dtype=grid_dtype).reshape(3, 4)
    vectors = np.array([[1, 2, 3, 4]], dtype=np.uint8)
    result = visdom._quiver_tips(grid, vectors)
    assert result.dtype == np.result_type(grid, vectors)
    np.testing.assert_array_equal(result, grid + vectors)


@pytest.mark.parametrize("dtype", [np.int8, np.uint8, np.int16, np.uint32])
def test_small_integer_overflow_does_not_need_splitting(monkeypatch, dtype):
    def unexpected_split(*args):
        pytest.fail("sub-64-bit sums fit in int64")

    monkeypatch.setattr(visdom, "_exact_64bit_sum_to_f64", unexpected_split)
    maximum = np.iinfo(dtype).max
    grid = np.array([maximum, 2], dtype=dtype)
    vectors = np.array([1, 3], dtype=dtype)
    np.testing.assert_array_equal(
        visdom._quiver_tips(grid, vectors), [float(int(maximum) + 1), 5.0]
    )


@pytest.mark.parametrize("dtype", [">i8", "<i8", ">u8", "<u8"])
def test_dense_64bit_overflow_rounds_exact_sums(dtype):
    maximum = int(np.iinfo(dtype).max)
    grid = np.full((32, 64), maximum, dtype=dtype)
    steps = np.array([1025, 2049, 3073, 6145], dtype=dtype)
    vectors = np.broadcast_to(np.tile(steps, 16), grid.shape)
    original_grid = grid.copy()
    expected = np.broadcast_to(
        np.tile([float(maximum + int(step)) for step in steps], 16), grid.shape
    )
    with np.errstate(over="raise", invalid="raise"):
        actual = visdom._quiver_tips(grid, vectors)
    np.testing.assert_array_equal(actual, expected)
    np.testing.assert_array_equal(grid, original_grid)


@pytest.mark.parametrize(
    "grid_kind,vector_kind", [("i", "i"), ("u", "u"), ("i", "u"), ("u", "i")]
)
@pytest.mark.parametrize(
    "grid_order,vector_order", [("<", "<"), ("<", ">"), (">", "<"), (">", ">")]
)
def test_integer_tips_match_single_rounding_oracle(
    grid_kind, vector_kind, grid_order, vector_order
):
    """Compare boundary pairs and random bit patterns to exact Python sums."""
    rng = np.random.default_rng(2173)
    candidates = {
        0,
        1,
        2,
        3,
        1023,
        1024,
        1025,
        2047,
        2048,
        2049,
        3073,
        4095,
        4096,
        6145,
        2**32 - 1,
        2**32,
        2**32 + 1,
        2**53 - 1,
        2**53,
        2**53 + 1,
        2**53 + 3,
        2**62 - 1,
        2**62,
        2**62 + 1,
        2**63 - 1,
        2**63,
        2**63 + 1,
        2**63 + 5,
        2**64 - 1,
    }
    candidates |= {-value for value in candidates}

    def values(kind, order):
        dtype = np.dtype(order + kind + "8")
        limits = np.iinfo(dtype)
        boundary = sorted(
            value for value in candidates if limits.min <= value <= limits.max
        )
        random = rng.bit_generator.random_raw(2048)
        if kind == "i":
            random = random.view(np.int64)
        return np.array(boundary, dtype=dtype), random.astype(dtype)

    grid_boundary, grid_random = values(grid_kind, grid_order)
    vector_boundary, vector_random = values(vector_kind, vector_order)
    grid, vectors = np.meshgrid(grid_boundary, vector_boundary)
    grid = np.concatenate((grid.ravel(), grid_random))
    vectors = np.concatenate((vectors.ravel(), vector_random))
    # concatenate normalizes byte order; restore it for the arithmetic under test.
    grid = grid.astype(grid_order + grid_kind + "8")
    vectors = vectors.astype(vector_order + vector_kind + "8")
    originals = grid.copy(), vectors.copy()
    expected = np.array(
        [float(int(a) + int(b)) for a, b in zip(grid, vectors)], dtype=np.float64
    )
    with np.errstate(over="raise", invalid="raise"):
        actual = visdom._quiver_tips(grid, vectors)
        split_sum = visdom._exact_64bit_sum_to_f64(grid, vectors)
    np.testing.assert_array_equal(np.asarray(actual, dtype=np.float64), expected)
    np.testing.assert_array_equal(split_sum, expected)
    np.testing.assert_array_equal(grid, originals[0])
    np.testing.assert_array_equal(vectors, originals[1])


@pytest.mark.parametrize("dtype", [">i8", "<i8", ">u8", "<u8"])
def test_overflowing_tips_broadcast_scalar_and_strided_inputs(dtype):
    maximum = int(np.iinfo(dtype).max)
    grid = np.array(maximum, dtype=dtype)
    vectors = np.array([[1, 1025, 2049, 6145]], dtype=dtype)[:, ::-1]
    expected = [[float(maximum + int(step)) for step in vectors[0]]]
    np.testing.assert_array_equal(visdom._quiver_tips(grid, vectors), expected)
    assert visdom._quiver_tips(grid, np.array(2049, dtype=dtype)) == float(
        maximum + 2049
    )


@pytest.mark.parametrize("dtype", [np.int8, np.int64, ">u8", np.float64, np.longdouble])
@pytest.mark.parametrize("masked_operand", ["grid", "vectors", "both"])
@pytest.mark.parametrize("mask", [np.ma.nomask, [False, True], [True, True]])
def test_masked_tips_preserve_addition_semantics(dtype, masked_operand, mask):
    grid = np.array([10, 20], dtype=dtype)
    vectors = np.array([1, 2], dtype=dtype)
    if masked_operand in ("grid", "both"):
        grid = np.ma.array(grid, mask=mask)
    if masked_operand in ("vectors", "both"):
        vectors = np.ma.array(vectors, mask=mask)
    originals = [
        (np.ma.getdata(value).copy(), np.ma.getmaskarray(value).copy())
        for value in (grid, vectors)
    ]
    expected = grid + vectors

    actual = visdom._quiver_tips(grid, vectors)

    assert np.ma.isMaskedArray(actual)
    assert actual.dtype == expected.dtype
    np.testing.assert_array_equal(actual.data, expected.data)
    np.testing.assert_array_equal(
        np.ma.getmaskarray(actual), np.ma.getmaskarray(expected)
    )
    for value, (data, original_mask) in zip((grid, vectors), originals):
        np.testing.assert_array_equal(np.ma.getdata(value), data)
        np.testing.assert_array_equal(np.ma.getmaskarray(value), original_mask)


@pytest.mark.parametrize(
    "grid_dtype,vector_dtype,start,step",
    [
        (np.int8, np.int8, 120, 20),
        (np.uint8, np.uint8, 250, 10),
        (">i8", "<i8", 2**63 - 1, 1025),
        (">u8", "<u8", 2**64 - 1, 2049),
        (np.int64, np.int64, -(2**63), -1025),
        (">u8", "<i8", 2**63 + 5, -(2**63)),
        (">i8", "<u8", -(2**63), 2**63 + 5),
    ],
)
@pytest.mark.parametrize("masked_operand", ["grid", "vectors", "both"])
def test_masked_tips_keep_exact_unmasked_sums_and_broadcast_masks(
    grid_dtype, vector_dtype, start, step, masked_operand
):
    grid = np.full((2, 1), start, dtype=grid_dtype)
    vectors = np.full((1, 3), step, dtype=vector_dtype)
    if masked_operand in ("grid", "both"):
        grid = np.ma.array(grid, mask=[[False], [True]])
    if masked_operand in ("vectors", "both"):
        vectors = np.ma.array(vectors, mask=[[False, True, False]])
    native = grid + vectors
    mask = np.ma.getmaskarray(native)

    with np.errstate(over="raise", invalid="raise"):
        actual = visdom._quiver_tips(grid, vectors)

    assert np.ma.isMaskedArray(actual)
    assert actual.shape == (2, 3)
    np.testing.assert_array_equal(np.ma.getmaskarray(actual), mask)
    np.testing.assert_array_equal(actual.data[~mask], float(start + step))
    # Quiver's column_stack drops masks. Keep native masked-addition backing
    # values too, so a masked endpoint still collapses to its grid coordinate.
    np.testing.assert_array_equal(
        actual.data[mask], native.data[mask].astype(actual.dtype)
    )


@pytest.mark.parametrize("dtype", [np.int64, np.float64])
@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize("arrowheads", [False, True])
@pytest.mark.parametrize("masked_operand", ["grid", "vectors", "both"])
def test_masked_quiver_payload_matches_native_addition(
    capture_send, monkeypatch, dtype, axis, arrowheads, masked_operand
):
    grid = np.array([[10, 20]], dtype=dtype)
    vectors = np.array([[1, 2]], dtype=dtype)
    if masked_operand in ("grid", "both"):
        grid = np.ma.array(grid, mask=[[False, True]])
    if masked_operand in ("vectors", "both"):
        vectors = np.ma.array(vectors, mask=[[False, True]])
    zero = np.zeros((1, 2), dtype=dtype)

    def draw(client):
        x, y = (vectors, zero) if axis == "x" else (zero, vectors)
        grid_x, grid_y = (grid, zero) if axis == "x" else (zero, grid)
        return client.quiver(
            x, y, gridX=grid_x, gridY=grid_y, opts={"arrowheads": arrowheads}
        )

    actual = capture_send(draw)["payload"]["data"][0]
    monkeypatch.setattr(visdom, "_quiver_tips", lambda grid, vectors: grid + vectors)
    expected = capture_send(draw)["payload"]["data"][0]
    for coordinate in ("x", "y"):
        np.testing.assert_equal(actual[coordinate], expected[coordinate])
    # The masked shaft must not grow from the grid to the hidden displacement.
    assert actual[axis][3] == actual[axis][4] == 20
    assert actual[axis][1] == 11


@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize("arrowheads", [False, True])
def test_masked_quiver_preserves_visible_mixed_integer_cancellation(
    capture_send, axis, arrowheads
):
    grid = np.array([[2**63 + 5, 100]], dtype=">u8")
    vectors = np.ma.array(
        np.array([[-(2**63), 20]], dtype="<i8"), mask=[[False, True]]
    )
    zero = np.zeros((1, 2), dtype=np.int64)
    x, y = (vectors, zero) if axis == "x" else (zero, vectors)
    grid_x, grid_y = (grid, zero) if axis == "x" else (zero, grid)
    sent = capture_send(
        lambda client: client.quiver(
            x, y, gridX=grid_x, gridY=grid_y, opts={"arrowheads": arrowheads}
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace[axis][1] == 5.0
    assert trace[axis][3] == trace[axis][4] == 100


@pytest.mark.parametrize("masked_operand", ["grid", "vectors", "both"])
def test_masked_scalar_tips_keep_mask_and_backing_value(masked_operand):
    grid, vectors = np.array(10), np.array(2)
    if masked_operand in ("grid", "both"):
        grid = np.ma.array(grid, mask=True)
    if masked_operand in ("vectors", "both"):
        vectors = np.ma.array(vectors, mask=True)
    expected = grid + vectors
    actual = visdom._quiver_tips(grid, vectors)
    assert np.ma.isMaskedArray(actual)
    assert actual.shape == ()
    assert actual.mask
    np.testing.assert_array_equal(actual.data, np.ma.getdata(expected))
