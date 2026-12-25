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
    compare_envs,
    find_existing_compare_snapshot_trace,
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
        [{"win": "w1", "traceIdx": 0, "unnamedIdx": -1}, {"win": "w2", "traceIdx": 0}],
        [
            {"win": "w1", "traceIdx": 0, "unnamedIdx": True},
            {"win": "w2", "traceIdx": 0},
        ],
        [{"win": "w1", "traceIdx": 0, "unnamedIdx": "0"}, {"win": "w2", "traceIdx": 0}],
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


def test_build_compare_plot_content_disambiguates_colliding_window_titles():
    env_jsons = {
        "w1": _plot_pane(
            "w1",
            "Loss",
            [
                {"type": "scatter", "name": "train", "y": [1]},
                {"type": "scatter", "name": "1", "y": [2]},
                {"type": "scatter", "y": [3]},
            ],
        ),
        "w2": _plot_pane(
            "w2",
            "Loss",
            [
                {"type": "scatter", "name": "train", "y": [4]},
                {"type": "scatter", "name": "1", "y": [5]},
                {"type": "scatter", "y": [6]},
            ],
        ),
    }

    content, resolved, _title = build_compare_plot_content(
        env_jsons,
        [
            {"win": "w1", "traceIdx": 0},
            {"win": "w2", "traceIdx": 0},
            {"win": "w1", "traceIdx": 1},
            {"win": "w2", "traceIdx": 1},
            {"win": "w1", "traceIdx": 2},
            {"win": "w2", "traceIdx": 2},
        ],
    )

    assert len(resolved) == 6
    assert [t["name"] for t in content["data"]] == [
        "Loss [w1]: train",
        "Loss [w2]: train",
        "Loss [w1] (1)",
        "Loss [w2] (1)",
        "Loss [w1] (trace 2)",
        "Loss [w2] (trace 2)",
    ]


def test_parse_compare_sources_keeps_distinct_trace_names_and_snapshot_lookup():
    parsed = parse_compare_sources(
        [
            {"win": "w1", "traceIdx": 0, "traceName": "old_trace"},
            {"win": "w1", "traceIdx": 0, "traceName": "new_trace"},
        ]
    )
    assert parsed == [
        {"win": "w1", "traceIdx": 0, "traceName": "old_trace"},
        {"win": "w1", "traceIdx": 0, "traceName": "new_trace"},
    ]
    old_data = [{"name": "old_trace", "y": [10]}]
    assert (
        find_existing_compare_snapshot_trace(parsed[:1], old_data, parsed[0])
        == old_data[0]
    )
    assert find_existing_compare_snapshot_trace(parsed[:1], old_data, parsed[1]) is None


def test_compare_envs_show_all_rewrites_compare_plot_source_window_ids():
    class CaptureSocket:
        def __init__(self):
            self.messages = []
            self.eid = None

        def write_message(self, msg):
            self.messages.append(msg)

    state = {
        "A": {
            "jsons": {
                "m1": _plot_pane(
                    "m1", "Metric", [{"type": "scatter", "name": "a", "y": [1]}]
                ),
                "m2": _plot_pane(
                    "m2", "Other", [{"type": "scatter", "name": "b", "y": [2]}]
                ),
            },
            "reload": {},
        },
        "B": {
            "jsons": {
                "m1": _plot_pane(
                    "m1", "Metric", [{"type": "scatter", "name": "a", "y": [9]}]
                ),
                "m2": _plot_pane(
                    "m2", "Other", [{"type": "scatter", "name": "b", "y": [8]}]
                ),
                "cmp": {
                    "id": "cmp",
                    "type": "compare_plot",
                    "title": "B Compare",
                    "sources": [
                        {"win": "m1", "traceIdx": 0, "traceName": "a"},
                        {"win": "m2", "traceIdx": 0, "traceName": "b"},
                    ],
                    "content": {"data": [{"y": [9]}, {"y": [8]}], "layout": {}},
                },
            },
            "reload": {},
        },
    }
    sock = CaptureSocket()
    compare_envs(state, ["A", "B"], sock, store=None, show_all=True)

    import json

    sent_objs = [json.loads(m) for m in sock.messages]
    b_cmp = next(m for m in sent_objs if m.get("id") == "B_env_cmp")
    assert b_cmp["sources"] == [
        {"win": "B_env_m1", "traceIdx": 0, "traceName": "a"},
        {"win": "B_env_m2", "traceIdx": 0, "traceName": "b"},
    ]


