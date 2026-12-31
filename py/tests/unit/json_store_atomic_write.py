#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import errno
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits only")
def test_atomic_write_preserves_existing_file_permissions(tmp_path):
    store = JSONStore(str(tmp_path))
    assert store.save_env("main", {"jsons": {"writer": "first"}})
    path = tmp_path / "main.json"
    path.chmod(0o600)

    assert store.save_env("main", {"jsons": {"writer": "second"}})

    assert store.load_env("main")["jsons"]["writer"] == "second"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX process umask only")
def test_new_atomic_write_respects_restrictive_umask(tmp_path):
    store = JSONStore(str(tmp_path))
    previous = os.umask(0o077)
    try:
        store.save_env("private", {"jsons": {"writer": "first"}})
    finally:
        os.umask(previous)

    path = tmp_path / "private.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_permission_copy_failure_does_not_fail_the_save(tmp_path, monkeypatch):
    store = JSONStore(str(tmp_path))
    original = {
        "jsons": {"win_0": {"id": "win_0", "writer": "original"}},
        "reload": {},
    }
    replacement = {
        "jsons": {"win_0": {"id": "win_0", "writer": "replacement"}},
        "reload": {},
    }
    store.save_env("main", original)

    def fail_copymode(source, destination):
        raise PermissionError(errno.EACCES, "permission copy denied")

    monkeypatch.setattr(json_store.shutil, "copymode", fail_copymode)

    assert store.save_env("main", replacement)
    assert store.load_env("main") == replacement
    assert list(tmp_path.glob(".visdom-*.tmp")) == []


def test_cleanup_failure_does_not_replace_the_write_error(
    tmp_path, monkeypatch, caplog
):
    store = JSONStore(str(tmp_path))
    original = {
        "jsons": {"win_0": {"id": "win_0", "writer": "original"}},
        "reload": {},
    }
    replacement = {
        "jsons": {"win_0": {"id": "win_0", "writer": "replacement"}},
        "reload": {},
    }
    store.save_env("main", original)
    write_error = OSError(errno.EIO, "replace failed")

    def fail_replace(source, destination):
        raise write_error

    def fail_unlink(path):
        raise PermissionError(errno.EACCES, "cleanup denied")

    monkeypatch.setattr(json_store.os, "replace", fail_replace)
    monkeypatch.setattr(json_store.os, "unlink", fail_unlink)

    with pytest.raises(OSError) as raised:
        store.save_env("main", replacement)

    assert raised.value.errno == errno.EIO
    assert "Failed to remove temporary file" in caplog.text
    assert store.load_env("main") == original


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
