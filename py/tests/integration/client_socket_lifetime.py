#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors
# https://www.apache.org/licenses/LICENSE-2.0

"""Real incoming connections against an in-process Visdom application."""

import asyncio
import gc
import json
import socket
import threading
import time
from unittest.mock import patch
import weakref

import pytest
from tornado.testing import gen_test
from tornado.web import RequestHandler

import visdom
from visdom import Visdom
from testutils.http import VisdomHTTPTestCase

pytestmark = pytest.mark.integration


async def wait_for(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "incoming worker did not settle"
        await asyncio.sleep(0.01)


class TestClientSocketLifetime(VisdomHTTPTestCase):
    def setUp(self):
        super().setUp()
        self.clients = weakref.WeakSet()
        self.states = []
        self.workers = []
        self.gates = []
        # These tests isolate the real socket worker. Unit tests cover the
        # independent HTTP session reaper, which has no public stop operation.
        self.reaper_patch = patch.object(
            Visdom, "_start_session_reaper", lambda self: None
        )
        self.reaper_patch.start()

    def tearDown(self):
        async def stop_workers():
            for client in self.clients:
                client.use_socket = False
            for gate in self.gates:
                gate.set()
            for state in self.states:
                state.close()
            # Also close the peer side if a failed state-isolation assertion
            # left a connection unreachable through its worker's state.
            for source in list(self._app.sources.values()):
                source.close()
            for worker in self.workers:
                await asyncio.to_thread(worker.join, 3)
                assert not worker.is_alive(), "test left a socket worker running"

        try:
            self.io_loop.run_sync(stop_workers)
        finally:
            self.reaper_patch.stop()
            super().tearDown()

    async def new_client(self, keyed=False):
        client = await asyncio.to_thread(
            Visdom,
            server="http://127.0.0.1",
            port=self.get_http_port(),
            use_incoming_socket=False,
            api_key="test-key" if keyed else None,
            workspace="test-workspace" if keyed else None,
        )
        self.clients.add(client)
        return client

    def start_socket(self, client, polling=False):
        client.use_socket = True
        client.setup_socket(polling=polling)
        state, worker = client._incoming_socket_state, client.socket_thread
        self.states.append(state)
        self.workers.append(worker)
        return state, worker

    @gen_test(timeout=10)
    async def test_stalled_polling_response_releases_discarded_client(self):
        accepted = threading.Event()
        disconnected = threading.Event()
        release = asyncio.Event()

        class StalledPolling(RequestHandler):
            async def post(self):
                accepted.set()
                await release.wait()

            def on_connection_close(self):
                disconnected.set()
                release.set()

        self._app.add_handlers(r".*$", [(r"/slow/vis_socket_wrap", StalledPolling)])
        client = await self.new_client()
        client.base_url = "/slow"
        reference = weakref.ref(client)
        try:
            with patch.object(visdom, "_POLL_RESPONSE_TIMEOUT", 0.2):
                state, worker = self.start_socket(client, polling=True)
                await wait_for(accepted.is_set)
                del client
                gc.collect()
                assert reference() is None
                await wait_for(lambda: not worker.is_alive())
                await wait_for(disconnected.is_set)
                assert state.stopped.is_set()
        finally:
            release.set()

    async def check_blocked_dns(self, keyed, discarded):
        import websocket._handshake as handshake

        client = await self.new_client(keyed=keyed)
        lookup_started = threading.Event()
        release_lookup = threading.Event()
        self.gates.append(release_lookup)
        original_lookup = socket.getaddrinfo
        original_send = handshake.send
        sent_headers = []

        def blocked_lookup(host, *args, **kwargs):
            if host == "127.0.0.1":
                lookup_started.set()
                if not release_lookup.wait(timeout=5):
                    raise OSError("test lookup was not released")
            return original_lookup(host, *args, **kwargs)

        def observe_send(*args, **kwargs):
            sent_headers.append(args[1])
            return original_send(*args, **kwargs)

        with (
            patch.object(socket, "getaddrinfo", blocked_lookup),
            patch.object(handshake, "send", observe_send),
            patch.object(visdom, "_SOCKET_CONNECT_TIMEOUT", 0.3),
        ):
            state, worker = self.start_socket(client)
            core = None
            try:
                await wait_for(lookup_started.is_set)
                core = state.connection
                if discarded:
                    reference = weakref.ref(client)
                    del client

                    def collected():
                        gc.collect()
                        return reference() is None

                    await wait_for(collected)
                await wait_for(lambda: not worker.is_alive(), timeout=2)
                assert not release_lookup.is_set()
                assert state.stopped.is_set()
                assert not self._app.sources
            finally:
                state.close()
                release_lookup.set()
                if core is not None:
                    future = getattr(core, "_startup_future", None)
                    if future is not None:
                        await wait_for(future.done)
                await wait_for(lambda: not worker.is_alive())
            assert not sent_headers, "a cancelled startup transmitted handshake headers"

    @gen_test(timeout=10)
    async def test_discarded_keyed_client_cancels_dns_before_sending_credentials(self):
        await self.check_blocked_dns(keyed=True, discarded=True)

    @gen_test(timeout=10)
    async def test_discarded_websocket_client_cancels_dns_before_sending_credentials(
        self,
    ):
        await self.check_blocked_dns(keyed=False, discarded=True)

    @gen_test(timeout=10)
    async def test_keyed_startup_deadline_includes_dns(self):
        await self.check_blocked_dns(keyed=True, discarded=False)

    @gen_test(timeout=10)
    async def test_websocket_startup_deadline_includes_dns(self):
        await self.check_blocked_dns(keyed=False, discarded=False)

    @gen_test(timeout=10)
    async def test_real_connection_has_startup_timeout_and_unlimited_idle_reads(self):
        client = await self.new_client()
        client.session.cookies.set("user_password", "test-cookie")
        startup_timeouts = []
        original_connect = visdom.websocket.WebSocket.connect

        def observe_connect(connection, *args, **kwargs):
            startup_timeouts.append(connection.gettimeout())
            return original_connect(connection, *args, **kwargs)

        with patch.object(visdom.websocket.WebSocket, "connect", observe_connect):
            state, worker = self.start_socket(client)
            await wait_for(lambda: client.socket_alive)
        assert startup_timeouts == [visdom._SOCKET_CONNECT_TIMEOUT]
        assert state.connection.gettimeout() is None
        assert state.connection.sock.gettimeout() is None
        source = next(iter(self._app.sources.values()))
        assert source.request.headers["Cookie"] == "user_password=test-cookie"

        received = threading.Event()
        client.register_event_handler(lambda message: received.set(), "test-pane")
        source.write_message(json.dumps({"target": "test-pane", "event_type": "Click"}))
        await wait_for(received.is_set)
        assert worker.is_alive()

    @gen_test(timeout=10)
    async def test_real_socket_thread_exits_after_client_is_garbage_collected(self):
        client = await self.new_client()
        state, worker = self.start_socket(client)
        await wait_for(lambda: client.socket_alive)
        client.register_event_handler(client.close, "unused-pane")
        reference = weakref.ref(client)
        del client

        def collected():
            gc.collect()
            return reference() is None

        await wait_for(collected)
        await wait_for(lambda: not worker.is_alive())
        await wait_for(lambda: not self._app.sources)
        assert state.stopped.is_set()

    async def check_reconnect_and_shutdown(self, keyed):
        client = await self.new_client(keyed=keyed)
        client.session.cookies.set("user_password", "test-cookie")
        received = threading.Event()
        state, worker = self.start_socket(client)
        await wait_for(lambda: state.connected)
        client.register_event_handler(lambda message: received.set(), "test-pane")
        first_connection = state.connection
        first_source = next(iter(self._app.sources.values()))

        # Close the server side after a successful handshake, then let the real
        # client retry loop establish a new connection without setup_socket().
        first_source.close()
        await wait_for(lambda: not state.connected)
        assert client.use_socket
        assert worker.is_alive()
        await wait_for(
            lambda: state.connected and state.connection is not first_connection,
            timeout=6,
        )
        assert client.socket_thread is worker
        assert not state.stopped.is_set()
        assert first_connection.sock is None
        assert state.connection.gettimeout() is None
        assert state.connection.sock.gettimeout() is None
        await wait_for(lambda: len(self._app.sources) == 1)
        source = next(iter(self._app.sources.values()))
        assert source is not first_source
        assert source.request.headers["Cookie"] == "user_password=test-cookie"
        if keyed:
            assert source.request.headers["X-API-KEY"] == "test-key"
            assert source.request.headers["X-Visdom-Workspace"] == "test-workspace"
        source.write_message(json.dumps({"target": "test-pane", "event_type": "Click"}))
        await wait_for(received.is_set)

        reference = weakref.ref(client)
        del client

        def collected():
            gc.collect()
            return reference() is None

        await wait_for(collected)
        await wait_for(lambda: not worker.is_alive())
        await wait_for(lambda: not self._app.sources)
        assert state.stopped.is_set()

    @gen_test(timeout=15)
    async def test_real_websocket_reconnects_and_shuts_down_after_collection(self):
        await self.check_reconnect_and_shutdown(keyed=False)

    @gen_test(timeout=15)
    async def test_real_keyed_socket_reconnects_and_shuts_down_after_collection(self):
        await self.check_reconnect_and_shutdown(keyed=True)

    async def check_repeated_setup(self, keyed):
        client = await self.new_client(keyed=keyed)
        first_entered = threading.Event()
        resume_first = threading.Event()
        self.gates.append(resume_first)
        original_run = visdom._IncomingSocketState.run

        def delayed_run(state, name):
            if not first_entered.is_set():
                first_entered.set()
                assert resume_first.wait(timeout=5)
            original_run(state, name)

        with patch.object(visdom._IncomingSocketState, "run", delayed_run):
            first_state, first_worker = self.start_socket(client)
            await wait_for(first_entered.is_set)
            second_state, second_worker = self.start_socket(client)
            await wait_for(lambda: len(self._app.sources) == 1)
            resume_first.set()
            await wait_for(lambda: len(self._app.sources) == 2)
            await wait_for(
                lambda: first_state.connection is not None
                and second_state.connection is not None
            )
            await wait_for(lambda: first_state.connected and second_state.connected)
        assert first_state.connection is not None
        assert second_state.connection is not None
        assert first_state.connection is not second_state.connection

        first_state.close()
        await wait_for(lambda: not first_worker.is_alive())
        assert second_worker.is_alive()
        assert not second_state.stopped.is_set()
        assert client.socket_alive
        assert client.use_socket
        await wait_for(lambda: len(self._app.sources) == 1)

        reference = weakref.ref(client)
        del client

        def collected():
            gc.collect()
            return reference() is None

        await wait_for(collected)
        await wait_for(lambda: not second_worker.is_alive())
        await wait_for(lambda: not self._app.sources)

    @gen_test(timeout=10)
    async def test_repeated_keyed_setup_keeps_each_workers_original_state(self):
        await self.check_repeated_setup(keyed=True)

    @gen_test(timeout=10)
    async def test_repeated_websocket_setup_keeps_each_workers_original_state(self):
        await self.check_repeated_setup(keyed=False)
