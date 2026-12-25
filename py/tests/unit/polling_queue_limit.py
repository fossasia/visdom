# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Unit tests for bounded polling socket queues (issue #2177)."""

from collections import deque

import pytest

from visdom.server.handlers import socket_handlers
from visdom.server.handlers.socket_handlers import (
    MAX_POLL_QUEUE_BYTES,
    MAX_POLL_QUEUE_MESSAGES,
    WS_TRY_AGAIN_LATER,
    AnySocketWrapper,
)

pytestmark = pytest.mark.unit


class _DummyPollWrapper(AnySocketWrapper):
    def __init__(self):
        self.polling = True
        self.sid = "poll-test-sid"
        self.messages = deque()
        self.queued_bytes = 0
        self.closed = False
        self.close_code = None
        self.close_reason = None

    def on_close(self):
        self.closed = True

    def close(self, code=None, reason=None):
        self.close_code = code
        self.close_reason = reason
        super().close(code=code, reason=reason)


def test_polling_queue_tracks_bytes_and_resets_on_read():
    wrapper = _DummyPollWrapper()
    wrapper.write_message("hello")
    wrapper.write_message(b"world!")

    assert wrapper.queued_bytes == 11
    assert wrapper.get_messages() == ["hello", b"world!"]
    assert wrapper.queued_bytes == 0


def test_polling_queue_closes_and_clears_when_message_limit_exceeded():
    wrapper = _DummyPollWrapper()
    for i in range(MAX_POLL_QUEUE_MESSAGES):
        wrapper.write_message(str(i))

    assert not wrapper.closed
    assert len(wrapper.messages) == MAX_POLL_QUEUE_MESSAGES

    wrapper.write_message("overflow")
    assert wrapper.closed
    assert wrapper.close_code == WS_TRY_AGAIN_LATER
    assert len(wrapper.messages) == 0
    assert wrapper.queued_bytes == 0


def test_polling_queue_closes_and_clears_when_byte_limit_exceeded(monkeypatch):
    monkeypatch.setattr(socket_handlers, "MAX_POLL_QUEUE_BYTES", 10)
    wrapper = _DummyPollWrapper()
    wrapper.write_message("123456")
    assert not wrapper.closed
    assert wrapper.queued_bytes == 6

    wrapper.write_message("78901")
    assert wrapper.closed
    assert wrapper.close_code == WS_TRY_AGAIN_LATER
    assert len(wrapper.messages) == 0
    assert wrapper.queued_bytes == 0


def test_polling_queue_allows_single_large_message_on_empty_queue():
    wrapper = _DummyPollWrapper()
    payload = "x" * (MAX_POLL_QUEUE_BYTES + 1)

    wrapper.write_message(payload)
    assert not wrapper.closed
    assert len(wrapper.messages) == 1
    assert wrapper.queued_bytes == MAX_POLL_QUEUE_BYTES + 1

    wrapper.write_message("second")
    assert wrapper.closed
    assert len(wrapper.messages) == 0
    assert wrapper.queued_bytes == 0
