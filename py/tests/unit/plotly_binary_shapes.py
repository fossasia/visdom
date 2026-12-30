# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Restore the multidimensional binary shape format emitted by Plotly 6."""

import base64
import copy

import numpy as np
import plotly.graph_objects as go
import pytest

from visdom import _decode_binary_arrays

pytestmark = pytest.mark.unit


def encoded(array, shape):
    return {
        "dtype": array.dtype.str,
        "bdata": base64.b64encode(array.tobytes()).decode("ascii"),
        "shape": shape,
    }


@pytest.mark.parametrize("shape", [(2, 3), (1, 3), (2, 1), (2, 2, 2), (0, 3)])
def test_decode_comma_separated_shape(shape):
    array = np.arange(np.prod(shape), dtype=np.float64).reshape(shape)
    payload = encoded(array, ", ".join(map(str, shape)))
    original = copy.deepcopy(payload)
    assert _decode_binary_arrays(payload) == array.tolist()
    assert payload == original


@pytest.mark.parametrize(
    "shape", ["2,x", "", "2,4", "-1,-1", "999999999999999999999,1"]
)
def test_invalid_string_shape_keeps_original_encoding(shape):
    payload = encoded(np.arange(6, dtype=np.float64), shape)
    assert _decode_binary_arrays(payload) is payload


@pytest.mark.parametrize("dtype", [np.float32, np.float64, np.int32, np.uint8])
def test_plotly_figure_heatmap_uses_nested_lists(capture_send, dtype):
    array = np.arange(6, dtype=dtype).reshape(2, 3)
    figure = go.Figure(go.Heatmap(z=array))
    sent = capture_send(lambda client: client.plotlyplot(figure))
    assert sent["payload"]["data"][0]["z"] == array.tolist()
    np.testing.assert_array_equal(figure.data[0].z, array)


@pytest.mark.parametrize("location", ["trace", "layout", "customdata"])
def test_plotlyplot_preserves_metadata_with_binary_array_keys(capture_send, location):
    values = np.array([1, 2], dtype=np.uint8)
    metadata = {
        "dtype": "uint8",
        "bdata": base64.b64encode(values.tobytes()).decode("ascii"),
        "model": "baseline",
    }
    original = copy.deepcopy(metadata)
    figure = go.Figure(go.Scatter(y=values))
    if location == "trace":
        figure.update_traces(meta=metadata, hovertemplate="%{meta.model}")
    elif location == "layout":
        figure.update_layout(meta=metadata)
    else:
        figure.update_traces(customdata=[metadata, metadata])

    sent = capture_send(lambda client: client.plotlyplot(figure))["payload"]

    if location == "trace":
        actual = sent["data"][0]["meta"]
    elif location == "layout":
        actual = sent["layout"]["meta"]
    else:
        actual = sent["data"][0]["customdata"][0]
    assert actual == original
    assert metadata == original
    assert sent["data"][0]["y"] == values.tolist()


def test_decode_preserves_parent_fields_and_decodes_nested_arrays():
    values = np.array([1, 2], dtype=np.uint8)
    payload = {
        **encoded(values, "2"),
        "model": "baseline",
        "nested": encoded(values, "2"),
    }
    original = copy.deepcopy(payload)

    result = _decode_binary_arrays(payload)

    assert result == {**original, "nested": values.tolist()}
    assert payload == original


def test_plotlyplot_still_decodes_array_valued_metadata(capture_send):
    values = np.array([1, 2], dtype=np.uint8)
    figure = go.Figure(go.Scatter(y=values, meta=values))

    sent = capture_send(lambda client: client.plotlyplot(figure))["payload"]

    assert sent["data"][0]["meta"] == values.tolist()
    np.testing.assert_array_equal(figure.data[0].meta, values)
