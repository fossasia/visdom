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
import json
from queue import Queue
import socket
import threading
from types import SimpleNamespace
from unittest.mock import Mock
import weakref

import pytest

import visdom
from visdom import Visdom

pytestmark = pytest.mark.unit


def test_stopped_keyed_worker_does_not_start_a_connection(monkeypatch):
    client = Visdom.__new__(Visdom)
    state = visdom._IncomingSocketState(client)
    state.close()
    connect = Mock()
    monkeypatch.setattr(visdom.websocket, "create_connection", connect)
    client._run_keyed_websocket(
        "ws://localhost/vis_socket", {}, {}, Mock(), Mock(), Mock(), state=state
    )
    connect.assert_not_called()


@pytest.mark.parametrize("mode", ["websocket", "keyed", "on_error"])
def test_collection_interrupts_a_worker_already_in_graceful_close(
    reaper_clock, monkeypatch, mode
):
    keyed = mode == "keyed"
    closing = threading.Event()
    interrupted = threading.Event()
    completed = threading.Event()
    transport = SimpleNamespace(shutdown=lambda direction: interrupted.set())

    class Connection:
        def __init__(self, *args, **kwargs):
            self.sock = transport if keyed else SimpleNamespace(sock=transport)
            self.timeout = None
            self.on_error = kwargs.get("on_error")

        def getstatus(self):
            return 101

        def settimeout(self, timeout):
            self.timeout = timeout

        def recv(self):
            return ""

        def run_forever(self, **kwargs):
            if mode == "on_error":
                self.on_error(self, RuntimeError("test close after socket error"))

        def close(self):
            closing.set()
            if interrupted.wait(timeout=3):
                completed.set()

    class App(Connection):
        pass

    monkeypatch.setattr(visdom.websocket, "WebSocketApp", App)
    monkeypatch.setattr(
        visdom.websocket, "create_connection", lambda *args, **kwargs: Connection()
    )
    client = Visdom(
        use_incoming_socket=False,
        api_key="test-key" if keyed else None,
        workspace="test-workspace" if keyed else None,
    )
    reaper_clock.wait()
    client.use_socket = True
    client.setup_socket()
    state, worker = client._incoming_socket_state, client.socket_thread
    reaper = client.session_reaper_thread
    reference = weakref.ref(client)
    try:
        assert closing.wait(timeout=3)
        assert state.connection is not None
        del client
        gc.collect()
        assert reference() is None
        worker.join(timeout=3)
        assert completed.is_set(), "close did not finish through transport shutdown"
        assert not worker.is_alive()
        reaper_clock.resume()
        reaper.join(timeout=3)
        assert not reaper.is_alive()
    finally:
        interrupted.set()
        state.close()
        worker.join(timeout=3)


@pytest.mark.parametrize("app_wrapper", [False, True])
@pytest.mark.parametrize("upgraded", [False, True])
def test_collection_interrupts_transport_without_waiting_for_send_lock(
    app_wrapper, upgraded
):
    interrupted = threading.Event()
    collected = threading.Event()
    transport = Mock()
    transport.shutdown.side_effect = lambda direction: interrupted.set()
    connection = visdom.websocket.WebSocket()
    connection.sock = transport
    connection.connected = upgraded
    connection._send = Mock(side_effect=lambda data: len(data))
    if app_wrapper:
        app = visdom.websocket.WebSocketApp("ws://localhost/vis_socket")
        app.sock = connection
        app.keep_running = True
    client = Visdom.__new__(Visdom)
    state = visdom._IncomingSocketState(client)
    state.set_connection(app if app_wrapper else connection)
    clients = [client]
    reference = weakref.ref(client)
    del client

    def discard():
        clients.clear()
        collected.set()

    collector = threading.Thread(target=discard, daemon=True)
    try:
        with connection.lock:
            # A sender owns the protocol lock: cleanup must bypass it.
            collector.start()
            did_interrupt = interrupted.wait(timeout=1)
            did_collect = collected.wait(timeout=1) if did_interrupt else False
    finally:
        collector.join(timeout=3)

    assert did_interrupt
    assert did_collect
    assert not collector.is_alive()
    assert reference() is None
    transport.shutdown.assert_called_once_with(socket.SHUT_RDWR)
    connection._send.assert_not_called()
    if app_wrapper:
        assert app.keep_running is False


@pytest.fixture
def reaper_clock(monkeypatch):
    class StopReaper(Exception):
        pass

    waits = Queue()
    resume = threading.Semaphore(0)
    stopped = threading.Event()
    workers = []
    clock = SimpleNamespace(now=100)

    def sleep(interval):
        waits.put(interval)
        resume.acquire()
        if stopped.is_set():
            raise StopReaper

    class ReaperThread(threading.Thread):
        def __init__(self, *, target, **kwargs):
            def run(*args):
                try:
                    target(*args)
                except StopReaper:
                    pass

            super().__init__(target=run, **kwargs)
            workers.append(self)

    monkeypatch.setattr(
        visdom, "time", SimpleNamespace(time=lambda: clock.now, sleep=sleep)
    )
    monkeypatch.setattr(
        visdom,
        "threading",
        SimpleNamespace(
            Thread=ReaperThread, Lock=threading.Lock, Event=threading.Event
        ),
    )
    monkeypatch.setattr(Visdom, "_handle_post", lambda *args, **kwargs: True)
    clock.wait = lambda: waits.get(timeout=3)
    clock.resume = resume.release
    yield clock
    stopped.set()
    for worker in workers:
        resume.release()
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


