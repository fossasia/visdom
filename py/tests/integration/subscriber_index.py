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


def test_direct_registration_replacement_and_removal(app):
    from testutils.fakes import FakeSocket

    viewer = open_sub(app)
    first = FakeSocket(eid="first")
    second = FakeSocket(eid="second")
    app.subs.update({"direct": first})
    broadcast(viewer, "first", "first")
    app.subs["direct"] = second
    broadcast(viewer, "stale", "first")
    broadcast(viewer, "second", "second")
    assert app.subs.pop("direct") is second
    broadcast(viewer, "removed", "second")
    assert list(first.messages) == ["first"]
    assert list(second.messages) == ["second"]


@pytest.mark.parametrize("selection", [["first"], {"first": True}, {"first"}])
def test_selection_mutation_requires_assignment(app, selection):
    viewer = open_sub(app)
    viewer.eid = selection

    def add(container, eid):
        if isinstance(container, list):
            container.append(eid)
        elif isinstance(container, dict):
            container[eid] = True
        else:
            container.add(eid)

    add(selection, "caller")
    copy = viewer.eid
    add(copy, "getter")

    viewer.messages.clear()
    for eid in ["first", "caller", "getter"]:
        broadcast(viewer, eid, eid)
    assert viewer.eid != selection
    assert viewer.eid != copy
    assert list(viewer.messages) == ["first"]
    viewer.eid = copy
    broadcast(viewer, "getter", "getter")
    assert list(viewer.messages) == ["first", "getter"]


def test_live_hparams_writer_uses_index(app):
    from visdom.server.handlers.experiments_handler import LivePaneWriter
    from visdom.utils.server_utils import publish_window

    viewer = open_sub(app)
    unrelated = open_sub(app)
    unrelated.eid = "elsewhere"
    unrelated.messages.clear()
    viewer.messages.clear()

    writer = LivePaneWriter(app.server_state)
    with patch.object(SocketWrapper, "eid", new_callable=PropertyMock) as selection:
        selection.return_value = "main"
        publish_window(writer, {"id": "hparams", "type": "hparams"}, "main")
        assert selection.call_count == 0
    assert len(viewer.messages) == 1
    assert not unrelated.messages
