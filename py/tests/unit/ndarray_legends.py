# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Column legends given as NumPy arrays in bar, boxplot and violin."""

import json

import numpy as np
import pytest

from visdom.utils.shared_utils import NanSafeEncoder

pytestmark = pytest.mark.unit

PLOTS = ["bar", "boxplot", "violin"]


@pytest.mark.parametrize("method", PLOTS)
@pytest.mark.parametrize(
    "legend",
    [
        np.array(["first", "second", "third"]),
        np.array([10, 20, 30]),
    ],
)
def test_ndarray_legend_names_each_column(capture_send, method, legend):
    X = np.arange(12.0).reshape(4, 3)
    sent = capture_send(lambda v: getattr(v, method)(X, opts={"legend": legend}))

    traces = sent["payload"]["data"]
    assert [trace["name"] for trace in traces] == legend.tolist()
    assert sent["payload"]["opts"]["legend"] == legend.tolist()
    # The payload must survive the encoder used for the real request.
    json.dumps(sent["payload"], cls=NanSafeEncoder)


@pytest.mark.parametrize("method", PLOTS)
@pytest.mark.parametrize(
    "legend",
    [
        np.array([b"first", b"second"]),
        np.array([b"first", "second"], dtype=object),
    ],
)
def test_byte_string_legend_is_sent_as_text(capture_send, method, legend):
    sent = capture_send(
        lambda v: getattr(v, method)(np.ones((3, 2)), opts={"legend": legend})
    )

    traces = sent["payload"]["data"]
    assert [trace["name"] for trace in traces] == ["first", "second"]
    assert sent["payload"]["opts"]["legend"] == ["first", "second"]
    json.dumps(sent["payload"], cls=NanSafeEncoder)


@pytest.mark.parametrize("method", PLOTS)
def test_extended_precision_legend_is_sent_as_numbers(capture_send, method):
    legend = np.array([np.longdouble(1), np.longdouble(2.5)], dtype=object)
    sent = capture_send(
        lambda v: getattr(v, method)(np.ones((3, 2)), opts={"legend": legend})
    )

    assert sent["payload"]["opts"]["legend"] == [1.0, 2.5]
    assert [trace["name"] for trace in sent["payload"]["data"]] == [1.0, 2.5]
    json.dumps(sent["payload"], cls=NanSafeEncoder)


@pytest.mark.skipif(
    np.finfo(np.longdouble).max <= np.finfo(np.float64).max,
    reason="longdouble is a double on this platform",
)
@pytest.mark.parametrize("method", PLOTS)
def test_longdouble_beyond_double_range_is_kept_as_text(capture_send, method):
    big = np.longdouble(10) ** 400
    legend = np.array([big, np.longdouble(1)], dtype=object)
    sent = capture_send(
        lambda v: getattr(v, method)(np.ones((3, 2)), opts={"legend": legend})
    )

    assert sent["payload"]["opts"]["legend"] == [str(big), 1.0]
    json.dumps(sent["payload"], cls=NanSafeEncoder)


@pytest.mark.parametrize("method", PLOTS)
def test_ndarray_legend_does_not_mutate_caller_opts(capture_send, method):
    legend = np.array(["a", "b"])
    opts = {"legend": legend}
    capture_send(lambda v: getattr(v, method)(np.ones((3, 2)), opts=opts))
    assert opts["legend"] is legend


@pytest.mark.parametrize("method", PLOTS)
def test_ndarray_legend_length_is_still_validated(offline_client, method):
    with pytest.raises(AssertionError):
        getattr(offline_client, method)(
            np.ones((3, 2)), opts={"legend": np.array(["only-one"])}
        )


@pytest.mark.parametrize("method", PLOTS)
def test_list_legend_is_unchanged(capture_send, method):
    sent = capture_send(
        lambda v: getattr(v, method)(np.ones((3, 2)), opts={"legend": ["a", "b"]})
    )
    assert [trace["name"] for trace in sent["payload"]["data"]] == ["a", "b"]
