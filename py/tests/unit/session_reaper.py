#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Control the worker's waits without depending on wall-clock sleeps."""

import gc
from queue import Queue
import threading
from types import SimpleNamespace
from unittest.mock import Mock
import weakref

import pytest

import visdom
from visdom import Visdom

pytestmark = pytest.mark.unit


@pytest.fixture
def reaper_clock(monkeypatch):
    waits = Queue()
    resume = threading.Semaphore(0)
    workers = []
    clock = SimpleNamespace(now=100)

    class StopEvent(threading.Event):
        def wait(self, interval):
            waits.put(interval)
            resume.acquire()
            return self.is_set()

        def set(self):
            super().set()
            resume.release()

    stop = StopEvent()

    def track_thread(**kwargs):
        worker = threading.Thread(**kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(visdom, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(
        visdom,
        "threading",
        SimpleNamespace(
            Thread=track_thread,
            Lock=threading.Lock,
            Event=lambda: stop,
            current_thread=threading.current_thread,
        ),
    )
    monkeypatch.setattr(Visdom, "_handle_post", lambda *args, **kwargs: True)
    clock.wait = lambda: waits.get(timeout=3)
    clock.resume = resume.release
    yield clock
    stop.set()
    for worker in workers:
        worker.join(timeout=3)
        assert not worker.is_alive(), "test left a session reaper running"


@pytest.mark.parametrize("completed_check", [False, True])
def test_discarded_client_is_collected_and_worker_exits(reaper_clock, completed_check):
    client = Visdom(
        use_incoming_socket=False,
        session_idle_timeout=20,
        session_idle_check_interval=5,
    )
    worker = client.session_reaper_thread
    reference = weakref.ref(client)
    assert reaper_clock.wait() == 5
    if completed_check:
        reaper_clock.now = 105
        reaper_clock.resume()
        assert reaper_clock.wait() == 5

    del client
    gc.collect()

    assert reference() is None
    reaper_clock.resume()
    worker.join(timeout=3)
    assert not worker.is_alive()


@pytest.mark.parametrize("close_fails", [False, True])
def test_idle_session_is_closed_and_client_can_create_another(
    reaper_clock, close_fails
):
    client = Visdom(use_incoming_socket=False, session_idle_timeout=20)
    session = Mock()
    if close_fails:
        session.close.side_effect = RuntimeError("close failed")
    client._session = session
    assert reaper_clock.wait() == visdom.SESSION_IDLE_CHECK_INTERVAL

    reaper_clock.now = 121
    reaper_clock.resume()
    reaper_clock.wait()

    session.close.assert_called_once_with()
    assert client._session is None
    replacement = client.session
    assert replacement is not session
    assert client.session is replacement
    replacement.close()


def test_explicit_stop_wakes_waiting_reaper_and_closes_session(reaper_clock):
    client = Visdom(use_incoming_socket=False, session_idle_check_interval=3600)
    session = client._session = Mock()
    assert reaper_clock.wait() == 3600

    client._stop_session_reaper()

    assert not client.session_reaper_thread.is_alive()
    session.close.assert_called_once_with()
    assert client._session is None


def test_recent_session_is_kept_and_updated_check_interval_is_used(reaper_clock):
    client = Visdom(use_incoming_socket=False, session_idle_timeout=20)
    session = Mock()
    client._session = session
    reaper_clock.wait()
    client.session_idle_check_interval = 7
    reaper_clock.now = 120
    reaper_clock.resume()

    assert reaper_clock.wait() == 7
    session.close.assert_not_called()
    assert client._session is session


def test_idle_check_rechecks_activity_after_acquiring_the_lock(reaper_clock):
    client = Visdom(use_incoming_socket=False, session_idle_timeout=20)
    session = Mock()
    client._session = session
    reaper_clock.wait()

    class ActiveOnLock:
        def __enter__(self):
            # A send completed while the reaper was waiting for this lock.
            client._last_post_time = reaper_clock.now

        def __exit__(self, *args):
            pass

    client._session_lock = ActiveOnLock()
    reaper_clock.now = 121
    reaper_clock.resume()
    reaper_clock.wait()

    session.close.assert_not_called()
    assert client._session is session


def test_reaped_client_is_collected_while_worker_waits(reaper_clock):
    client = Visdom(use_incoming_socket=False, session_idle_timeout=20)
    client._session = Mock()
    reaper_clock.wait()
    reaper_clock.now = 121
    reaper_clock.resume()
    reaper_clock.wait()
    assert client._session is None
    worker = client.session_reaper_thread
    reference = weakref.ref(client)

    del client
    gc.collect()

    assert reference() is None
    reaper_clock.resume()
    worker.join(timeout=3)
    assert not worker.is_alive()


def test_client_is_collected_after_incoming_worker_stops(reaper_clock, monkeypatch):
    connected = threading.Event()
    disconnect = threading.Event()

    class WebSocketApp:
        def __init__(self, address, *, on_message, on_error, on_close, on_open, header):
            self.on_message = on_message

        def run_forever(self, **kwargs):
            self.on_message(self, '{"command":"alive","data":"vis_alive"}')
            connected.set()
            assert disconnect.wait(timeout=3)

        def close(self):
            pass

    monkeypatch.setattr(visdom.websocket, "WebSocketApp", WebSocketApp)
    client = Visdom(use_incoming_socket=False)
    reaper_clock.wait()
    client.use_socket = True
    client.setup_socket()
    socket_worker = client.socket_thread
    reaper_worker = client.session_reaper_thread
    reference = weakref.ref(client)

    try:
        assert connected.wait(timeout=3)
        assert client.socket_connection_achieved
    finally:
        client.use_socket = False
        disconnect.set()
        socket_worker.join(timeout=3)
    assert not socket_worker.is_alive()

    del client
    gc.collect()

    assert reference() is None
    reaper_clock.resume()
    reaper_worker.join(timeout=3)
    assert not reaper_worker.is_alive()
