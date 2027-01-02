#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import json
import traceback
from types import SimpleNamespace
from unittest import mock

import pytest
from websocket._http import proxy_info

import visdom
from visdom import Visdom

pytestmark = pytest.mark.unit


def _client():
    client = Visdom.__new__(Visdom)
    client.event_handlers = {}
    client.socket_alive = False
    client.socket_connection_achieved = False
    client.api_key = None
    client.workspace = None
    return client


def test_shared_incoming_handler_accepts_alive_handshake():
    client = _client()

    client._handle_incoming_message(
        json.dumps({"command": "alive", "data": "vis_alive"})
    )

    assert client.socket_alive
    assert client.socket_connection_achieved


@pytest.mark.parametrize(
    "env, eid",
    [
        ("train", "train"),
        ("run/fold", "run_fold"),
        ("run\\fold", "run_fold"),
        (" run ", "run"),
        ("run\nfold", "run-fold"),
        ("run\rfold", "run-fold"),
        ("実験/fold", "実験_fold"),
        ("", ""),
    ],
)
def test_scoped_callbacks_use_the_server_environment_id(offline_client, env, eid):
    client = offline_client
    client.use_socket = True
    seen = []
    other_env = mock.Mock()
    other_window = mock.Mock()
    client.register_event_handler(seen.append, "pane", env=env)
    client.register_event_handler(other_env, "pane", env="other")
    client.register_event_handler(other_window, "other-pane", env=env)
    message = {"target": "pane", "eid": eid, "event_type": "KeyPress"}

    client._handle_incoming_message(json.dumps(message))

    assert seen == [message]
    other_env.assert_not_called()
    other_window.assert_not_called()


@pytest.mark.parametrize("operation", ["register", "clear"])
@pytest.mark.parametrize(
    "env",
    [0, 42, False, 1.5, b"run/fold", ["train"], {"env": "train"}, ("train",), object()],
    ids=[
        "zero",
        "integer",
        "boolean",
        "float",
        "bytes",
        "list",
        "dict",
        "tuple",
        "object",
    ],
)
def test_callback_methods_reject_non_string_env_without_changing_handlers(
    offline_client, operation, env
):
    client = offline_client
    client.use_socket = True
    scoped = mock.Mock()
    global_handler = mock.Mock()
    client.register_event_handler(scoped, "pane", env="run/fold")
    client.register_event_handler(global_handler, "pane")
    before = {key: list(handlers) for key, handlers in client.event_handlers.items()}

    with pytest.raises(TypeError, match="env must be a string or None"):
        if operation == "register":
            client.register_event_handler(mock.Mock(), "pane", env=env)
        else:
            client.clear_event_handlers("pane", env=env)

    assert client.event_handlers == before
    message = {"target": "pane", "eid": "run_fold", "event_type": "Click"}
    client._handle_incoming_message(json.dumps(message))
    scoped.assert_called_once_with(message)
    global_handler.assert_called_once_with(message)


@pytest.mark.parametrize("registered_env", ["run/fold", "run_fold"])
@pytest.mark.parametrize("cleared_env", ["run/fold", "run_fold"])
def test_clear_scoped_callbacks_accepts_raw_or_normalized_environment(
    offline_client, registered_env, cleared_env
):
    client = offline_client
    client.use_socket = True
    scoped = mock.Mock()
    other_env = mock.Mock()
    global_handler = mock.Mock()
    client.register_event_handler(scoped, "pane", env=registered_env)
    client.register_event_handler(other_env, "pane", env="other")
    client.register_event_handler(global_handler, "pane")

    client.clear_event_handlers("pane", env=cleared_env)
    message = {"target": "pane", "eid": "run_fold", "event_type": "Click"}
    client._handle_incoming_message(json.dumps(message))
    other_message = dict(message, eid="other")
    client._handle_incoming_message(json.dumps(other_message))

    scoped.assert_not_called()
    other_env.assert_called_once_with(other_message)
    assert global_handler.call_args_list == [
        mock.call(message),
        mock.call(other_message),
    ]


def test_clearing_global_callbacks_keeps_scoped_callbacks(offline_client):
    client = offline_client
    client.use_socket = True
    scoped = mock.Mock()
    global_handler = mock.Mock()
    client.register_event_handler(scoped, "pane", env="run/fold")
    client.register_event_handler(global_handler, "pane")

    client.clear_event_handlers("pane")
    message = {"target": "pane", "eid": "run_fold", "event_type": "Click"}
    client._handle_incoming_message(json.dumps(message))

    scoped.assert_called_once_with(message)
    global_handler.assert_not_called()


