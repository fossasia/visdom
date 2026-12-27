# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Unit tests for ndarray row names, column names and text labels."""

import datetime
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


@pytest.mark.parametrize("names", [["a"], [["a", "b"], ["c", "d"]]])
def test_wrong_number_of_ndarray_names_is_still_rejected(offline_client, names):
    names = np.array(names)
    with pytest.raises(AssertionError, match="number of row names"):
        offline_client.bar(np.array([1, 2]), opts={"rownames": names})
    with pytest.raises(AssertionError, match="number of column names"):
        offline_client.heatmap(np.eye(2), opts={"columnnames": names})


DAYS = ["2024-01-01", "2024-01-02"]


@pytest.mark.parametrize(
    "labels, expected",
    [
        (np.array(DAYS, dtype="datetime64[D]"), DAYS),
        (
            np.array(DAYS, dtype="datetime64[s]"),
            [day + "T00:00:00" for day in DAYS],
        ),
        # tolist() would give these as integers
        (
            np.array(DAYS, dtype="datetime64[ns]"),
            [day + "T00:00:00.000000000" for day in DAYS],
        ),
        (
            np.array([datetime.date(2024, 1, 1), datetime.datetime(2024, 1, 2, 3)]),
            ["2024-01-01", "2024-01-02T03:00:00"],
        ),
    ],
    ids=["days", "seconds", "nanoseconds", "objects"],
)
def test_date_labels_are_sent_as_iso_text(capture_send, labels, expected):
    heatmap = capture_send(
        lambda v: v.heatmap(np.eye(2), opts={"rownames": labels, "columnnames": labels})
    )["payload"]
    bar = capture_send(lambda v: v.bar([1, 2], opts={"rownames": labels}))["payload"]
    scatter = capture_send(lambda v: v.scatter(np.eye(2), opts={"textlabels": labels}))[
        "payload"
    ]

    assert heatmap["data"][0]["x"] == heatmap["data"][0]["y"] == expected
    assert bar["data"][0]["x"] == expected
    assert scatter["data"][0]["text"] == expected
    json.dumps([heatmap, bar, scatter])


@pytest.mark.filterwarnings("ignore:the matrix subclass")
@pytest.mark.parametrize("array", [np.array, np.matrix])
def test_a_column_of_names_is_read_flat(capture_send, array):
    names = array([[b"a"], [b"b"]])
    payload = capture_send(
        lambda v: v.heatmap(np.eye(2), opts={"rownames": names, "columnnames": names})
    )["payload"]
    assert payload["data"][0]["x"] == payload["data"][0]["y"] == ["a", "b"]
    json.dumps(payload)


@pytest.mark.parametrize(
    "labels, expected",
    [
        (np.array([1, "b"], dtype=object), [1, "b"]),
        (np.array([2**63 + 1, 1], dtype=np.uint64), [2**63 + 1, 1]),
    ],
    ids=["mixed", "uint64"],
)
def test_scatter_textlabels_keep_their_values(capture_send, labels, expected):
    payload = capture_send(lambda v: v.scatter(np.eye(2), opts={"textlabels": labels}))[
        "payload"
    ]
    text = payload["data"][0]["text"]
    assert text == payload["opts"]["textlabels"] == expected
    assert [type(label) for label in text] == [type(label) for label in expected]


def test_masked_labels_are_sent_as_null(capture_send):
    labels = np.ma.array(["a", "b"], mask=[False, True])
    heatmap = capture_send(
        lambda v: v.heatmap(np.eye(2), opts={"rownames": labels, "columnnames": labels})
    )["payload"]
    bar = capture_send(
        lambda v: v.bar(np.eye(2), opts={"rownames": labels, "legend": labels})
    )["payload"]
    scatter = capture_send(lambda v: v.scatter(np.eye(2), opts={"textlabels": labels}))[
        "payload"
    ]

    assert heatmap["data"][0]["x"] == heatmap["data"][0]["y"] == ["a", None]
    assert bar["data"][0]["x"] == ["a", None]
    assert [trace["name"] for trace in bar["data"]] == ["a", None]
    assert scatter["data"][0]["text"] == ["a", None]
    json.dumps([heatmap, bar, scatter])


def test_structured_masked_legends_send_masked_fields_as_null(capture_send):
    legend = np.ma.array(
        [(1, "a"), (2, "b")],
        dtype=[("id", "i8"), ("label", "U8")],
        mask=[(False, True), (False, False)],
    )
    for plot in ("bar", "boxplot", "violin"):
        payload = capture_send(
            lambda v: getattr(v, plot)(np.eye(2), opts={"legend": legend})
        )["payload"]
        json.dumps(payload)
        names = [list(trace["name"]) for trace in payload["data"]]
        assert names == [[1, None], [2, "b"]], plot
