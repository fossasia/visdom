# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Unit tests for the disk-backed scalar metric history store (issue #2177)."""

import os

import pytest

from visdom.server.history_store import ScalarHistoryStore

pytestmark = pytest.mark.unit


def test_append_read_count_and_pagination(tmp_path):
    store = ScalarHistoryStore(tmp_path)

    written = store.append("main", "loss", "train", [0, 1, 2], [1.5, 1.0, 0.5])
    assert written == 3
    assert store.append("main", "loss", "val", [0, 1], [1.8, 1.2]) == 2

    assert store.count("main", "loss") == 5
    assert store.count("main", "loss", trace_name="train") == 3
    assert store.count("main", "loss", trace_name="val") == 2

    page = store.read("main", "loss", trace_name="train", offset=1, limit=2)
    assert page == [
        {"trace": "train", "x": 1, "y": 1.0},
        {"trace": "train", "x": 2, "y": 0.5},
    ]
    assert store.read("main", "loss", limit=0) == []


def test_read_and_count_missing_window_return_empty(tmp_path):
    store = ScalarHistoryStore(tmp_path)
    assert store.read("main", "missing") == []
    assert store.count("main", "missing") == 0


def test_append_validates_lengths_and_scalar_types(tmp_path):
    store = ScalarHistoryStore(tmp_path)

    with pytest.raises(ValueError, match="same length"):
        store.append("main", "loss", "train", [0, 1], [1.0])

    with pytest.raises(ValueError, match="numeric"):
        store.append("main", "loss", "train", [0], ["bad"])

    with pytest.raises(ValueError, match="numeric"):
        store.append("main", "loss", "train", [True], [1.0])

    assert store.append("main", "loss", "train", [], []) == 0


def test_delete_window_and_delete_env(tmp_path):
    store = ScalarHistoryStore(tmp_path)
    store.append("exp1", "win_a", "loss", [0], [1.0])
    store.append("exp1", "win_b", "loss", [0], [2.0])

    assert store.delete_window("exp1", "win_a") is True
    assert store.delete_window("exp1", "win_a") is False
    assert store.count("exp1", "win_a") == 0
    assert store.count("exp1", "win_b") == 1

    assert store.delete_env("exp1") is True
    assert store.delete_env("exp1") is False
    assert store.count("exp1", "win_b") == 0


def test_window_path_is_contained_in_history_root(tmp_path):
    store = ScalarHistoryStore(tmp_path)
    store.append("../escape", "../../win", "loss", [1], [2.0])

    history_root = os.path.realpath(tmp_path / "history")
    stored_files = list((tmp_path / "history").rglob("*.jsonl"))
    assert len(stored_files) == 1
    assert (
        os.path.commonpath([history_root, os.path.realpath(stored_files[0])])
        == history_root
    )
