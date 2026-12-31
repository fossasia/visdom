# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors

import json

import pytest
import requests

from visdom.mcp.reader import Reader, ReaderError

pytestmark = pytest.mark.unit


class Recorded(requests.adapters.BaseAdapter):
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []
        self.proxies = []

    def send(self, request, **kwargs):
        self.calls.append(request)
        self.proxies.append(
            requests.utils.select_proxy(request.url, kwargs.get("proxies"))
        )
        status, headers, body = next(self.replies)
        response = requests.Response()
        response.status_code = status
        response.headers.update(headers)
        response._content = json.dumps(body).encode()
        response._content_consumed = True
        response.request = request
        return response

    def close(self):
        pass


VERSION = {"X-Visdom-Read-Version": "1"}
OK = (200, VERSION, {"status": "ok"})


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_loopback_ignores_environment_proxies(monkeypatch, host):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:3128")
    for name in ("http_proxy", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    reader = Reader(f"http://{host}:8097", api_key="test-key", workspace="alpha")
    scope = {**VERSION, "X-Visdom-Workspace": "alpha"}
    wire = Recorded([OK, (200, scope, {"environments": []})])
    reader.session.mount("http://", wire)
    try:
        reader.read("env_state", {})
        assert wire.proxies == [None, None]
        assert all(r.headers["X-API-KEY"] == "test-key" for r in wire.calls)
    finally:
        reader.close()


def test_local_tls_keeps_custom_ca_without_using_a_proxy(monkeypatch):
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/custom/local-ca.pem")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    reader = Reader("https://localhost:8097")
    try:
        assert not reader.session.trust_env
        assert reader.session.verify == "/custom/local-ca.pem"
    finally:
        reader.close()


def test_discovery_is_lazy_and_hosted_requests_keep_scope():
    reader = Reader("https://example.test/vis/", api_key="key", workspace="alpha")
    scope = {**VERSION, "X-Visdom-Workspace": "alpha"}
    wire = Recorded(
        [OK, (200, scope, {"runs": []}), (200, scope, {"environments": []})]
    )
    reader.session.mount("https://", wire)
    assert reader.session.trust_env
    assert wire.calls == []
    reader.read("experiments/search", {})
    reader.read("env_state", {})
    assert [r.url for r in wire.calls] == [
        "https://example.test/vis/health",
        "https://example.test/vis/experiments/search",
        "https://example.test/vis/env_state",
    ]
    assert all(
        r.headers["X-API-KEY"] == "key" and r.headers["X-Visdom-Workspace"] == "alpha"
        for r in wire.calls
    )
    assert json.loads(wire.calls[1].body) == {"view": "summary"}


@pytest.mark.parametrize(
    "status,headers,error",
    [
        (200, {}, "upgrade"),
        (404, {}, "base URL"),
        (401, {}, "401"),
        (403, {}, "403"),
        (302, {"Location": "https://other.test"}, "redirect"),
    ],
)
def test_bad_health_stops_before_any_data_call(status, headers, error):
    reader = Reader("https://example.test/vis", api_key="key", workspace="alpha")
    wire = Recorded([(status, headers, {})])
    reader.session.mount("https://", wire)
    with pytest.raises(ReaderError, match=error):
        reader.read("env_state", {})
    assert len(wire.calls) == 1


def test_default_local_connection_reads_without_credentials(monkeypatch):
    for name in (
        "VISDOM_MCP_URL",
        "VISDOM_API_KEY",
        "VISDOM_WORKSPACE",
        "VISDOM_USERNAME",
        "VISDOM_PASSWORD",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(requests.sessions, "get_netrc_auth", lambda url: ("u", "p"))
    reader = Reader.from_environment()
    wire = Recorded([OK, (200, VERSION, {"environments": ["main"]})])
    reader.session.mount("http://", wire)
    assert reader.read("env_state", {}) == {"environments": ["main"]}
    assert [(r.method, r.url) for r in wire.calls] == [
        ("GET", "http://localhost:8097/health"),
        ("POST", "http://localhost:8097/env_state"),
    ]
    for request in wire.calls:
        for header in ("Authorization", "Cookie", "X-API-KEY", "X-Visdom-Workspace"):
            assert header not in request.headers


@pytest.mark.parametrize(
    "settings",
    [
        {"VISDOM_USERNAME": "tester"},
        {"VISDOM_PASSWORD": "unused"},
        {"VISDOM_USERNAME": "tester", "VISDOM_PASSWORD": "unused"},
    ],
)
def test_password_settings_fail_before_connecting(monkeypatch, settings):
    for name in ("VISDOM_USERNAME", "VISDOM_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="password login") as error:
        Reader.from_environment()
    assert "unused" not in str(error.value)


@pytest.mark.parametrize("status", [307, 308])
def test_read_redirect_never_forwards_the_workspace_key(status):
    reader = Reader("https://example.test/vis", api_key="key", workspace="alpha")
    wire = Recorded([OK, (status, {"Location": "https://other.test/"}, {})])
    reader.session.mount("https://", wire)
    with pytest.raises(ReaderError, match="redirect"):
        reader.read("env_state", {})
    assert [r.url for r in wire.calls] == [
        "https://example.test/vis/health",
        "https://example.test/vis/env_state",
    ]


@pytest.mark.parametrize("status", [401, 403])
def test_workspace_key_refusals_are_not_retried(status):
    reader = Reader("https://example.test", api_key="k", workspace="w")
    wire = Recorded([OK, (status, {}, {})])
    reader.session.mount("https://", wire)
    with pytest.raises(ReaderError, match=str(status)):
        reader.read("env_state", {})
    assert [r.path_url for r in wire.calls] == ["/health", "/env_state"]


@pytest.mark.parametrize("status", [401, 403])
def test_local_access_refusal_does_not_attempt_login(status):
    reader = Reader()
    wire = Recorded([OK, (status, {}, {})])
    reader.session.mount("http://", wire)
    with pytest.raises(ReaderError, match=f"{status}.*password login"):
        reader.read("env_state", {})
    assert [r.path_url for r in wire.calls] == ["/health", "/env_state"]


@pytest.mark.parametrize(
    "url,credentials",
    [
        ("http://example.test", {"api_key": "k", "workspace": "w"}),
        ("https://example.test", {"workspace": "w"}),
        ("http://localhost", {"api_key": "k"}),
        ("https://example.test", {}),
        ("http://example.test", {}),
        ("http://u:p@localhost:8097", {}),
        ("https://visdom.dev/vis/", {}),
        ("https://u:p@example.test", {}),
    ],
)
def test_invalid_connection_fails_before_network(url, credentials):
    with pytest.raises(ValueError):
        Reader(url, **credentials)


def test_size_errors_and_scope_refusals_are_reported():
    reader = Reader("https://example.test", api_key="k", workspace="w")
    wire = Recorded(
        [
            OK,
            (422, {}, {"error": "result_too_large"}),
            (403, {}, {}),
            (200, {**VERSION, "X-Visdom-Workspace": "w"}, {"rows": ["x" * 68000]}),
        ]
    )
    reader.session.mount("https://", wire)
    for message in ("result_too_large", "403", "64 KiB"):
        with pytest.raises(ReaderError, match=message):
            reader.read("experiments/compare", {"env_ids": ["a", "b"]})
    assert all(request.headers["X-Visdom-Workspace"] == "w" for request in wire.calls)


@pytest.mark.parametrize(
    "headers, error",
    [
        ({}, "compact"),
        (VERSION, "confirm the configured workspace"),
        (
            {**VERSION, "X-Visdom-Workspace": "other"},
            "confirm the configured workspace",
        ),
    ],
)
def test_unconfirmed_read_never_returns_an_unscoped_or_legacy_body(headers, error):
    reader = Reader("https://example.test/vis/", api_key="key", workspace="alpha")
    reader.session.mount(
        "https://", Recorded([OK, (200, headers, {"experiments": ["other"]})])
    )
    with pytest.raises(ReaderError, match=error):
        reader.read("experiments/search", {})