@pytest.mark.parametrize("discarded", [False, True])
def test_non_keyed_startup_is_guarded_before_transport_creation(
    reaper_clock, monkeypatch, discarded
):
    import websocket._app as websocket_app

    creating = threading.Event()
    create = threading.Event()
    decided = threading.Event()
    release_upgrade = threading.Event()
    attempts = []
    idle_timeouts = []
    cores = []
    default_timeout = visdom.websocket.getdefaulttimeout()

    class Socket(visdom.websocket.WebSocket):
        def connect(self, url, **options):
            attempts.append({"timeout": self.gettimeout(), "header": options["header"]})
            decided.set()
            if discarded:
                assert release_upgrade.wait(timeout=3)
                raise visdom.websocket.WebSocketConnectionClosedException()
            self.sock = SimpleNamespace(settimeout=lambda timeout: None)
            self.connected = True

        def close(self, **kwargs):
            self.connected = False
            self.sock = None
            decided.set()

    def delayed_socket(*args, **kwargs):
        # Pause inside real run_forever, before it assigns WebSocketApp.sock.
        creating.set()
        assert create.wait(timeout=3)
        core = Socket(*args, **kwargs)
        cores.append(core)
        return core

    def read(*args):
        idle_timeouts.append(cores[0].gettimeout())
        reference().use_socket = False

    monkeypatch.setattr(websocket_app, "WebSocket", delayed_socket)
    monkeypatch.setattr(visdom, "_StartupWebSocket", lambda **kwargs: cores[0])
    monkeypatch.setattr(
        visdom.websocket.WebSocketApp,
        "create_dispatcher",
        lambda *args: SimpleNamespace(read=read),
    )
    client = Visdom(use_incoming_socket=False)
    reaper_clock.wait()
    client.session.cookies.set("user_password", "test-cookie")
    client.use_socket = True
    client.setup_socket()
    socket_worker = client.socket_thread
    reaper_worker = client.session_reaper_thread
    reference = weakref.ref(client)

    try:
        assert creating.wait(timeout=3)
        assert client._incoming_socket_state.connection.sock is None
        if discarded:
            del client
            gc.collect()
            assert reference() is None
        create.set()
        assert decided.wait(timeout=3)
        if discarded:
            assert not attempts
        else:
            assert len(attempts) == 1
            assert 0 < attempts[0]["timeout"] <= 5
            assert attempts[0]["header"] == {"Cookie": "user_password=test-cookie"}
        socket_worker.join(timeout=3)
        assert not socket_worker.is_alive()
        if not discarded:
            assert idle_timeouts == [None]
            del client
            gc.collect()
        reaper_clock.resume()
        reaper_worker.join(timeout=3)
        assert not reaper_worker.is_alive()
        assert visdom.websocket.getdefaulttimeout() == default_timeout
    finally:
        remaining = reference()
        if remaining is not None:
            remaining.use_socket = False
        del remaining
        create.set()
        release_upgrade.set()
        socket_worker.join(timeout=3)


