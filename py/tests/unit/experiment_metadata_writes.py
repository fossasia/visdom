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
from types import SimpleNamespace

import pytest

from visdom.data_model import JSONStore
from visdom.server.handlers import web_handlers

pytestmark = pytest.mark.unit

METADATA_KEY = web_handlers.METADATA_KEY


def make_handler(path):
    server_state = SimpleNamespace(metadata_locks={})
    return SimpleNamespace(
        server_state=server_state,
        state={"main": {"jsons": {}, "reload": {}}},
        storage=JSONStore(str(path)),
    )


def setter(handler, value):
    def mutate(_store):
        handler.state["main"][METADATA_KEY] = value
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

    async def save(_handler, _eid):
        nonlocal release
        seen.append(handler.state["main"].get(METADATA_KEY))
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
        assert handler.state["main"][METADATA_KEY] == "A"
        release.set()
        with pytest.raises(OSError):
            await first
        await second

    run(scenario())

    assert seen == ["A", "B"]
    assert handler.state["main"][METADATA_KEY] == "B"
