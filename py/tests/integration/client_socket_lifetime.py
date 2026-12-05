#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors
# https://www.apache.org/licenses/LICENSE-2.0

"""Real incoming connections against an in-process Visdom application."""

import asyncio
import gc
import json
import threading
import time
from unittest.mock import patch
import weakref

import pytest
from tornado.testing import gen_test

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

    def start_socket(self, client):
        client.use_socket = True
        client.setup_socket()
        state, worker = client._incoming_socket_state, client.socket_thread
        self.states.append(state)
        self.workers.append(worker)
        return state, worker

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
        assert state.connection.sock.gettimeout() is None
        assert state.connection.sock.sock.gettimeout() is None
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
        assert first_state.connection is not None
        assert second_state.connection is not None
        assert first_state.connection is not second_state.connection

        first_state.close()
        await wait_for(lambda: not first_worker.is_alive())
        assert second_worker.is_alive()
        assert not second_state.stopped.is_set()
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
