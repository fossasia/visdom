# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

import time
from unittest.mock import PropertyMock, patch

import pytest

from visdom.server.app import Application
from visdom.server.handlers.socket_handlers import SocketWrapper
from visdom.utils.server_utils import broadcast, compare_envs, load_env

from testutils import open_sub

pytestmark = pytest.mark.integration


def test_broadcast_does_not_read_unrelated_subscriptions(app):
    viewer = open_sub(app)
    bystanders = [open_sub(app) for _ in range(8)]
    for bystander in bystanders:
        bystander.eid = ["other", "another"]
        bystander.messages.clear()
    viewer.messages.clear()
    with patch.object(SocketWrapper, "eid", new_callable=PropertyMock) as selection:
        selection.return_value = "main"
        broadcast(viewer, "probe", "main")
        assert selection.call_count == 0
    assert list(viewer.messages) == ["probe"]
    assert all(not sub.messages for sub in bystanders)


def test_load_and_compare_replace_all_memberships(app):
    state = app.server_state
    for eid in ["first", "second"]:
        app.state[eid] = {"jsons": {}, "reload": {}}
    viewer = open_sub(app)

    compare_envs(app.state, ["first", "second", "first"], viewer, state.storage)
    assert viewer.eid == ["first", "second", "first"]
    assert state.subscribers_for_env("first") == (viewer,)
    assert state.subscribers_for_env("second") == (viewer,)
    assert not state.subscribers_for_env("main")

    load_env(app.state, "second", viewer, state.storage)
    assert viewer.eid == "second"
    assert not state.subscribers_for_env("first")
    assert state.subscribers_for_env("second") == (viewer,)


def test_polling_expiry_and_reconnect_do_not_reuse_memberships(app):
    state = app.server_state
    old = open_sub(app)
    old.eid = ["first", "second"]
    old.last_read_time = time.time() - 3600
    state.reap_stale_connections()

    viewer = open_sub(app)
    assert old.sid != viewer.sid
    assert old.sid not in state.subs
    assert not state.subscribers_for_env("first")
    assert not state.subscribers_for_env("second")
    assert state.subscribers_for_env("main") == (viewer,)

    # A warm-up may complete after expiry and finish setting the old selection.
    old.eid = "main"
    assert state.subscribers_for_env("main") == (viewer,)


def test_index_is_local_and_cleared_on_shutdown(app, tmp_path):
    other = Application(port=8097, env_path=str(tmp_path / "other"))
    try:
        viewer = open_sub(app)
        other_viewer = open_sub(other)
        other_viewer.messages.clear()
        broadcast(viewer, "probe", "main")
        assert list(other_viewer.messages) == []
        app.server_state.close_connections()
        assert not app.server_state.subscribers_for_env("main")
        assert other.server_state.subscribers_for_env("main") == (other_viewer,)
    finally:
        other.server_state.close_connections()
        other.server_state.shutdown_storage()
