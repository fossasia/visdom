# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Narrow floating-point input keeps every requested bin.

The retry in `histogram()` only runs when numpy cannot bin the input in its
own dtype. Whether it can depends on the numpy version (1.26 bins these
float16/float32 arrays fine, 2.x raises "Too many bins for data range"), so
the expected counts are asked of numpy rather than hard-coded, and the retry
itself gets its own test that raises the error on purpose.
"""

import numpy as np
import pytest

pytestmark = pytest.mark.unit


def _expected_counts(x, numbins):
    """What `histogram()` should send: the original-dtype counts when numpy
    can produce them, the float64 retry's counts when it cannot."""
    lo, hi = float(np.fmin.reduce(x)), float(np.fmax.reduce(x))
    try:
        counts, _ = np.histogram(x, bins=numbins, range=(lo, hi))
    except ValueError:
        counts, _ = np.histogram(x.astype(np.float64), bins=numbins, range=(lo, hi))
    return counts.tolist()


@pytest.mark.parametrize(
    "dtype,values",
    [
        (np.float16, [0.5, 0.5, 0.50048828125, 0.50048828125]),
        (np.float32, [0.1, 0.1, 0.10000001, 0.10000001]),
    ],
)
def test_narrow_dtype_keeps_every_requested_bin(capture_send, dtype, values):
    x = np.array(values, dtype=dtype)
    sent = capture_send(lambda client: client.histogram(x, opts={"numbins": 4}))
    trace = sent["payload"]["data"][0]

    assert trace["y"] == _expected_counts(x, 4)
    assert len(trace["x"]) == 4
    np.testing.assert_array_equal(x, np.array(values, dtype=dtype))


def test_retry_bins_in_float64_when_the_original_call_raises(capture_send, monkeypatch):
    # The numpy-version-dependent branch, exercised on purpose: the first
    # attempt raises the error numpy 2.x raises for this input, the retry runs
    # in float64 and keeps all four bins.
    x = np.array([0.1, 0.1, 0.10000001, 0.10000001], dtype=np.float32)
    real_histogram = np.histogram
    dtypes = []

    def histogram(a, *args, **kwargs):
        dtypes.append(np.asarray(a).dtype)
        if len(dtypes) == 1:
            raise ValueError("Too many bins for data range")
        return real_histogram(a, *args, **kwargs)

    monkeypatch.setattr(np, "histogram", histogram)
    sent = capture_send(lambda client: client.histogram(x, opts={"numbins": 4}))

    assert dtypes == [np.dtype(np.float32), np.dtype(np.float64)]
    assert sent["payload"]["data"][0]["y"] == [2, 0, 0, 2]


def test_narrow_dtype_that_already_binned_keeps_its_counts(capture_send):
    # 0.333251953125 is a float16 value that lands on its own bin edge; the
    # fallback must not move it, so input that already worked keeps its counts.
    x = np.array([0, 0.333251953125, 1], dtype=np.float16)
    sent = capture_send(lambda client: client.histogram(x, opts={"numbins": 3}))
    assert sent["payload"]["data"][0]["y"] == [1, 1, 1]
