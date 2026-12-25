# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Unit tests for bounded polling socket queues (issue #2177)."""

from collections import deque
from types import SimpleNamespace

import pytest

from visdom.server.handlers.socket_handlers import (
    WS_TRY_AGAIN_LATER,
    AnySocketWrapper,
)

pytestmark = pytest.mark.unit


class _DummyPollWrapper(AnySocketWrapper):
    def __init__(self, max_bytes=0, max_messages=0):
        self.server_state = SimpleNamespace(
            max_poll_queue_bytes=max_bytes, max_poll_queue_messages=max_messages
        )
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
    wrapper = _DummyPollWrapper(max_bytes=11)
    wrapper.write_message("hello")
    wrapper.write_message(b"world!")

    assert wrapper.queued_bytes == 11
    assert wrapper.get_messages() == ["hello", b"world!"]
    assert wrapper.queued_bytes == 0


def test_polling_queue_closes_and_clears_when_message_limit_exceeded():
    wrapper = _DummyPollWrapper(max_messages=3)
    for i in range(3):
        wrapper.write_message(str(i))

    assert not wrapper.closed
    assert len(wrapper.messages) == 3

    wrapper.write_message("overflow")
    assert wrapper.closed
    assert wrapper.close_code == WS_TRY_AGAIN_LATER
    assert len(wrapper.messages) == 0
    assert wrapper.queued_bytes == 0


def test_polling_queue_closes_and_clears_when_byte_limit_exceeded():
    wrapper = _DummyPollWrapper(max_bytes=10)
    wrapper.write_message("ééé")
    assert not wrapper.closed
    assert wrapper.queued_bytes == 6

    wrapper.write_message("78901")
    assert wrapper.closed
    assert wrapper.close_code == WS_TRY_AGAIN_LATER
    assert len(wrapper.messages) == 0
    assert wrapper.queued_bytes == 0


def test_oversized_first_message_closes_and_later_writes_are_ignored():
    wrapper = _DummyPollWrapper(max_bytes=4)
    wrapper.write_message("large")
    assert wrapper.closed
    wrapper.write_message("late")
    assert wrapper.queued_bytes == 0
    assert wrapper.get_messages() == []


def test_unlimited_polling_does_not_enforce_the_previous_fixed_limits():
    wrapper = _DummyPollWrapper()
    payload = "x" * 17_000
    for _ in range(1001):
        wrapper.write_message(payload)
    assert not wrapper.closed
    assert wrapper.get_messages() == [payload] * 1001