def test_shared_incoming_handler_isolates_callback_failures():
    client = _client()
    calls = []

    def failing_handler(message):
        calls.append(("failing", message))
        raise RuntimeError("callback failed")

    def env_handler(message):
        calls.append(("env", message))

    def global_handler(message):
        calls.append(("global", message))

    client.event_handlers = {
        ("train", "pane"): [failing_handler, env_handler],
        (None, "pane"): [global_handler],
    }
    message = {"target": "pane", "eid": "train", "event_type": "Click"}

    with mock.patch.object(visdom.traceback, "print_exc") as print_exc:
        client._handle_incoming_message(json.dumps(message))

    assert [name for name, _ in calls] == ["failing", "env", "global"]
    assert all(received == message for _, received in calls)
    print_exc.assert_called_once_with()


def test_polling_runner_uses_shared_message_handler():
    client = _client()
    client.server = "http://localhost"
    client.port = 8097
    client.base_url = ""
    client.use_socket = True
    client.socket_alive = True
    raw_message = json.dumps({"target": "pane", "eid": "train"})
    requests = []

    def handle_post(url, data):
        requests.append((url, json.loads(data)))
        if len(requests) == 1:
            return json.dumps({"success": True, "sid": "source-1"})
        client.use_socket = False
        return json.dumps({"success": True, "messages": [raw_message]})

    client._handle_post = mock.Mock(side_effect=handle_post)
    client._handle_incoming_message = mock.Mock()

    with mock.patch.object(visdom.time, "sleep") as sleep:
        client._run_polling()

    assert client.vis_sid == "source-1"
    assert requests == [
        (
            "http://localhost:8097/vis_socket_wrap",
            {"message_type": "init"},
        ),
        (
            "http://localhost:8097/vis_socket_wrap",
            {"message_type": "query", "sid": "source-1"},
        ),
    ]
    client._handle_incoming_message.assert_called_once_with(raw_message)
    sleep.assert_called_once_with(0.1)
    assert not client.socket_alive


def test_polling_ignores_bad_messages_and_isolates_handler_failures(caplog):
    client = _client()
    client.server = "http://localhost"
    client.port = 8097
    client.base_url = ""
    client.use_socket = True
    calls = []

    def failing_handler(message):
        calls.append(("failing", message))
        raise RuntimeError("callback failed")

    def healthy_handler(message):
        calls.append(("healthy", message))

    client.event_handlers = {
        ("train", "pane"): [failing_handler, healthy_handler],
    }
    message = {"target": "pane", "eid": "train", "event_type": "Click"}
    requests = []

    def handle_post(_url, data):
        request = json.loads(data)
        requests.append(request)
        if request["message_type"] == "init":
            return json.dumps({"success": True, "sid": "source-1"})

        client.use_socket = False
        return json.dumps(
            {
                "success": True,
                "messages": ["not-json", json.dumps(message)],
            }
        )

    client._handle_post = mock.Mock(side_effect=handle_post)

    with (
        mock.patch.object(visdom.time, "sleep") as sleep,
        mock.patch.object(visdom.traceback, "print_exc") as print_exc,
    ):
        client._run_polling()

    assert [name for name, _ in calls] == ["failing", "healthy"]
    assert all(received == message for _, received in calls)
    assert requests == [
        {"message_type": "init"},
        {"message_type": "query", "sid": "source-1"},
    ]
    assert "failed to decode incoming message" in caplog.text
    print_exc.assert_called_once_with()
    sleep.assert_called_once_with(0.1)
    assert not client.socket_alive


def test_websocket_runner_uses_shared_message_handler():
    client = _client()
    client.server = "http://localhost"
    client.server_base_name = "localhost"
    client.port = 8097
    client.base_url = ""
    client.http_proxy_host = None
    client.http_proxy_port = None
    client.ssl_verify = True
    client.use_socket = True
    client._handle_incoming_message = mock.Mock()
    ws = mock.Mock()
    ws.run_forever.side_effect = lambda **kwargs: setattr(client, "use_socket", False)

    with (
        mock.patch.object(
            Visdom,
            "session",
            new_callable=mock.PropertyMock,
            return_value=SimpleNamespace(cookies={}),
        ),
        mock.patch.object(
            visdom.websocket, "WebSocketApp", return_value=ws
        ) as websocket_app,
        mock.patch.object(visdom.time, "sleep"),
    ):
        client._run_websocket()

    on_message = websocket_app.call_args.kwargs["on_message"]
    on_message(ws, "raw-message")

    client._handle_incoming_message.assert_called_once_with("raw-message")
    ws.run_forever.assert_called_once_with(
        http_proxy_host=None,
        http_proxy_port=None,
        ping_timeout=100.0,
    )
    ws.close.assert_called_once_with()


