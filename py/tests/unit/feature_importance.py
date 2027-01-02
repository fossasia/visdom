# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Unit tests for vis.feature_importance()."""

import numpy as np
import pytest

from visdom import Visdom

pytestmark = pytest.mark.unit


@pytest.fixture
def capture_send(tmp_path):
    captured = {}
    client = Visdom(
        offline=True,
        use_incoming_socket=False,
        log_to_filename=str(tmp_path / "log.json"),
    )

    def _fake_send(msg, endpoint="events", create=True):
        captured["endpoint"] = endpoint
        captured["payload"] = msg
        return msg.get("win") or "win_fi"

    client._send = _fake_send

    def _run(fn):
        captured.clear()
        fn(client)
        return captured

    return _run


def test_feature_importance_sorts_by_abs_and_puts_top_at_top_of_hbar(capture_send):
    sent = capture_send(
        lambda v: v.feature_importance(["a", "b", "c"], [0.2, -0.9, 0.5])
    )
    assert sent["endpoint"] == "events"
    trace = sent["payload"]["data"][0]
    assert trace["type"] == "bar"
    assert trace["orientation"] == "h"
    # Reversed order so largest |score| ('b') renders at the top in Plotly.
    assert trace["y"] == ["a", "c", "b"]
    assert trace["x"] == [0.2, 0.5, -0.9]
    assert trace["marker"]["color"] == ["#1f77b4", "#1f77b4", "#d62728"]
    assert sent["payload"]["layout"]["title"]["text"] == "Feature Importance"
    assert sent["payload"]["layout"]["yaxis"]["automargin"] is True
    assert sent["payload"]["layout"]["yaxis"]["type"] == "category"


def test_feature_importance_preserves_caller_layoutopts_and_accepts_longdouble(
    capture_send,
):
    sent = capture_send(
        lambda v: v.feature_importance(
            ["2024-01-01", "2024-01-02"],
            np.array([2.0, 1.0], dtype=np.longdouble),
            errors=np.array([0.2, 0.1], dtype=np.longdouble),
            opts={
                "layoutopts": {
                    "plotly": {
                        "xaxis": {"title": {"text": "Custom X"}},
                        "yaxis": {
                            "title": {"text": "Custom Y"},
                            "automargin": False,
                            "type": "linear",
                        },
                    }
                }
            },
        )
    )
    layout = sent["payload"]["layout"]
    assert layout["xaxis"]["title"] == {"text": "Custom X"}
    assert layout["yaxis"]["title"] == {"text": "Custom Y"}
    assert layout["yaxis"]["automargin"] is False
    assert layout["yaxis"]["type"] == "linear"


def test_feature_importance_sort_by_value_and_none(capture_send):
    by_val = capture_send(
        lambda v: v.feature_importance(
            ["a", "b", "c"], [0.2, -0.9, 0.5], sort_by="value"
        )
    )
    assert by_val["payload"]["data"][0]["y"] == ["b", "a", "c"]
    assert by_val["payload"]["data"][0]["x"] == [-0.9, 0.2, 0.5]

    keep = capture_send(
        lambda v: v.feature_importance(["a", "b", "c"], [0.2, 0.9, 0.5], sort_by="none")
    )
    assert keep["payload"]["data"][0]["y"] == ["c", "b", "a"]
    assert keep["payload"]["data"][0]["x"] == [0.5, 0.9, 0.2]
    assert keep["payload"]["data"][0]["marker"]["color"] == "#1f77b4"


def test_feature_importance_top_k_errors_and_no_opts_mutation(capture_send):
    caller_opts = {"title": "Top 2", "color": "#2ca02c"}
    sent = capture_send(
        lambda v: v.feature_importance(
            np.array(["f1", "f2", "f3"]),
            np.array([0.1, 0.8, 0.4], dtype=np.float32),
            errors=np.array([0.01, 0.05, 0.02], dtype=np.float32),
            top_k=np.int64(2),
            opts=caller_opts,
        )
    )
    assert caller_opts == {"title": "Top 2", "color": "#2ca02c"}
    trace = sent["payload"]["data"][0]
    assert trace["y"] == ["f3", "f2"]
    assert trace["x"] == pytest.approx([0.4, 0.8])
    assert trace["error_x"]["visible"] is True
    assert trace["error_x"]["array"] == pytest.approx([0.02, 0.05])
    assert trace["marker"]["color"] == "#2ca02c"


def test_feature_importance_custom_signed_colors(capture_send):
    sent = capture_send(
        lambda v: v.feature_importance(
            ["pos", "neg"],
            [1.0, -2.0],
            opts={"positive_color": "#00aa00", "negative_color": "#aa0000"},
        )
    )
    # Sorted by |score| descending then reversed for h-bar: ["pos", "neg"].
    assert sent["payload"]["data"][0]["marker"]["color"] == ["#00aa00", "#aa0000"]


def test_feature_importance_validation_errors(tmp_path):
    client = Visdom(
        offline=True,
        use_incoming_socket=False,
        log_to_filename=str(tmp_path / "log.json"),
    )

    with pytest.raises(TypeError, match="names"):
        client.feature_importance("abc", [1.0, 2.0, 3.0])

    with pytest.raises(ValueError, match="non-empty"):
        client.feature_importance([], [])

    with pytest.raises(ValueError, match="same length"):
        client.feature_importance(["a", "b"], [1.0])

    for bad_score in (True, "bad", float("nan"), float("inf")):
        with pytest.raises(ValueError):
            client.feature_importance(["a"], [bad_score])

    with pytest.raises(ValueError, match="numeric"):
        client.feature_importance(["a", "b"], [True, 2.0])

    masked_scores = np.ma.masked_array([1.0, 999.0], mask=[False, True])
    with pytest.raises(ValueError, match="masked"):
        client.feature_importance(["a", "b"], masked_scores)

    with pytest.raises(ValueError, match="masked"):
        client.feature_importance(["a", "b"], [1.0, np.ma.masked])

    for bad_err in (-0.1, float("nan"), True, "bad"):
        with pytest.raises(ValueError):
            client.feature_importance(["a"], [1.0], errors=[bad_err])

    with pytest.raises(ValueError, match="numeric"):
        client.feature_importance(["a", "b"], [1.0, 2.0], errors=[False, 0.1])

    masked_errors = np.ma.masked_array([0.1, 999.0], mask=[False, True])
    with pytest.raises(ValueError, match="masked"):
        client.feature_importance(["a", "b"], [1.0, 2.0], errors=masked_errors)

    with pytest.raises(ValueError, match="unique"):
        client.feature_importance(["age", "age"], [2.0, 1.0])

    with pytest.raises(ValueError, match="unique"):
        client.feature_importance([1, "1"], [2.0, 1.0])

    with pytest.raises(ValueError, match="sort_by"):
        client.feature_importance(["a"], [1.0], sort_by="invalid")

    for bad_k in (0, -1, True, 1.5):
        with pytest.raises(ValueError, match="top_k"):
            client.feature_importance(["a", "b"], [1.0, 2.0], top_k=bad_k)


def test_feature_importance_preserves_int_precision_when_ranking(capture_send):
    sent = capture_send(
        lambda v: v.feature_importance(
            ["a", "b"], (9007199254740992, 9007199254740993), top_k=1
        )
    )
    assert sent["payload"]["data"][0]["y"] == ["b"]
    assert isinstance(sent["payload"]["data"][0]["x"][0], float)


def test_async_visdom_exposes_feature_importance():
    from visdom.async_client import _PROXIED

    assert "feature_importance" in _PROXIED
