#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for ndarray row names, column names and text labels."""

import json

import numpy as np
import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("dtype", [None, object, "S1"])
def test_heatmap_accepts_ndarray_names(capture_send, dtype):
    opts = {
        "rownames": np.array(["a", "b"], dtype=dtype),
        "columnnames": np.array(["c", "d", "e"], dtype=dtype),
    }
    payload = capture_send(lambda v: v.heatmap(np.ones((2, 3)), opts=opts))["payload"]
    assert payload["data"][0]["y"] == ["a", "b"]
    assert payload["data"][0]["x"] == ["c", "d", "e"]
    json.dumps(payload)
    assert isinstance(opts["rownames"], np.ndarray)


@pytest.mark.parametrize("names", [["a", "b"], [2023, 2024]])
def test_bar_accepts_ndarray_rownames(capture_send, names):
    payload = capture_send(
        lambda v: v.bar(np.array([1, 2]), opts={"rownames": np.array(names)})
    )["payload"]
    assert payload["data"][0]["x"] == names
    json.dumps(payload)


@pytest.mark.parametrize("values", [np.ones((2, 2)), np.ones((2, 3))])
def test_scatter_accepts_ndarray_textlabels(capture_send, values):
    labels = np.array(["a", "b"])
    payload = capture_send(lambda v: v.scatter(values, opts={"textlabels": labels}))[
        "payload"
    ]
    assert payload["data"][0]["text"] == ["a", "b"]
    assert payload["opts"]["textlabels"] == ["a", "b"]
    json.dumps(payload)


def test_wrong_number_of_ndarray_names_is_still_rejected(offline_client):
    with pytest.raises(AssertionError, match="number of row names"):
        offline_client.bar(np.array([1, 2]), opts={"rownames": np.array(["a"])})
    with pytest.raises(AssertionError, match="number of column names"):
        offline_client.heatmap(np.eye(2), opts={"columnnames": np.array(["a"])})
