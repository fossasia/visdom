# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Rescaling finite activations must preserve non-finite overlay semantics."""

import base64
from contextlib import nullcontext
from io import BytesIO
import sys
from unittest.mock import patch

import numpy as np
import pytest
from PIL import Image

pytestmark = pytest.mark.unit

EPS = np.finfo(np.float32).eps


def _softmax_sums():
    # Uniform and peaked logits accumulate different float64 rounding errors.
    logits = np.zeros((100, 2), dtype=np.float64)
    logits[1:, 1] = -50.0
    weights = np.exp(logits)
    return (weights / weights.sum(axis=0)).sum(axis=0)


def _extreme_overlay(dtype):
    limit = np.finfo(dtype).max
    return np.array([-limit, 0, limit, np.nan, np.inf, -np.inf], dtype=dtype)


@pytest.mark.parametrize(
    "raw,normalized",
    [
        ([-5.0, -1.0, np.nan, np.inf, -np.inf], [0.0, 1.0, 0.0, 1.0, 0.0]),
        ([2.0, 6.0, np.nan, np.inf, -np.inf], [0.0, 1.0, 0.0, 1.0, 0.0]),
        ([-2.0, -2.0, np.nan, np.inf, -np.inf], [0.0, 0.0, 0.0, 1.0, 0.0]),
        ([2.0, 2.0, np.nan, np.inf, -np.inf], [0.0, 0.0, 0.0, 1.0, 0.0]),
        ([0.2, 0.8, np.nan, np.inf, -np.inf], [0.2, 0.8, 0.0, 1.0, 0.0]),
        ([np.nan, np.inf, -np.inf], [0.0, 1.0, 0.0]),
        (np.array([1.0, 1.0 + 2**-52, 1.0 + 2**-51]), [1.0, 1.0, 1.0]),
        ([-EPS, 0.0, EPS, np.inf], [0.0, 0.5, 1.0, 1.0]),
        (np.array([-1e-8, 0.0, 1e-8]), [0.0, 0.5, 1.0]),
        (_softmax_sums(), [1.0, 1.0]),
        (np.array([1.0, 1.0 + 2e-12]), [0.0, 1.0]),
        (np.array([1.0, 1.0 + 1e-8]), [0.0, 1.0]),
        ([0.5, 1.0 + EPS], [0.0, 1.0]),
        ([1.0, 1.0 + EPS], [1.0, 1.0]),
        ([1.0 + EPS, 1.0 + EPS, np.inf], [0.0, 0.0, 1.0]),
        ([1.0, 1.0], [1.0, 1.0]),
        ([1.0, 1.0 + 2 * EPS], [0.0, 1.0]),
        (np.array([1e8, 1e8 + 1, 1e8 + 2]), [0.0, 0.5, 1.0]),
        (_extreme_overlay(np.float32), [0.0, 0.5, 1.0, 0.0, 1.0, 0.0]),
        (_extreme_overlay(np.float64), [0.0, 0.5, 1.0, 0.0, 1.0, 0.0]),
    ],
)
@pytest.mark.parametrize("strided", [False, True])
@pytest.mark.parametrize("matplotlib", [False, True])
def test_overlay_rescaling_preserves_missing_and_infinite_values(
    capture_send, raw, normalized, strided, matplotlib
):
    image = np.full((1, len(raw)), 100, dtype=np.uint8)
    heatmap = np.asarray(raw, dtype=getattr(raw, "dtype", np.float32))[None, :]
    if strided:
        heatmap = np.repeat(heatmap, 2, axis=1)[:, ::2]
    original = heatmap.copy()

    def render(values):
        sent = capture_send(lambda client: client.image_heatmap(image, values))
        source = sent["payload"]["data"][0]["content"]["src"]
        encoded = source.split(",", 1)[1]
        with Image.open(BytesIO(base64.b64decode(encoded))) as png:
            return np.asarray(png).copy()

    if matplotlib:
        cm = pytest.importorskip("matplotlib.cm")
    with nullcontext() if matplotlib else patch.dict(sys.modules, {"matplotlib": None}):
        with np.errstate(over="raise", invalid="raise"):
            actual = render(heatmap)
        expected = render(np.array([normalized], dtype=np.float32))
    # Every reference includes a full-strength sample. At the default alpha
    # its pixel is halfway between the gray base and the colormap endpoint.
    endpoint = cm.jet(1.0)[:3] if matplotlib else (1.0, 0.0, 0.0)
    pixel = [(100 + int(channel * 255)) // 2 for channel in endpoint]
    np.testing.assert_array_equal(expected[0, normalized.index(1.0)], pixel)
    np.testing.assert_array_equal(actual, expected)
    np.testing.assert_array_equal(heatmap, original)
    np.testing.assert_array_equal(image, 100)
