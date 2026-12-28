#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for normalizing experiment env_ids with escape_eid (#2497)."""

import pytest

from visdom.data_model.json_store import JSONStore
from visdom.experiments.live import _escape_eid, resolve_targets
from visdom.experiments.store import ExperimentStore
from visdom.server.handlers.experiments_handler import ExperimentHparamsHandler
from visdom.server.handlers.web_handlers import ExperimentCompareHandler
from visdom.utils.server_utils import escape_eid

pytestmark = pytest.mark.unit


def test_hparams_resolve_spec_normalizes_and_deduplicates_env_ids():
    spec = ExperimentHparamsHandler._resolve_spec(
        None, [" cifar10/run1 ", "cifar10_run1", "exp\\run2"], "env_ids"
    )
    assert spec["env_ids"] == ["cifar10_run1", "exp_run2"]


def test_hparams_select_both_mode_with_unescaped_env_id(tmp_path):
    store = ExperimentStore(JSONStore(str(tmp_path)))
    escaped = escape_eid("cifar10/run1")
    store.log_experiment(escaped, params={"lr": 0.01})
    store.log_metric(escaped, "acc", 0.92)

    spec = ExperimentHparamsHandler._resolve_spec("lr < 0.1", ["cifar10/run1"], "both")
    selected = ExperimentHparamsHandler._select(store, spec)
    assert [exp.env_id for exp in selected] == [escaped]


def test_hparams_select_env_ids_deduplicates_raw_and_escaped(tmp_path):
    store = ExperimentStore(JSONStore(str(tmp_path)))
    escaped = escape_eid("cifar10/run1")
    store.log_experiment(escaped, params={"lr": 0.01})

    spec = ExperimentHparamsHandler._resolve_spec(
        None, ["cifar10/run1", escaped], "env_ids"
    )
    selected = ExperimentHparamsHandler._select(store, spec)
    assert [exp.env_id for exp in selected] == [escaped]


def test_compare_require_env_ids_normalizes_and_deduplicates():
    result = ExperimentCompareHandler._require_env_ids(
        {"env_ids": [" cifar10/run1 ", "cifar10_run1", "a\\b"]}
    )
    assert result == ["cifar10_run1", "a_b"]


def test_resolve_targets_matches_legacy_unescaped_spec():
    raw_eid = "cifar10/run1"
    escaped = escape_eid(raw_eid)
    state = {
        "dashboard": {
            "jsons": {
                "p1": {
                    "type": "hparams",
                    "hparams": {
                        "query": None,
                        "env_ids": [raw_eid],
                        "mode": "env_ids",
                    },
                }
            }
        }
    }
    assert resolve_targets(state, {escaped}) == [("dashboard", "p1")]


@pytest.mark.parametrize(
    "raw",
    ["cifar10/run1", "  run\\a  ", "line1\nline2\r\n", "plain-id"],
)
def test_live_escape_eid_matches_server_utils(raw):
    assert _escape_eid(raw) == escape_eid(raw)
