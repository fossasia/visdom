#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Bad-body validation for ``DeleteEnvHandler`` and ``EnvStateHandler``."""

import asyncio
from types import SimpleNamespace

import pytest
import tornado.web

from visdom.server.handlers import web_handlers

pytestmark = pytest.mark.unit


def _make_handler(body, *, handler_cls):
    handler = handler_cls.__new__(handler_cls)
    handler.request = SimpleNamespace(body=body)
    handler.server_state = SimpleNamespace(
        login_enabled=False,
        readonly=False,
        state={"main": {"jsons": {}}},
    )
    return handler


@pytest.mark.parametrize(
    "handler_cls",
    [web_handlers.DeleteEnvHandler, web_handlers.EnvStateHandler],
)
@pytest.mark.parametrize(
    "body",
    [
        b"{not valid json",
        b"\xff\xfe",
        b"[]",
        b"null",
        b'"hello"',
        b"[" * 100_000 + b"]" * 100_000,
    ],
)
def test_bad_json_body_raises_400(handler_cls, body):
    handler = _make_handler(body, handler_cls=handler_cls)
    with pytest.raises(tornado.web.HTTPError) as exc_info:
        asyncio.run(handler.post())
    assert exc_info.value.status_code == 400


@pytest.mark.parametrize("bad_eid", [123, ["a"], {"a": 1}, True])
def test_delete_env_non_string_eid_raises_400(bad_eid):
    handler = _make_handler(b"{}", handler_cls=web_handlers.DeleteEnvHandler)
    with pytest.raises(tornado.web.HTTPError) as exc_info:
        web_handlers.DeleteEnvHandler.wrap_func(handler, {"eid": bad_eid})
    assert exc_info.value.status_code == 400
    assert "main" in handler.state


def test_delete_env_null_eid_is_noop():
    handler = _make_handler(b"{}", handler_cls=web_handlers.DeleteEnvHandler)
    result = web_handlers.DeleteEnvHandler.wrap_func(handler, {"eid": None})
    assert result is None
    assert "main" in handler.state


@pytest.mark.parametrize("body", [None, b"", b"   \t\n"])
def test_delete_env_blank_body_raises_400(body):
    handler = _make_handler(body, handler_cls=web_handlers.DeleteEnvHandler)
    with pytest.raises(tornado.web.HTTPError) as exc_info:
        asyncio.run(handler.post())
    assert exc_info.value.status_code == 400
