# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Capped parallel-coordinate plots should not fully rank discarded rows."""

import numpy as np
import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("mode", ["random", "cutoff-ties", "missing-cutoff"])
def test_small_parallel_coordinate_cap_bounds_sort_work(
    capture_send, monkeypatch, mode
):
    count, cap = 4096, 7
    scores = np.random.default_rng(42).random(count)
    if mode == "cutoff-ties":
        scores[:] = 1.0
        scores[::1000] = 2.0
    elif mode == "missing-cutoff":
        scores[:] = np.nan
        scores[::1000] = 1.0
    rows = np.column_stack((np.arange(count), np.arange(count) + 1.0))
    original_argsort = np.argsort
    expected = original_argsort(-scores, kind="stable")[:cap]
    sorted_values = 0

    def record_sort(values, *args, **kwargs):
        nonlocal sorted_values
        sorted_values += np.size(values)
        return original_argsort(values, *args, **kwargs)

    monkeypatch.setattr(np, "argsort", record_sort)
    sent = capture_send(
        lambda client: client.parallel_coordinates(
            rows, Y=scores, opts={"max_experiments": cap}
        )
    )
    work = sorted_values
    trace = sent["payload"]["data"][0]
    assert trace["dimensions"][0]["values"] == rows[expected, 0].tolist()
    assert trace["dimensions"][1]["values"] == rows[expected, 1].tolist()
    np.testing.assert_equal(trace["line"]["color"], scores[expected])
    assert 0 < work <= cap


@pytest.mark.parametrize("count", [1023, 1024, 4096])
@pytest.mark.parametrize("cap", [1, 7, 257])
@pytest.mark.parametrize(
    "mode", ["random", "ties", "all-missing", "nonfinite", "ordered", "zeros"]
)
def test_parallel_coordinate_topk_matches_stable_ranking(
    capture_send, count, cap, mode
):
    rng = np.random.default_rng(42)
    scores = rng.random(count)
    if mode == "ties":
        scores = rng.integers(0, 4, count).astype(float)
    elif mode == "all-missing":
        scores[:] = np.nan
    elif mode == "nonfinite":
        scores = np.resize([np.nan, -np.inf, np.inf, -0.0, 0.0, 1.0], count)
    elif mode == "ordered":
        scores = np.arange(count, dtype=float)
    elif mode == "zeros":
        scores = np.resize([-0.0, 0.0], count)
    rows = np.column_stack((np.arange(count), np.arange(count) + 1.0))
    original_rows, original_scores = rows.copy(), scores.copy()
    expected = np.argsort(-scores, kind="stable")[:cap]
    sent = capture_send(
        lambda client: client.parallel_coordinates(
            rows, Y=scores, opts={"max_experiments": cap}
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["dimensions"][0]["values"] == rows[expected, 0].tolist()
    assert trace["dimensions"][1]["values"] == rows[expected, 1].tolist()
    np.testing.assert_equal(trace["line"]["color"], scores[expected])
    np.testing.assert_equal(rows, original_rows)
    np.testing.assert_equal(scores, original_scores)


@pytest.mark.parametrize("mask_rows", [False, True])
@pytest.mark.parametrize("mask_scores", [False, True])
def test_parallel_coordinate_topk_keeps_masked_rows_aligned(
    capture_send, mask_rows, mask_scores
):
    count, cap = 4096, 7
    rows = np.column_stack((np.arange(count), np.arange(count) + 1.0))
    scores = np.random.default_rng(42).random(count)
    keep = np.ones(count, dtype=bool)
    if mask_rows:
        mask = np.zeros(rows.shape, dtype=bool)
        mask[::5, 1] = True
        rows = np.ma.array(rows, mask=mask)
        keep[::5] = False
    if mask_scores:
        mask = np.zeros(count, dtype=bool)
        mask[::11] = True
        scores = np.ma.array(scores, mask=mask)
        scores.data[mask] = 999.0
    original_rows, original_scores = rows.copy(), scores.copy()
    values = scores.filled(np.nan) if mask_scores else scores
    eligible = np.flatnonzero(keep)
    expected = eligible[np.argsort(-values[eligible], kind="stable")[:cap]]
    sent = capture_send(
        lambda client: client.parallel_coordinates(
            rows, Y=scores, opts={"max_experiments": cap}
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["dimensions"][0]["values"] == np.asarray(rows)[expected, 0].tolist()
    np.testing.assert_equal(trace["line"]["color"], values[expected])
    np.testing.assert_equal(np.asarray(rows), np.asarray(original_rows))
    np.testing.assert_equal(np.ma.getmaskarray(rows), np.ma.getmaskarray(original_rows))
    np.testing.assert_equal(np.asarray(scores), np.asarray(original_scores))
    np.testing.assert_equal(
        np.ma.getmaskarray(scores), np.ma.getmaskarray(original_scores)
    )


@pytest.mark.parametrize("cap", [None, 4096, 4097])
def test_parallel_coordinate_topk_does_not_reorder_uncapped_rows(capture_send, cap):
    rows = np.column_stack((np.arange(4096), np.arange(4096) + 1.0))
    scores = np.random.default_rng(42).random(4096)
    opts = {} if cap is None else {"max_experiments": cap}
    sent = capture_send(
        lambda client: client.parallel_coordinates(rows, Y=scores, opts=opts)
    )
    trace = sent["payload"]["data"][0]
    assert trace["dimensions"][0]["values"] == rows[:, 0].tolist()
    np.testing.assert_equal(trace["line"]["color"], scores)
