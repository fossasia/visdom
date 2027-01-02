# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Local server management is strictly opt-in."""

from concurrent.futures import ThreadPoolExecutor
import os
import socket
import subprocess
import threading
from unittest.mock import Mock

import pytest

from visdom import Visdom, _local_server

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"autostart": True, "offline": True, "log_to_filename": os.devnull},
        {"autostart": True, "server": "http://localhost.example.org"},
        {"autostart": True, "server": "https://localhost"},
        {"autostart": True, "username": "name", "password": "test"},
        {"autostart": True, "api_key": "test", "workspace": "research"},
        {"autostart": True, "proxies": {"http": "http://proxy:8080"}},
    ],
)
def test_normal_connections_never_launch_or_open(monkeypatch, options):
    start = Mock(side_effect=AssertionError("unexpected server startup"))
    monkeypatch.setattr(_local_server, "ensure_running", start)
    monkeypatch.setattr(_local_server, "show_dashboard", start)
    monkeypatch.setattr(Visdom, "_register_env", lambda *a: True)
    monkeypatch.setattr(Visdom, "_start_session_reaper", lambda self: None)
    client = Visdom(use_incoming_socket=False, open_browser=True, **options)
    client.stop_server()
    start.assert_not_called()


def test_failed_client_setup_stops_its_child(monkeypatch):
    server = Mock()
    monkeypatch.setattr(_local_server, "ensure_running", lambda *a: (12345, server))
    monkeypatch.setattr(Visdom, "_register_env", lambda *a: False)
    with pytest.raises(ConnectionError):
        Visdom(autostart=True, use_incoming_socket=False)
    server.stop.assert_called_once()


def test_decoder_recursion_limit_treats_port_as_occupied(monkeypatch):
    monkeypatch.setattr(_local_server, "_get", lambda *a: b"[]")
    monkeypatch.setattr(_local_server.json, "loads", Mock(side_effect=RecursionError))
    assert not _local_server._is_visdom(8097, "")


@pytest.mark.parametrize("prefix", ["/a+b", "/lab one", "/模型", "/lab%2b", "/a/../b"])
def test_unsupported_prefix_fails_before_launch(monkeypatch, prefix):
    launch = Mock(side_effect=AssertionError("unexpected launch"))
    monkeypatch.setattr(_local_server, "_launch", launch)
    with pytest.raises(ValueError, match="base_url"):
        _local_server.ensure_running(8097, prefix)


def test_base_url_directories_stay_distinct_on_case_insensitive_disks():
    lower = _local_server._directory(8097, "/lab")
    upper = _local_server._directory(8097, "/Lab")
    assert lower.name.casefold() != upper.name.casefold()


def test_shared_home_keeps_stores_and_listener_locks_per_host(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(socket, "gethostname", lambda: "worker-a")
    store = _local_server._directory(8097, "/lab")
    with _local_server._register_listener(8097) as first:
        monkeypatch.setattr(socket, "gethostname", lambda: "worker-b")
        assert _local_server._directory(8097, "/lab") != store
        with _local_server._register_listener(8097) as second:
            assert first.name != second.name


def test_waiter_rechecks_requested_port_when_lock_becomes_free(monkeypatch, tmp_path):
    monkeypatch.setattr(_local_server, "_directory", lambda *a: tmp_path)
    monkeypatch.setattr(_local_server, "_try_lock", Mock(side_effect=[False, True]))
    monkeypatch.setattr(_local_server, "_is_visdom", Mock(side_effect=[False, True]))
    launch = Mock(side_effect=AssertionError("duplicate launch"))
    monkeypatch.setattr(_local_server, "_launch", launch)
    assert _local_server.ensure_running(8097, "") == (8097, None)
    launch.assert_not_called()


def test_startup_with_a_redirector_reports_the_server_pid(monkeypatch, tmp_path):
    # Windows venv launchers start the interpreter in a separate process.
    process = Mock(pid=123)
    process.poll.side_effect = [None, 1]
    monkeypatch.setattr(_local_server, "_directory", lambda *a: tmp_path)
    monkeypatch.setattr(_local_server, "_is_visdom", Mock(side_effect=[False, True]))

    def redirect(command, **options):
        launch_id = options["env"]["_VISDOM_LAUNCH_ID"]
        (tmp_path / "port").write_text(f"456 8097 {launch_id}")
        return process

    monkeypatch.setattr(subprocess, "Popen", redirect)
    port, owner = _local_server.ensure_running(8097, "")
    assert port == 8097
    assert owner.process is process
    assert owner.pid == 456


def test_startup_timeout_reaps_the_child(monkeypatch, tmp_path):
    process = Mock()
    process.poll.return_value = None
    monkeypatch.setattr(_local_server, "_launch", lambda *a: process)
    monkeypatch.setattr(_local_server, "_is_visdom", lambda *a: False)
    monkeypatch.setattr(_local_server, "_STARTUP_TIMEOUT", 0)
    monkeypatch.setattr(_local_server, "_directory", lambda *a: tmp_path)
    with pytest.raises(TimeoutError):
        _local_server.ensure_running(8097, "")
    process.terminate.assert_called_once()
    process.wait.assert_called_once()


def test_early_exit_shows_the_server_log(monkeypatch, tmp_path):
    process = Mock()
    process.poll.return_value = 1
    monkeypatch.setattr(_local_server, "_launch", lambda *a: process)
    monkeypatch.setattr(_local_server, "_is_visdom", lambda *a: False)
    monkeypatch.setattr(_local_server, "_directory", lambda *a: tmp_path)
    with pytest.raises(RuntimeError, match="server.log"):
        _local_server.ensure_running(8097, "")
    process.terminate.assert_not_called()


def test_concurrent_stops_signal_the_child_once(tmp_path):
    reader, writer = os.pipe()
    start = threading.Barrier(8)
    with os.fdopen(reader, "rb") as messages:
        with os.fdopen(writer, "wb") as pipe:
            process = Mock(stdin=pipe)
            process.wait.return_value = 0
            server = _local_server._OwnedServer(process, tmp_path, pid=123)

            def stop(_):
                start.wait(timeout=5)
                server.stop()

            with ThreadPoolExecutor(8) as pool:
                list(pool.map(stop, range(8)))
        assert messages.read() == b"s"


def test_slow_final_save_can_be_awaited_again_and_failure_is_reported(tmp_path):
    process = Mock()
    process.stdin.closed = True
    process.wait.side_effect = [subprocess.TimeoutExpired("visdom", 30), 1]
    client = Visdom(offline=True, log_to_filename=os.devnull)
    client._local_server = _local_server._OwnedServer(process, tmp_path, pid=123)
    with pytest.raises(TimeoutError, match="still shutting down"):
        client.stop_server()
    with pytest.raises(RuntimeError, match="server.log"):
        client.stop_server()
    process.terminate.assert_not_called()
    process.kill.assert_not_called()
