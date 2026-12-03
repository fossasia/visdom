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


OK = (200, {"X-Visdom-Read-Version": "1"}, {"status": "ok"})


def test_discovery_is_lazy_and_hosted_requests_keep_scope():
    reader = Reader("https://example.test/vis/", api_key="key", workspace="alpha")
    wire = Recorded([OK, (200, {}, {"runs": []}), (200, {}, {"environments": []})])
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
    wire = Recorded([(200, {}, {}), OK, (404, {}, {"error": "Run not found"})])
    reader.session.mount("http://", wire)
    with pytest.raises(ReaderError, match="404"):
        reader.read("experiments/history", {"eid": "no", "metric": "loss"})
    assert json.loads(wire.calls[0].body) == {
        "username": "tester",
        "password": hashlib.sha256(b"local-pass").hexdigest(),
    }
    assert wire.calls[0].url == "http://localhost:8097/vis/"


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
            (200, {}, {"rows": ["x" * 68000]}),
        ]
    )
    reader.session.mount("https://", wire)
    for message in ("result_too_large", "403", "64 KiB"):
        with pytest.raises(ReaderError, match=message):
            reader.read("experiments/compare", {"env_ids": ["a", "b"]})
    assert all(request.headers["X-Visdom-Workspace"] == "w" for request in wire.calls)
