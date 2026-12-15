# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors

import hashlib
import json

import pytest
import requests

from visdom.mcp.reader import Reader, ReaderError

pytestmark = pytest.mark.unit


class Recorded(requests.adapters.BaseAdapter):
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def send(self, request, **kwargs):
        self.calls.append(request)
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


def test_discovery_is_lazy_and_hosted_requests_keep_scope():
    reader = Reader("https://example.test/vis/", api_key="key", workspace="alpha")
    scope = {**VERSION, "X-Visdom-Workspace": "alpha"}
    wire = Recorded(
        [OK, (200, scope, {"runs": []}), (200, scope, {"environments": []})]
    )
    reader.session.mount("https://", wire)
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
    reader = Reader("https://example.test/vis")
    wire = Recorded([(status, headers, {})])
    reader.session.mount("https://", wire)
    with pytest.raises(ReaderError, match=error):
        reader.read("env_state", {})
    assert len(wire.calls) == 1


def test_cookie_login_uses_existing_password_format():
    reader = Reader(
        "http://localhost:8097/vis/", username="tester", password="local-pass"
    )
    wire = Recorded([OK, (200, {}, {}), (404, {}, {"error": "Run not found"})])
    reader.session.mount("http://", wire)
    with pytest.raises(ReaderError, match="404"):
        reader.read("experiments/history", {"eid": "no", "metric": "loss"})
    assert wire.calls[0].method == "GET" and wire.calls[0].url.endswith("/health")
    assert json.loads(wire.calls[1].body) == {
        "username": "tester",
        "password": hashlib.sha256(b"local-pass").hexdigest(),
    }
    assert wire.calls[1].url == "http://localhost:8097/vis/"


def test_remote_cookie_login_requires_https():
    with pytest.raises(ValueError, match="Credentials require HTTPS"):
        Reader("http://example.test", username="tester", password="local-pass")


@pytest.mark.parametrize("status", [307, 308])
def test_login_redirect_never_forwards_the_password_digest(status):
    reader = Reader(
        "https://example.test/vis", username="tester", password="local-pass"
    )
    wire = Recorded([OK, (status, {"Location": "https://other.test/"}, {})])
    reader.session.mount("https://", wire)
    try:
        with pytest.raises(ReaderError, match="redirect"):
            reader.read("env_state", {})
        assert [r.url for r in wire.calls] == [
            "https://example.test/vis/health",
            "https://example.test/vis/",
        ]
    finally:
        reader.close()


@pytest.mark.parametrize("status", [400, 401, 403])
def test_rejected_password_returns_a_login_error(status):
    reader = Reader("http://localhost", username="tester", password="incorrect")
    wire = Recorded([OK, (status, {}, {})])
    reader.session.mount("http://", wire)
    with pytest.raises(ReaderError, match="username or password"):
        reader.read("env_state", {})
    assert len(wire.calls) == 2


def test_cookie_session_renews_once_and_reuses_the_new_login():
    reader = Reader("http://localhost", username="tester", password="local-pass")
    data = (200, VERSION, {"environments": ["main"]})
    login = (200, {}, {})
    wire = Recorded([OK, login, data, (401, {}, {}), login, data, data])
    reader.session.mount("http://", wire)

    for _ in range(3):
        assert reader.read("env_state", {}) == {"environments": ["main"]}

    assert [r.path_url for r in wire.calls] == [
        "/health",
        "/",
        "/env_state",
        "/env_state",
        "/",
        "/env_state",
        "/env_state",
    ]
    assert wire.calls[1].body == wire.calls[4].body
    assert wire.calls[3].body == wire.calls[5].body


def test_persistent_cookie_refusal_is_bounded_and_reported():
    reader = Reader("http://localhost", username="tester", password="local-pass")
    denied = (401, {}, {})
    login = (200, {}, {})
    wire = Recorded([OK, login, denied, login, denied, login, (200, VERSION, {})])
    reader.session.mount("http://", wire)

    with pytest.raises(ReaderError, match="401"):
        reader.read("env_state", {})
    assert [r.path_url for r in wire.calls] == [
        "/health",
        "/",
        "/env_state",
        "/",
        "/env_state",
    ]
    assert reader.read("env_state", {}) == {}
    assert [r.path_url for r in wire.calls[-2:]] == ["/", "/env_state"]


@pytest.mark.parametrize("status", [401, 403])
def test_workspace_key_refusals_are_not_retried(status):
    reader = Reader("https://example.test", api_key="k", workspace="w")
    wire = Recorded([OK, (status, {}, {})])
    reader.session.mount("https://", wire)
    with pytest.raises(ReaderError, match=str(status)):
        reader.read("env_state", {})
    assert [r.path_url for r in wire.calls] == ["/health", "/env_state"]


def test_cookie_permission_denial_does_not_repeat_the_login():
    reader = Reader("http://localhost", username="tester", password="local-pass")
    wire = Recorded([OK, (200, {}, {}), (403, {}, {})])
    reader.session.mount("http://", wire)
    with pytest.raises(ReaderError, match="403"):
        reader.read("env_state", {})
    assert [r.path_url for r in wire.calls] == ["/health", "/", "/env_state"]


@pytest.mark.parametrize(
    "url,credentials",
    [
        ("http://example.test", {"api_key": "k", "workspace": "w"}),
        ("https://example.test", {"workspace": "w"}),
        ("http://localhost", {"username": "u"}),
        (
            "http://localhost",
            {"api_key": "k", "workspace": "w", "username": "u", "password": "p"},
        ),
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
