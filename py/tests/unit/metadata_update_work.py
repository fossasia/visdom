# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Metadata-only plot updates should not traverse stored coordinates."""

import jsonpatch
import numpy as np
import pytest

from visdom.server.handlers import web_handlers
from visdom.server.handlers.web_handlers import UpdateHandler
from visdom.utils.server_utils import window
from visdom.utils.shared_utils import copy_json_data

pytestmark = pytest.mark.unit


def test_title_update_does_not_copy_or_diff_coordinates(capture_send, monkeypatch):
    sent = capture_send(
        lambda client: client.line(
            np.arange(4096.0), opts={"title": "old"}, win="metadata"
        )
    )
    pane = window(sent["payload"])
    old = copy_json_data(pane)
    request = capture_send(
        lambda client: client.update_window_opts("metadata", {"title": "new"})
    )["payload"]
    copied, diffed = [], []
    original_copy = web_handlers.copy_json_data
    original_patch = web_handlers.jsonpatch.make_patch

    def point_count(content):
        if not isinstance(content, dict):
            return 0
        return sum(len(trace.get("x", [])) for trace in content.get("data", []))

    def record_copy(value):
        copied.append(point_count(value))
        return original_copy(value)

    def record_patch(before, after, *args, **kwargs):
        diffed.append(point_count(before.get("content")))
        return original_patch(before, after, *args, **kwargs)

    monkeypatch.setattr(web_handlers, "copy_json_data", record_copy)
    monkeypatch.setattr(web_handlers.jsonpatch, "make_patch", record_patch)
    updated, patch = UpdateHandler.update_packet(pane, request, 100, 100, 100, 100)
    work = (sum(copied), sum(diffed))
    assert updated["title"] == "new"
    assert updated["content"]["layout"]["title"]["text"] == "new"
    assert updated["content"]["data"] == old["content"]["data"]
    assert updated["version"] == old["version"] + 1
    assert jsonpatch.apply_patch(old, patch) == updated
    assert work == (0, 0)


@pytest.mark.parametrize(
    "opts",
    [
        {"title": "new"},
        {"caption": "new caption"},
        {"width": 700, "height": 500},
        {"showlegend": False},
        {"layoutopts": {"plotly": {"xaxis": {"range": [1, 2]}}}},
        {"legend": ["renamed"]},
        {"max_points": 8},
        {"marginleft": 90},
    ],
)
@pytest.mark.parametrize("legacy", [False, True])
def test_metadata_patch_preserves_update_semantics(
    capture_send, monkeypatch, opts, legacy
):
    sent = capture_send(
        lambda client: client.line(
            np.arange(32.0), opts={"title": "old"}, win="metadata"
        )
    )
    pane = window(sent["payload"])
    if legacy:
        pane.pop("version", None)
    old = copy_json_data(pane)
    request = capture_send(lambda client: client.update_window_opts("metadata", opts))[
        "payload"
    ]
    expected = UpdateHandler.update(
        copy_json_data(old), copy_json_data(request), 100, 100, 100, 100
    )
    web_handlers.trim_plot_points(expected)
    if expected != old:
        UpdateHandler.bump_version(expected)
        expected["contentID"] = "metadata-revision"
    monkeypatch.setattr(web_handlers, "get_rand_id", lambda: "metadata-revision")
    updated, patch = UpdateHandler.update_packet(pane, request, 100, 100, 100, 100)
    assert updated == expected
    assert jsonpatch.apply_patch(old, patch) == expected


def test_unchanged_metadata_keeps_version_and_content_id(capture_send):
    sent = capture_send(
        lambda client: client.line(np.arange(32.0), opts={"title": "old"})
    )
    pane = window(sent["payload"])
    old = copy_json_data(pane)
    request = capture_send(
        lambda client: client.update_window_opts(pane["id"], {"title": "old"})
    )["payload"]
    updated, patch = UpdateHandler.update_packet(pane, request, 100, 100, 100, 100)
    assert updated == old
    assert patch == []


@pytest.mark.parametrize("guard", ["max_points", "old_content"])
def test_metadata_update_preserves_general_path_guards(capture_send, guard):
    sent = capture_send(
        lambda client: client.line(np.arange(32.0), opts={"title": "old"})
    )
    pane = window(sent["payload"])
    pane[guard] = 8 if guard == "max_points" else [{"data": [1, 2, 3]}]
    old = copy_json_data(pane)
    request = capture_send(
        lambda client: client.update_window_opts(pane["id"], {"title": "new"})
    )["payload"]
    updated, patch = UpdateHandler.update_packet(pane, request, 100, 100, 100, 100)
    assert updated["title"] == "new"
    assert jsonpatch.apply_patch(old, patch) == updated
    if guard == "max_points":
        assert updated["content"]["data"][0]["y"] == list(np.arange(24.0, 32.0))
    else:
        assert updated["old_content"] == old["old_content"]


def test_metadata_failure_rolls_back_layout_and_title(capture_send, monkeypatch):
    sent = capture_send(
        lambda client: client.line(np.arange(32.0), opts={"title": "old"})
    )
    pane = window(sent["payload"])
    old = copy_json_data(pane)
    request = capture_send(
        lambda client: client.update_window_opts(pane["id"], {"title": "new"})
    )["payload"]
    real_update = web_handlers.update_window

    def update_then_fail(pane, args):
        real_update(pane, args)
        raise RuntimeError("failure after metadata mutation")

    monkeypatch.setattr(web_handlers, "update_window", update_then_fail)
    with pytest.raises(RuntimeError, match="after metadata mutation"):
        UpdateHandler.update_packet(pane, request, 100, 100, 100, 100)
    assert pane == old
