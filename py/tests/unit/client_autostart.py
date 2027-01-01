# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Local server management is strictly opt-in."""

import os
import subprocess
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


def test_slow_final_save_can_be_awaited_again_and_failure_is_reported(tmp_path):
    process = Mock()
    process.stdin.closed = True
    process.wait.side_effect = [subprocess.TimeoutExpired("visdom", 30), 1]
    client = Visdom(offline=True, log_to_filename=os.devnull)
    client._local_server = _local_server._OwnedServer(process, tmp_path)
    with pytest.raises(TimeoutError, match="still shutting down"):
        client.stop_server()
    with pytest.raises(RuntimeError, match="server.log"):
        client.stop_server()
    process.terminate.assert_not_called()
    process.kill.assert_not_called()
