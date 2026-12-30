#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import json
import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from visdom.data_model import json_store
from visdom.data_model.json_store import JSONStore

pytestmark = pytest.mark.unit


def test_concurrent_stores_use_independent_atomic_write_files(tmp_path, monkeypatch):
    path = str(tmp_path / "main.json")
    stores = (JSONStore(str(tmp_path)), JSONStore(str(tmp_path)))
    payloads = (
        {"jsons": {"writer": "first"}},
        {"jsons": {"writer": "second"}},
    )
    both_ready = threading.Barrier(2)
    temporary_paths = []
    replace = json_store.os.replace

    def synchronized_replace(source, destination):
        if destination == path:
            temporary_paths.append(source)
            if len(temporary_paths) <= 2:
                both_ready.wait(timeout=5)
        return replace(source, destination)

    monkeypatch.setattr(json_store.os, "replace", synchronized_replace)

    def save(store, payload):
        return store.save_env("main", payload)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(save, stores, payloads))

    assert results == [True, True]
    assert len(set(temporary_paths)) == 2
    with open(path, encoding="utf-8") as env_file:
        saved = json.load(env_file)
    assert saved["jsons"]["writer"] in ("first", "second")


def test_atomic_write_retries_a_windows_sharing_violation(tmp_path, monkeypatch):
    store = JSONStore(str(tmp_path))
    replace = json_store.os.replace
    attempts = []

    def fail_once(source, destination):
        attempts.append((source, destination))
        if len(attempts) == 1:
            error = PermissionError("destination is briefly in use")
            error.winerror = 32
            raise error
        return replace(source, destination)

    monkeypatch.setattr(json_store.os, "replace", fail_once)

    assert store.save_env("main", {"jsons": {"writer": "done"}})
    assert len(attempts) == 2


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits only")
def test_atomic_write_preserves_existing_file_permissions(tmp_path):
    store = JSONStore(str(tmp_path))
    store.save_env("main", {"jsons": {"writer": "first"}})
    path = tmp_path / "main.json"
    path.chmod(0o600)

    store.save_env("main", {"jsons": {"writer": "second"}})

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
