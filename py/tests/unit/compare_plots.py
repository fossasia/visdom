#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for compare-plot source parsing and figure merging."""

import pytest

from visdom.utils.server_utils import (
    CompareLimitError,
    MAX_COMPARE_SOURCES,
    build_compare_plot_content,
    parse_compare_sources,
    refresh_compare_panes_in_env,
)

pytestmark = pytest.mark.unit


def _plot_pane(win, title, traces):
    return {
        "id": win,
        "i": 0,
        "type": "plot",
        "title": title,
        "content": {"data": traces, "layout": {"title": {"text": title}}},
    }


def test_parse_compare_sources_deduplicates_and_excludes_self():
    sources = [
        {"win": "w1", "traceIdx": 0, "traceName": "loss"},
        {"win": "w1", "traceIdx": 0, "traceName": "loss"},
        {"win": "self_win", "traceIdx": 1},
        {"win": "w2", "traceIdx": 2, "traceName": "  acc  "},
    ]

    assert parse_compare_sources(sources, exclude_win="self_win") == [
        {"win": "w1", "traceIdx": 0, "traceName": "loss"},
        {"win": "w2", "traceIdx": 2, "traceName": "acc"},
    ]
    assert (
        parse_compare_sources(
            [{"win": "w1", "traceIdx": 0}, {"win": "self_win", "traceIdx": 0}],
            exclude_win="self_win",
        )
        is None
    )


