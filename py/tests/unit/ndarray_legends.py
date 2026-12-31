# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Legends given as NumPy arrays across Visdom plot methods."""

from decimal import Decimal
import json
from unittest.mock import patch
import warnings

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


# ---- scatter, line, stem, learning_curve, and curve plots ----


@pytest.mark.parametrize(
    "legend, expected",
    [
        (np.array(["first", "second"]), ["first", "second"]),
        (np.array([10, 20]), ["10", "20"]),
        (np.array([b"first", b"second"]), ["first", "second"]),
        (np.array([[b"first"], [b"second"]]), ["first", "second"]),
    ],
)
def test_scatter_accepts_ndarray_legend(capture_send, legend, expected):
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    Y = np.array([1, 2])
    opts = {"legend": legend}
    sent = capture_send(lambda v: v.scatter(X, Y=Y, opts=opts))

    assert [trace["name"] for trace in sent["payload"]["data"]] == expected
    assert sent["payload"]["opts"]["legend"] == expected
    assert opts["legend"] is legend
    json.dumps(sent["payload"], cls=NanSafeEncoder)


def test_scatter_ndarray_legend_supports_sparse_integer_labels(capture_send):
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    Y = np.array([10, 20])
    legend = np.array(["ten", "twenty"])
    sent = capture_send(lambda v: v.scatter(X, Y=Y, opts={"legend": legend}))

    assert [trace["name"] for trace in sent["payload"]["data"]] == ["ten", "twenty"]
    assert sent["payload"]["opts"]["legend"] == ["ten", "twenty"]
    json.dumps(sent["payload"], cls=NanSafeEncoder)


def test_scatter_ndarray_legend_validates_length(offline_client):
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    Y = np.array([1, 2])
    with pytest.raises(
        AssertionError, match="largest label should not be greater than size"
    ):
        offline_client.scatter(X, Y=Y, opts={"legend": np.array(["only-one"])})
    with pytest.raises(
        AssertionError, match="largest label should not be greater than size"
    ):
        offline_client.scatter(X, Y=Y, opts={"legend": np.array([])})


def test_line_accepts_ndarray_legend_and_named_append(capture_send):
    legend = np.array(["train", "val"])
    opts = {"legend": legend}
    sent = capture_send(lambda v: v.line(Y=np.ones((3, 2)), opts=opts))

    assert [trace["name"] for trace in sent["payload"]["data"]] == ["train", "val"]
    assert sent["payload"]["opts"]["legend"] == ["train", "val"]
    assert opts["legend"] is legend
    json.dumps(sent["payload"], cls=NanSafeEncoder)

    upd = capture_send(
        lambda v: v.line(
            X=np.array([4.0]),
            Y=np.array([0.5]),
            win="loss",
            update="append",
            name="train",
            opts={"legend": legend},
        )
    )
    assert upd["payload"]["data"][0]["name"] == "train"
    assert "legend" not in upd["payload"]["opts"]
    json.dumps(upd["payload"], cls=NanSafeEncoder)


def test_stem_accepts_ndarray_legend(capture_send):
    legend = np.array([b"s1", b"s2"])
    opts = {"legend": legend}
    sent = capture_send(
        lambda v: v.stem(
            X=np.array([[1.0, 2.0], [3.0, 4.0]]),
            opts=opts,
        )
    )

    assert [trace["name"] for trace in sent["payload"]["data"]] == ["s1", "s2"]
    assert sent["payload"]["opts"]["legend"] == ["s1", "s2"]
    assert opts["legend"] is legend
    assert opts == {"legend": legend}
    json.dumps(sent["payload"], cls=NanSafeEncoder)


def test_learning_curve_accepts_ndarray_legend(capture_send, offline_client):
    legend = np.array([b"Train", b"Val"])
    opts = {"legend": legend}
    sent = capture_send(
        lambda v: v.learning_curve(
            {"train": [1.0, 0.5], "val": [1.2, 0.6]},
            opts=opts,
        )
    )

    assert [trace["name"] for trace in sent["payload"]["data"]] == ["Train", "Val"]
    assert sent["payload"]["opts"]["legend"] == ["Train", "Val"]
    assert opts["legend"] is legend
    json.dumps(sent["payload"], cls=NanSafeEncoder)

    with pytest.raises(
        AssertionError, match="legend should have at least as many entries"
    ):
        offline_client.learning_curve(
            {"train": [1.0, 0.5], "val": [1.2, 0.6]},
            opts={"legend": np.array(["only-one"])},
        )


def test_learning_curve_ndarray_legend_on_update(offline_client):
    matching = np.array(["train", "val"])
    with patch.object(offline_client, "_send", return_value="lc") as send:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            offline_client.learning_curve(
                {"train": [0.4], "val": [0.5]},
                step=[2],
                win="lc",
                update="append",
                opts={"legend": matching},
            )
    assert caught == []
    updates = [
        call.args[0]
        for call in send.call_args_list
        if call.kwargs.get("endpoint") == "update"
    ]
    assert [u["name"] for u in updates] == ["train", "val"]
    assert [u["data"][0]["name"] for u in updates] == ["train", "val"]

    mismatched = np.array(["Train", "Val"])
    with patch.object(offline_client, "_send", return_value="lc") as send:
        with pytest.warns(UserWarning, match="Positional legends"):
            offline_client.learning_curve(
                {"train": [0.4], "val": [0.5]},
                step=[2],
                win="lc",
                update="append",
                opts={"legend": mismatched},
            )
    updates = [
        call.args[0]
        for call in send.call_args_list
        if call.kwargs.get("endpoint") == "update"
    ]
    assert [u["name"] for u in updates] == ["train", "val"]
    assert [u["data"][0]["name"] for u in updates] == ["train", "val"]


