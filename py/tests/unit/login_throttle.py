#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""The login rate limit, as the design agreed in #2411 shapes it.

The throttle counts only failed logins per address, refuses once the
count reaches the threshold, and forgets the count when its fixed wait
passes or a login from that address succeeds. Correct logins are never
counted, so any number of clients holding the right password can start
together -- the reservation machinery that refused some of them is gone.
These tests move time by hand through the ``now`` arguments the class
already takes, so nothing sleeps and every answer is exact.
"""

import pytest

from visdom.utils.server_utils import MAX_TRACKED_ADDRESSES, LoginThrottle

pytestmark = pytest.mark.unit


def test_an_untouched_address_is_never_refused():
    throttle = LoginThrottle(max_failures=3, lockout_seconds=60.0)
    assert throttle.refused_for("1.2.3.4", now=100.0) is None


def test_failures_below_the_threshold_do_not_refuse():
    throttle = LoginThrottle(max_failures=3, lockout_seconds=60.0)
    throttle.record_failure("1.2.3.4", now=100.0)
    throttle.record_failure("1.2.3.4", now=101.0)
    assert throttle.refused_for("1.2.3.4", now=102.0) is None


def test_reaching_the_threshold_refuses_for_the_full_wait():
    throttle = LoginThrottle(max_failures=3, lockout_seconds=60.0)
    for when in (100.0, 101.0, 102.0):
        throttle.record_failure("1.2.3.4", now=when)
    assert throttle.refused_for("1.2.3.4", now=102.0) == 60.0


def test_the_wait_counts_down_and_then_clears():
    throttle = LoginThrottle(max_failures=3, lockout_seconds=60.0)
    for when in (100.0, 101.0, 102.0):
        throttle.record_failure("1.2.3.4", now=when)
    assert throttle.refused_for("1.2.3.4", now=131.0) == 31.0
    assert throttle.refused_for("1.2.3.4", now=162.0) is None


def test_a_success_clears_the_count():
    throttle = LoginThrottle(max_failures=3, lockout_seconds=60.0)
    throttle.record_failure("1.2.3.4", now=100.0)
    throttle.record_failure("1.2.3.4", now=101.0)
    throttle.record_success("1.2.3.4")
    # The count starts over, so it takes the full threshold of fresh
    # failures to refuse again.
    for when in (103.0, 104.0):
        throttle.record_failure("1.2.3.4", now=when)
    assert throttle.refused_for("1.2.3.4", now=105.0) is None
    throttle.record_failure("1.2.3.4", now=105.0)
    assert throttle.refused_for("1.2.3.4", now=105.0) == 60.0


def test_successes_are_never_counted_as_failures():
    """The whole point of #2411: correct logins never touch the limit."""
    throttle = LoginThrottle(max_failures=3, lockout_seconds=60.0)
    for _ in range(1000):
        throttle.record_success("1.2.3.4")
    assert throttle.refused_for("1.2.3.4", now=100.0) is None


def test_addresses_are_counted_separately():
    throttle = LoginThrottle(max_failures=2, lockout_seconds=60.0)
    throttle.record_failure("1.2.3.4", now=100.0)
    throttle.record_failure("1.2.3.4", now=101.0)
    assert throttle.refused_for("1.2.3.4", now=101.0) == 60.0
    assert throttle.refused_for("5.6.7.8", now=101.0) is None


def test_a_success_cannot_unlock_another_address():
    throttle = LoginThrottle(max_failures=2, lockout_seconds=60.0)
    throttle.record_failure("1.2.3.4", now=100.0)
    throttle.record_failure("1.2.3.4", now=101.0)
    throttle.record_success("5.6.7.8")
    assert throttle.refused_for("1.2.3.4", now=101.0) == 60.0


def test_the_oldest_address_is_forgotten_when_the_table_fills():
    throttle = LoginThrottle(max_failures=1, lockout_seconds=60.0)
    first = "10.0.0.1"
    last = "10.4.0.0"
    # Fill the table one address at a time, newest last. The first
    # address is the one the table must drop to make room for the last.
    for i in range(MAX_TRACKED_ADDRESSES - 1):
        address = f"10.{(i + 1) // 256}.{(i + 1) % 256}"
        throttle.record_failure(address, now=100.0 + i)
    throttle.record_failure(last, now=200.0)
    assert throttle.refused_for(first, now=200.0) is None
    assert throttle.refused_for(last, now=200.0) == 60.0


def test_counts_survive_long_enough_to_be_useful():
    """A failure is remembered for the whole wait, not just the request."""
    throttle = LoginThrottle(max_failures=2, lockout_seconds=60.0)
    throttle.record_failure("1.2.3.4", now=100.0)
    # One failure short of the threshold, and the wait still ahead.
    assert throttle.refused_for("1.2.3.4", now=159.0) is None
    throttle.record_failure("1.2.3.4", now=159.0)
    assert throttle.refused_for("1.2.3.4", now=159.0) == 60.0


def test_a_count_does_not_carry_across_the_wait_it_belonged_to():
    """Ten failures, one a day, never lock the address out.

    A count older than the wait belongs to a window that has passed; the
    failure that arrives after it starts a fresh count. Before this, the
    tally never expired and a guess a day locked the door on the tenth
    day for a full minute.
    """
    throttle = LoginThrottle(max_failures=3, lockout_seconds=60.0)
    # Three failures, each days after the one before it.
    for day in range(3):
        throttle.record_failure("1.2.3.4", now=100_000.0 * day)
    assert throttle.refused_for("1.2.3.4", now=100_000.0 * 2) is None
    # The same failures close together are the pattern the limit exists
    # for, and they still refuse.
    throttle.record_success("1.2.3.4")
    for when in (200_000.0, 200_001.0, 200_002.0):
        throttle.record_failure("1.2.3.4", now=when)
    assert throttle.refused_for("1.2.3.4", now=200_002.0) == 60.0
