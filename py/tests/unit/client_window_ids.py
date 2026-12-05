#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Ids minted for windows the caller did not name.

``Visdom._send`` generates a ``window_`` id whenever a plotting call
arrives without one. The id used to be derived from the wall clock, so
two calls inside the same clock tick collided and the second pane
silently overwrote the first. It is a UUID now, the same scheme the
server side already used.
"""

import time
import uuid
from unittest.mock import Mock

import pytest

pytestmark = pytest.mark.unit


def _minted_wins(offline_client, monkeypatch, count):
    """Ids the real ``_send`` mints for windowless ``line`` calls.

    ``_send`` assigns the window id right before it logs the message,
    so a ``_log`` patched to record sees the id the server would have
    received, while the patched transport keeps the loop hermetic.
    """
    wins = []

    def capture_log(msg, endpoint):
        wins.append(msg["win"])

    monkeypatch.setattr(offline_client, "_log", capture_log)
    monkeypatch.setattr(offline_client, "_handle_post", Mock(return_value=True))
    for _ in range(count):
        offline_client.line(Y=[1, 2, 3])
    return wins


def test_auto_window_ids_carry_the_prefix_over_a_uuid(offline_client, monkeypatch):
    """A minted id is ``window_`` followed by a parseable UUID."""
    win = _minted_wins(offline_client, monkeypatch, 1)[0]
    assert win.startswith("window_")
    uuid.UUID(win[len("window_") :])


def test_get_rand_id_remains_importable_from_the_client_module():
    """``visdom.get_rand_id`` stays a top-level export.

    The name predates the consolidation and downstream code imports it
    directly, so removing it raised ``ImportError`` for callers. It now
    re-exports the uuid-based helper from ``shared_utils`` instead of
    the wall-clock hex it started as.
    """
    from visdom import get_rand_id

    uuid.UUID(get_rand_id())


def test_auto_window_ids_do_not_collide_within_a_clock_tick(
    offline_client, monkeypatch
):
    """Two windowless calls mint distinct ids even with a frozen clock.

    The previous id was ``hex(int(time.time() * 10000000))``, the same
    string for every call of a frozen clock, so the second pane reused
    the first one's id and overwrote it.
    """
    monkeypatch.setattr(time, "time", lambda: 1234567.890)
    first, second = _minted_wins(offline_client, monkeypatch, 2)
    assert first != second