def test_build_compare_plot_content_normalizes_numeric_and_exponent_trace_names():
    env_jsons = {
        "w1": _plot_pane(
            "w1",
            "Nums",
            [
                {"type": "scatter", "name": 1.0, "y": [1]},
                {"type": "scatter", "name": 1e-5, "y": [2]},
                {"type": "scatter", "name": 1e-7, "y": [3]},
                {"type": "scatter", "name": 1e20, "y": [4]},
                {"type": "scatter", "name": -0.0, "y": [5]},
                {"type": "scatter", "name": True, "y": [6]},
            ],
        ),
    }

    content, resolved, _title = build_compare_plot_content(
        env_jsons,
        [
            {"win": "w1", "traceIdx": 0, "traceName": "1"},
            {"win": "w1", "traceIdx": 1, "traceName": "0.00001"},
            {"win": "w1", "traceIdx": 2, "traceName": "1e-7"},
            {"win": "w1", "traceIdx": 3, "traceName": "100000000000000000000"},
            {"win": "w1", "traceIdx": 4, "traceName": "0"},
            {"win": "w1", "traceIdx": 5, "traceName": "true"},
        ],
    )

    assert [s["traceName"] for s in resolved] == [
        "1",
        "0.00001",
        "1e-7",
        "100000000000000000000",
        "0",
        "true",
    ]
    assert [t["name"] for t in content["data"]] == [
        "Nums (1)",
        "0.00001",
        "1e-7",
        "Nums (100000000000000000000)",
        "Nums (0)",
        "true",
    ]


def test_refresh_compare_panes_refreshes_closing_compare_and_skips_malformed_sources(
    caplog,
):
    env_jsons = {
        "w1": _plot_pane("w1", "M1", [{"type": "scatter", "name": "m1", "y": [1, 2]}]),
        "w2": _plot_pane("w2", "M2", [{"type": "scatter", "name": "m2", "y": [3, 4]}]),
        "cmp_closing": {
            "id": "cmp_closing",
            "type": "compare_plot",
            "title": "Closing",
            "version": 1,
            "contentID": "cid_closing",
            "sources": [
                {"win": "w1", "traceIdx": 0, "traceName": "m1"},
                {"win": "w2", "traceIdx": 0, "traceName": "m2"},
            ],
            "content": {
                "data": [
                    {"type": "scatter", "name": "m1", "y": [1]},
                    {"type": "scatter", "name": "m2", "y": [3]},
                ],
                "layout": {"title": {"text": "Closing"}, "showlegend": True},
            },
        },
        "cmp_bad_dict": {
            "id": "cmp_bad_dict",
            "type": "compare_plot",
            "title": "BadDict",
            "sources": [{}],
            "content": {"data": [], "layout": {}},
        },
        "cmp_bad_unhashable": {
            "id": "cmp_bad_unhashable",
            "type": "compare_plot",
            "title": "BadUnhashable",
            "sources": [{"win": {}, "traceIdx": 0}],
            "content": {"data": [], "layout": {}},
        },
        "cmp_bad_type": {
            "id": "cmp_bad_type",
            "type": "compare_plot",
            "title": "BadType",
            "sources": "not-a-list",
            "content": {"data": [], "layout": {}},
        },
    }

    with caplog.at_level("WARNING"):
        refreshed = refresh_compare_panes_in_env(
            env_jsons, target_wins={"w1", "w2", "cmp_closing"}
        )

    assert refreshed == []
    assert env_jsons["cmp_closing"]["content"]["data"][0]["y"] == [1, 2]
    assert env_jsons["cmp_closing"]["contentID"] != "cid_closing"
    assert env_jsons["cmp_closing"]["version"] == 1
    assert "cmp_bad_dict" in caplog.text
    assert "cmp_bad_unhashable" in caplog.text
    assert "cmp_bad_type" in caplog.text


def test_build_compare_plot_content_preserves_prefix_when_duplicate_source_closed():
    env_jsons = {
        "w1": _plot_pane("w1", "A", [{"type": "scatter", "name": "loss", "y": [1]}]),
    }

    content, resolved, _title = build_compare_plot_content(
        env_jsons,
        [
            {"win": "w1", "traceIdx": 0, "traceName": "loss"},
            {"win": "closed_w2", "traceIdx": 0, "traceName": "loss"},
        ],
        fallback_data=[
            {"type": "scatter", "name": "A: loss", "y": [1]},
            {"type": "scatter", "name": "B: loss", "y": [2]},
        ],
    )

    assert len(resolved) == 2
    assert [t["name"] for t in content["data"]] == ["A: loss", "B: loss"]


