#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Tests for how concurrent metadata writes to one environment are ordered.

A metadata write changes the live env, then waits for the save. If that save
fails the change is undone, so a second write that began during the wait must
not exist yet: undoing the first would take the second's change with it while
the second answered success.
"""

import asyncio
import gc
from types import SimpleNamespace

import pytest

from visdom.data_model import JSONStore
from visdom.server.handlers import web_handlers
from visdom.utils import server_utils
from visdom.utils.server_utils import snapshot_state

pytestmark = pytest.mark.unit

METADATA_KEY = web_handlers.METADATA_KEY


def make_handler(path):
    handler = SimpleNamespace(
        provisional_metadata={},
        dirty_envs={},
        state={"main": {"jsons": {}, "reload": {}}},
        storage=JSONStore(str(path)),
        marked=[],
    )
    handler.mark_dirty = handler.marked.append
    return handler


def setter(handler, value):
    def mutate(_store):
        handler.state["main"][METADATA_KEY] = {"name": value}
        return value

    return mutate


def run(coro):
    return asyncio.run(coro)


def test_a_later_write_waits_for_an_earlier_save_to_finish(monkeypatch, tmp_path):
    handler = make_handler(tmp_path)
    seen = []
    release = None

    async def ensure(_handler, _eid):
        return None

    async def save(_handler, _eid, on_saved):
        nonlocal release
        seen.append(handler.state["main"][METADATA_KEY]["name"])
        if len(seen) == 1:
            release = asyncio.Event()
            await release.wait()
            raise OSError("disk full")

    monkeypatch.setattr(web_handlers, "ensure_env_present", ensure)
    monkeypatch.setattr(web_handlers, "save_env_off_loop", save)

    async def scenario():
        first = asyncio.ensure_future(
            web_handlers._write_experiment_metadata(
                handler, "main", setter(handler, "A")
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        second = asyncio.ensure_future(
            web_handlers._write_experiment_metadata(
                handler, "main", setter(handler, "B")
            )
        )
        await asyncio.sleep(0)
        # B has not touched the env while A's save is outstanding.
        assert handler.state["main"][METADATA_KEY]["name"] == "A"
        release.set()
        with pytest.raises(OSError):
            await first
        await second

    run(scenario())

    assert seen == ["A", "B"]
    assert handler.state["main"][METADATA_KEY]["name"] == "B"


def test_a_lock_is_dropped_once_no_request_holds_it(monkeypatch, tmp_path):
    handler = make_handler(tmp_path)

    async def ensure(_handler, _eid):
        return None

    async def save(_handler, _eid, on_saved):
        return None

    def missing(_store):
        raise KeyError("no such experiment")

    monkeypatch.setattr(web_handlers, "ensure_env_present", ensure)
    monkeypatch.setattr(web_handlers, "save_env_off_loop", save)

    run(web_handlers._write_experiment_metadata(handler, "main", setter(handler, "A")))
    with pytest.raises(KeyError):
        run(web_handlers._write_experiment_metadata(handler, "gone", missing))

    gc.collect()
    held = [
        key for key in server_utils._METADATA_WRITE_LOCKS if key[0] == id(handler.state)
    ]
    assert held == []


def full_save_during(monkeypatch, handler, outcome):
    """Take a full snapshot while a metadata save waits; return what it held."""
    taken = {}

    async def ensure(_handler, _eid):
        return None

    async def save(_handler, _eid, on_saved):
        snapshot = snapshot_state(handler.state, handler.provisional_metadata)
        handler.saved.append(snapshot["main"][METADATA_KEY]["name"])
        if not taken:
            taken.update(snapshot)
            if outcome is not None:
                raise outcome
        on_saved()

    monkeypatch.setattr(web_handlers, "ensure_env_present", ensure)
    monkeypatch.setattr(web_handlers, "save_env_off_loop", save)
    handler.state["main"][METADATA_KEY] = {"name": "before"}
    handler.saved = []
    return taken


def test_a_full_save_during_a_metadata_save_keeps_the_old_metadata(
    monkeypatch, tmp_path
):
    handler = make_handler(tmp_path)
    taken = full_save_during(monkeypatch, handler, OSError("disk full"))

    with pytest.raises(OSError):
        run(
            web_handlers._write_experiment_metadata(
                handler, "main", setter(handler, "rejected")
            )
        )

    assert taken["main"][METADATA_KEY]["name"] == "before"
    assert handler.state["main"][METADATA_KEY]["name"] == "before"
    assert handler.provisional_metadata == {}


def test_a_metadata_save_that_succeeds_is_carried_by_a_full_save_behind_it(
    monkeypatch, tmp_path
):
    handler = make_handler(tmp_path)
    taken = full_save_during(monkeypatch, handler, None)

    run(web_handlers._write_experiment_metadata(handler, "main", setter(handler, "A")))

    # The copy was taken without "A", while its save could still fail. It is
    # written after that save, so once "A" is committed the copy carries it
    # too, and "A" needs no second write of its own.
    assert handler.saved == ["before"]
    assert taken["main"][METADATA_KEY]["name"] == "A"
    assert handler.state["main"][METADATA_KEY]["name"] == "A"
    assert handler.marked == []
    assert handler.provisional_metadata == {}


def test_a_failed_metadata_save_is_not_written_again(monkeypatch, tmp_path):
    handler = make_handler(tmp_path)
    full_save_during(monkeypatch, handler, OSError("disk full"))

    with pytest.raises(OSError):
        run(
            web_handlers._write_experiment_metadata(
                handler, "main", setter(handler, "rejected")
            )
        )

    assert handler.saved == ["before"]