@pytest.mark.parametrize("mode", ["connected", "keyed", "starting", "constructing"])
def test_connected_client_is_collected_and_both_workers_exit(
    reaper_clock, monkeypatch, mode
):
    connected = threading.Event()
    closed = threading.Event()
    completed = threading.Event()
    start = threading.Event()
    connections = []
    close_options = []
    shutdown_calls = []

    def shutdown(direction):
        shutdown_calls.append(direction)
        closed.set()

    transport = SimpleNamespace(shutdown=shutdown)

    class WebSocketApp:
        def __init__(self, address, **callbacks):
            self.on_message = callbacks["on_message"]
            self.on_error = callbacks["on_error"]
            self.on_close = callbacks["on_close"]
            self.on_open = callbacks.get("on_open")
            self.sock = SimpleNamespace(sock=transport, settimeout=lambda timeout: None)
            self.keep_running = True
            connections.append(self)
            if mode == "constructing":
                connected.set()
                assert start.wait(timeout=3)

        def run_forever(self, **kwargs):
            if mode == "starting":
                connected.set()
                assert start.wait(timeout=3)
                # WebSocketApp resets its running flag when run_forever starts.
                self.keep_running = True
            if closed.is_set():
                completed.set()
                return
            if self.on_open is not None:
                self.on_open(self)
            self.on_message(self, '{"command":"alive","data":"vis_alive"}')
            connected.set()
            assert closed.wait(timeout=3)
            self.on_close(self)
            completed.set()

        def close(self, **kwargs):
            close_options.append(kwargs)
            closed.set()

    class KeyedSocket:
        def __init__(self):
            self.sock = transport
            self.timeout = "not configured"

        def getstatus(self):
            return 101

        def settimeout(self, timeout):
            self.timeout = timeout

        def recv(self):
            assert self.timeout is None
            connected.set()
            assert closed.wait(timeout=3)
            completed.set()
            raise visdom.websocket.WebSocketConnectionClosedException()

        def close(self, **kwargs):
            close_options.append(kwargs)
            closed.set()

    def create_connection(*args, **kwargs):
        connection = KeyedSocket()
        connections.append(connection)
        return connection

    monkeypatch.setattr(visdom.websocket, "WebSocketApp", WebSocketApp)
    monkeypatch.setattr(visdom.websocket, "create_connection", create_connection)
    client = Visdom(
        use_incoming_socket=False,
        api_key="test-key" if mode == "keyed" else None,
        workspace="test-workspace" if mode == "keyed" else None,
    )
    reaper_clock.wait()
    client.use_socket = True
    client.register_event_handler(client.close, "pane")
    client.setup_socket()
    socket_worker = client.socket_thread
    reaper_worker = client.session_reaper_thread
    reference = weakref.ref(client)

    try:
        assert connected.wait(timeout=3)
        del client
        gc.collect()
        assert reference() is None
        start.set()
        assert closed.wait(timeout=3)
        socket_worker.join(timeout=3)
        assert not socket_worker.is_alive()
        if mode != "constructing":
            assert completed.is_set(), "transport exited through an exception"
        assert shutdown_calls and all(
            value == socket.SHUT_RDWR for value in shutdown_calls
        )
        assert close_options[0] == {}
        reaper_clock.resume()
        reaper_worker.join(timeout=3)
        assert not reaper_worker.is_alive()
        # Keep the transport and its callbacks alive beyond client collection.
        assert len(connections) == 1
        if mode != "keyed":
            connection = connections[0]
            connection.on_message(connection, '{"target":"pane"}')
            connection.on_error(connection, RuntimeError("closed"))
            connection.on_close(connection)
    finally:
        remaining = reference()
        if remaining is not None:
            remaining.use_socket = False
        del remaining
        start.set()
        closed.set()
        socket_worker.join(timeout=3)


@pytest.mark.parametrize("polling", [False, True])
def test_client_is_collected_during_incoming_retry_wait(
    reaper_clock, monkeypatch, polling
):
    class WebSocketApp:
        def __init__(self, address, **callbacks):
            self.callbacks = callbacks

        def run_forever(self, **kwargs):
            self.callbacks["on_message"](self, '{"command":"alive","data":"vis_alive"}')
            self.callbacks["on_close"](self)

        def close(self):
            pass

    client = Visdom(use_incoming_socket=False)
    reaper_clock.wait()

    def handle_post(self, url, data=None):
        raise RuntimeError("server unavailable")

    monkeypatch.setattr(visdom.websocket, "WebSocketApp", WebSocketApp)
    monkeypatch.setattr(Visdom, "_handle_post", handle_post)
    client.use_socket = True
    client.setup_socket(polling=polling)
    socket_worker = client.socket_thread
    reaper_worker = client.session_reaper_thread
    reference = weakref.ref(client)
    assert reaper_clock.wait() == 3
    del client

    try:
        gc.collect()
        assert reference() is None
        reaper_clock.resume()
        reaper_clock.resume()
        socket_worker.join(timeout=3)
        reaper_worker.join(timeout=3)
        assert not socket_worker.is_alive()
        assert not reaper_worker.is_alive()
    finally:
        remaining = reference()
        if remaining is not None:
            remaining.use_socket = False
        del remaining
        reaper_clock.resume()
        reaper_clock.resume()
        socket_worker.join(timeout=3)


def test_polling_client_is_collected_between_requests(reaper_clock, monkeypatch):
    client = Visdom(use_incoming_socket=False)
    reaper_clock.wait()

    def handle_post(self, url, data=None):
        if json.loads(data)["message_type"] == "init":
            return json.dumps({"sid": "source-1"})
        return json.dumps(
            {"messages": [json.dumps({"command": "alive", "data": "vis_alive"})]}
        )

    monkeypatch.setattr(Visdom, "_handle_post", handle_post)
    client.use_socket = True
    client.setup_socket(polling=True)
    socket_worker = client.socket_thread
    reaper_worker = client.session_reaper_thread
    reference = weakref.ref(client)
    assert reaper_clock.wait() == 0.1
    assert client.socket_alive
    del client

    try:
        gc.collect()
        assert reference() is None
        reaper_clock.resume()
        reaper_clock.resume()
        socket_worker.join(timeout=3)
        reaper_worker.join(timeout=3)
        assert not socket_worker.is_alive()
        assert not reaper_worker.is_alive()
    finally:
        remaining = reference()
        if remaining is not None:
            remaining.use_socket = False
        del remaining
        reaper_clock.resume()
        reaper_clock.resume()
        socket_worker.join(timeout=3)