def test_find_existing_compare_snapshot_trace_preserves_duplicate_name_indices():
    old_sources = [
        {"win": "w1", "traceIdx": 0, "traceName": "train"},
        {"win": "w1", "traceIdx": 1, "traceName": "train"},
        {"win": "w2", "traceIdx": 1, "traceName": "solo"},
    ]
    old_data = [
        {"name": "train (0)", "y": [10]},
        {"name": "train (1)", "y": [20]},
        {"name": "solo", "y": [30]},
    ]

    assert (
        find_existing_compare_snapshot_trace(
            old_sources, old_data, {"win": "w1", "traceIdx": 0, "traceName": "train"}
        )
        == old_data[0]
    )
    assert (
        find_existing_compare_snapshot_trace(
            old_sources, old_data, {"win": "w1", "traceIdx": 1, "traceName": "train"}
        )
        == old_data[1]
    )
    # Unique name falls back across shifted index; duplicated name at missing index does not.
    assert (
        find_existing_compare_snapshot_trace(
            old_sources, old_data, {"win": "w2", "traceIdx": 0, "traceName": "solo"}
        )
        == old_data[2]
    )
    assert (
        find_existing_compare_snapshot_trace(
            old_sources, old_data, {"win": "w1", "traceIdx": 2, "traceName": "train"}
        )
        is None
    )


def test_build_compare_plot_content_tracks_unnamed_trace_after_prefix_deletion():
    env_jsons = {
        "w1": _plot_pane(
            "w1",
            "Multi",
            [
                {"type": "scatter", "name": "drop_me", "y": [1]},
                {"type": "scatter", "y": [10, 20]},
                {"type": "scatter", "name": "other", "y": [99]},
            ],
        ),
        "w2": _plot_pane(
            "w2", "Single", [{"type": "scatter", "name": "solo", "y": [7]}]
        ),
    }

    content, resolved, _title = build_compare_plot_content(
        env_jsons,
        [{"win": "w1", "traceIdx": 1}, {"win": "w2", "traceIdx": 0}],
    )
    assert resolved == [
        {"win": "w1", "traceIdx": 1, "unnamedIdx": 0},
        {"win": "w2", "traceIdx": 0, "traceName": "solo"},
    ]
    assert [t["y"] for t in content["data"]] == [[10, 20], [7]]
    assert content["data"][0]["name"] == "Multi (trace 1)"

    # Simulate deleting drop_me so `other` shifts into saved index 1 while
    # the selected unnamed trace shifts to index 0.
    env_jsons["w1"]["content"]["data"] = [
        {"type": "scatter", "y": [10, 20]},
        {"type": "scatter", "name": "other", "y": [99]},
    ]
    rebuilt, rebuilt_sources, _title = build_compare_plot_content(
        env_jsons, resolved, fallback_data=content["data"]
    )
    assert rebuilt_sources == [
        {"win": "w1", "traceIdx": 0, "unnamedIdx": 0},
        {"win": "w2", "traceIdx": 0, "traceName": "solo"},
    ]
    assert [t["y"] for t in rebuilt["data"]] == [[10, 20], [7]]
    assert rebuilt["data"][0]["name"] == "Multi (trace 0)"

    # If all unnamed traces disappear, keep the saved snapshot rather than picking `other`.
    env_jsons["w1"]["content"]["data"] = [
        {"type": "scatter", "name": "other", "y": [99]}
    ]
    fallback_only, fallback_sources, _title = build_compare_plot_content(
        env_jsons, resolved, fallback_data=content["data"]
    )
    assert fallback_sources == resolved
    assert [t["y"] for t in fallback_only["data"]] == [[10, 20], [7]]
    assert (
        find_existing_compare_snapshot_trace(
            resolved,
            content["data"],
            {"win": "w1", "traceIdx": 0, "unnamedIdx": 0},
        )
        == content["data"][0]
    )
    assert (
        find_existing_compare_snapshot_trace(
            resolved,
            content["data"],
            {"win": "w1", "traceIdx": 1, "unnamedIdx": 1},
        )
        is None
    )