def test_websocket_runner_preserves_wss_ssl_options():
    client = _client()
    client.server = "https://localhost"
    client.server_base_name = "localhost"
    client.port = 8097
    client.base_url = ""
    client.http_proxy_host = None
    client.http_proxy_port = None
    client.ssl_verify = False
    client.use_socket = True
    ws = mock.Mock()
    ws.run_forever.side_effect = lambda **kwargs: setattr(client, "use_socket", False)

    with (
        mock.patch.object(
            Visdom,
            "session",
            new_callable=mock.PropertyMock,
            return_value=SimpleNamespace(cookies={}),
        ),
        mock.patch.object(
            visdom.websocket, "WebSocketApp", return_value=ws
        ) as websocket_app,
        mock.patch.object(visdom.time, "sleep"),
    ):
        client._run_websocket()

    assert websocket_app.call_args.args[0] == "wss://localhost:8097/vis_socket"
    ws.run_forever.assert_called_once_with(
        http_proxy_host=None,
        http_proxy_port=None,
        ping_timeout=100.0,
        sslopt={"cert_reqs": visdom.ssl.CERT_NONE},
    )


def test_setup_polling_uses_merged_socket_setup():
    client = _client()
    client.setup_socket = mock.Mock()

    client.setup_polling()

    client.setup_socket.assert_called_once_with(polling=True)


@pytest.mark.parametrize(
    ("polling", "runner_name"),
    [
        (False, "_run_websocket"),
        (True, "_run_polling"),
    ],
)
def test_setup_socket_selects_daemon_runner(polling, runner_name):
    client = _client()
    thread = mock.Mock()

    with mock.patch.object(
        visdom.threading, "Thread", return_value=thread
    ) as thread_class:
        client.setup_socket(polling=polling)

    thread_class.assert_called_once_with(
        target=getattr(client, runner_name),
        name="Visdom-Socket-Thread",
        daemon=True,
    )
    thread.start.assert_called_once_with()
    assert client.socket_thread is thread


@pytest.mark.parametrize(
    ("proxy_url", "expected_host", "expected_port", "expected_auth", "expected_type"),
    [
        ("http://127.0.0.1:8080", "127.0.0.1", 8080, None, None),
        (
            "http://user:p%40ss@127.0.0.1:8080",
            "127.0.0.1",
            8080,
            ("user", "p@ss"),
            None,
        ),
        ("socks5://127.0.0.1:1080", "127.0.0.1", 1080, None, "socks5"),
        ("http://[::1]:8080", "::1", 8080, None, None),
        ("localhost:3128", "localhost", 3128, None, None),
        ("127.0.0.1", "127.0.0.1", None, None, None),
        ("http://127.0.0.1", "127.0.0.1", None, None, None),
        ("  http://127.0.0.1:8080  ", "127.0.0.1", 8080, None, None),
        ("", None, None, None, None),
        ("   ", None, None, None, None),
        (None, None, None, None, None),
        (123, None, None, None, None),
    ],
)
def test_init_parses_http_proxy_urls(
    tmp_path, proxy_url, expected_host, expected_port, expected_auth, expected_type
):
    client = Visdom(
        proxies={"http": proxy_url},
        offline=True,
        log_to_filename=str(tmp_path / "vis.log"),
    )
    assert client.http_proxy_host == expected_host
    assert client.http_proxy_port == expected_port
    assert client.http_proxy_auth == expected_auth
    assert client.http_proxy_type == expected_type
    if isinstance(proxy_url, str) and proxy_url.strip():
        assert client.proxies == {"http": proxy_url.strip()}
    else:
        assert client.proxies == {}


def test_websocket_runner_forwards_proxy_auth_and_type(tmp_path):
    client = Visdom(
        proxies={"http": "socks5://user:pass@127.0.0.1:1080"},
        offline=True,
        log_to_filename=str(tmp_path / "vis.log"),
    )
    client.use_socket = True
    ws = mock.Mock()
    ws.run_forever.side_effect = lambda **kwargs: setattr(client, "use_socket", False)

    with (
        mock.patch.object(
            Visdom,
            "session",
            new_callable=mock.PropertyMock,
            return_value=SimpleNamespace(cookies={}),
        ),
        mock.patch.object(visdom.websocket, "WebSocketApp", return_value=ws),
        mock.patch.object(visdom.time, "sleep"),
    ):
        client._run_websocket()

    ws.run_forever.assert_called_once_with(
        http_proxy_host="127.0.0.1",
        http_proxy_port=1080,
        http_proxy_auth=("user", "pass"),
        proxy_type="socks5",
        ping_timeout=100.0,
    )


def test_legacy_proxy_args_clear_parsed_auth_and_type(tmp_path):
    with pytest.warns(DeprecationWarning):
        client = Visdom(
            proxies={"http": "socks5://user:pass@127.0.0.1:1080"},
            http_proxy_host="127.0.0.2",
            http_proxy_port=3128,
            offline=True,
            log_to_filename=str(tmp_path / "vis.log"),
        )
    assert client.http_proxy_host == "127.0.0.2"
    assert client.http_proxy_port == 3128
    assert client.http_proxy_auth is None
    assert client.http_proxy_type is None


