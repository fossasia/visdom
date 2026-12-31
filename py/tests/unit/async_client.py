#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for ``AsyncVisdom`` and its transport.

Nothing here binds a socket. The client is built with a recording transport
handed to ``AsyncVisdom.create``, so the full construction path -- worker
thread, opening POST to ``/env/<eid>``, proxying -- runs while the wire is a
list of tuples. The transport's own request building and error translation are
checked directly, without a loop.

Coroutine bodies run under ``tornado.testing.AsyncTestCase`` + ``@gen_test``;
the suite has no pytest-asyncio and tornado's own harness is already the
pattern used by the handler tests.
"""

import asyncio
import contextlib
import errno
import inspect
import json
import ssl
import threading
import time
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest
import requests
import tornado.testing
from tornado.httpclient import AsyncHTTPClient, HTTPClientError, HTTPRequest
from tornado.simple_httpclient import HTTPTimeoutError
from tornado.testing import gen_test

from visdom import async_client, REFUSED_STATUSES, ServerError, Visdom
from visdom.async_client import (
    AsyncVisdom,
    DEFAULT_MAX_CONCURRENCY,
    _AsyncPolling,
    _AsyncTransport,
    _AsyncWebSocket,
    _as_requests_error,
    _BridgedVisdom,
    _Call,
    _Construction,
    _extract_cookie,
    _PROXIED,
)

pytestmark = pytest.mark.unit


class RecordingTransport(object):
    """Stands in for ``_AsyncTransport``: records posts, answers canned text."""

    def __init__(self, response=""):
        self.calls = []
        self.response = response
        self.closed = False
        self.server = "http://localhost"
        self.port = 8097
        self.base_url = ""

    async def post(self, url, data=None):
        self.calls.append((url, data))
        if callable(self.response):
            return self.response(url, data)
        return self.response

    async def _ensure_login(self):
        """No credentials to exchange; the backchannel calls it regardless."""

    def websocket_request(self):
        return HTTPRequest("ws://localhost:8097/vis_socket")

    def close(self):
        self.closed = True

    @property
    def endpoints(self):
        """Just the path of each recorded call, in order."""
        return [url.split("8097", 1)[-1] for url, _ in self.calls]


@contextlib.contextmanager
def _pool_spy(occupy=None):
    """Hand out the pools ``create`` builds, which a cancelled one never returns.

    With ``occupy`` set the pool has a single worker and that worker is already
    busy, so the queued build stays queued: that is how the not-yet-started
    branch is reached without racing the pool.
    """
    pools = []
    original = async_client.ThreadPoolExecutor

    def spy(*args, **kwargs):
        if occupy is None:
            pool = original(*args, **kwargs)
        else:
            pool = original(max_workers=1)
            pool.submit(occupy.wait)
        pools.append(pool)
        return pool

    async_client.ThreadPoolExecutor = spy
    try:
        yield pools
    finally:
        async_client.ThreadPoolExecutor = original


async def wait_until(predicate, message, timeout=5):
    """Poll ``predicate`` -- for work a worker thread hands back to the loop."""
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, message
        await asyncio.sleep(0.01)


async def make_client(transport=None, **kwargs):
    """An ``AsyncVisdom`` wired to a recording transport instead of a server."""
    transport = RecordingTransport() if transport is None else transport
    kwargs.setdefault("raise_exceptions", False)
    client = await AsyncVisdom.create(transport=transport, **kwargs)
    return client, transport


# ----------------------------------------------------------------- cancelling --


def test_a_call_cancels_the_post_it_is_attached_to():
    call = _Call()
    future = _FakeFuture()
    assert call.attach(future) is False
    call.cancel()
    assert future.cancelled is True


def test_a_call_cancelled_first_cancels_the_post_that_arrives_after():
    """The cancel can land between the worker's check and its submit, so the
    flag has to outlive the request that was not there to receive it."""
    call = _Call()
    call.cancel()
    assert call.attach(_FakeFuture()) is True


def test_a_settled_post_is_not_cancelled_by_a_later_cancel():
    """``detach`` runs when a POST returns; the next one has not been made yet,
    so there is nothing for the cancel to reach until it is."""
    call = _Call()
    future = _FakeFuture()
    call.attach(future)
    call.detach()
    call.cancel()
    assert future.cancelled is False


def test_construction_leaves_the_release_to_a_worker_still_running():
    """``run_in_executor`` cannot interrupt it, so a ``create`` cancelled now
    would release a transport the worker has not built yet."""
    state = _Construction()
    inner = object()
    state.publish(inner)
    assert state.abandon() is None
    assert state.finish() is True


def test_construction_leaves_the_release_to_the_canceller_when_the_worker_won():
    """The other order: the client was fully built a moment before the cancel,
    and the worker is gone by the time anyone knows it is unwanted."""
    state = _Construction()
    inner = object()
    state.publish(inner)
    assert state.finish() is False
    assert state.abandon() is inner


def test_construction_releases_nothing_when_nobody_cancels():
    state = _Construction()
    state.publish(object())
    assert state.finish() is False


class _FakeFuture(object):
    def __init__(self):
        self.cancelled = False

    def cancel(self):
        self.cancelled = True


# ------------------------------------------------------------------ transport --


def test_extract_cookie_finds_the_named_cookie():
    response = _FakeResponse(
        set_cookie=[
            "other=1; Path=/",
            'user_password="abc|123"; expires=Fri; Path=/',
        ]
    )
    assert _extract_cookie(response, "user_password") == 'user_password="abc|123"'


def test_extract_cookie_returns_none_when_absent():
    assert (
        _extract_cookie(_FakeResponse(set_cookie=["other=1"]), "user_password") is None
    )


def test_ssl_failures_translate_to_the_requests_ssl_error():
    """``_send`` matches on ``requests.exceptions.SSLError`` to print the
    mkcert hint, so a tornado TLS failure has to arrive as that type."""
    translated = _as_requests_error(ssl.SSLCertVerificationError("bad cert"))
    assert isinstance(translated, requests.exceptions.SSLError)


def test_timeouts_translate_to_the_requests_timeout():
    translated = _as_requests_error(HTTPTimeoutError("Timeout while connecting"))
    assert isinstance(translated, requests.exceptions.Timeout)


def test_other_transport_failures_translate_to_a_connection_error():
    translated = _as_requests_error(HTTPClientError(599, "Stream closed"))
    assert isinstance(translated, requests.exceptions.ConnectionError)
    assert isinstance(
        _as_requests_error(ConnectionRefusedError("nope")),
        requests.exceptions.ConnectionError,
    )


def test_request_bounds_both_the_connect_and_the_request():
    """20s each way: a hung read holds one of only ``max_concurrency`` workers,
    so unlike the sync client's ``timeout=(20, None)`` the read is bounded too.
    """
    transport = _AsyncTransport("http://localhost", 8097)
    request = transport._request("http://localhost:8097/events", "{}")
    assert request.method == "POST"
    assert request.body == b"{}"
    assert request.connect_timeout == 20.0
    assert request.request_timeout == 20.0


def test_request_carries_the_login_cookie_once_set():
    transport = _AsyncTransport("http://localhost", 8097, username="u", password="p")
    assert "Cookie" not in transport._request("http://x", "").headers
    transport.cookie = "user_password=abc"
    request = transport._request("http://x", "")
    assert request.headers["Cookie"] == "user_password=abc"


def test_ssl_verify_string_becomes_a_ca_bundle():
    transport = _AsyncTransport("https://localhost", 8097, ssl_verify="/tmp/ca.pem")
    assert transport._request("https://x", "").ca_certs == "/tmp/ca.pem"


def test_max_clients_defaults_to_the_shared_concurrency_limit():
    assert _AsyncTransport("http://localhost", 8097).max_clients == (
        DEFAULT_MAX_CONCURRENCY
    )


def test_ssl_verify_false_disables_validation():
    transport = _AsyncTransport("https://localhost", 8097, ssl_verify=False)
    assert transport._request("https://x", "").validate_cert is False


class _FakeResponse(object):
    def __init__(self, set_cookie=(), code=200, body=b"", reason=""):
        self.code = code
        self.body = body
        self.reason = reason
        self.headers = _FakeHeaders(list(set_cookie))


class _FakeHeaders(object):
    def __init__(self, cookies):
        self._cookies = cookies

    def get_list(self, name):
        return self._cookies if name == "Set-Cookie" else []


# ----------------------------------------------------------------- allowlist --


def test_allowlist_covers_every_public_visdom_method_but_the_socket_ones():
    """A method added to ``Visdom`` should not join the async API by accident,
    and one removed from it should not linger here."""
    import inspect

    from visdom import Visdom

    public = {
        name
        for name, value in inspect.getmembers(Visdom)
        if not name.startswith("_") and inspect.isfunction(value)
    }
    assert _PROXIED - public == set()
    # 'show' is deliberately not proxied: it builds an iframe for a notebook
    # cell out of attributes the client already holds, so there is no wire hop
    # to put on the thread pool and awaiting it would only make a display
    # helper harder to call. AsyncVisdom therefore does not answer to it.
    assert public - _PROXIED == {
        "register_event_handler",
        "clear_event_handlers",
        "setup_socket",
        "setup_polling",
        "show",
    }


# -------------------------------------------------------------------- client --


class TestAsyncVisdomConstruction(tornado.testing.AsyncTestCase):
    @gen_test
    async def test_create_posts_the_env_once(self):
        """``Visdom.__init__`` announces the env; the bridge must carry it."""
        _, transport = await make_client(env="demo")
        assert transport.endpoints == ["/env/demo"]

    @gen_test
    async def test_create_defaults_the_preflight_off(self):
        """New code against a server that understands ``layout_create``, so an
        append costs one POST rather than two. Opt back in for an old server."""
        client, _ = await make_client()
        assert client.client.use_preflight_checks is False
        opted_in, _ = await make_client(use_preflight_checks=True)
        assert opted_in.client.use_preflight_checks is True

    @gen_test
    async def test_create_defaults_the_backchannel_off(self):
        """Unlike ``Visdom``: an async caller who never registers a handler
        should not pay for a held-open connection and an events thread."""
        client, _ = await make_client()
        assert client.use_socket is False
        assert client.client._backchannel is None

    @gen_test
    async def test_create_rejects_proxies(self):
        with pytest.raises(NotImplementedError, match="prox"):
            await AsyncVisdom.create(
                transport=RecordingTransport(), proxies={"http": "localhost:3128"}
            )

    @gen_test
    async def test_a_failed_construction_closes_the_transport(self):
        """``create`` is the only one who can: the caller never sees the object.

        ``Visdom.__init__`` POSTs, and that POST is what builds the private
        ``AsyncHTTPClient``. When the announcement is refused -- a bad login, a
        rejected env -- the half-built bridge is discarded with a live transport
        still attached, and no wrapper exists to call ``shutdown()`` on.
        """

        class FailingTransport(RecordingTransport):
            async def post(self, url, data=None):
                self.calls.append((url, data))
                raise requests.exceptions.ConnectionError("refused")

        transport = FailingTransport()
        with pytest.raises(ConnectionError):
            await AsyncVisdom.create(transport=transport, raise_exceptions=True)
        assert transport.closed is True

    @gen_test
    async def test_a_cancelled_construction_cancels_the_opening_post(self):
        """A cancel arrives while the worker is still inside the POST.

        ``wait_for``, a task group unwinding, a plain ``task.cancel()``: they
        all resume ``create`` while ``Visdom.__init__`` is parked on the
        announcement of the env, and ``run_in_executor`` cannot interrupt that
        worker. Without the cancel reaching the request, the thread stays there
        until ``REQUEST_TIMEOUT`` -- 20s of a pool the caller has already given
        up on.
        """
        started = asyncio.Event()
        cancelled = asyncio.Event()

        class HangingTransport(RecordingTransport):
            async def post(self, url, data=None):
                self.calls.append((url, data))
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

        task = asyncio.ensure_future(AsyncVisdom.create(transport=HangingTransport()))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(cancelled.wait(), timeout=5)

    @gen_test
    async def test_a_cancelled_construction_releases_what_it_built(self):
        """The cancelled ``create`` returns no object, so nobody else can.

        The worker is still building when the cancel lands, and what it goes on
        to build -- the transport, its ``AsyncHTTPClient``, the pool it all runs
        on -- reaches no caller: there is no wrapper to call ``shutdown`` on.
        Whichever side finishes last has to release it.
        """
        started = asyncio.Event()

        class HangingTransport(RecordingTransport):
            async def post(self, url, data=None):
                self.calls.append((url, data))
                started.set()
                await asyncio.Event().wait()

        transport = HangingTransport()
        with _pool_spy() as pools:
            task = asyncio.ensure_future(AsyncVisdom.create(transport=transport))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await wait_until(
            lambda: transport.closed,
            "the cancelled construction stranded its transport",
        )
        await wait_until(
            lambda: pools[0]._shutdown,
            "the cancelled construction stranded its worker pool",
        )

    @gen_test
    async def test_a_construction_cancelled_before_its_worker_starts_is_released(self):
        """The other branch: the cancel beats the worker to the build.

        Nothing was constructed and nothing ever will be, so there is no worker
        to hand the release to -- and the pool ``create`` made for it is
        visible to nobody else. This is the one case the loop has to clean up
        on the spot.
        """
        blocked = threading.Event()
        transport = RecordingTransport()
        with _pool_spy(occupy=blocked) as pools:
            task = asyncio.ensure_future(AsyncVisdom.create(transport=transport))
            await asyncio.sleep(0)  # let ``create`` queue its build
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            blocked.set()
        assert transport.calls == [], "the build ran after being cancelled"
        assert pools[0]._shutdown is True, "the cancelled create stranded its pool"

    @gen_test
    async def test_no_session_reaper_thread_is_started(self):
        """There is no ``requests`` session here, so reaping one is pointless
        -- and a daemon thread per client would be a leak."""
        client, _ = await make_client()
        assert not hasattr(client.client, "session_reaper_thread")

    @gen_test
    async def test_create_records_rejected_env_registration_status(self):
        """A 4xx response to the opening ``/env/<eid>`` POST must leave
        ``_env_registered`` False, matching the synchronous client."""

        class _FakeResponse:
            code = 403
            body = b'{"success": false, "error": "readonly"}'

        transport = _AsyncTransport("http://localhost", 8097)

        async def _fake_fetch(_request):
            return _FakeResponse()

        transport._fetch = _fake_fetch
        client = await AsyncVisdom.create(transport=transport, raise_exceptions=False)
        try:
            assert client.client._env_registered is False
            assert client.client._last_post_status == 403
        finally:
            await client.shutdown()

    @gen_test
    async def test_worker_thread_sees_response_status_and_logs_refusal_once(self):
        """``_handle_post`` records ``_last_response_status`` on the worker
        thread that ran the call, and logs each distinct refusal only once."""

        class _FakeResponse:
            def __init__(self, code, body):
                self.code = code
                self.body = body

        responses = iter(
            [
                _FakeResponse(200, b"ok"),
                _FakeResponse(403, b'{"success": false, "error": "readonly"}'),
            ]
        )
        transport = _AsyncTransport("http://localhost", 8097)

        async def _fake_fetch(_request):
            return next(responses)

        transport._fetch = _fake_fetch
        seen_on_worker = []

        client = await AsyncVisdom.create(transport=transport, raise_exceptions=False)
        try:
            assert client.client._env_registered is True
            assert client.client._last_post_status == 200
            orig_send = client.client._send

            def _capture_status(*args, **kwargs):
                result = orig_send(*args, **kwargs)
                seen_on_worker.append(
                    (
                        threading.current_thread().ident,
                        client.client._last_response_status,
                        client.client._last_post_status,
                    )
                )
                return result

            client.client._send = _capture_status
            loop_tid = threading.current_thread().ident
            with patch("visdom.logger.warning") as warn:
                await client.text("hello", win="w1")
            assert len(seen_on_worker) == 1
            worker_tid, resp_status, post_status = seen_on_worker[0]
            assert worker_tid != loop_tid
            assert resp_status == 403
            assert post_status == 403
            assert warn.call_count == 1
        finally:
            await client.shutdown()

    @gen_test
    async def test_transport_subclass_post_override_is_preserved(self):
        """A custom ``_AsyncTransport`` subclass overriding ``post()`` keeps
        running its override instead of being bypassed by ``_post_response``."""

        class _CustomTransport(_AsyncTransport):
            async def post(self, url, data=None):
                return "custom-body"

        transport = _CustomTransport("http://localhost", 8097)
        client = await AsyncVisdom.create(transport=transport, raise_exceptions=False)
        try:
            assert await client.text("hello", win="w1") == "custom-body"
        finally:
            await client.shutdown()

    @gen_test
    async def test_transport_instance_post_override_is_preserved(self):
        """An instance-level ``transport.post`` override is also preserved."""
        transport = _AsyncTransport("http://localhost", 8097)

        async def _custom_post(url, data=None):
            return "instance-body"

        transport.post = _custom_post
        client = await AsyncVisdom.create(transport=transport, raise_exceptions=False)
        try:
            assert await client.text("hello", win="w1") == "instance-body"
        finally:
            await client.shutdown()

    @gen_test
    async def test_custom_on_refusal_callback_runs_on_loop_without_duplicate_log(self):
        """An injected ``_AsyncTransport`` with a custom ``on_refusal``
        callback runs on the event-loop thread, does not duplicate refusal
        logging via ``_note_refusal``, and still records worker status."""

        class _FakeResponse:
            code = 403
            body = b'{"success": false, "error": "readonly"}'

        loop_tid = threading.current_thread().ident
        recorded = []
        transport = _AsyncTransport("http://localhost", 8097)
        transport.on_refusal = lambda code, body: recorded.append(
            (threading.current_thread().ident, code, body)
        )

        async def _fake_fetch(_request):
            return _FakeResponse()

        transport._fetch = _fake_fetch
        with patch("visdom.logger.warning") as warn:
            client = await AsyncVisdom.create(
                transport=transport, raise_exceptions=False
            )
            try:
                assert recorded == [
                    (loop_tid, 403, '{"success": false, "error": "readonly"}')
                ]
                assert client.client._env_registered is False
                assert client.client._last_post_status == 403
                refusal_warnings = [
                    c for c in warn.call_args_list if "refused" in str(c)
                ]
                assert refusal_warnings == []
            finally:
                await client.shutdown()


class TestTransportHTTPClient(tornado.testing.AsyncTestCase):
    @gen_test
    async def test_max_clients_reaches_the_http_client(self):
        """Built lazily because an ``AsyncHTTPClient`` binds to its loop."""
        transport = _AsyncTransport("http://localhost", 8097, max_clients=3)
        assert transport.client.max_clients == 3

    @gen_test
    async def test_the_http_client_is_a_private_instance(self):
        """``AsyncHTTPClient()`` hands back a per-loop singleton; closing that
        on shutdown would break every other user of the loop."""
        transport = _AsyncTransport("http://localhost", 8097)
        assert transport.client is not AsyncHTTPClient()
        transport.close()


class TestTransportLogin(tornado.testing.AsyncTestCase):
    """A configured ``username`` makes the login the first thing that touches
    the network, so it is where an unreachable server is met first."""

    @staticmethod
    def _failing(error):
        transport = _AsyncTransport(
            "http://localhost", 8097, username="u", password="p"
        )

        async def _fetch(request):
            raise error

        transport._fetch = _fetch
        return transport

    @gen_test
    async def test_a_refused_login_arrives_as_a_requests_connection_error(self):
        """``_send`` matches ``requests`` exceptions by type. A tornado error
        escaping the login would skip ``raise_exceptions`` and crash the call
        that the sync client answers with ``False``."""
        transport = self._failing(ConnectionRefusedError("nope"))
        with pytest.raises(requests.exceptions.ConnectionError):
            await transport._ensure_login()

    @gen_test
    async def test_a_login_tls_failure_keeps_the_ssl_type(self):
        """``_send`` prints the mkcert hint only for ``requests`` SSLError."""
        transport = self._failing(ssl.SSLCertVerificationError("bad cert"))
        with pytest.raises(requests.exceptions.SSLError):
            await transport._ensure_login()

    @gen_test
    async def test_a_login_timeout_keeps_the_timeout_type(self):
        transport = self._failing(HTTPTimeoutError("Timeout while connecting"))
        with pytest.raises(requests.exceptions.Timeout):
            await transport._ensure_login()

    @gen_test
    async def test_a_rejected_password_still_raises_authentication_failed(self):
        """Only transport failures are translated: a served 403 is a real
        credential error and the sync client raises there too."""
        transport = _AsyncTransport(
            "http://localhost", 8097, username="u", password="p"
        )

        async def _fetch(request):
            return _FakeResponse(code=403)

        transport._fetch = _fetch
        with pytest.raises(RuntimeError, match="Authentication failed"):
            await transport._ensure_login()

    @staticmethod
    def _logging_in(server):
        """A transport whose login succeeds and hands back a cookie."""
        transport = _AsyncTransport(server, 8097, username="u", password="p")

        async def _fetch(request):
            return _FakeResponse(set_cookie=["user_password=abc; Path=/"])

        transport._fetch = _fetch
        return transport

    @gen_test
    async def test_an_unencrypted_login_warns_that_the_cookie_is_readable(self):
        """The cookie this returns is replayed on every POST and on the
        backchannel handshake, whose ``ws://`` scheme comes off the same url.
        None of that is encrypted, and nothing else tells the caller so."""
        transport = self._logging_in("http://example.com")
        with patch.object(async_client.logger, "warning") as warned:
            await transport._ensure_login()

        assert warned.call_count == 1
        assert "unencrypted" in warned.call_args[0][0]

    @gen_test
    async def test_the_insecure_login_warning_is_not_repeated(self):
        """One line per client, not one per reconnect: the backchannel calls
        ``_ensure_login`` again on every session it opens."""
        transport = self._logging_in("http://example.com")
        with patch.object(async_client.logger, "warning") as warned:
            await transport._ensure_login()
            transport.cookie = None
            await transport._ensure_login()

        assert warned.call_count == 1

    @gen_test
    async def test_an_https_login_does_not_warn(self):
        transport = self._logging_in("https://example.com")
        with patch.object(async_client.logger, "warning") as warned:
            await transport._ensure_login()

        assert warned.call_args_list == []

    @gen_test
    async def test_a_loopback_login_does_not_warn(self):
        """The usual visdom deployment. Nothing leaves the machine, so there is
        nothing on the path to read it."""
        for server in ("http://localhost", "http://127.0.0.1", "http://[::1]"):
            transport = self._logging_in(server)
            with patch.object(async_client.logger, "warning") as warned:
                await transport._ensure_login()

            assert warned.call_args_list == [], server

    @gen_test
    async def test_an_anonymous_client_does_not_warn(self):
        """No credentials are exchanged without a username, so there is no
        cookie to leak."""
        transport = self._logging_in("http://example.com")
        transport.username = None
        with patch.object(async_client.logger, "warning") as warned:
            await transport._ensure_login()

        assert warned.call_args_list == []

    @gen_test
    async def test_a_failed_login_does_not_retry_as_an_unauthenticated_post(self):
        """``post`` retries a recycled connection, but the login must not be
        swept into that retry: the second attempt would carry no cookie."""
        transport = self._failing(ConnectionRefusedError("nope"))
        transport._connected = True
        with pytest.raises(requests.exceptions.ConnectionError):
            await transport.post("http://localhost:8097/events", "{}")


class TestAsyncVisdomProxying(tornado.testing.AsyncTestCase):
    @gen_test
    async def test_plot_methods_are_coroutines_returning_the_window_id(self):
        client, transport = await make_client()
        win = await client.text("hello", win="w1")
        assert win == ""  # the recording transport's canned body
        assert transport.endpoints[-1] == "/events"

    @gen_test
    async def test_payload_matches_the_sync_client(self):
        """The plot bodies are the untouched synchronous ones, so the bytes on
        the wire have to be identical -- that is the whole point of the bridge."""
        import json

        client, transport = await make_client()
        await client.text("hello", win="w1", env="e1")
        _, data = transport.calls[-1]
        payload = json.loads(data)
        assert payload["win"] == "w1"
        assert payload["eid"] == "e1"
        assert payload["data"][0]["content"] == "hello"

    @gen_test
    async def test_proxy_keeps_the_wrapped_name_and_docstring(self):
        client, _ = await make_client()
        assert client.line.__name__ == "line"
        assert client.line.__doc__ == type(client.client).line.__doc__

    @gen_test
    async def test_unknown_attributes_raise_attribute_error(self):
        client, _ = await make_client()
        with pytest.raises(AttributeError):
            client.not_a_method

    @gen_test
    async def test_private_attributes_are_not_proxied(self):
        """``__getattr__`` must reject private names before touching
        ``self._inner``, or a missing ``_inner`` recurses forever."""
        client, _ = await make_client()
        with pytest.raises(AttributeError):
            client._send

    @gen_test
    async def test_dir_advertises_the_proxied_methods(self):
        client, _ = await make_client()
        assert "line" in dir(client)
        assert "scatter" in dir(client)

    @gen_test
    async def test_env_is_readable_and_writable(self):
        client, transport = await make_client(env="one")
        assert client.env == "one"
        client.env = "two"
        await client.text("hi")
        import json

        assert json.loads(transport.calls[-1][1])["eid"] == "two"

    @gen_test
    async def test_env_list_and_win_data_pass_through(self):
        client, _ = await make_client(env="one")
        assert client.env_list == client.client.env_list
        assert client.win_data is client.client.win_data
        assert client.offline is False


class TestAsyncVisdomConcurrency(tornado.testing.AsyncTestCase):
    @gen_test
    async def test_gather_runs_calls_concurrently(self):
        client, transport = await make_client()
        await asyncio.gather(*[client.text("m", win="w%d" % i) for i in range(5)])
        assert len(transport.calls) == 6  # the env announcement plus five texts

    @gen_test
    async def test_the_event_loop_stays_free_while_a_call_is_in_flight(self):
        """The bridge blocks the worker thread, never the loop.

        The gate is only opened by a coroutine scheduled after the plot call
        starts, so if ``_handle_post`` blocked the loop this would deadlock and
        time out rather than fail an assertion.
        """
        gate = asyncio.Event()

        class GatedTransport(RecordingTransport):
            async def post(self, url, data=None):
                self.calls.append((url, data))
                if self.calls[1:]:  # let construction through unhindered
                    await gate.wait()
                return ""

        client, transport = await make_client(GatedTransport())
        task = asyncio.ensure_future(client.text("hello"))
        await asyncio.sleep(0)
        gate.set()
        await task
        assert len(transport.calls) == 2

    @gen_test
    async def test_calls_run_on_the_clients_own_thread_pool(self):
        """Not ``asyncio.to_thread``: see the deadlock guarded below."""
        client, _ = await make_client()
        client.client.text = lambda *a, **kw: threading.current_thread().name
        assert (await client.text("x")).startswith("visdom-async-client")

    @gen_test
    async def test_more_calls_than_workers_all_complete(self):
        """The regression guard for the default-executor deadlock.

        asyncio resolves hostnames on the default executor. While the proxies
        used ``asyncio.to_thread``, a gather wider than that pool left no
        thread for ``getaddrinfo``, and every request in the batch hung until
        its connect timeout instead of finishing. A private pool cannot starve
        the loop's own resolver, so a batch far wider than the pool is fine.
        """
        client, transport = await make_client(max_concurrency=2)
        await asyncio.gather(*[client.text("m", win="w%d" % i) for i in range(20)])
        assert len(transport.calls) == 21

    @gen_test
    async def test_max_concurrency_sizes_the_pool_and_the_http_client(self):
        """One knob has to move both, or requests queue inside tornado with
        their connect timeout already running."""
        client, _ = await make_client(max_concurrency=3)
        assert client._executor._max_workers == 3
        assert client.client._max_clients == 3


class TestAsyncVisdomErrors(tornado.testing.AsyncTestCase):
    @gen_test
    async def test_connection_errors_keep_the_sync_return_false_contract(self):
        """``_send`` swallows ``requests`` errors when ``raise_exceptions`` is
        False. Translating tornado failures into ``requests`` types is what
        keeps that behavior identical for async callers."""

        class FailingTransport(RecordingTransport):
            async def post(self, url, data=None):
                raise requests.exceptions.ConnectionError("down")

        client, _ = await make_client(FailingTransport(), raise_exceptions=False)
        assert await client.text("hello") is False

    @gen_test
    async def test_connection_errors_raise_when_asked_to(self):
        class FailingTransport(RecordingTransport):
            def __init__(self):
                super().__init__()
                self.first = True

            async def post(self, url, data=None):
                if self.first:  # construction has to succeed
                    self.first = False
                    return ""
                raise requests.exceptions.ConnectionError("down")

        client, _ = await make_client(FailingTransport(), raise_exceptions=True)
        with pytest.raises(ConnectionError):
            await client.text("hello")

    @gen_test
    async def test_ssl_errors_still_produce_the_certificate_hint(self):
        class SSLFailingTransport(RecordingTransport):
            def __init__(self):
                super().__init__()
                self.first = True

            async def post(self, url, data=None):
                if self.first:
                    self.first = False
                    return ""
                raise requests.exceptions.SSLError("bad cert")

        client, _ = await make_client(SSLFailingTransport(), raise_exceptions=True)
        with pytest.raises(ConnectionError, match="ssl_verify=False"):
            await client.text("hello")

    @staticmethod
    def _answering_transport():
        """A real transport whose server answers ``transport.answer``."""
        transport = _AsyncTransport("http://localhost", 8097)
        transport.answer = (200, b"")

        async def _fetch(request):
            code, body = transport.answer
            return _FakeResponse(
                code=code, body=body, reason="experiment 'a' is finished"
            )

        transport._fetch = _fetch
        return transport

    @gen_test
    async def test_server_errors_raise_when_asked_to(self):
        transport = self._answering_transport()
        client, _ = await make_client(transport, raise_exceptions=True)
        transport.answer = (409, b"<html>")
        with pytest.raises(ServerError, match="409 experiment 'a' is finished"):
            await client.log_metrics({"acc": 0.1}, step=2)

    @gen_test
    async def test_server_errors_keep_returning_the_page_otherwise(self):
        transport = self._answering_transport()
        client, _ = await make_client(transport, raise_exceptions=False)
        transport.answer = (409, b"<html>")
        assert await client.log_metrics({"acc": 0.1}, step=2) == "<html>"

    @gen_test
    async def test_a_refusal_never_raises_even_when_asked_to(self):
        transport = self._answering_transport()
        client, _ = await make_client(transport, raise_exceptions=True)
        for status in REFUSED_STATUSES:
            transport.answer = (status, b'{"detail": "read-only key"}')
            assert await client.text("hi", win="w") == '{"detail": "read-only key"}'

    @gen_test
    async def test_a_refusal_is_delivered_once_and_other_errors_raise(self):
        """To the client's own handler or a custom callback, never to both."""
        for custom in (False, True):
            transport = self._answering_transport()
            delivered = []
            if custom:
                transport.on_refusal = lambda code, body: delivered.append(code)
            client, _ = await make_client(transport, raise_exceptions=True)
            delivered.clear()
            with patch("visdom.logger.warning") as warn:
                for status in REFUSED_STATUSES:
                    transport.answer = (status, b"refused")
                    assert await client.text("hi", win="w") == "refused"
                    assert client.client._last_post_status == status
                transport.answer = (409, b"<html>")
                with pytest.raises(ServerError):
                    await client.text("hi", win="w")
            assert delivered == ([*REFUSED_STATUSES, 409] if custom else [])
            assert warn.call_count == (0 if custom else len(REFUSED_STATUSES))

    @gen_test
    async def test_a_raised_status_is_recorded_for_the_calling_thread(self):
        transport = self._answering_transport()
        client, _ = await make_client(transport, raise_exceptions=True)
        transport.answer = (409, b"<html>")
        seen = []

        def log(viz):
            with pytest.raises(ServerError):
                viz.text("hi", win="w")
            seen.append((viz._last_response_status, viz._last_post_status))

        await self.io_loop.run_in_executor(None, log, client.client)
        assert seen == [(409, 409)]

    @gen_test
    async def test_clients_sharing_a_transport_keep_their_own_setting(self):
        """The other client posts while this one still awaits its answer."""
        transport = self._answering_transport()
        raising, _ = await make_client(transport, raise_exceptions=True)
        quiet, _ = await make_client(transport, raise_exceptions=False)
        transport.answer = (409, b"<html>")
        both, answer = asyncio.Event(), transport._fetch
        waiting = []

        async def _fetch(request):
            waiting.append(request)
            if len(waiting) == 2:
                both.set()
            await both.wait()
            return await answer(request)

        transport._fetch = _fetch
        for first, second in ((raising, quiet), (quiet, raising)):
            waiting.clear()
            both.clear()
            calls = {first: asyncio.ensure_future(first.text("hi", win="w"))}
            await wait_until(lambda: waiting, "the first request never started")
            calls[second] = asyncio.ensure_future(second.text("hi", win="w"))
            assert await calls[quiet] == "<html>"
            with pytest.raises(ServerError):
                await calls[raising]

    @gen_test
    async def test_check_connection_is_false_rather_than_raising(self):
        transport = self._answering_transport()
        client, _ = await make_client(
            transport, raise_exceptions=True, use_incoming_socket=False
        )
        transport.answer = (200, b"false")
        assert await client.check_connection() is True
        transport.answer = (502, b"<html>")
        assert await client.check_connection() is False

    @gen_test
    async def test_create_raises_connection_error_for_an_error_status(self):
        transport = self._answering_transport()
        transport.answer = (502, b"<html>")
        with pytest.raises(ConnectionError, match="it answered 502 ") as caught:
            await AsyncVisdom.create(
                transport=transport, raise_exceptions=True, use_incoming_socket=False
            )
        assert isinstance(caught.value.__cause__, ServerError)
        assert caught.value.__cause__.status == 502

    @gen_test
    async def test_an_injected_transport_needs_no_new_attributes(self):
        class SlottedTransport(object):
            __slots__ = ()

            async def post(self, url, data=None):
                return "ok"

            def close(self):
                pass

        for raise_exceptions in (None, False, True):
            client = await AsyncVisdom.create(
                transport=SlottedTransport(),
                raise_exceptions=raise_exceptions,
                use_incoming_socket=False,
            )
            assert await client.text("hi", win="w") == "ok"
            await client.shutdown()

    @gen_test
    async def test_an_injected_transport_keeps_its_own_setting(self):
        transport = RecordingTransport()
        transport.raise_exceptions = "mine"
        await make_client(transport, raise_exceptions=True)
        assert transport.raise_exceptions == "mine"

    @gen_test
    async def test_a_server_error_from_an_injected_transport_is_raised(self):
        def respond(url, data):
            if url.endswith("/events"):
                raise ServerError(409, "finished", "<html>")
            return "ok"

        client, _ = await make_client(
            RecordingTransport(response=respond), raise_exceptions=True
        )
        with pytest.raises(ServerError, match="409 finished"):
            await client.text("hi", win="w")

    @gen_test
    async def test_the_transport_raises_for_an_error_status(self):
        transport = self._answering_transport()
        transport.raise_exceptions = True
        transport.answer = (409, b"<html>")
        with pytest.raises(ServerError) as caught:
            await transport.post("http://localhost:8097/experiments/log", "{}")
        assert caught.value.status == 409
        assert caught.value.body == "<html>"

    @gen_test
    async def test_the_transport_gives_an_empty_reason_when_there_is_none(self):
        transport = _AsyncTransport("http://localhost", 8097)
        transport.raise_exceptions = True

        async def _fetch(request):
            return _FakeResponse(code=502, body=b"<html>", reason=None)

        transport._fetch = _fetch
        with pytest.raises(ServerError) as caught:
            await transport.post("http://localhost:8097/x", "{}")
        assert caught.value.reason == ""
        assert str(caught.value) == "502"

    @gen_test
    async def test_the_transport_returns_the_page_unless_asked_to_raise(self):
        transport = self._answering_transport()
        transport.answer = (409, b"<html>")
        assert await transport.post("http://localhost:8097/x", "{}") == "<html>"

    @gen_test
    async def test_an_undecodable_error_page_still_raises_server_error(self):
        """Decoded with replacement, as ``requests`` does for ``r.text``."""
        transport = self._answering_transport()
        transport.raise_exceptions = True
        transport.answer = (409, b"<html>\xff</html>")
        with pytest.raises(ServerError) as caught:
            await transport.post("http://localhost:8097/experiments/log", "{}")
        assert caught.value.body == "<html>�</html>"


