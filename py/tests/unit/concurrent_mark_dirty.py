# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""
Tests for thread safety of dirty_envs counter in ServerState.

These tests verify that concurrent calls to mark_dirty() do not lose updates
due to race conditions, which could delay autosaves and lead to data loss.
"""

import pytest
import threading
import time

from visdom.server.server_state import ServerState

pytestmark = pytest.mark.unit


def _minimal_server_state(**overrides):
    """Create a minimal ServerState for testing.

    Args:
        **overrides: Override default values for any ServerState parameter.

    Returns:
        ServerState: A configured server state instance.
    """
    defaults = {
        "state": {},
        "subs": {},
        "sources": {},
        "storage": None,
        "env_path": None,
        "port": 8097,
        "login_enabled": False,
        "readonly": False,
        "user_credential": None,
        "base_url": "",
        "wrap_socket": False,
        "user_settings": {},
        "max_text_lines": 100,
        "max_old_content": 100,
        "max_image_history": 10,
        "max_plot_history": 10,
        "save_interval": 0.1,
        "save_threshold": 999999,  # Very high to prevent auto-flush during tests
        "env_idle_seconds": 0,
    }
    defaults.update(overrides)
    return ServerState(**defaults)


def test_mark_dirty_single_threaded():
    """mark_dirty() should increment counter correctly in single-threaded context"""
    state = _minimal_server_state()
    eid = "test_env"

    # Ensure environment exists to prevent flush from deleting the counter
    state.state[eid] = {"jsons": {}}

    # Mark dirty 10 times
    for _ in range(10):
        state.mark_dirty(eid)

    assert state.dirty_envs[eid] == 10, "Single-threaded marks should count correctly"


def test_mark_dirty_concurrent_updates():
    """Concurrent mark_dirty calls should not lose updates due to race conditions"""
    state = _minimal_server_state()
    eid = "test_env"

    # Ensure environment exists to prevent flush from deleting the counter
    state.state[eid] = {"jsons": {}}

    iterations_per_thread = 100
    num_threads = 10
    expected_total = iterations_per_thread * num_threads

    def mark_repeatedly():
        """Mark dirty repeatedly in a thread"""
        for _ in range(iterations_per_thread):
            state.mark_dirty(eid)

    # Spawn threads that all mark the same environment dirty
    threads = [
        threading.Thread(target=mark_repeatedly, daemon=True)
        for _ in range(num_threads)
    ]

    # Start all threads
    for t in threads:
        t.start()

    # Wait for all threads to complete
    for t in threads:
        t.join()

    # Verify no updates were lost
    actual = state.dirty_envs[eid]
    assert actual == expected_total, (
        f"Lost {expected_total - actual} updates out of {expected_total} "
        f"due to race condition (got {actual}, expected {expected_total})"
    )


def test_mark_dirty_multiple_environments_concurrent():
    """Concurrent updates to different environments should not interfere"""
    state = _minimal_server_state()

    iterations_per_thread = 50
    num_envs = 5
    num_threads_per_env = 4
    expected_per_env = iterations_per_thread * num_threads_per_env

    # Ensure all environments exist
    for env_num in range(num_envs):
        eid = f"env_{env_num}"
        state.state[eid] = {"jsons": {}}

    def mark_env_repeatedly(eid):
        """Mark a specific environment dirty repeatedly"""
        for _ in range(iterations_per_thread):
            state.mark_dirty(eid)

    # Create threads for each environment
    threads = []
    for env_num in range(num_envs):
        eid = f"env_{env_num}"
        for _ in range(num_threads_per_env):
            t = threading.Thread(target=mark_env_repeatedly, args=(eid,), daemon=True)
            threads.append(t)

    # Start all threads
    for t in threads:
        t.start()

    # Wait for completion
    for t in threads:
        t.join()

    # Verify each environment has correct count
    for env_num in range(num_envs):
        eid = f"env_{env_num}"
        actual = state.dirty_envs[eid]
        assert (
            actual == expected_per_env
        ), f"Environment {eid} lost updates: got {actual}, expected {expected_per_env}"


def test_mark_dirty_no_deadlock_with_flush():
    """mark_dirty with save_threshold should not deadlock"""

    # Track whether flush_envs was called
    flush_called = threading.Event()

    # Need a mock storage to prevent AttributeError in _load_layouts
    class MockStorage:
        def load_layouts(self):
            return ""

        def save_envs(self, snapshots, eids):
            pass

    state = _minimal_server_state(
        save_threshold=10,  # Low threshold to trigger flush
        env_path="/tmp/visdom_test",  # Need path for flush to work
        storage=MockStorage(),  # Provide storage to prevent AttributeError
    )
    eid = "test_env"

    # Ensure environment exists in state
    state.state[eid] = {"jsons": {}}

    # Spy on flush_envs to verify it's called
    original_flush = state.flush_envs

    def flush_spy(eids):
        flush_called.set()
        # Verify lock is released when flush is called
        lock_acquired = state._dirty_lock.acquire(blocking=False)
        if lock_acquired:
            state._dirty_lock.release()
        assert lock_acquired, "_dirty_lock should be released when flush_envs is called"
        return original_flush(eids)

    state.flush_envs = flush_spy

    completed = threading.Event()

    def mark_until_flush():
        """Mark dirty until threshold is reached and flush triggers"""
        try:
            for _ in range(15):  # More than threshold
                state.mark_dirty(eid)
                time.sleep(0.001)  # Small delay to allow context switching
            completed.set()
        except Exception:
            pass  # If deadlock occurs, test will timeout

    # Use daemon thread so it won't block pytest exit if deadlocked
    thread = threading.Thread(target=mark_until_flush, daemon=True)
    thread.start()

    # Wait for completion with timeout
    # If deadlock occurs, completed.wait() will return False
    success = completed.wait(timeout=5.0)

    thread.join(timeout=5.0)

    assert success, "mark_dirty() should not deadlock when triggering flush_envs()"
    assert (
        flush_called.is_set()
    ), "flush_envs() should have been called when threshold was reached"
    assert state.dirty_envs[eid] >= 10, "Counter should have been incremented"


def test_mark_dirty_with_idle_seconds():
    """mark_dirty should update last_dirty timestamp when env_idle_seconds is set"""
    state = _minimal_server_state(env_idle_seconds=300)
    eid = "test_env"

    # Ensure environment exists
    state.state[eid] = {"jsons": {}}

    # First mark
    state.mark_dirty(eid)
    first_timestamp = state.last_dirty.get(eid)
    assert first_timestamp is not None, "last_dirty should be set"

    # Small delay
    time.sleep(0.01)

    # Second mark
    state.mark_dirty(eid)
    second_timestamp = state.last_dirty.get(eid)

    assert (
        second_timestamp > first_timestamp
    ), "last_dirty timestamp should be updated on each mark"
    assert state.dirty_envs[eid] == 2, "Counter should still increment correctly"


def test_mark_dirty_stress_test():
    """Stress test with many threads and iterations to expose race conditions"""
    state = _minimal_server_state()
    eid = "stress_test_env"

    # Ensure environment exists
    state.state[eid] = {"jsons": {}}

    iterations_per_thread = 500
    num_threads = 20
    expected_total = iterations_per_thread * num_threads

    def mark_repeatedly():
        for _ in range(iterations_per_thread):
            state.mark_dirty(eid)
            # No sleep - maximum contention

    threads = [
        threading.Thread(target=mark_repeatedly, daemon=True)
        for _ in range(num_threads)
    ]

    start_time = time.time()

    for t in threads:
        t.start()

    for t in threads:
        t.join()

    elapsed = time.time() - start_time

    actual = state.dirty_envs[eid]
    assert (
        actual == expected_total
    ), f"Stress test lost {expected_total - actual} updates out of {expected_total}"

    # Sanity check: should complete in reasonable time
    assert (
        elapsed < 10.0
    ), f"Stress test took too long ({elapsed:.2f}s), possible lock contention issue"


def test_held_envs_via_handler_delegation():
    """Test that handlers can use hold_env/release_env through delegation"""
    from visdom.server.server_state import StateAccessorsMixin

    # Create a mock handler that uses StateAccessorsMixin
    class MockHandler(StateAccessorsMixin):
        def __init__(self, server_state):
            self.server_state = server_state

    state = _minimal_server_state()
    handler = MockHandler(state)
    eid = "test_env"

    # Verify handler has the delegation methods
    assert hasattr(handler, "hold_env"), "Handler should have hold_env method"
    assert hasattr(handler, "release_env"), "Handler should have release_env method"

    # Test hold and release via handler
    handler.hold_env(eid)
    assert state.held_envs[eid] == 1, "held_envs should be incremented"

    handler.hold_env(eid)
    assert state.held_envs[eid] == 2, "held_envs should be incremented again"

    handler.release_env(eid)
    assert state.held_envs[eid] == 1, "held_envs should be decremented"

    handler.release_env(eid)
    assert (
        eid not in state.held_envs
    ), "held_envs should be removed when count reaches 0"


def test_held_envs_concurrent_via_handler():
    """Test that held_envs is thread-safe when accessed via handlers"""
    from visdom.server.server_state import StateAccessorsMixin

    class MockHandler(StateAccessorsMixin):
        def __init__(self, server_state):
            self.server_state = server_state

    state = _minimal_server_state()
    handler = MockHandler(state)
    eid = "concurrent_held_env"
    num_threads = 10
    iterations = 100

    def hold_and_release():
        for _ in range(iterations):
            handler.hold_env(eid)
            handler.release_env(eid)

    threads = []
    for _ in range(num_threads):
        t = threading.Thread(target=hold_and_release, daemon=True)
        threads.append(t)
        t.start()

    for thread in threads:
        thread.join(timeout=5.0)

    # After all hold/release pairs complete, count should be 0
    assert (
        eid not in state.held_envs
    ), f"held_envs should be empty, got {state.held_envs.get(eid, 0)}"
