#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import io
import threading
import time

import pytest
import requests

import visdom
from visdom import Visdom

pytestmark = pytest.mark.unit


def _client(port):
    client = Visdom.__new__(Visdom)
    client._session_lock = threading.Lock()
    client._session = None
    client._pid = None
    client.proxies = None
    client.ssl_verify = True
    client.api_key = None
    client.workspace = None
    client.server = "http://127.0.0.1"
    client.port = port
    client.base_url = ""
    client.username = "user"
    client.password = "pass"
    return client


def test_the_login_has_a_positive_connect_and_read_timeout():
    connect, read = visdom.LOGIN_TIMEOUT

    assert connect > 0
    assert read > 0


@pytest.fixture
def closed_sessions(monkeypatch):
    closed = []
    original = visdom._KeySession.close

    def close(self):
        closed.append(self)
        original(self)

    monkeypatch.setattr(visdom._KeySession, "close", close)
    return closed


def _response(status_code):
    response = requests.Response()
    response.status_code = status_code
    response.raw = io.BytesIO(b"")
    return response


def test_the_login_request_uses_the_login_timeout(monkeypatch):
    seen = {}
    accepted = _response(200)

    def post(self, url, **kwargs):
        seen.update(kwargs)
        return accepted

    monkeypatch.setattr(visdom._KeySession, "post", post)
    _client(1).session

    assert seen["timeout"] == visdom.LOGIN_TIMEOUT


def _timing_out(*args, **kwargs):
    raise requests.exceptions.ReadTimeout("no answer")


def test_a_login_that_times_out_closes_its_session(monkeypatch, closed_sessions):
    monkeypatch.setattr(visdom._KeySession, "post", _timing_out)
    client = _client(1)

    with pytest.raises(requests.exceptions.Timeout):
        client.session
    assert len(closed_sessions) == 1
    assert client._session is None


def test_visdom_raises_connection_error_when_the_login_times_out(monkeypatch):
    # The path from the bug report: the constructor's first request logs in.
    def post(self, url, **kwargs):
        assert kwargs["timeout"] == visdom.LOGIN_TIMEOUT
        _timing_out()

    monkeypatch.setattr(visdom._KeySession, "post", post)

    with pytest.raises(ConnectionError, match="Error connecting to Visdom server"):
        Visdom(
            username="user",
            password="pass",
            raise_exceptions=True,
            use_incoming_socket=False,
        )


def test_a_refused_login_closes_its_session(monkeypatch, closed_sessions):
    refused = _response(401)
    monkeypatch.setattr(visdom._KeySession, "post", lambda *a, **k: refused)
    client = _client(1)

    with pytest.raises(RuntimeError, match="Authentication failed"):
        client.session
    assert len(closed_sessions) == 1
    assert client._session is None


def test_a_failed_relogin_after_a_fork_drops_the_old_session(
    monkeypatch, closed_sessions
):
    monkeypatch.setattr(visdom._KeySession, "post", lambda *a, **k: _response(401))
    client = _client(1)
    old = visdom._KeySession()
    client._session = old
    client._pid = -1  # session was made by another process

    with pytest.raises(RuntimeError, match="Authentication failed"):
        client.session
    assert old in closed_sessions
    assert client._session is None

    # The next call tries to log in again instead of reusing the closed session.
    with pytest.raises(RuntimeError, match="Authentication failed"):
        client.session


def test_a_successful_login_keeps_its_session(monkeypatch, closed_sessions):
    accepted = _response(200)
    monkeypatch.setattr(visdom._KeySession, "post", lambda *a, **k: accepted)
    client = _client(1)

    session = client.session
    assert closed_sessions == []
    assert client._session is session


def test_the_login_deadline_covers_the_connect_and_read_timeouts():
    assert visdom.LOGIN_DEADLINE >= sum(visdom.LOGIN_TIMEOUT)


class _Trickle:
    """A response body that sends a byte at a time and never ends."""

    closed = False

    def read(self, amt=None):
        time.sleep(0.05)
        return b"x"

    def close(self):
        self.closed = True


def test_a_login_whose_answer_never_ends_stops_at_the_deadline(
    monkeypatch, closed_sessions
):
    answer = _response(200)
    answer.raw = _Trickle()
    monkeypatch.setattr(visdom, "LOGIN_DEADLINE", 0.2)
    monkeypatch.setattr(visdom._KeySession, "post", lambda *a, **k: answer)
    client = _client(1)

    with pytest.raises(requests.exceptions.Timeout):
        client.session
    assert answer.raw.closed
    assert len(closed_sessions) == 1
    assert client._session is None
