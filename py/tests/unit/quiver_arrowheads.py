# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Quiver arrowheads scale with the displacement, including at zero."""

import numpy as np
import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("normalize", [False, 1.0])
def test_zero_vector_head_stays_at_grid_origin(capture_send, normalize):
    # Include a nonzero neighbour so normalization has a valid scale.
    sent = capture_send(
        lambda v: v.quiver(
            X=np.array([[0.0, 2.0]]),
            Y=np.array([[0.0, 0.0]]),
            gridX=np.array([[2.0, 3.0]]),
            gridY=np.array([[-3.0, 4.0]]),
            opts={"normalize": normalize},
        )
    )
    trace = sent["payload"]["data"][0]
    # Two shafts (start, end, gap) precede the first head.
    np.testing.assert_array_equal(trace["x"][6:9], [2.0] * 3)
    np.testing.assert_array_equal(trace["y"][6:9], [-3.0] * 3)


@pytest.mark.parametrize("dx,dy", [(1, 0), (0, 1), (1, 1)])
@pytest.mark.parametrize("size", [1.0, -1.0, 1e-9, -1e-9, -1e-5])
def test_arrowhead_scales_and_reverses_with_vector(capture_send, dx, dy, size):
    vector = np.array([dx, dy]) * size
    sent = capture_send(lambda v: v.quiver(X=vector[:1, None], Y=vector[1:, None]))
    trace = sent["payload"]["data"][0]
    left, tip, right = np.column_stack((trace["x"], trace["y"]))[3:6]

    # The base is 33% back from the tip, with half-width 33% of head length.
    perpendicular = np.array([-dy, dx]) * size
    np.testing.assert_array_equal(tip, vector)
    np.testing.assert_allclose((left + right) / 2, 0.67 * vector, atol=0)
    np.testing.assert_allclose((left - right) / 2, 0.1089 * perpendicular, atol=0)
