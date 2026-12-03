# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors

import json

import pytest

from visdom.experiments import Experiment
from visdom.experiments import read_views as views

pytestmark = pytest.mark.unit


def experiment(name, values):
    return Experiment.from_dict(
        {
            "env_id": name,
            "metrics": [
                {"key": "loss", "value": v, "step": 10 * i}
                for i, v in enumerate(values, 1)
            ],
        }
    )


def test_rank_last_and_best_use_distinct_evidence():
    runs = [experiment("baseline", [0.41, 0.24]), experiment("tuned", [0.18, 0.31])]
    last = views.compare(runs, "loss", "last", "ascending")
    best = views.compare(runs, "loss", "min", "ascending")
    assert last["ranking"][0] == dict(
        env_id="baseline", value=0.24, step=20, timestamp=None, rank=1
    )
    assert best["ranking"][0] == dict(
        env_id="tuned", value=0.18, step=10, timestamp=None, rank=1
    )
    assert best["env_ids"] == ["baseline", "tuned"]
    assert "experiments" not in best


def test_ties_missing_and_nonfinite():
    runs = [
        experiment("a", [4, 4]),
        experiment("b", [4]),
        experiment("none", []),
        experiment("nan", [1, float("nan")]),
    ]
    answer = views.compare(runs, "loss", "last", "descending")
    assert [r["rank"] for r in answer["ranking"]] == [1, 1]
    assert answer["unranked"] == ["none", "nan"]
    high = views.compare(runs, "loss", "max", "descending")
    assert high["ranking"][0]["step"] == 10
    assert high["ranking"][-1]["env_id"] == "nan"


def test_history_offsets_count_only_selected_metric():
    run = Experiment.from_dict(
        {
            "env_id": "x",
            "metrics": [
                {"key": "loss", "value": 3},
                {"key": "acc", "value": 0.8},
                {"key": "loss", "value": 2},
            ],
        }
    )
    first = views.history(run, "loss", 0, 1)
    assert first == {
        "points": [{"step": None, "timestamp": None, "value": 3}],
        "total": 2,
        "next_offset": 1,
    }
    assert views.history(run, "loss", 1, 1)["points"][0]["value"] == 2
    assert views.detail(run)["metrics"]["loss"]["timestamp"] is None


def test_byte_budget_preserves_pages_and_rejects_oversize_row():
    rows = ["Δ<" * 3000] * 12
    offset = 0
    seen = []
    while offset is not None:
        result = views.page("rows", rows[offset:], len(rows), offset)
        assert len(views.encode(result)) <= views.MAX_BYTES
        seen.extend(result["rows"])
        offset = result["next_offset"]
    assert seen == rows
    with pytest.raises(views.ResultTooLarge):
        views.page("rows", ["x" * views.MAX_BYTES], 1, 0)
