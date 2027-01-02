#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""End-to-end tests for ``AsyncVisdom`` against a real Application.

These drive the actual transport -- ``AsyncHTTPClient`` over a loopback socket
-- so the wire format, the status-code semantics and the concurrency claim are
tested for real rather than against a stub. ``VisdomHTTPTestCase`` gives the
in-process app on an ephemeral port, and ``@gen_test`` runs the coroutine
bodies on that same IOLoop, which is what makes this a true test of the bridge:
one loop serving the requests that the worker threads are blocked on.
"""

import asyncio
import json
import logging
import time

import pytest
import tornado.httpserver
import tornado.routing
import tornado.web
from tornado.testing import bind_unused_port, gen_test

from visdom.async_client import AsyncVisdom, _AsyncTransport

from testutils.http import VisdomHTTPTestCase

pytestmark = pytest.mark.integration


async def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting for the backchannel"
        await asyncio.sleep(0.01)


class AsyncClientTestCase(VisdomHTTPTestCase):
    """Adds a client factory bound to this test's server.

    Every client it hands out is shut down in ``tearDown`` -- the whole client,
    so the backchannel task is awaited and the pool released along with the
    transport, whether or not the test got as far as its own ``shutdown``. It
    has to happen before the base ``tearDown``, which closes the loop that
    ``shutdown`` runs on; an ``addCleanup`` would run after that.
    """

    def setUp(self):
        super().setUp()
        self.clients = []

    def tearDown(self):
        """Shut every client down, then hand back to the server's teardown.

        Each client is released on its own, and the base ``tearDown`` runs
        whatever happened: one client failing to shut down must not leave the
        rest of them, the IOLoop and the temporary ``env_path`` behind for the
        remainder of the run. A failure here is logged rather than raised, so
        the test's own failure stays the one reported.
        """
        try:
            for client in self.clients:
                try:
                    self.io_loop.run_sync(client.shutdown)
                except Exception:
                    logging.exception("Failed to shut an async client down")
        finally:
            self.clients = []
            super().tearDown()

    async def connect(self, **kwargs):
        kwargs.setdefault("raise_exceptions", True)
        client = await AsyncVisdom.create(
            server="http://localhost", port=self.get_http_port(), **kwargs
        )
        self.clients.append(client)
        return client


class TestAsyncVisdomAgainstServer(AsyncClientTestCase):
    @gen_test
    async def test_create_registers_the_env(self):
        client = await self.connect(env="demo")
        assert "demo" in self._app.state
        assert client.client._env_registered is True
        assert client.client._last_post_status == 200

    @gen_test
    async def test_text_creates_a_window_on_the_server(self):
        client = await self.connect()
        win = await client.text("hello", win="w1")
        assert win == "w1"
        assert self.panes("main")["w1"]["content"] == "hello"

    @gen_test
    async def test_line_round_trips_through_the_real_transport(self):
        client = await self.connect()
        win = await client.line(Y=[1.0, 2.0, 3.0], win="plot")
        pane = self.panes("main")[win]
        assert pane["type"] == "plot"
        assert pane["content"]["data"][0]["y"] == [1.0, 2.0, 3.0]

    @gen_test
    async def test_win_exists_reads_the_response_body(self):
        client = await self.connect()
        await client.text("hello", win="w1")
        assert await client.win_exists("w1") is True
        assert await client.win_exists("nope") is False

    @gen_test
    async def test_close_removes_the_window(self):
        client = await self.connect()
        await client.text("hello", win="w1")
        await client.close(win="w1")
        assert "w1" not in self.panes("main")

    @gen_test
    async def test_get_env_list_parses_the_json_response(self):
        client = await self.connect(env="listed")
        assert "listed" in await client.get_env_list()

    @gen_test
    async def test_get_env_state_keeps_a_window_named_error(self):
        client = await self.connect(env="diagnostics")
        assert await client.text("Training error", win="error") == "error"
        state = await client.get_env_state("diagnostics")
        assert state is not None
        assert state["error"]["content"] == "Training error"

        await client.text("Training loss", win="loss")
        state = await client.get_env_state("diagnostics")
        assert set(state) == {"error", "loss"}
        assert await client.get_env_state("missing-env") is None

    @gen_test
    async def test_update_appends_to_an_existing_window(self):
        client = await self.connect()
        win = await client.line(Y=[1.0, 2.0], X=[1.0, 2.0], win="appended")
        await client.line(Y=[3.0], X=[3.0], win=win, update="append")
        assert self.panes("main")[win]["content"]["data"][0]["y"] == [1.0, 2.0, 3.0]

    @gen_test
    async def test_concurrent_plots_all_land(self):
        """Five plots in flight at once on one loop -- the point of the bridge.

        The synchronous client would serialize these; here the loop is serving
        every request while five worker threads wait on their POSTs.
        """
        client = await self.connect()
        wins = await asyncio.gather(
            *[client.text("m%d" % i, win="w%d" % i) for i in range(5)]
        )
        assert sorted(wins) == ["w0", "w1", "w2", "w3", "w4"]
        panes = self.panes("main")
        for i in range(5):
            assert panes["w%d" % i]["content"] == "m%d" % i

    @gen_test
    async def test_more_concurrent_plots_than_workers_all_land(self):
        """Regression guard, against the real transport this time.

        A gather wider than the client's worker pool used to deadlock: the
        proxies ran on asyncio's default executor, which is also where the loop
        resolves hostnames, so a full pool left no thread to resolve the very
        connections the pool was waiting on. Every request then sat until its
        20s connect timeout. Twenty-four calls through a pool of four is a
        batch the old code could not finish at all.
        """
        client = await self.connect(max_concurrency=4)
        wins = await asyncio.gather(
            *[client.text("m%d" % i, win="many%d" % i) for i in range(24)]
        )
        assert len(set(wins)) == 24
        panes = self.panes("main")
        assert all("many%d" % i in panes for i in range(24))

    @gen_test
    async def test_the_loop_serves_requests_while_a_plot_is_blocked(self):
        """A plain ``self.fetch`` completes while a proxied call is in flight.

        This is the guarantee the synchronous client cannot make: its POST owns
        the calling thread outright.
        """
        client = await self.connect()
        plot = asyncio.ensure_future(client.text("slow", win="slow"))
        response = await self.http_client.fetch(
            self.get_url("/env_state"), method="POST", body="{}"
        )
        assert response.code == 200
        await plot

    @gen_test
    async def test_save_persists_the_env_to_disk(self):
        client = await self.connect(env="saved")
        await client.text("hello", win="w1", env="saved")
        await client.save(["saved"])
        with open("%s/saved.json" % self.env_path) as handle:
            assert "w1" in json.load(handle)["jsons"]


class TestAsyncVisdomBackchannel(AsyncClientTestCase):
    """The real handshake, over a real socket, against the real routes."""

    async def push(self, message):
        """What ``forward_to_vis`` does when the browser reports an event."""
        await wait_for(lambda: self._app.sources)
        for source in list(self._app.sources.values()):
            source.write_message(json.dumps(message))

    @gen_test
    async def test_the_websocket_handshake_completes(self):
        client = await self.connect(use_incoming_socket=True)

        assert client.socket_alive is True
        assert len(self._app.sources) == 1

    @gen_test
    async def test_an_event_reaches_a_handler(self):
        client = await self.connect(use_incoming_socket=True)
        seen = []
        client.register_event_handler(seen.append, "w1")

        await client.text("hello", win="w1")
        await self.push({"target": "w1", "eid": "main", "event_type": "Click"})
        await wait_for(lambda: seen)

        assert seen[0]["event_type"] == "Click"

    @gen_test
    async def test_polling_delivers_the_same_events(self):
        """The fallback for deployments that cannot hold a websocket open."""
        client = await self.connect(use_polling=True)
        seen = []
        client.register_event_handler(seen.append, "w1")

        await self.push({"target": "w1", "eid": "main", "event_type": "Click"})
        await wait_for(lambda: seen)

        assert client.socket_alive is True
        assert seen[0]["event_type"] == "Click"

    @gen_test
    async def test_shutdown_drops_the_connection_server_side(self):
        client = await self.connect(use_incoming_socket=True)
        await client.shutdown()
        await wait_for(lambda: not self._app.sources)

        assert self._app.sources == {}


class TestAsyncVisdomAgainstReadonlyServer(AsyncClientTestCase):
    """A refused write has to look exactly like it does for ``requests``."""

    app_kwargs = {"readonly": True}

    @gen_test
    async def test_error_status_returns_the_body_instead_of_raising(self):
        """``requests`` does not raise on 4xx, so neither may the transport:
        ``_send`` is written to hand the response text back to the caller."""
        client = await self.connect()
        result = await client.text("hello", win="w1")
        assert "read" in result.lower()
        assert client.client._last_post_status == 403
        assert "w1" not in self._app.state.get("main", {}).get("jsons", {})

    @gen_test
    async def test_rejected_new_env_leaves_env_registered_false(self):
        """Creating a new env against a readonly server returns 403, so
        ``_env_registered`` must be False, matching the synchronous client."""
        client = await self.connect(env="readonly_new")
        assert client.client._env_registered is False
        assert client.client._last_post_status == 403
        assert "readonly_new" not in self._app.state


class TestAsyncTransportRedirects(VisdomHTTPTestCase):
    """Redirect targets must never receive session cookies or login bodies."""

    def get_app(self):
        app = super().get_app()
        target_port = self.target_port

        class Origin(tornado.web.RequestHandler):
            def post(self):
                if self.request.path == "/events":
                    self.set_status(302)
                    self.set_header(
                        "Location",
                        "http://127.0.0.1:{}/steal".format(target_port),
                    )
                elif self.request.path == "/login302":
                    self.set_status(302)
                    self.set_header(
                        "Location",
                        "http://127.0.0.1:{}/done".format(target_port),
                    )
                elif self.request.path == "/login307":
                    self.set_status(307)
                    self.set_header(
                        "Location",
                        "http://127.0.0.1:{}/steal".format(target_port),
                    )
                elif self.request.path == "/events307":
                    self.set_status(307)
                    self.set_header(
                        "Location",
                        "http://127.0.0.1:{}/steal".format(target_port),
                    )

        app.wildcard_router.rules[0:0] = [
            tornado.routing.Rule(tornado.routing.PathMatches(path), Origin)
            for path in (r"/events", r"/events307", r"/login302", r"/login307")
        ]
        return app

    def setUp(self):
        self.seen = []
        self.target_server = None
        # Bind before super().setUp() so get_app() knows target_port, but
        # attach target_server after super().setUp() installs the test loop.
        self.target_sock, self.target_port = bind_unused_port()
        try:
            super().setUp()
        except Exception:
            self.target_sock.close()
            raise
        self.target_server = tornado.httpserver.HTTPServer(
            tornado.web.Application([(r"/.*", self._make_target_handler())])
        )
        self.target_server.add_socket(self.target_sock)

    def tearDown(self):
        try:
            if self.target_server is not None:
                self.target_server.stop()
            else:
                self.target_sock.close()
        finally:
            super().tearDown()

    def _make_target_handler(self):
        seen = self.seen

        class Target(tornado.web.RequestHandler):
            def get(self):
                seen.append(("GET", self.request.headers.get("Cookie"), None))
                self.write("<html>not logged in</html>")

            def post(self):
                seen.append(
                    (
                        "POST",
                        self.request.headers.get("Cookie"),
                        self.request.body.decode("utf-8"),
                    )
                )
                self.write("<html>not logged in</html>")

        return Target

    @gen_test
    async def test_anonymous_post_still_follows_redirect_to_target(self):
        port = self.get_http_port()
        transport = _AsyncTransport("http://127.0.0.1", port)
        try:
            status, body = await transport._post_response(
                "http://127.0.0.1:{}/events".format(port), "{}"
            )
        finally:
            transport.close()

        assert status == 200
        assert "not logged in" in body
        assert self.seen == [("GET", None, None)]

    @gen_test
    async def test_cookie_authenticated_post_does_not_follow_302_redirect(self):
        port = self.get_http_port()
        transport = _AsyncTransport("http://127.0.0.1", port)
        transport.cookie = "user_password=SECRET_COOKIE"
        try:
            status, _ = await transport._post_response(
                "http://127.0.0.1:{}/events".format(port), "{}"
            )
        finally:
            transport.close()

        assert status == 302
        assert self.seen == []

    @gen_test
    async def test_userinfo_post_does_not_follow_302_or_307_redirects(self):
        port = self.get_http_port()
        for path, expected_status in (("/events", 302), ("/events307", 307)):
            transport = _AsyncTransport("http://alice:secret@127.0.0.1", port)
            try:
                status, _ = await transport._post_response(
                    "http://alice:secret@127.0.0.1:{}{}".format(port, path),
                    "SENSITIVE_BODY",
                )
            finally:
                transport.close()
            assert status == expected_status

        assert self.seen == []

    @gen_test
    async def test_login_does_not_follow_302_or_307_redirects(self):
        port = self.get_http_port()
        for path in ("/login302", "/login307"):
            transport = _AsyncTransport(
                "http://127.0.0.1",
                port,
                base_url=path,
                username="alice",
                password="HASHED_PASSWORD",
            )
            try:
                with pytest.raises(RuntimeError, match="Authentication failed"):
                    await transport._ensure_login()
            finally:
                transport.close()
            assert transport.cookie is None

        assert self.seen == []
