# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Narrow floating-point input keeps every requested bin."""

import numpy as np
import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "dtype,values",
    [
        (np.float16, [0.5, 0.5, 0.50048828125, 0.50048828125]),
        (np.float32, [0.1, 0.1, 0.10000001, 0.10000001]),
    ],
)
def test_narrow_dtype_is_binned_in_float64(capture_send, dtype, values):
    x = np.array(values, dtype=dtype)
    sent = capture_send(lambda client: client.histogram(x, opts={"numbins": 4}))
    trace = sent["payload"]["data"][0]

    assert trace["y"] == [2, 0, 0, 2]
    assert len(trace["x"]) == 4
    np.testing.assert_array_equal(x, np.array(values, dtype=dtype))


def test_narrow_dtype_that_already_binned_keeps_its_counts(capture_send):
    # 0.333251953125 is a float16 value that lands on its own bin edge; the
    # fallback must not move it, so input that already worked keeps its counts.
    x = np.array([0, 0.333251953125, 1], dtype=np.float16)
    sent = capture_send(lambda client: client.histogram(x, opts={"numbins": 3}))
    assert sent["payload"]["data"][0]["y"] == [1, 1, 1]
