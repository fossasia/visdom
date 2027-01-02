# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Real loopback listeners with disposable stores and no CDN downloads."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from unittest.mock import Mock

import pytest

from visdom import Visdom, _local_server
from visdom.async_client import AsyncVisdom

pytestmark = pytest.mark.integration


@pytest.fixture
def port(tmp_path, monkeypatch):
    # Skip only the CLI's external asset download, inside the child.
    (tmp_path / "sitecustomize.py").write_text(
        "import visdom.server.build as build\nbuild.download_scripts = lambda **kw: None\n"
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join([str(tmp_path), str(Path(_local_server.__file__).parents[1])]),
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_reuse_and_graceful_stop_persist_the_plot(port, monkeypatch, capsys):
    monkeypatch.setenv("DISPLAY", ":0")
    opened = Mock(side_effect=OSError("no desktop"))
    monkeypatch.setattr(_local_server.webbrowser, "open", opened)
    options = dict(autostart=True, port=port, base_url="/lab", env="trial 1")
    owner = Visdom(**options, open_browser=True)
    try:
        url = f"http://127.0.0.1:{port}/lab/env/trial%201"
        assert url in capsys.readouterr().out
        opened.assert_called_once_with(url)
        assert owner.socket_alive
        owner.text("saved", win="sample")
        other = Visdom(**options, use_incoming_socket=False, use_polling=True)
        try:
            assert other.socket_alive
            other.stop_server()
            assert other.win_exists("sample")
            opened.assert_called_once()
        finally:
            other.use_socket = False
            other._stop_session_reaper()
    finally:
        owner.stop_server()
        owner.stop_server()
    assert not _local_server._is_visdom(port, "/lab")
    restarted = Visdom(**options, use_incoming_socket=False)
    try:
        if sys.platform.startswith("linux"):
            assert restarted.port == port
        assert restarted.win_exists("sample")
    finally:
        restarted.stop_server()


def test_reuse_requires_the_exact_base_url(port):
    options = dict(autostart=True, port=port, use_incoming_socket=False)
    first = Visdom(base_url="/lab.v1", **options)
    try:
        first.text("private", win="sample")
        # Both URLs match the first server's route pattern.
        second = Visdom(base_url="/labXv1", **options)
        try:
            assert second.port != first.port
            assert not second.win_exists("sample")
        finally:
            second.stop_server()
    finally:
        first.stop_server()


def test_failed_reuse_releases_client_and_keeps_server(port, monkeypatch):
    owner = Visdom(autostart=True, port=port, use_incoming_socket=False)
    client = Visdom.__new__(Visdom)
    try:
        monkeypatch.setattr(
            _local_server, "show_dashboard", Mock(side_effect=BrokenPipeError)
        )
        with pytest.raises(BrokenPipeError):
            client.__init__(autostart=True, port=port)
        assert not client.use_socket
        assert client._session is None
        for name in ("session_reaper_thread", "socket_thread"):
            thread = getattr(client, name, None)
            if thread is not None:
                thread.join(timeout=2)
                assert not thread.is_alive()
        assert owner.check_connection()
    finally:
        owner.stop_server()


@pytest.mark.parametrize(
    "host, body",
    [
        ("127.0.0.1", b'{"status":"ok"}'),
        ("127.0.0.1", b"<title>visdom</title>js/main.js"),
        ("127.0.0.1", None),
        ("0.0.0.0", None),
    ],
)
def test_occupied_port_is_left_alone_and_fallback_is_reused(port, host, body):
    calls = []

    class OtherApp(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.command)
            self.send_response(200)
            self.end_headers()
            # A listener that returns both public markers is still unrelated.
            response = (
                b'{"status":"ok"}'
                if self.path == "/health"
                else b"<title>Visdom</title>js/main.js"
            )
            self.wfile.write(body or response)

        def do_POST(self):
            calls.append(self.command)
            self.send_error(405)

    if body is None:
        # A previous dashboard left an unlocked registration on this port.
        _local_server._register_listener(port).close()

    with HTTPServer((host, port), OtherApp) as app:
        thread = threading.Thread(target=app.serve_forever, daemon=True)
        thread.start()
        clients = []
        try:

            def connect(_):
                client = Visdom(port=port, autostart=True, use_incoming_socket=False)
                clients.append(client)

            with ThreadPoolExecutor(2) as pool:
                list(pool.map(connect, range(2)))
            actual = clients[0].port
            assert actual != port
            assert clients[1].port == actual
            assert sum(c._local_server is not None for c in clients) == 1
            assert calls and set(calls) == {"GET"}
        finally:
            for client in clients:
                client.stop_server()
                client._stop_session_reaper()
            app.shutdown()
            thread.join()
        assert not _local_server._is_visdom(actual, "")


def test_streaming_response_cannot_hold_the_startup_probe_open(port):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", port))
        listener.listen()
        listener.settimeout(2)

        def trickle():
            conn, _ = listener.accept()
            with conn:
                conn.recv(4096)
                conn.sendall(b"HTTP/1.0 200 OK\r\n\r\n")
                for _ in range(30):
                    try:
                        conn.sendall(b"x")
                    except OSError:
                        break
                    time.sleep(0.05)

        thread = threading.Thread(target=trickle, daemon=True)
        thread.start()
        start = time.monotonic()
        assert not _local_server._is_visdom(port, "", start + 0.25)
        assert time.monotonic() - start < 1
        thread.join()


def test_shutdown_saves_plot_accepted_before_environment_load(port, tmp_path):
    # Signal shutdown from inside the child while the plot handler yields.
    with (tmp_path / "sitecustomize.py").open("a") as init:
        init.write(
            """
import asyncio
from visdom.server import run_server
from visdom.server.handlers import web_handlers
stops = []
run_server._install_stop_handlers = stops.append
load = web_handlers.ensure_env_loaded
async def stop_during_load(handler, eid):
    if isinstance(handler, web_handlers.PostHandler):
        stops[0].set()
        await asyncio.sleep(0)
    return await load(handler, eid)
web_handlers.ensure_env_loaded = stop_during_load
"""
        )
    options = dict(port=port, autostart=True, use_incoming_socket=False)
    owner = Visdom(**options)
    try:
        assert owner.text("last plot", win="last")
        assert owner._local_server.process.wait(timeout=5) == 0
    finally:
        owner.stop_server()
    restarted = Visdom(**options)
    try:
        assert restarted.win_exists("last")
    finally:
        restarted.stop_server()


def test_end_of_launchers_pipe_keeps_the_dashboard_running(port):
    actual, owner = _local_server.ensure_running(port, "")
    try:
        owner.process.stdin.close()  # A short script exits without stop_server().
        with pytest.raises(subprocess.TimeoutExpired):
            owner.process.wait(timeout=0.3)
        assert _local_server.ensure_running(port, "") == (actual, None)
    finally:
        _local_server._terminate(owner.process)


def test_async_shutdown_keeps_server_until_explicit_stop(port):
    async def exercise():
        client = await AsyncVisdom.create(port=port, autostart=True)
        try:
            assert await client.text("async")
            other = await AsyncVisdom.create(port=port, autostart=True)
            try:
                await other.stop_server()
                with pytest.raises(RuntimeError):
                    await other.text("closed")
                assert await client.text("owner still connected")
            finally:
                await other.shutdown()
            await client.shutdown()
            assert _local_server._is_visdom(port, "")
        finally:
            await client.stop_server()
        assert not _local_server._is_visdom(port, "")

    asyncio.run(exercise())
