#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors

"""Incoming worker ownership against a real, in-process Visdom server."""

import asyncio
import gc
import json
import multiprocessing
import os
import threading
import weakref

import pytest
from tornado.testing import gen_test

from testutils.http import VisdomHTTPTestCase
from visdom import Visdom

pytestmark = pytest.mark.integration


async def wait_for(predicate, timeout=8):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


def connected_client(port, **options):
    client = Visdom(
        server="http://127.0.0.1", port=port, session_idle_check_interval=0.1, **options
    )
    assert client.socket_alive
    return client


def connect_in_child(port):
    client = connected_client(port)
    assert client.socket_thread.is_alive()


class TestClientSocketLifetime(VisdomHTTPTestCase):
    @gen_test(timeout=20)
    async def test_handler_keeps_client_until_last_target_is_cleared(self):
        client = await asyncio.to_thread(connected_client, self.get_http_port())
        received = threading.Event()
        client.register_event_handler(lambda msg: None, "first")
        client.register_event_handler(lambda msg: received.set(), "second")
        ref = weakref.ref(client)
        worker, reaper = client.socket_thread, client.session_reaper_thread
        try:
            del client
            gc.collect()
            assert ref() is not None
            ref().clear_event_handlers("first")
            gc.collect()
            assert ref() is not None
            source = next(iter(self._app.sources.values()))
            await source.write_message(json.dumps({"target": "second"}))
            await wait_for(received.is_set)
        finally:
            remaining = ref()
            if remaining is not None:
                remaining.clear_event_handlers("first")
                remaining.clear_event_handlers("second")
            del remaining
        gc.collect()
        await wait_for(
            lambda: ref() is None and not worker.is_alive() and not reaper.is_alive()
        )
        await wait_for(lambda: not self._app.sources)

    async def check_reconnect(self, keyed):
        options = (
            {"api_key": "test-key", "workspace": "test-workspace"} if keyed else {}
        )
        client = await asyncio.to_thread(
            connected_client, self.get_http_port(), **options
        )
        received = threading.Event()
        worker = client.socket_thread
        client.register_event_handler(lambda msg: received.set(), "pane")
        try:
            first = next(iter(self._app.sources.values()))
            first.close()
            await wait_for(
                lambda: any(
                    source is not first for source in self._app.sources.values()
                )
            )
            source = next(
                source for source in self._app.sources.values() if source is not first
            )
            if keyed:
                assert source.request.headers["X-API-KEY"] == "test-key"
            await source.write_message(json.dumps({"target": "pane"}))
            await wait_for(received.is_set)
            assert client.socket_thread is worker
        finally:
            client.clear_event_handlers("pane")
        ref = weakref.ref(client)
        del client
        gc.collect()
        await wait_for(lambda: ref() is None and not worker.is_alive())
        await wait_for(lambda: not self._app.sources)

    @gen_test(timeout=20)
    async def test_keyed_reconnect_and_collection(self):
        await self.check_reconnect(keyed=True)

    @gen_test(timeout=20)
    async def test_websocket_reconnect_and_collection(self):
        await self.check_reconnect(keyed=False)

    @gen_test(timeout=15)
    async def test_discarded_polling_client_releases_both_workers(self):
        client = await asyncio.to_thread(
            connected_client,
            self.get_http_port(),
            use_incoming_socket=False,
            use_polling=True,
        )
        ref = weakref.ref(client)
        worker, reaper = client.socket_thread, client.session_reaper_thread
        del client
        gc.collect()
        await wait_for(
            lambda: ref() is None and not worker.is_alive() and not reaper.is_alive()
        )

    @pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
    @gen_test(timeout=25)
    async def test_forked_child_can_start_a_new_incoming_socket(self):
        port = self.get_http_port()
        parent = await asyncio.to_thread(connected_client, port)
        child = multiprocessing.get_context("fork").Process(
            target=connect_in_child, args=(port,)
        )
        child.start()
        try:
            await asyncio.to_thread(child.join, 12)
            assert child.exitcode == 0
            assert parent.socket_alive
        finally:
            if child.is_alive():
                child.kill()
                await asyncio.to_thread(child.join, 3)
            child.close()
