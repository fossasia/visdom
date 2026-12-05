# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors
# https://www.apache.org/licenses/LICENSE-2.0

"""Bound incoming startup without retaining clients in system DNS calls."""

from concurrent.futures import Future, TimeoutError
from queue import Full, Queue
import socket
import threading
import time
import weakref

import websocket


class SocketStatus:
    def __init__(self, client):
        self.client_ref = weakref.ref(client)
        self.lock = threading.RLock()
        self.states = set()

    def publish(self, stop_if_inactive=False):
        # Callers hold lock. RLock also permits collection of the last client
        # reference here to re-enter its workers' cleanup callbacks.
        client = self.client_ref()
        if client is None:
            return
        client.socket_alive = any(state.connected for state in self.states)
        if client.socket_alive:
            client.socket_connection_achieved = True
        pending = any(state.connecting for state in self.states)
        if not self.states or (
            stop_if_inactive
            and not client.socket_alive
            and not pending
            and not getattr(client, "socket_connection_achieved", False)
        ):
            client.use_socket = False


class _StartupPool:
    """A bounded daemon pool: a blocked OS resolver never holds a client.

    Python cannot cancel getaddrinfo itself. Timed-out jobs may finish later,
    but socket workers stop waiting and late transports are rejected below.
    Fixed workers and a bounded queue prevent per-client resolver thread leaks.
    """

    def __init__(self):
        self.jobs = Queue(maxsize=32)
        self.lock = threading.Lock()
        self.started = False

    def submit(self, operation):
        with self.lock:
            if not self.started:
                for index in range(4):
                    threading.Thread(
                        target=self.run,
                        name="Visdom-Startup-%d" % index,
                        daemon=True,
                    ).start()
                self.started = True
        future = Future()
        try:
            self.jobs.put_nowait((future, operation))
        except Full:
            raise websocket.WebSocketTimeoutException("Socket startup queue is full")
        return future

    def run(self):
        while True:
            future, operation = self.jobs.get()
            try:
                if future.set_running_or_notify_cancel():
                    try:
                        future.set_result(operation())
                    except BaseException as error:
                        future.set_exception(error)
            finally:
                self.jobs.task_done()
                future = operation = None


_STARTUP_POOL = _StartupPool()


class StartupWebSocket(websocket.WebSocket):
    def __init__(self, *, state, **kwargs):
        self._state = state
        self._transport = None
        self._deadline = None
        self._cancelled = threading.Event()
        self._startup_future = None
        super().__init__(**kwargs)
        if not state.set_connection(self):
            raise websocket.WebSocketConnectionClosedException(
                "Incoming worker stopped"
            )

    def check_startup(self):
        if self._cancelled.is_set() or self._state.stopped.is_set():
            raise websocket.WebSocketConnectionClosedException(
                "Incoming worker stopped"
            )
        if self._deadline is not None and time.monotonic() >= self._deadline:
            raise websocket.WebSocketTimeoutException("Socket startup timed out")

    @property
    def sock(self):
        return self._transport

    @sock.setter
    def sock(self, transport):
        self._transport = transport
        if transport is not None:
            try:
                # This assignment happens after DNS/TCP/TLS, before the HTTP
                # upgrade sends headers. Reject any late result without keys.
                self.check_startup()
            except BaseException:
                self.interrupt()
                transport.close()
                self._transport = None
                raise

    def interrupt(self):
        transport = self._transport
        if transport is not None:
            try:
                transport.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def connect(self, url, **options):
        options.pop("state", None)
        if self._startup_future is not None:
            raise websocket.WebSocketException("Socket startup already attempted")
        self._deadline = time.monotonic() + self.gettimeout()
        self.check_startup()

        def establish():
            try:
                self.check_startup()
                return super(StartupWebSocket, self).connect(url, **options)
            finally:
                if self._cancelled.is_set() or self._state.stopped.is_set():
                    self.interrupt()
                    self.shutdown()

        future = self._startup_future = _STARTUP_POOL.submit(establish)
        try:
            while True:
                self.check_startup()
                try:
                    result = future.result(
                        timeout=min(0.05, self._deadline - time.monotonic())
                    )
                except TimeoutError:
                    if future.done():
                        raise
                    continue
                self.check_startup()
                return result
        except BaseException:
            self._cancelled.set()
            future.cancel()
            self.interrupt()
            raise

    def close(self, *args, **kwargs):
        self._cancelled.set()
        if not self.connected:
            self.interrupt()
            self.shutdown()
            return
        return super().close(*args, **kwargs)