class TestAsyncVisdomLifecycle(tornado.testing.AsyncTestCase):
    @gen_test
    async def test_shutdown_closes_the_transport(self):
        client, transport = await make_client()
        await client.shutdown()
        assert transport.closed is True

    @gen_test
    async def test_shutdown_is_idempotent(self):
        client, transport = await make_client()
        await client.shutdown()
        await client.shutdown()
        assert transport.closed is True

    @gen_test
    async def test_shutdown_releases_the_worker_pool(self):
        """The pool is the client's, so shutting the client down must reclaim
        its threads rather than leave one pool per client alive."""
        client, _ = await make_client()
        await client.shutdown()
        with pytest.raises(RuntimeError):
            await client.text("hello")

    @gen_test
    async def test_cancelling_a_call_cancels_the_request_it_is_on(self):
        """``run_in_executor`` cannot interrupt a worker, so the cancel has to
        reach the POST itself.

        ``REQUEST_TIMEOUT`` only expires after 20s, so a request nobody awaits
        any more would hold its worker for that whole time. Once
        ``max_concurrency`` of them accumulate, every later call queues behind
        them and the client is wedged.
        """
        started = asyncio.Event()
        cancelled = asyncio.Event()

        class HangingTransport(RecordingTransport):
            async def post(self, url, data=None):
                self.calls.append((url, data))
                if len(self.calls) == 1:  # let construction through
                    return ""
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

        client, _ = await make_client(HangingTransport())
        task = asyncio.ensure_future(client.text("hello"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(cancelled.wait(), timeout=5)

    @gen_test
    async def test_shutdown_waits_for_a_call_already_in_flight(self):
        """Closing the transport first would pull it out from under the POST.

        ``_AsyncTransport.close`` only drops the client and the ``transport``
        property rebuilds it, so an unfinished call would quietly reopen the
        HTTP client and keep talking to the server after ``shutdown`` returned.
        """
        started = asyncio.Event()
        release = asyncio.Event()
        finished = []

        class GatedTransport(RecordingTransport):
            async def post(self, url, data=None):
                self.calls.append((url, data))
                if len(self.calls) > 1:
                    started.set()
                    await release.wait()
                    finished.append(url)
                return ""

        client, transport = await make_client(GatedTransport())
        call = asyncio.ensure_future(client.text("hello"))
        # Not ``sleep(0)``: the POST only reaches the transport once a worker
        # thread has picked the call up and handed the coroutine back to the
        # loop, which is wall-clock work no number of loop turns can force.
        # Staging on the event is what makes "already in flight" true here
        # rather than usually-true.
        await started.wait()
        shutdown = asyncio.ensure_future(client.shutdown())
        # This one is safe: ``shutdown`` runs to its ``gather`` without
        # suspending, so a single turn lands it there.
        await asyncio.sleep(0)
        assert transport.closed is False, "closed while a call was still running"
        release.set()
        await call
        await shutdown
        assert finished, "the in-flight call never completed"
        assert transport.closed is True

    @gen_test
    async def test_a_call_queued_behind_shutdown_never_reaches_the_wire(self):
        """``shutdown(wait=False)`` does not cancel what is already queued.

        With one worker, a second call is still sitting in the pool's queue when
        ``shutdown`` runs; without ``cancel_futures`` it starts afterwards and
        POSTs through a client the caller believes is released.
        """
        started = asyncio.Event()
        release = asyncio.Event()

        class GatedTransport(RecordingTransport):
            async def post(self, url, data=None):
                self.calls.append((url, data))
                if len(self.calls) > 1:
                    started.set()
                    await release.wait()
                return ""

        client, transport = await make_client(GatedTransport(), max_concurrency=1)
        running = asyncio.ensure_future(client.text("first", win="w1"))
        # The single worker has to be genuinely parked on this POST before the
        # second call can be "queued behind" it. A ``sleep(0)`` only turns the
        # loop; it does not wait for the thread.
        await started.wait()
        queued = asyncio.ensure_future(client.text("second", win="w2"))
        # Safe: the proxy submits to the pool without suspending, and the one
        # worker is parked, so this call cannot leave the queue.
        await asyncio.sleep(0)

        shutdown = asyncio.ensure_future(client.shutdown())
        await asyncio.sleep(0)
        release.set()
        await running
        with pytest.raises((asyncio.CancelledError, RuntimeError)):
            await queued
        await shutdown

        # construction plus the one call that had already started
        assert len(transport.calls) == 2

    @gen_test
    async def test_a_cancelled_shutdown_still_releases_the_transport(self):
        """Giving up on ``shutdown`` must not strand the HTTP client.

        Waiting for the in-flight calls is the only await in ``shutdown``, so a
        caller cancelled there -- by ``wait_for``, by a task group unwinding on
        someone else's error -- used to leave ``_closed`` set with the transport
        still open, and every later ``shutdown`` returned on that flag without
        ever closing it.
        """
        started = asyncio.Event()
        release = asyncio.Event()
        closed = asyncio.Event()

        class GatedTransport(RecordingTransport):
            async def post(self, url, data=None):
                self.calls.append((url, data))
                if len(self.calls) > 1:
                    started.set()
                    await release.wait()
                return ""

            def close(self):
                super().close()
                closed.set()

        client, transport = await make_client(GatedTransport())
        call = asyncio.ensure_future(client.text("hello"))
        await started.wait()

        shutdown = asyncio.ensure_future(client.shutdown())
        await asyncio.sleep(0)
        shutdown.cancel()
        with pytest.raises(asyncio.CancelledError):
            await shutdown

        release.set()
        await call
        # Nobody is awaiting the shutdown any more; the release still has to run.
        await asyncio.wait_for(closed.wait(), timeout=1)
        assert transport.closed is True, "the cancelled shutdown stranded the client"

    @gen_test
    async def test_a_shutdown_after_a_cancelled_one_waits_for_the_same_release(self):
        """The retry has to finish the job, not return on a stale flag."""
        started = asyncio.Event()
        release = asyncio.Event()

        class GatedTransport(RecordingTransport):
            async def post(self, url, data=None):
                self.calls.append((url, data))
                if len(self.calls) > 1:
                    started.set()
                    await release.wait()
                return ""

        client, transport = await make_client(GatedTransport())
        call = asyncio.ensure_future(client.text("hello"))
        await started.wait()

        first = asyncio.ensure_future(client.shutdown())
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        second = asyncio.ensure_future(client.shutdown())
        await asyncio.sleep(0)
        assert transport.closed is False, "returned before the call had settled"

        release.set()
        await call
        await second
        assert transport.closed is True

    @gen_test
    async def test_context_manager_shuts_down_on_exit(self):
        client, transport = await make_client()
        async with client as entered:
            assert entered is client
        assert transport.closed is True


class TestBridgedVisdom(tornado.testing.AsyncTestCase):
    @gen_test
    async def test_transport_is_built_from_the_normalized_url_fields(self):
        """Built lazily off the instance, so it picks up the scheme/port/base
        url exactly as ``Visdom.__init__`` parsed them."""
        inner = await asyncio.to_thread(
            _BridgedVisdom,
            asyncio.get_running_loop(),
            transport=RecordingTransport(),
            server="localhost",
            port=9999,
            base_url="/proxy",
            use_incoming_socket=False,
        )
        inner._transport = None
        transport = inner.transport
        assert transport.server == "http://localhost"
        assert transport.port == 9999
        assert transport.base_url == "/proxy"

    @gen_test
    async def test_offline_clients_never_reach_the_transport(
        self,
    ):
        """Offline mode short-circuits inside ``_send``; the bridge must not
        change that."""
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "offline.log"
            transport = RecordingTransport()
            client = await AsyncVisdom.create(
                transport=transport, offline=True, log_to_filename=str(log_path)
            )
            try:
                await client.text("hello", win="w1")
                assert transport.calls == []
                with log_path.open() as log:
                    entries = [json.loads(line) for line in log]
                assert len(entries) == 1
                endpoint, message = entries[0]
                assert endpoint == "events"
                assert message["win"] == "w1"
                assert message["data"] == [{"content": "hello", "type": "text"}]
            finally:
                await client.shutdown()


# -------------------------------------------------------------- backchannel --


ALIVE = json.dumps({"command": "alive", "data": "vis_alive"})


class FakeConnection(object):
    """Stands in for a ``WebSocketClientConnection``: ``read_message`` drains a
    queue and returns ``None`` once closed, as the real one does."""

    def __init__(self, *messages):
        self.queue = asyncio.Queue()
        self.closed = False
        for message in messages:
            self.queue.put_nowait(message)

    def push(self, message):
        self.queue.put_nowait(message)

    async def read_message(self):
        return await self.queue.get()

    def close(self):
        self.closed = True
        self.queue.put_nowait(None)


class FakeConnector(object):
    """Patched in for ``websocket_connect``. Once out of prepared connections
    it raises ``refusal`` -- a refused connect unless told otherwise -- which
    is how a test says the server went away."""

    def __init__(self, *connections, refusal=None):
        self.connections = list(connections)
        self.refusal = refusal
        self.requests = []

    async def __call__(self, request, **kwargs):
        self.requests.append(request)
        if not self.connections:
            if self.refusal is not None:
                raise self.refusal
            raise ConnectionRefusedError(errno.ECONNREFUSED, "refused")
        return self.connections.pop(0)


class HangingConnector(object):
    """A server that accepts the connection and never upgrades it."""

    def __init__(self):
        self.requests = []

    async def __call__(self, request, **kwargs):
        self.requests.append(request)
        await asyncio.Event().wait()


@asynccontextmanager
async def socket_client(connector, **kwargs):
    """A client whose websocket is ``connector`` rather than a real socket."""
    with patch("visdom.async_client.websocket_connect", connector):
        client, transport = await make_client(use_incoming_socket=True, **kwargs)
        try:
            yield client, transport
        finally:
            await client.shutdown()


async def wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting for the backchannel"
        await asyncio.sleep(0.01)


def _slowly(seconds):
    """``_handle_incoming_message``, but taking ``seconds`` over it.

    Patched onto the class rather than registered as a handler, because the
    messages these tests are slow about arrive before there is a client to
    register anything on.
    """
    handle = Visdom._handle_incoming_message

    def slow(self, raw_message):
        time.sleep(seconds)
        return handle(self, raw_message)

    return slow


def test_the_websocket_url_follows_the_http_url():
    transport = _AsyncTransport("http://localhost", 8097, base_url="/proxy")
    assert transport.websocket_url() == "ws://localhost:8097/proxy/vis_socket"


def test_an_https_server_gets_a_wss_socket():
    transport = _AsyncTransport("https://example.com", 443)
    assert transport.websocket_url() == "wss://example.com:443/vis_socket"


def test_the_handshake_request_carries_the_login_cookie():
    """The socket route is behind the same login as the POST routes."""
    transport = _AsyncTransport("http://localhost", 8097, username="u", password="p")
    transport.cookie = "user_password=abc"
    assert transport.websocket_request().headers["Cookie"] == "user_password=abc"


def test_the_handshake_request_leaves_the_read_unbounded():
    """A request timeout would tear down a healthy long-lived socket."""
    request = _AsyncTransport("http://localhost", 8097).websocket_request()
    assert request.request_timeout == 0


class TestWebSocketBackchannel(tornado.testing.AsyncTestCase):
    @gen_test
    async def test_the_handshake_marks_the_socket_alive(self):
        """``Visdom.__init__`` waits for this flag before returning, so the
        loop has to serve the socket while the constructor thread waits."""
        async with socket_client(FakeConnector(FakeConnection(ALIVE))) as (client, _):
            assert client.socket_alive is True
            assert isinstance(client.client._backchannel, _AsyncWebSocket)

    @gen_test
    async def test_events_reach_a_registered_handler_in_order(self):
        connection = FakeConnection(ALIVE)
        async with socket_client(FakeConnector(connection)) as (client, _):
            seen = []
            client.register_event_handler(seen.append, "win")
            for index in range(3):
                connection.push(json.dumps({"target": "win", "index": index}))
            await wait_for(lambda: len(seen) == 3)

            assert [message["index"] for message in seen] == [0, 1, 2]

    @gen_test
    async def test_a_coroutine_handler_runs_on_the_loop(self):
        """Handlers arrive on the events thread; an ``async def`` one is
        bridged back so it can await other calls on this same client."""
        connection = FakeConnection(ALIVE)
        async with socket_client(FakeConnector(connection)) as (client, _):
            seen = []

            async def handler(message):
                seen.append((message["target"], asyncio.get_running_loop()))

            client.register_event_handler(handler, "win")
            connection.push(json.dumps({"target": "win"}))
            await wait_for(lambda: seen)

            assert seen == [("win", asyncio.get_running_loop())]

    @gen_test
    async def test_an_async_callable_object_runs_on_the_loop(self):
        """A class with an ``async def __call__`` is an asynchronous handler
        too, and nothing about the instance says so: only the awaitable it
        returns does, so that is what decides."""
        connection = FakeConnection(ALIVE)
        async with socket_client(FakeConnector(connection)) as (client, _):
            seen = []

            class Handler(object):
                async def __call__(self, message):
                    seen.append((message["target"], asyncio.get_running_loop()))

            handler = Handler()
            assert not inspect.iscoroutinefunction(handler)

            client.register_event_handler(handler, "win")
            connection.push(json.dumps({"target": "win"}))
            await wait_for(lambda: seen)

            assert seen == [("win", asyncio.get_running_loop())]

    @gen_test
    async def test_a_handler_returning_a_plain_awaitable_is_awaited(self):
        """The bridge takes any awaitable, not just a coroutine: the loop only
        accepts coroutines, so one that is not gets wrapped into one."""
        connection = FakeConnection(ALIVE)
        async with socket_client(FakeConnector(connection)) as (client, _):
            seen = []

            class Awaited(object):
                def __init__(self, message):
                    self._message = message

                def __await__(self):
                    async def run():
                        seen.append(
                            (self._message["target"], asyncio.get_running_loop())
                        )

                    return run().__await__()

            client.register_event_handler(Awaited, "win")
            connection.push(json.dumps({"target": "win"}))
            await wait_for(lambda: seen)

            assert seen == [("win", asyncio.get_running_loop())]

    @gen_test
    async def test_clearing_handlers_stops_delivery(self):
        connection = FakeConnection(ALIVE)
        async with socket_client(FakeConnector(connection)) as (client, _):
            seen = []
            client.register_event_handler(seen.append, "win")
            client.clear_event_handlers("win")
            connection.push(json.dumps({"target": "win"}))
            await asyncio.sleep(0.05)

            assert seen == []

    @gen_test
    async def test_a_refused_socket_runs_socketless(self):
        """A socket that never worked stops retrying, so the constructor stops
        waiting for a handshake that is not coming."""
        async with socket_client(FakeConnector()) as (client, _):
            assert client.use_socket is False
            assert client.socket_alive is False

    @gen_test
    async def test_a_rejected_upgrade_runs_socketless(self):
        """Not only a refused connect: a proxy or a server without the route
        answers the upgrade with an HTTP error, which used to retry forever."""
        connector = FakeConnector(refusal=HTTPClientError(403, "Forbidden"))
        with patch("visdom.async_client.RECONNECT_DELAY", 0):
            async with socket_client(connector) as (client, _):
                await asyncio.sleep(0.05)

                assert client.use_socket is False
                assert len(connector.requests) == 1

    @gen_test
    async def test_a_handshake_that_times_out_runs_socketless(self):
        connector = FakeConnector(refusal=TimeoutError())
        with patch("visdom.async_client.RECONNECT_DELAY", 0):
            async with socket_client(connector) as (client, _):
                await asyncio.sleep(0.05)

                assert client.use_socket is False
                assert len(connector.requests) == 1

    @gen_test
    async def test_a_socket_closed_before_the_handshake_runs_socketless(self):
        """What a login-protected server does to a client without the cookie."""
        connection = FakeConnection()
        connection.close()
        connector = FakeConnector(connection)
        with patch("visdom.async_client.RECONNECT_DELAY", 0):
            async with socket_client(connector) as (client, _):
                await asyncio.sleep(0.05)

                assert client.use_socket is False
                assert len(connector.requests) == 1

    @gen_test
    async def test_an_open_socket_without_the_handshake_runs_socketless(self):
        """The upgrade succeeding is not the handshake. A server that accepts
        the socket and never sends ``vis_alive`` used to park the read forever:
        no timeout, no retry, no socketless fallback."""
        connection = FakeConnection()
        connector = FakeConnector(connection)
        with patch("visdom.async_client.HANDSHAKE_TIMEOUT", 0.05), patch(
            "visdom.async_client.RECONNECT_DELAY", 0
        ):
            async with socket_client(connector) as (client, _):
                await wait_for(lambda: not client.use_socket)
                await asyncio.sleep(0.05)

                assert client.socket_alive is False
                assert connection.closed is True
                assert len(connector.requests) == 1

    @gen_test
    async def test_a_healthy_socket_outlives_the_handshake_deadline(self):
        """The deadline covers the handshake only; the socket is meant to last."""
        connection = FakeConnection(ALIVE)
        connector = FakeConnector(connection)
        with patch("visdom.async_client.HANDSHAKE_TIMEOUT", 0.05):
            async with socket_client(connector) as (client, _):
                seen = []
                client.register_event_handler(seen.append, "win")
                await asyncio.sleep(0.2)
                connection.push(json.dumps({"target": "win"}))
                await wait_for(lambda: seen)

                assert client.socket_alive is True
                assert connection.closed is False
                assert len(connector.requests) == 1

    @gen_test
    async def test_a_handshake_that_never_finishes_runs_socketless(self):
        """The give-up rule is about connecting, not about being refused.

        A server that accepts the TCP connection and never upgrades it trips
        the handshake timeout instead of raising a connection error, and
        retrying it every ``RECONNECT_DELAY`` for the life of the process is
        what the documented rule says does not happen.
        """
        connector = HangingConnector()
        with patch("visdom.async_client.HANDSHAKE_TIMEOUT", 0.01), patch(
            "visdom.async_client.RECONNECT_DELAY", 0
        ):
            async with socket_client(connector) as (client, _):
                assert client.use_socket is False
                assert client.socket_alive is False
        assert len(connector.requests) == 1, "the socket kept retrying"

    @gen_test
    async def test_a_backchannel_that_cannot_log_in_runs_socketless(self):
        """The failure need not come from the handshake itself. The login in
        front of it raises before the socket is ever dialled, and that is the
        case the rule was written for."""

        class UnauthorizedTransport(RecordingTransport):
            async def _ensure_login(self):
                raise requests.exceptions.ConnectionError("login refused")

        connector = FakeConnector(FakeConnection(ALIVE))
        with patch("visdom.async_client.RECONNECT_DELAY", 0), patch(
            "visdom.async_client.websocket_connect", connector
        ):
            client, _ = await make_client(
                transport=UnauthorizedTransport(), use_incoming_socket=True
            )
            try:
                assert client.use_socket is False
                assert connector.requests == []
            finally:
                await client.shutdown()

    @gen_test
    async def test_a_socket_that_worked_once_retries_a_failed_handshake(self):
        """The other side of the rule, and the reason it is not just "stop on
        any error": a connection that was achieved once is worth redialling,
        however the next handshake fails."""
        connection = FakeConnection(ALIVE)
        connector = FakeConnector(connection)
        with patch("visdom.async_client.RECONNECT_DELAY", 0):
            async with socket_client(connector) as (client, _):
                await wait_for(lambda: client.socket_alive)
                connection.close()
                await wait_for(lambda: len(connector.requests) >= 3)

                assert client.use_socket is True

    @gen_test
    async def test_a_cancelled_construction_closes_the_backchannel(self):
        """``Visdom.__init__`` opens the backchannel before it returns, so a
        ``create`` cancelled during the handshake wait that follows leaves one
        running: a reader task on this loop, a dispatch thread behind it, and a
        reconnect loop. The caller got no client, so nothing else could ever
        stop them.
        """
        connection = FakeConnection(ALIVE)
        connector = FakeConnector(connection)
        transport = RecordingTransport()
        released = threading.Event()

        def hold(self):
            # Runs on the worker immediately after ``setup_socket``: the
            # backchannel is live, and the cancel has somewhere to land.
            released.wait(5)

        with patch("visdom.async_client.websocket_connect", connector), patch(
            "visdom.async_client.RECONNECT_DELAY", 0
        ), patch.object(_BridgedVisdom, "_start_session_reaper", hold):
            task = asyncio.ensure_future(
                AsyncVisdom.create(transport=transport, use_incoming_socket=True)
            )
            await wait_until(lambda: connector.requests, "the backchannel never opened")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            released.set()
            await wait_until(
                lambda: connection.closed,
                "the cancelled construction stranded its backchannel",
            )
            await wait_until(
                lambda: transport.closed,
                "the cancelled construction stranded its transport",
            )
            await asyncio.sleep(0.05)

        assert len(connector.requests) == 1, "the stranded backchannel reconnected"

    @gen_test
    async def test_a_cancelled_construction_holds_on_to_its_release(self):
        """That release is awaited by nobody -- the caller is already unwinding
        -- and ``asyncio`` references a running task only weakly. Dropped, it
        can be collected part-way through, leaving the backchannel, the
        transport and the worker pool of a client nobody has open for the rest
        of the process.
        """
        held = []
        real_drain = _AsyncWebSocket.drain

        async def watched_drain(self, *args, **kwargs):
            held.append(len(async_client._CLEANUPS))
            return await real_drain(self, *args, **kwargs)

        connection = FakeConnection(ALIVE)
        connector = FakeConnector(connection)
        transport = RecordingTransport()
        released = threading.Event()

        def hold(self):
            released.wait(5)

        with patch("visdom.async_client.websocket_connect", connector), patch(
            "visdom.async_client.RECONNECT_DELAY", 0
        ), patch.object(_BridgedVisdom, "_start_session_reaper", hold), patch.object(
            _AsyncWebSocket, "drain", watched_drain
        ):
            task = asyncio.ensure_future(
                AsyncVisdom.create(transport=transport, use_incoming_socket=True)
            )
            await wait_until(lambda: connector.requests, "the backchannel never opened")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            released.set()
            await wait_until(
                lambda: transport.closed,
                "the cancelled construction stranded its transport",
            )

        assert held == [1], "the release ran as a task nothing referenced"
        await wait_until(
            lambda: not async_client._CLEANUPS,
            "the finished release was never let go of",
        )

    @gen_test
    async def test_a_socket_that_worked_once_reconnects(self):
        """The other side of that rule: a dropped connection is retried."""
        first, second = FakeConnection(ALIVE), FakeConnection(ALIVE)
        connector = FakeConnector(first, second)
        with patch("visdom.async_client.RECONNECT_DELAY", 0):
            async with socket_client(connector) as (client, _):
                first.close()
                await wait_for(lambda: len(connector.requests) == 2)
                await wait_for(lambda: client.socket_alive)

                assert client.use_socket is True

    @gen_test
    async def test_shutdown_closes_the_socket(self):
        connection = FakeConnection(ALIVE)
        async with socket_client(FakeConnector(connection)) as (client, _):
            await client.shutdown()

            assert connection.closed is True
            assert client.client._backchannel is None
            assert client.use_socket is False

    @gen_test
    async def test_a_slow_handler_does_not_spend_the_handshake_budget(self):
        """The budget bounds the wait for ``vis_alive``, not what happens
        after it arrives. Handling is the caller's code and runs on its own
        thread; charged to the handshake it would tear down the very session
        that had just delivered one."""
        with patch("visdom.async_client.HANDSHAKE_TIMEOUT", 0.1), patch.object(
            Visdom, "_handle_incoming_message", _slowly(0.4)
        ):
            connector = FakeConnector(FakeConnection(ALIVE))
            async with socket_client(connector) as (client, _):
                assert client.socket_alive is True
                assert client.use_socket is True
                assert len(connector.requests) == 1, "the session restarted"

    @gen_test
    async def test_shutdown_waits_for_a_handler_already_running(self):
        """A pool cannot interrupt a worker, so a handler mid-flight outlives
        the reader task's cancellation. Returning from ``shutdown`` while it
        runs hands back a client whose handlers are still firing."""
        connection = FakeConnection(ALIVE)
        async with socket_client(FakeConnector(connection)) as (client, _):
            started = threading.Event()
            finished = []

            def handler(message):
                started.set()
                time.sleep(0.2)
                finished.append(message)

            client.register_event_handler(handler, "win")
            connection.push(json.dumps({"target": "win"}))
            await wait_for(started.is_set)
            await client.shutdown()

            assert finished, "shutdown returned with a handler still running"

    @gen_test
    async def test_a_handler_can_shut_the_client_down(self):
        """``shutdown`` drains the handler thread, and here that thread is the
        caller: it is blocked inside ``_handle_incoming_message`` until this
        very coroutine returns. Waiting for it spent the whole
        ``DISPATCH_DRAIN_TIMEOUT`` and then cancelled the call the handler was
        parked on, so ``await vis.shutdown()`` in a handler raised
        ``CancelledError`` after the wait instead of shutting the client down.
        """
        connection = FakeConnection(ALIVE)
        async with socket_client(FakeConnector(connection)) as (client, transport):
            finished = asyncio.Event()
            outcome = []

            async def handler(message):
                try:
                    await client.shutdown()
                    outcome.append("shut down")
                except BaseException as error:
                    outcome.append(error)
                finally:
                    finished.set()

            client.register_event_handler(handler, "win")
            # Raised well past the test's own patience, so a drain that waits
            # for this handler fails the test rather than passing slowly.
            with patch("visdom.async_client.DISPATCH_DRAIN_TIMEOUT", 30):
                connection.push(json.dumps({"target": "win"}))
                await asyncio.wait_for(finished.wait(), timeout=5)

            assert outcome == ["shut down"]
            assert transport.closed is True
            assert client.use_socket is False

    @gen_test
    async def test_a_handler_joining_a_shutdown_already_running_unblocks_it(self):
        """The other order: someone else's ``shutdown`` is already draining
        this handler when the handler asks to shut down too. It waits on the
        same release, so the drain is still waiting for its own caller."""
        connection = FakeConnection(ALIVE)
        async with socket_client(FakeConnector(connection)) as (client, transport):
            entered = asyncio.Event()
            go = asyncio.Event()
            finished = asyncio.Event()
            outcome = []

            async def handler(message):
                entered.set()
                await go.wait()
                try:
                    await client.shutdown()
                    outcome.append("shut down")
                except BaseException as error:
                    outcome.append(error)
                finally:
                    finished.set()

            client.register_event_handler(handler, "win")
            with patch("visdom.async_client.DISPATCH_DRAIN_TIMEOUT", 30):
                connection.push(json.dumps({"target": "win"}))
                await entered.wait()
                shutdown = asyncio.ensure_future(client.shutdown())
                go.set()
                await asyncio.wait_for(finished.wait(), timeout=5)
                await asyncio.wait_for(shutdown, timeout=5)

            assert outcome == ["shut down"]
            assert transport.closed is True

    @gen_test
    async def test_shutdown_releases_a_coroutine_handler_that_never_finishes(self):
        """A coroutine handler finishes by waiting on this loop, which
        ``shutdown`` is about to hand back. One still parked then would never
        be woken, and the interpreter-exit join every ``ThreadPoolExecutor``
        registers would hang the process on its thread."""
        connection = FakeConnection(ALIVE)
        async with socket_client(FakeConnector(connection)) as (client, _):
            entered = asyncio.Event()

            async def handler(message):
                entered.set()
                await asyncio.Event().wait()

            client.register_event_handler(handler, "win")
            threads = list(client.client._backchannel._dispatch_executor._threads)
            connection.push(json.dumps({"target": "win"}))
            await entered.wait()

            with patch("visdom.async_client.DISPATCH_DRAIN_TIMEOUT", 0.1):
                await client.shutdown()

            for thread in threads:
                thread.join(5)
                assert not thread.is_alive(), "the handler thread is still parked"

    @gen_test
    async def test_a_message_arriving_after_the_drain_is_dropped(self):
        """``submit`` raises on a pool that has been shut down, so the check
        and the submit have to happen under the drain's own lock."""
        connection = FakeConnection(ALIVE)
        async with socket_client(FakeConnector(connection)) as (client, _):
            backchannel = client.client._backchannel
            await client.shutdown()

            assert backchannel._submit(json.dumps({"target": "win"})) is None


class TestPollingBackchannel(tornado.testing.AsyncTestCase):
    @gen_test
    async def test_polling_hands_the_queued_messages_to_the_handlers(self):
        """The synchronous polling protocol -- one ``init`` for a sid, then
        ``query`` in a loop -- with awaits instead of a parked thread."""
        outbox = [ALIVE]

        def respond(url, data):
            if not url.endswith("/vis_socket_wrap"):
                return ""
            payload = json.loads(data)
            if payload["message_type"] == "init":
                return json.dumps({"success": True, "sid": "sid-1"})
            assert payload["sid"] == "sid-1"
            messages, outbox[:] = list(outbox), []
            return json.dumps({"success": True, "messages": messages})

        client, transport = await make_client(
            transport=RecordingTransport(response=respond), use_polling=True
        )
        try:
            seen = []
            client.register_event_handler(seen.append, "win")
            outbox.append(json.dumps({"target": "win", "index": 0}))
            await wait_for(lambda: seen)

            assert client.socket_alive is True
            assert isinstance(client.client._backchannel, _AsyncPolling)
            assert client.client.vis_sid == "sid-1"
            assert seen == [{"target": "win", "index": 0}]
            assert "/vis_socket_wrap" in transport.endpoints
        finally:
            await client.shutdown()

    @gen_test
    async def test_a_query_without_a_batch_is_an_empty_poll(self):
        """``{"success": true}`` with no ``messages`` is the wrapper saying it
        has nothing queued. Indexing the key used to raise ``KeyError``, which
        ended the session and cost the sid over an idle poll."""
        outbox = [ALIVE]
        queries = []

        def respond(url, data):
            if not url.endswith("/vis_socket_wrap"):
                return ""
            payload = json.loads(data)
            if payload["message_type"] == "init":
                return json.dumps({"success": True, "sid": "sid-1"})
            queries.append(payload["sid"])
            if len(queries) <= 3:
                return json.dumps({"success": True})
            messages, outbox[:] = list(outbox), []
            return json.dumps({"success": True, "messages": messages})

        client, transport = await make_client(
            transport=RecordingTransport(response=respond), use_polling=True
        )
        try:
            seen = []
            client.register_event_handler(seen.append, "win")
            outbox.append(json.dumps({"target": "win", "index": 0}))
            await wait_for(lambda: seen)

            assert client.socket_alive is True
            assert client.client.vis_sid == "sid-1"
            assert set(queries) == {"sid-1"}, "the session restarted"
            inits = [data for _, data in transport.calls if data and "init" in data]
            assert len(inits) == 1
        finally:
            await client.shutdown()

    @gen_test
    async def test_a_failed_polling_init_runs_socketless(self):
        """A server without ``/vis_socket_wrap`` answers ``init`` with a 404
        page, which is not a sid; that must not be retried forever."""
        inits = []

        def respond(url, data):
            if not url.endswith("/vis_socket_wrap"):
                return ""
            inits.append(json.loads(data)["message_type"])
            return "404: Not Found"

        with patch("visdom.async_client.RECONNECT_DELAY", 0):
            client, _ = await make_client(
                transport=RecordingTransport(response=respond), use_polling=True
            )
            try:
                await asyncio.sleep(0.05)

                assert client.use_socket is False
                assert client.socket_alive is False
                assert inits == ["init"]
            finally:
                await client.shutdown()

    @gen_test
    async def test_polling_without_the_handshake_runs_socketless(self):
        """A wrapper that answers every query but never queues ``vis_alive``
        must not be polled forever as though it were connected."""
        queries = []

        def respond(url, data):
            if not url.endswith("/vis_socket_wrap"):
                return ""
            payload = json.loads(data)
            if payload["message_type"] == "init":
                return json.dumps({"success": True, "sid": "sid-1"})
            queries.append(payload["sid"])
            return json.dumps({"success": True, "messages": []})

        with patch("visdom.async_client.HANDSHAKE_TIMEOUT", 0.05), patch(
            "visdom.async_client.RECONNECT_DELAY", 0
        ):
            client, _ = await make_client(
                transport=RecordingTransport(response=respond), use_polling=True
            )
            try:
                await wait_for(lambda: not client.use_socket)
                polled = len(queries)
                await asyncio.sleep(0.3)

                assert client.socket_alive is False
                assert len(queries) == polled, "still polling after giving up"
            finally:
                await client.shutdown()

    @gen_test
    async def test_polling_outlives_the_handshake_deadline(self):
        def respond(url, data):
            if not url.endswith("/vis_socket_wrap"):
                return ""
            payload = json.loads(data)
            if payload["message_type"] == "init":
                return json.dumps({"success": True, "sid": "sid-1"})
            messages, outbox[:] = list(outbox), []
            return json.dumps({"success": True, "messages": messages})

        outbox = [ALIVE]
        with patch("visdom.async_client.HANDSHAKE_TIMEOUT", 0.05):
            client, transport = await make_client(
                transport=RecordingTransport(response=respond), use_polling=True
            )
            try:
                seen = []
                client.register_event_handler(seen.append, "win")
                await asyncio.sleep(0.3)
                outbox.append(json.dumps({"target": "win"}))
                await wait_for(lambda: seen)

                assert client.socket_alive is True
                assert client.use_socket is True
                inits = [data for _, data in transport.calls if data and "init" in data]
                assert len(inits) == 1
            finally:
                await client.shutdown()

    @gen_test
    async def test_a_slow_handler_does_not_bury_the_handshake_behind_it(self):
        """Polling hands over a whole batch between two checks of the budget.
        A handler slower than the budget on an earlier message used to spend
        it before the ``vis_alive`` behind it was ever looked at."""
        outbox = [json.dumps({"target": "win"}), ALIVE]

        def respond(url, data):
            if not url.endswith("/vis_socket_wrap"):
                return ""
            payload = json.loads(data)
            if payload["message_type"] == "init":
                return json.dumps({"success": True, "sid": "sid-1"})
            messages, outbox[:] = list(outbox), []
            return json.dumps({"success": True, "messages": messages})

        with patch("visdom.async_client.HANDSHAKE_TIMEOUT", 0.1), patch.object(
            Visdom, "_handle_incoming_message", _slowly(0.2)
        ):
            client, transport = await make_client(
                transport=RecordingTransport(response=respond), use_polling=True
            )
            try:
                assert client.socket_alive is True
                assert client.use_socket is True
                inits = [data for _, data in transport.calls if data and "init" in data]
                assert len(inits) == 1, "the session restarted"
            finally:
                await client.shutdown()

    @gen_test
    async def test_a_polling_session_that_worked_once_reconnects(self):
        """A rejected ``query`` after the handshake is a server restart, not a
        server without polling, so the session starts over with a new sid."""
        sids = []

        def respond(url, data):
            if not url.endswith("/vis_socket_wrap"):
                return ""
            payload = json.loads(data)
            if payload["message_type"] == "init":
                sids.append("sid-%d" % len(sids))
                return json.dumps({"success": True, "sid": sids[-1]})
            if payload["sid"] == "sid-0":
                if client_ready:
                    return json.dumps({"success": False, "detail": "gone"})
                return json.dumps({"success": True, "messages": [ALIVE]})
            return json.dumps({"success": True, "messages": [ALIVE]})

        client_ready = False
        with patch("visdom.async_client.RECONNECT_DELAY", 0):
            client, _ = await make_client(
                transport=RecordingTransport(response=respond), use_polling=True
            )
            try:
                client_ready = True
                await wait_for(lambda: len(sids) == 2)
                await wait_for(lambda: client.socket_alive)

                assert client.use_socket is True
                assert client.client.vis_sid == "sid-1"
            finally:
                await client.shutdown()
