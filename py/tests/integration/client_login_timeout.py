#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""The client login against a real server that accepts and never answers.

The unit tests in ``unit/client_login.py`` mock the request; this one opens a
local TCP listener, so it lives here. The login runs in a worker thread with a
bounded join, so if the timeout ever stops working the test fails instead of
hanging the suite.
"""

import socket
import threading
import time

import pytest
import requests

import visdom
from visdom import Visdom

pytestmark = pytest.mark.integration

# How long the test waits for the login before calling it a hang. Well above
# the (1, 1) timeout the test uses, well below any CI job limit.
HANG_LIMIT = 10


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


@pytest.fixture
def silent_server():
    """A server that accepts connections and never answers them."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    accepted = []
    stop = threading.Event()

    def accept():
        server.settimeout(0.1)
        while not stop.is_set():
            try:
                accepted.append(server.accept()[0])
            except OSError:
                pass

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    yield server.getsockname()[1]
    stop.set()
    thread.join()
    for conn in accepted:
        conn.close()
    server.close()


def _login_in_thread(client):
    """Log in on a daemon thread; return what it raised, or fail on a hang."""
    outcome = {}

    def login():
        try:
            client.session
        except BaseException as e:  # handed back to the test
            outcome["error"] = e

    worker = threading.Thread(target=login, daemon=True)
    worker.start()
    worker.join(HANG_LIMIT)
    if worker.is_alive():
        pytest.fail("login did not return within %ss" % HANG_LIMIT)
    return outcome.get("error")


def test_a_login_the_server_never_answers_times_out(silent_server, monkeypatch):
    monkeypatch.setattr(visdom, "LOGIN_TIMEOUT", (1, 1))
    client = _client(silent_server)

    started = time.monotonic()
    error = _login_in_thread(client)

    assert isinstance(error, requests.exceptions.Timeout)
    assert time.monotonic() - started < HANG_LIMIT
    assert client._session is None


@pytest.fixture
def trickling_server():
    """A server that answers one byte at a time and never finishes."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    stop = threading.Event()

    def trickle(conn):
        try:
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n")
            while not stop.wait(0.2):
                conn.sendall(b"x")
        except OSError:
            pass
        finally:
            conn.close()

    def accept():
        server.settimeout(0.1)
        while not stop.is_set():
            try:
                conn = server.accept()[0]
            except OSError:
                continue
            threading.Thread(target=trickle, args=(conn,), daemon=True).start()

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    yield server.getsockname()[1]
    stop.set()
    thread.join()
    server.close()


def test_a_login_the_server_never_finishes_answering_times_out(
    trickling_server, monkeypatch
):
    # Each byte arrives well inside the read timeout, so only the deadline ends it.
    monkeypatch.setattr(visdom, "LOGIN_TIMEOUT", (1, 1))
    monkeypatch.setattr(visdom, "LOGIN_DEADLINE", 2, raising=False)
    client = _client(trickling_server)

    started = time.monotonic()
    error = _login_in_thread(client)

    assert isinstance(error, requests.exceptions.Timeout)
    assert time.monotonic() - started < HANG_LIMIT
    assert client._session is None