def test_websocket_runner_defaults_port_for_portless_proxy(tmp_path):
    client = Visdom(
        proxies={"http": "http://proxy.example"},
        offline=True,
        log_to_filename=str(tmp_path / "vis.log"),
    )
    assert client.http_proxy_port is None
    client.use_socket = True
    ws = mock.Mock()
    ws.run_forever.side_effect = lambda **kwargs: setattr(client, "use_socket", False)

    with (
        mock.patch.object(
            Visdom,
            "session",
            new_callable=mock.PropertyMock,
            return_value=SimpleNamespace(cookies={}),
        ),
        mock.patch.object(visdom.websocket, "WebSocketApp", return_value=ws),
        mock.patch.object(visdom.time, "sleep"),
    ):
        client._run_websocket()

    ws.run_forever.assert_called_once_with(
        http_proxy_host="proxy.example",
        http_proxy_port=80,
        proxy_type="http",
        ping_timeout=100.0,
    )
    info = proxy_info(**ws.run_forever.call_args.kwargs)
    assert info.proxy_host == "proxy.example"
    assert info.proxy_port == 80
    assert info.proxy_protocol == "http"


def test_websocket_runner_passes_http_proxy_type_to_websocket_client(tmp_path):
    client = Visdom(
        proxies={"http": "http://user:pass@proxy.example:8080"},
        offline=True,
        log_to_filename=str(tmp_path / "vis.log"),
    )
    client.use_socket = True
    ws = mock.Mock()
    ws.run_forever.side_effect = lambda **kwargs: setattr(client, "use_socket", False)

    with (
        mock.patch.object(
            Visdom,
            "session",
            new_callable=mock.PropertyMock,
            return_value=SimpleNamespace(cookies={}),
        ),
        mock.patch.object(visdom.websocket, "WebSocketApp", return_value=ws),
        mock.patch.object(visdom.time, "sleep"),
    ):
        client._run_websocket()

    ws.run_forever.assert_called_once_with(
        http_proxy_host="proxy.example",
        http_proxy_port=8080,
        http_proxy_auth=("user", "pass"),
        proxy_type="http",
        ping_timeout=100.0,
    )
    info = proxy_info(**ws.run_forever.call_args.kwargs)
    assert info.proxy_host == "proxy.example"
    assert info.proxy_port == 8080
    assert info.auth == ("user", "pass")
    assert info.proxy_protocol == "http"


def test_websocket_runner_rejects_https_proxy_scheme(tmp_path):
    client = Visdom(
        proxies={"http": "https://user:pass@proxy.example:8443"},
        offline=True,
        log_to_filename=str(tmp_path / "vis.log"),
    )
    client.use_socket = True

    with (
        mock.patch.object(
            Visdom,
            "session",
            new_callable=mock.PropertyMock,
            return_value=SimpleNamespace(cookies={}),
        ),
        mock.patch.object(visdom.websocket, "WebSocketApp") as websocket_app,
        mock.patch.object(visdom.websocket, "create_connection") as create_conn,
        mock.patch.object(visdom.time, "sleep"),
    ):
        with mock.patch.object(visdom.logger, "error") as log_error:
            client._run_websocket()

    assert not client.use_socket
    websocket_app.assert_not_called()
    create_conn.assert_not_called()
    log_msg = str(log_error.call_args.args[0])
    assert "Unsupported WebSocket proxy scheme: https" in log_msg
    assert "disabling socket" in log_msg
    assert "attempting restart" not in log_msg


@pytest.mark.parametrize(
    "bad_proxy",
    [
        "http://127.0.0.1:notaport",
        "http://user:supersecret@127.0.0.1:notaport",
        "http://user:Secr3t#x@host:3128",
        "http://user:Secr3t?x@host:3128",
        "http://user:Secr3t/x@host:3128",
        "http://127.0.0.1:99999",
        "http://[::1",
        "http://",
        ":8080",
    ],
)
def test_init_rejects_invalid_proxy_url_with_context(tmp_path, bad_proxy):
    with pytest.raises(ValueError, match=r"proxies\['http'\]") as exc_info:
        Visdom(
            proxies={"http": bad_proxy},
            offline=True,
            log_to_filename=str(tmp_path / "vis.log"),
        )
    exc = exc_info.value
    assert exc.__cause__ is None
    assert exc.__context__ is None or exc.__suppress_context__ is True
    formatted = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    for secret in ("supersecret", "Secr3t"):
        assert secret not in str(exc)
        assert secret not in formatted
