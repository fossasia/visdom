#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Quiver leaves out arrows whose vector or grid position is masked."""

import numpy as np
import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("normalize", [False, 2.0])
@pytest.mark.parametrize("masked", ["X", "Y", "gridX", "gridY"])
def test_masked_arrow_is_not_drawn(capture_send, masked, normalize):
    arrows = {
        "X": np.array([[1, 3]]),
        "Y": np.array([[0, 4]]),
        "gridX": np.array([[0, 0]]),
        "gridY": np.array([[0, 1]]),
    }
    arrows[masked] = np.ma.array(arrows[masked], mask=[[False, True]])
    original = arrows[masked].copy()

    sent = capture_send(lambda v: v.quiver(**arrows, opts={"normalize": normalize}))

    trace = sent["payload"]["data"][0]
    points = np.column_stack((trace["x"], trace["y"])).astype(float)
    finite = np.isfinite(points).all(axis=1)
    # Two shafts of three points come first, then two heads of four. Only the
    # first arrow has a line: its shaft, and the two sides of its head.
    assert np.flatnonzero(finite[:-1] & finite[1:]).tolist() == [0, 6, 7]
    # The hidden arrow is longer, but must not change the length of this one.
    assert points[1].tolist() == [normalize or 1, 0]
    np.testing.assert_array_equal(arrows[masked].data, original.data)
    np.testing.assert_array_equal(arrows[masked].mask, original.mask)
