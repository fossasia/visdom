#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import asyncio
import json
from types import SimpleNamespace
from unittest import mock

import pytest

from visdom.server.handlers.socket_handlers import (
    AnySocketHandlerOrWrapper,
    VisSocketHandlerOrWrapper,
)

pytestmark = pytest.mark.unit


BAD_MESSAGES = [
    "{bad",
    b"\xff\xfe",
    "[]",
    '"hello"',
    "null",
    "123",
    "[" * 100_000 + "]" * 100_000,
]


def _make_handler(cls):
    handler = cls.__new__(cls)
    handler.server_state = SimpleNamespace(sources={}, subs={})
    return handler


@pytest.mark.parametrize("message", BAD_MESSAGES)
def test_any_socket_on_message_ignores_bad_payloads(caplog, message):
    handler = _make_handler(AnySocketHandlerOrWrapper)

    with caplog.at_level("WARNING"):
        asyncio.run(handler.on_message(message))

    assert any("ignoring" in rec.message for rec in caplog.records)


@pytest.mark.parametrize("message", BAD_MESSAGES)
def test_vis_socket_on_message_ignores_bad_payloads(caplog, message):
    handler = _make_handler(VisSocketHandlerOrWrapper)

    with caplog.at_level("WARNING"):
        asyncio.run(handler.on_message(message))

    assert any("ignoring" in rec.message for rec in caplog.records)


def test_vis_socket_on_message_still_echoes_valid_dict():
    handler = _make_handler(VisSocketHandlerOrWrapper)
    source = mock.Mock()
    handler.server_state.sources = {"s1": source}
    payload = {"cmd": "echo", "data": "ping"}

    asyncio.run(handler.on_message(json.dumps(payload)))

    source.write_message.assert_called_once_with(json.dumps(payload))
