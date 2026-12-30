#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Masked bar observations must not expose their hidden backing values."""

import json

import numpy as np
import pytest

from visdom.utils.shared_utils import NanSafeEncoder

pytestmark = pytest.mark.unit


def test_masked_bar_heights_are_sent_as_null(capture_send):
    values = np.ma.array([1, 999, 3], mask=[False, True, False])
    original_data, original_mask = values.data.copy(), values.mask.copy()
    sent = capture_send(lambda client: client.bar(values))
    assert sent["payload"]["data"][0]["y"] == [1, None, 3]
    np.testing.assert_array_equal(values.data, original_data)
    np.testing.assert_array_equal(values.mask, original_mask)
    assert json.loads(json.dumps(sent["payload"], cls=NanSafeEncoder))["data"][0][
        "y"
    ] == [1, None, 3]


def test_masked_bar_positions_are_sent_as_null(capture_send):
    positions = np.ma.array([10, 999, 30], mask=[False, True, False])
    original_data, original_mask = positions.data.copy(), positions.mask.copy()
    sent = capture_send(lambda client: client.bar(np.array([1, 2, 3]), positions))
    trace = sent["payload"]["data"][0]
    assert trace["x"] == [10, None, 30]
    assert trace["y"] == [1, 2, 3]
    np.testing.assert_array_equal(positions.data, original_data)
    np.testing.assert_array_equal(positions.mask, original_mask)


@pytest.mark.parametrize("stacked", [False, True])
def test_masked_series_keep_row_labels_legends_and_gaps(capture_send, stacked):
    values = np.ma.array([[1, 900], [3, 4]], mask=[[False, True], [False, False]])
    original_data, original_mask = values.data.copy(), values.mask.copy()
    opts = {"legend": ["A", "B"], "rownames": ["first", "second"], "stacked": stacked}
    sent = capture_send(
        lambda client: client.bar(values, win="bars", env="masks", opts=opts)
    )
    payload = sent["payload"]
    assert payload["win"] == "bars"
    assert payload["eid"] == "masks"
    assert [trace["y"] for trace in payload["data"]] == [[1, 3], [None, 4]]
    assert [trace["name"] for trace in payload["data"]] == ["A", "B"]
    assert all(trace["x"] == ["first", "second"] for trace in payload["data"])
    assert payload["opts"]["stacked"] is stacked
    np.testing.assert_array_equal(values.data, original_data)
    np.testing.assert_array_equal(values.mask, original_mask)


@pytest.mark.parametrize("shape", [(), (1,), (1, 1), (1, 1, 1)])
def test_fully_masked_singleton_keeps_a_null_bar(capture_send, shape):
    values = np.ma.array(np.full(shape, 999), mask=True)
    sent = capture_send(lambda client: client.bar(values))
    assert sent["payload"]["data"][0]["y"] == [None]
    np.testing.assert_array_equal(values.data, np.full(shape, 999))
    assert np.all(np.ma.getmaskarray(values))


@pytest.mark.parametrize("shape", [(1, 2), (2, 1)])
def test_masked_single_group_preserves_column_series_layout(capture_send, shape):
    values = np.ma.array(
        np.array([1, 999]).reshape(shape), mask=np.array([False, True]).reshape(shape)
    )
    sent = capture_send(
        lambda client: client.bar(values, Y=np.array([10]), opts={"legend": ["A", "B"]})
    )
    assert [trace["y"] for trace in sent["payload"]["data"]] == [[1], [None]]
    assert [trace["x"] for trace in sent["payload"]["data"]] == [[10], [10]]
    assert [trace["name"] for trace in sent["payload"]["data"]] == ["A", "B"]


@pytest.mark.parametrize("hidden", [999.0, -999.0, np.inf, -np.inf, np.nan])
def test_masked_backing_values_do_not_enter_json(capture_send, hidden):
    values = np.ma.array([1.0, hidden, 3.0], mask=[False, True, False])
    sent = capture_send(lambda client: client.bar(values))
    wire = json.loads(json.dumps(sent["payload"], cls=NanSafeEncoder))
    assert wire["data"][0]["y"] == [1.0, None, 3.0]


def test_unmasked_masked_array_matches_plain_array(capture_send):
    values = np.array([[1, 2], [3, 4]])
    ordinary = capture_send(lambda client: client.bar(values))
    unmasked = capture_send(lambda client: client.bar(np.ma.array(values, mask=False)))
    assert ordinary["payload"] == unmasked["payload"]


def test_masked_positions_are_shared_by_all_series(capture_send):
    positions = np.ma.array([10, 999], mask=[False, True])
    sent = capture_send(
        lambda client: client.bar(
            np.array([[1, 2], [3, 4]]), positions, opts={"legend": ["A", "B"]}
        )
    )
    assert [trace["x"] for trace in sent["payload"]["data"]] == [[10, None], [10, None]]
    assert [trace["y"] for trace in sent["payload"]["data"]] == [[1, 3], [2, 4]]