@pytest.mark.parametrize(
    "method, call_kwargs",
    [
        (
            "roc_curve",
            {
                "y_true": np.array([0, 0, 1, 1]),
                "y_score": np.array([0.1, 0.4, 0.35, 0.8]),
            },
        ),
        (
            "pr_curve",
            {
                "y_true": np.array([0, 0, 1, 1]),
                "y_score": np.array([0.1, 0.4, 0.35, 0.8]),
            },
        ),
        (
            "calibration_curve",
            {
                "y_true": np.array([0, 0, 1, 1]),
                "y_prob": np.array([0.1, 0.4, 0.6, 0.9]),
            },
        ),
    ],
)
def test_curve_plots_accept_ndarray_legend(capture_send, method, call_kwargs):
    legend = np.array([b"Model", b"Reference"])
    opts = {"title": 5, "legend": legend}
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        sent = capture_send(lambda v: getattr(v, method)(opts=opts, **call_kwargs))

    assert caught == []
    assert [trace["name"] for trace in sent["payload"]["data"]] == [
        "Model",
        "Reference",
    ]
    assert sent["payload"]["opts"]["legend"] == ["Model", "Reference"]
    assert opts["legend"] is legend
    assert opts["title"] == 5
    json.dumps(sent["payload"], cls=NanSafeEncoder)


def test_pr_curve_precomputed_accepts_single_ndarray_legend(capture_send):
    legend = np.array(["PR-only"])
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        sent = capture_send(
            lambda v: v.pr_curve(
                precision=np.array([1.0, 0.5]),
                recall=np.array([0.5, 1.0]),
                opts={"legend": legend},
            )
        )

    assert caught == []
    assert [trace["name"] for trace in sent["payload"]["data"]] == ["PR-only"]
    assert sent["payload"]["opts"]["legend"] == ["PR-only"]
    json.dumps(sent["payload"], cls=NanSafeEncoder)


def test_curve_plot_short_ndarray_legend_still_falls_back(capture_send):
    with pytest.warns(UserWarning, match="legend should be a list/tuple"):
        sent = capture_send(
            lambda v: v.roc_curve(
                y_true=np.array([0, 0, 1, 1]),
                y_score=np.array([0.1, 0.4, 0.35, 0.8]),
                opts={"legend": np.array(["only-one"])},
            )
        )

    assert [trace["name"] for trace in sent["payload"]["data"]] == ["ROC", "Chance"]


def test_masked_ndarray_legend_in_scatter_and_curve(capture_send):
    legend = np.ma.array(["first", "second"], mask=[False, True])
    scatter_sent = capture_send(
        lambda v: v.scatter(
            np.array([[1.0, 2.0], [3.0, 4.0]]),
            Y=np.array([1, 2]),
            opts={"legend": legend},
        )
    )
    assert [trace.get("name") for trace in scatter_sent["payload"]["data"]] == [
        "first",
        None,
    ]
    assert scatter_sent["payload"]["opts"]["legend"] == ["first", None]
    json.dumps(scatter_sent["payload"], cls=NanSafeEncoder)

    roc_sent = capture_send(
        lambda v: v.roc_curve(
            y_true=np.array([0, 0, 1, 1]),
            y_score=np.array([0.1, 0.4, 0.35, 0.8]),
            opts={"legend": legend},
        )
    )
    assert [trace["name"] for trace in roc_sent["payload"]["data"]] == ["first", None]
    json.dumps(roc_sent["payload"], cls=NanSafeEncoder)


@pytest.mark.parametrize(
    "legend",
    [
        [10, "10"],
        np.array([10, "10"], dtype=object),
    ],
)
def test_scatter_rejects_colliding_mixed_type_legend(offline_client, legend):
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    Y = np.array([1, 2])
    with pytest.raises(ValueError, match="collide"):
        offline_client.scatter(X, Y=Y, opts={"legend": legend})


def test_scatter_matches_numeric_traceopts_key_with_ndarray_legend(capture_send):
    X = np.array([[1.0, 2.0], [3.0, 4.0]])
    Y = np.array([1, 2])
    opts = {
        "legend": np.array([10, 20]),
        "traceopts": {"plotly": {10: {"mode": "lines"}}},
    }
    sent = capture_send(lambda v: v.scatter(X, Y=Y, opts=opts))

    traces = sent["payload"]["data"]
    assert [trace["name"] for trace in traces] == ["10", "20"]
    assert traces[0]["mode"] == "lines"
    assert traces[1]["mode"] == "markers"
    json.dumps(sent["payload"], cls=NanSafeEncoder)


@pytest.mark.parametrize(
    "method, call_kwargs",
    [
        (
            "roc_curve",
            {
                "y_true": np.array([0, 0, 1, 1]),
                "y_score": np.array([0.1, 0.4, 0.35, 0.8]),
            },
        ),
        (
            "pr_curve",
            {
                "y_true": np.array([0, 0, 1, 1]),
                "y_score": np.array([0.1, 0.4, 0.35, 0.8]),
            },
        ),
        (
            "calibration_curve",
            {
                "y_true": np.array([0, 0, 1, 1]),
                "y_prob": np.array([0.1, 0.4, 0.6, 0.9]),
            },
        ),
    ],
)
def test_curve_plots_serialize_decimal_object_ndarray_legend(
    capture_send, method, call_kwargs
):
    legend = np.array([Decimal("0.1"), Decimal("0.2")], dtype=object)
    sent = capture_send(
        lambda v: getattr(v, method)(opts={"legend": legend}, **call_kwargs)
    )

    assert [trace["name"] for trace in sent["payload"]["data"]] == ["0.1", "0.2"]
    assert sent["payload"]["opts"]["legend"] == ["0.1", "0.2"]
    json.dumps(sent["payload"], cls=NanSafeEncoder)