@pytest.mark.parametrize(
    "raw",
    [
        None,
        [],
        [{"win": "w1", "traceIdx": 0}],
        [{"win": "w1", "traceIdx": 0}, {"win": "w1", "traceIdx": 0}],
        "w1",
        {"win": "w1", "traceIdx": 0},
        [{}],
        [{"win": "w1"}, {"win": "w2", "traceIdx": 0}],
        [{"win": "", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
        [{"win": "   ", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
        [{"win": 123, "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
        [{"win": "w1", "traceIdx": -1}, {"win": "w2", "traceIdx": 0}],
        [{"win": "w1", "traceIdx": True}, {"win": "w2", "traceIdx": 0}],
        [{"win": "w1", "traceIdx": 1.0}, {"win": "w2", "traceIdx": 0}],
        [{"win": "w1", "traceIdx": "0"}, {"win": "w2", "traceIdx": 0}],
        [{"win": "w1", "traceIdx": 0, "traceName": 123}, {"win": "w2", "traceIdx": 0}],
        ["bad", "bad2"],
    ],
)
def test_parse_compare_sources_rejects_invalid_inputs(raw):
    assert parse_compare_sources(raw) is None


def test_parse_compare_sources_enforces_max_source_limit():
    too_many = [{"win": f"w{i}", "traceIdx": 0} for i in range(MAX_COMPARE_SOURCES + 1)]
    with pytest.raises(CompareLimitError):
        parse_compare_sources(too_many)


def test_build_compare_plot_content_keeps_distinct_names_and_strips_axes():
    env_jsons = {
        "w1": _plot_pane(
            "w1",
            "Loss",
            [
                {
                    "type": "scatter",
                    "name": "train_loss",
                    "x": [1, 2],
                    "y": [0.5, 0.25],
                    "xaxis": "x2",
                    "yaxis": "y2",
                }
            ],
        ),
        "w2": _plot_pane(
            "w2",
            "Accuracy",
            [{"type": "scatter", "name": "val_acc", "x": [1, 2], "y": [0.7, 0.9]}],
        ),
    }

    content, resolved, title = build_compare_plot_content(
        env_jsons,
        [{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )

    assert resolved == [
        {"win": "w1", "traceIdx": 0, "traceName": "train_loss"},
        {"win": "w2", "traceIdx": 0, "traceName": "val_acc"},
    ]
    assert title == "Compare: Loss, Accuracy"
    assert content["layout"]["showlegend"] is True
    assert content["layout"]["title"] == {"text": "Compare: Loss, Accuracy"}
    assert [t["name"] for t in content["data"]] == ["train_loss", "val_acc"]
    assert "xaxis" not in content["data"][0]
    assert "yaxis" not in content["data"][0]
    assert "xaxis" in env_jsons["w1"]["content"]["data"][0]
    assert "yaxis" in env_jsons["w1"]["content"]["data"][0]


def test_build_compare_plot_content_tracks_reordered_and_deleted_named_traces():
    env_jsons = {
        "w1": _plot_pane(
            "w1",
            "Multi",
            [
                {"type": "scatter", "name": "keep_me", "y": [42]},
                {"type": "scatter", "name": "other", "y": [99]},
            ],
        ),
        "w2": _plot_pane(
            "w2",
            "Single",
            [{"type": "scatter", "name": "solo", "y": [7]}],
        ),
    }

    content, resolved, _title = build_compare_plot_content(
        env_jsons,
        [
            {"win": "w1", "traceIdx": 1, "traceName": "keep_me"},
            {"win": "w2", "traceIdx": 0, "traceName": "deleted_name"},
            {"win": "w2", "traceIdx": 0, "traceName": "solo"},
        ],
    )

    assert resolved == [
        {"win": "w1", "traceIdx": 0, "traceName": "keep_me"},
        {"win": "w2", "traceIdx": 0, "traceName": "solo"},
    ]
    assert [t["y"] for t in content["data"]] == [[42], [7]]


def test_build_compare_plot_content_disambiguates_numeric_and_duplicate_names():
    env_jsons = {
        "w1": _plot_pane(
            "w1",
            "Metric 1",
            [
                {"type": "scatter", "name": 0, "x": [0], "y": [1]},
                {"type": "scatter", "name": "shared", "x": [0], "y": [2]},
            ],
        ),
        "w2": _plot_pane(
            "w2",
            "Metric 2",
            [
                {"type": "scatter", "name": "0", "x": [0], "y": [3]},
                {"type": "scatter", "name": "shared", "x": [0], "y": [4]},
                {"type": "scatter", "x": [0], "y": [5]},
            ],
        ),
    }

    content, _resolved, title = build_compare_plot_content(
        env_jsons,
        [
            {"win": "w1", "traceIdx": 0},
            {"win": "w2", "traceIdx": 0},
            {"win": "w1", "traceIdx": 1},
            {"win": "w2", "traceIdx": 1},
            {"win": "w2", "traceIdx": 2},
        ],
        title="Custom Compare",
    )

    assert title == "Custom Compare"
    assert [t["name"] for t in content["data"]] == [
        "Metric 1 (0)",
        "Metric 2 (0)",
        "Metric 1: shared",
        "Metric 2: shared",
        "Metric 2 (trace 2)",
    ]


def test_build_compare_plot_content_auto_title_truncates_and_falls_back_to_win():
    env_jsons = {
        "w1": _plot_pane("w1", "   ", [{"type": "scatter", "name": "0", "y": [1]}]),
        "w2": _plot_pane("w2", None, [{"type": "scatter", "name": "b", "y": [2]}]),
        "w3": _plot_pane("w3", "P3", [{"type": "scatter", "name": "c", "y": [3]}]),
        "w4": _plot_pane("w4", "P4", [{"type": "scatter", "name": "d", "y": [4]}]),
    }

    content, resolved, title = build_compare_plot_content(
        env_jsons,
        [
            {"win": "w1", "traceIdx": 0},
            {"win": "w2", "traceIdx": 0},
            {"win": "w3", "traceIdx": 0},
            {"win": "w4", "traceIdx": 0},
        ],
        title="   ",
    )

    assert len(resolved) == 4
    assert title == "Compare: w1, w2, P3 (+1 more)"
    assert content["data"][0]["name"] == "w1 (0)"


def test_build_compare_plot_content_skips_non_plots_and_preserves_layout():
    existing_layout = {"annotations": [{"text": "peak", "x": 0, "y": 1}]}
    env_jsons = {
        "txt": {"id": "txt", "type": "text", "content": "hello"},
        "cmp": {"id": "cmp", "type": "compare_plot", "content": {"data": [{"y": [1]}]}},
        "hist": {
            "id": "hist",
            "type": "plot_history",
            "content": [{"data": [{"y": [1]}]}],
        },
        "w1": _plot_pane("w1", "Plot A", [{"type": "bar", "name": "a", "y": [1]}]),
    }

    content, resolved, _title = build_compare_plot_content(
        env_jsons,
        [
            {"win": "txt", "traceIdx": 0},
            {"win": "cmp", "traceIdx": 0},
            {"win": "hist", "traceIdx": 0},
            {"win": "w1", "traceIdx": 99},
            {"win": "w1", "traceIdx": 0},
        ],
        title="Annotated Compare",
        existing_layout=existing_layout,
    )

    assert resolved == [{"win": "w1", "traceIdx": 0, "traceName": "a"}]
    assert content["layout"]["annotations"] == [{"text": "peak", "x": 0, "y": 1}]
    assert content["layout"]["title"] == {"text": "Annotated Compare"}
    assert "title" not in existing_layout


def test_build_compare_plot_content_enforces_byte_budget():
    env_jsons = {
        "w1": _plot_pane("w1", "A", [{"type": "scatter", "name": "a", "y": [1] * 200}]),
        "w2": _plot_pane("w2", "B", [{"type": "scatter", "name": "b", "y": [2] * 200}]),
    }

    with pytest.raises(CompareLimitError):
        build_compare_plot_content(
            env_jsons,
            [{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
            max_bytes=100,
        )


def test_refresh_compare_panes_syncs_and_keeps_closed_snapshot():
    env_jsons = {
        "w1": _plot_pane("w1", "M1", [{"type": "scatter", "name": "m1", "y": [1, 2]}]),
        "cmp": {
            "id": "cmp",
            "type": "compare_plot",
            "title": "Sync",
            "version": 1,
            "contentID": "cid_old",
            "sources": [
                {"win": "w1", "traceIdx": 0, "traceName": "m1"},
                {"win": "closed_w2", "traceIdx": 0, "traceName": "m2"},
            ],
            "content": {
                "data": [
                    {"type": "scatter", "name": "m1", "y": [1]},
                    {"type": "scatter", "name": "m2", "y": [9]},
                ],
                "layout": {"title": {"text": "Sync"}, "showlegend": True},
            },
        },
    }

    refreshed = refresh_compare_panes_in_env(env_jsons, target_wins={"w1"})
    assert len(refreshed) == 1
    assert env_jsons["cmp"]["version"] == 2
    assert env_jsons["cmp"]["content"]["data"][0]["y"] == [1, 2]
    assert env_jsons["cmp"]["content"]["data"][1]["y"] == [9]
    assert refresh_compare_panes_in_env(env_jsons, target_wins={"w1"}) == []


def test_build_compare_plot_content_returns_empty_when_no_traces_resolve():
    content, resolved, title = build_compare_plot_content(
        {}, [{"win": "missing", "traceIdx": 0}]
    )

    assert content is None
    assert resolved == []
    assert title == ""
