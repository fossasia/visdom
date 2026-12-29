# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Regression tests for named line updates with mismatched opts.legend (#2351)."""

from unittest.mock import patch

import numpy as np
import pytest

from visdom.server.handlers.web_handlers import UpdateHandler

pytestmark = pytest.mark.unit


def _plot_pane(traces):
    return {
        "id": "loss",
        "type": "plot",
        "version": 1,
        "contentID": "cid-1",
        "content": {
            "data": [
                {"x": list(xs), "y": list(ys), "type": "scatter", "name": name}
                for name, xs, ys in traces
            ],
            "layout": {"showlegend": True},
        },
    }


@pytest.mark.parametrize("update", ["append", "replace"])
def test_named_update_uses_trace_name_and_omits_legend_from_update_opts(
    offline_client, update
):
    opts = {"title": "Loss", "legend": ["Training loss"]}
    with (
        patch.object(offline_client, "_send", return_value="loss") as send,
        patch.object(offline_client, "win_exists", return_value=True),
    ):
        offline_client.line(
            X=np.array([1.0]),
            Y=np.array([1.9]),
            win="loss",
            update=update,
            name="train",
            opts=opts,
        )

    payload = send.call_args.args[0]
    assert send.call_args.kwargs["endpoint"] == "update"
    assert payload["name"] == "train"
    assert payload["data"][0]["name"] == "train"
    assert "legend" not in payload["opts"]
    assert opts == {"title": "Loss", "legend": ["Training loss"]}


def test_named_append_creating_window_uses_name_and_preserves_showlegend(
    offline_client,
):
    opts = {"title": "Loss", "legend": ["Training loss"]}
    with (
        patch.object(offline_client, "_send", return_value="loss") as send,
        patch.object(offline_client, "win_exists", return_value=False),
    ):
        offline_client.use_preflight_checks = True
        offline_client.offline = False
        offline_client.line(
            X=np.array([0.0]),
            Y=np.array([2.0]),
            win="loss",
            update="append",
            name="train",
            opts=opts,
        )

    payload = send.call_args.args[0]
    assert send.call_args.kwargs["endpoint"] == "events"
    assert payload["data"][0]["name"] == "train"
    assert payload["layout"]["showlegend"] is True
    assert opts == {"title": "Loss", "legend": ["Training loss"]}


def test_named_append_without_preflight_sets_layout_create_showlegend(offline_client):
    opts = {"title": "Loss", "legend": ["Training loss"]}
    with patch.object(offline_client, "_send", return_value="loss") as send:
        offline_client.line(
            X=np.array([0.0]),
            Y=np.array([2.0]),
            win="loss",
            update="append",
            name="train",
            opts=opts,
        )

    payload = send.call_args.args[0]
    assert send.call_args.kwargs["endpoint"] == "update"
    assert payload["name"] == "train"
    assert payload["data"][0]["name"] == "train"
    assert "legend" not in payload["opts"]
    assert payload["layout_create"]["showlegend"] is True


def test_server_named_append_resolves_trace_before_legend_rename():
    pane = _plot_pane([("first", [0.0, 1.0], [1.0, 2.0])])
    args = {
        "name": "first",
        "append": True,
        "data": [{"x": [2.0], "y": [3.0], "type": "scatter", "name": "first"}],
        "opts": {"legend": ["renamed"]},
    }

    updated = UpdateHandler.update(pane, args, 100, 10, 10, 10)
    traces = [(t["name"], t["x"], t["y"]) for t in updated["content"]["data"]]
    assert traces == [("renamed", [0.0, 1.0, 2.0], [1.0, 2.0, 3.0])]


def test_server_named_delete_resolves_trace_before_legend_rename():
    pane = _plot_pane([("first", [0.0], [1.0]), ("second", [0.0], [2.0])])
    args = {
        "name": "first",
        "delete": True,
        "data": [],
        "opts": {"legend": ["renamed"]},
    }

    updated = UpdateHandler.update(pane, args, 100, 10, 10, 10)
    traces = [t["name"] for t in updated["content"]["data"]]
    assert traces == ["second"]
