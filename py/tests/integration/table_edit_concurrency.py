#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Optimistic-concurrency protection for ``table_edit`` across transports.

Covers:
- current-version edits across all table ops and legacy panes without version
- simultaneous edits from two clients in both WebSocket and polling modes
- deterministic ``table_edit_conflict`` responses (stale, missing, invalid)
- stale edits targeting rows/columns deleted by a newer edit
- real HTTP polling round-trip (``GET``/``POST send``/``POST query``)
- reconnect after missed updates
- read-only server and read-only table pane enforcement
- version persistence across ``JSONStore`` save/reload
"""

import asyncio
import json
import types
from collections import deque

import pytest

from visdom.data_model.json_store import JSONStore
from visdom.server.app import Application
from visdom.server.handlers.base_handlers import BaseWebSocketHandler
from visdom.server.handlers.socket_handlers import SocketHandler
from visdom.utils.server_utils import snapshot_env

from testutils import VisdomHTTPTestCase, open_source, open_sub, sent

pytestmark = pytest.mark.integration


def _table_pane(win="win_0", version=1, editable=True, headers=None, rows=None):
    pane = {
        "command": "window",
        "id": win,
        "i": 0,
        "type": "table",
        "title": "Metrics",
        "editable": editable,
        "content": {
            "headers": ["name", "score"] if headers is None else headers,
            "rows": [["alpha", "10"], ["beta", "20"]] if rows is None else rows,
        },
        "contentID": "cid_0",
    }
    if version is not None:
        pane["version"] = version
    return pane


def _make_ws_sub(app, eid="expt"):
    """Open a real ``SocketHandler`` (``polling=False``) without a network socket."""
    handler = object.__new__(SocketHandler)
    handler.polling = False
    handler.request = types.SimpleNamespace(remote_ip="127.0.0.1", cookies={})
    handler.messages = deque()
    handler.write_message = lambda msg, binary=False: handler.messages.append(msg)
    handler.close = lambda code=None, reason=None: handler.on_close()
    handler.application = app
    BaseWebSocketHandler.initialize(handler, app.server_state)
    handler.open()
    handler.eid = eid
    handler.messages.clear()
    return handler


def _make_polling_sub(app, eid="expt"):
    sub = open_sub(app)
    sub.eid = eid
    sub.messages.clear()
    return sub


def _send(sock, **msg):
    asyncio.run(sock.on_message(json.dumps(msg)))


def _seed_env(app, eid="expt", **pane_kwargs):
    app.state[eid] = {"jsons": {"win_0": _table_pane(**pane_kwargs)}, "reload": {}}
    return app


def _messages_of_command(sock, command):
    return [
        m for m in sent(sock) if isinstance(m, dict) and m.get("command") == command
    ]


@pytest.mark.parametrize("transport", ["websocket", "polling"])
def test_current_version_edit_succeeds_and_broadcasts_next_version(app, transport):
    _seed_env(app, version=1)
    make_sub = _make_ws_sub if transport == "websocket" else _make_polling_sub
    sub_a = make_sub(app)
    sub_b = make_sub(app)
    source = open_source(app)
    source.messages.clear()

    _send(
        sub_a,
        cmd="table_edit",
        eid="expt",
        win="win_0",
        op="edit_cell",
        version=1,
        data={"row": 0, "col": 1, "value": "99"},
    )

    pane = app.state["expt"]["jsons"]["win_0"]
    assert pane["version"] == 2
    assert pane["content"]["rows"][0][1] == "99"
    assert app.dirty_envs["expt"] == 1

    for sub in (sub_a, sub_b):
        updates = _messages_of_command(sub, "window_update")
        assert len(updates) == 1
        assert updates[0]["version"] == 2
        assert updates[0]["eid"] == "expt"
        assert updates[0]["win"] == "win_0"
        assert {"op": "replace", "path": "/version", "value": 2} in updates[0][
            "content"
        ]
        assert {"op": "replace", "path": "/content/rows/0/1", "value": "99"} in updates[
            0
        ]["content"]
        assert _messages_of_command(sub, "table_edit_conflict") == []

    source_events = sent(source)
    assert len(source_events) == 1
    assert source_events[0]["event_type"] == "TableEdit"
    assert source_events[0]["data"] == {"row": 0, "col": 1, "value": "99"}


@pytest.mark.parametrize(
    "op,data,check",
    [
        (
            "edit_cell",
            {"row": 0, "col": 0, "value": "gamma"},
            lambda c: c["rows"][0][0] == "gamma",
        ),
        (
            "edit_header",
            {"col": 1, "value": "points"},
            lambda c: c["headers"][1] == "points",
        ),
        (
            "add_row",
            {"values": ["gamma", "30"]},
            lambda c: len(c["rows"]) == 3 and c["rows"][2] == ["gamma", "30"],
        ),
        (
            "delete_row",
            {"row": 1},
            lambda c: len(c["rows"]) == 1,
        ),
        (
            "add_col",
            {"name": "city", "default": "NA"},
            lambda c: c["headers"][-1] == "city" and c["rows"][0][-1] == "NA",
        ),
        (
            "delete_col",
            {"col": 1},
            lambda c: c["headers"] == ["name"] and c["rows"][0] == ["alpha"],
        ),
    ],
)
def test_all_table_ops_advance_version(app, op, data, check):
    _seed_env(app, version=3)
    sub = _make_polling_sub(app)

    _send(
        sub,
        cmd="table_edit",
        eid="expt",
        win="win_0",
        op=op,
        version=3,
        data=data,
    )

    pane = app.state["expt"]["jsons"]["win_0"]
    assert pane["version"] == 4
    assert check(pane["content"])
    updates = _messages_of_command(sub, "window_update")
    assert len(updates) == 1
    assert updates[0]["version"] == 4


def test_legacy_pane_without_version_uses_add_patch_ops(app):
    _seed_env(app, version=None)
    del app.state["expt"]["jsons"]["win_0"]["contentID"]
    sub = _make_polling_sub(app)

    _send(
        sub,
        cmd="table_edit",
        eid="expt",
        win="win_0",
        op="edit_cell",
        version=1,
        data={"row": 0, "col": 0, "value": "updated"},
    )

    pane = app.state["expt"]["jsons"]["win_0"]
    assert pane["version"] == 2
    updates = _messages_of_command(sub, "window_update")
    assert len(updates) == 1
    ops = updates[0]["content"]
    assert {"op": "add", "path": "/version", "value": 2} in ops
    assert any(op["op"] == "add" and op["path"] == "/contentID" for op in ops)


@pytest.mark.parametrize("transport", ["websocket", "polling"])
def test_simultaneous_edit_rejects_stale_client_without_overwriting(app, transport):
    _seed_env(app, version=1)
    make_sub = _make_ws_sub if transport == "websocket" else _make_polling_sub
    sub_a = make_sub(app)
    sub_b = make_sub(app)
    source = open_source(app)
    source.messages.clear()

    # Both viewers start at version 1 and submit edits concurrently.
    _send(
        sub_a,
        cmd="table_edit",
        eid="expt",
        win="win_0",
        op="edit_cell",
        version=1,
        data={"row": 0, "col": 1, "value": "from_a"},
    )
    _send(
        sub_b,
        cmd="table_edit",
        eid="expt",
        win="win_0",
        op="edit_cell",
        version=1,
        data={"row": 0, "col": 1, "value": "from_b"},
    )

    pane = app.state["expt"]["jsons"]["win_0"]
    assert pane["version"] == 2
    # First edit (A) won and must not be overwritten by stale edit (B).
    assert pane["content"]["rows"][0][1] == "from_a"
    assert app.dirty_envs["expt"] == 1

    # Winning client never receives a conflict.
    assert _messages_of_command(sub_a, "table_edit_conflict") == []
    assert len(_messages_of_command(sub_a, "window_update")) == 1

    # Stale client receives exactly one deterministic conflict with current state.
    conflicts = _messages_of_command(sub_b, "table_edit_conflict")
    assert len(conflicts) == 1
    conflict = conflicts[0]
    assert conflict["eid"] == "expt"
    assert conflict["win"] == "win_0"
    assert conflict["reason"] == "version_mismatch"
    assert conflict["expected_version"] == 1
    assert conflict["version"] == 2
    assert conflict["op"] == "edit_cell"
    assert conflict["data"] == {"row": 0, "col": 1, "value": "from_b"}
    assert conflict["pane"]["version"] == 2
    assert conflict["pane"]["eid"] == "expt"
    assert conflict["pane"]["id"] == "win_0"
    assert conflict["pane"]["command"] == "window"
    assert conflict["pane"]["content"]["rows"][0][1] == "from_a"

    # Source only sees the winning edit.
    assert len(sent(source)) == 1
    assert sent(source)[0]["data"]["value"] == "from_a"


def test_websocket_and_polling_emit_identical_conflict_payload(app):
    _seed_env(app, version=2)
    ws_sub = _make_ws_sub(app)
    poll_sub = _make_polling_sub(app)

    edit = dict(
        cmd="table_edit",
        eid="expt",
        win="win_0",
        op="edit_cell",
        version=1,
        data={"row": 0, "col": 0, "value": "stale"},
    )
    _send(ws_sub, **edit)
    _send(poll_sub, **edit)

    assert list(ws_sub.messages) == list(poll_sub.messages)
    assert len(ws_sub.messages) == 1


@pytest.mark.parametrize(
    "version_kwarg,expected_reason,expected_value",
    [
        ({}, "missing_version", None),
        ({"version": None}, "missing_version", None),
        ({"version": True}, "invalid_version", True),
        ({"version": False}, "invalid_version", False),
        ({"version": "1"}, "invalid_version", "1"),
        ({"version": 1.0}, "invalid_version", 1.0),
        ({"version": [1]}, "invalid_version", [1]),
        ({"version": 99}, "version_mismatch", 99),
        ({"version": 0}, "version_mismatch", 0),
    ],
)
def test_missing_or_invalid_version_is_rejected_deterministically(
    app, version_kwarg, expected_reason, expected_value
):
    _seed_env(app, version=2)
    sub = _make_polling_sub(app)

    _send(
        sub,
        cmd="table_edit",
        eid="expt",
        win="win_0",
        op="edit_cell",
        data={"row": 0, "col": 0, "value": "bad"},
        **version_kwarg,
    )

    pane = app.state["expt"]["jsons"]["win_0"]
    assert pane["version"] == 2
    assert pane["content"]["rows"][0][0] == "alpha"
    assert app.dirty_envs == {}

    conflicts = _messages_of_command(sub, "table_edit_conflict")
    assert len(conflicts) == 1
    assert conflicts[0]["reason"] == expected_reason
    assert conflicts[0]["expected_version"] == expected_value
    assert conflicts[0]["version"] == 2
    assert conflicts[0]["pane"]["content"]["rows"][0][0] == "alpha"


def test_stale_edit_on_deleted_row_returns_conflict_not_silent_drop(app):
    _seed_env(app, version=1)
    sub_a = _make_polling_sub(app)
    sub_b = _make_polling_sub(app)

    _send(
        sub_a,
        cmd="table_edit",
        eid="expt",
        win="win_0",
        op="delete_row",
        version=1,
        data={"row": 1},
    )
    assert app.state["expt"]["jsons"]["win_0"]["version"] == 2

    # Client B still saw two rows at version 1 and tries to edit row 1.
    _send(
        sub_b,
        cmd="table_edit",
        eid="expt",
        win="win_0",
        op="edit_cell",
        version=1,
        data={"row": 1, "col": 0, "value": "ghost"},
    )

    conflicts = _messages_of_command(sub_b, "table_edit_conflict")
    assert len(conflicts) == 1
    assert conflicts[0]["version"] == 2
    assert conflicts[0]["reason"] == "version_mismatch"
    assert len(conflicts[0]["pane"]["content"]["rows"]) == 1


def test_reconnect_rejects_stale_edit_then_accepts_refreshed_version(app):
    _seed_env(app, version=1)
    sub_a = _make_ws_sub(app)
    sub_b = _make_ws_sub(app)

    # Client A disconnects after observing version 1.
    sub_a.on_close()
    assert sub_a.sid not in app.subs

    # Client B makes two edits while A is offline.
    _send(
        sub_b,
        cmd="table_edit",
        eid="expt",
        win="win_0",
        op="edit_cell",
        version=1,
        data={"row": 0, "col": 1, "value": "20"},
    )
    _send(
        sub_b,
        cmd="table_edit",
        eid="expt",
        win="win_0",
        op="edit_cell",
        version=2,
        data={"row": 0, "col": 1, "value": "30"},
    )
    assert app.state["expt"]["jsons"]["win_0"]["version"] == 3

    # Client A reconnects and submits an edit based on stale version 1.
    sub_a_reconnected = _make_ws_sub(app)
    _send(
        sub_a_reconnected,
        cmd="table_edit",
        eid="expt",
        win="win_0",
        op="edit_cell",
        version=1,
        data={"row": 0, "col": 1, "value": "stale_after_reconnect"},
    )

    conflicts = _messages_of_command(sub_a_reconnected, "table_edit_conflict")
    assert len(conflicts) == 1
    assert conflicts[0]["version"] == 3
    assert conflicts[0]["pane"]["content"]["rows"][0][1] == "30"
    assert app.state["expt"]["jsons"]["win_0"]["content"]["rows"][0][1] == "30"

    # Retrying with the refreshed version succeeds and advances to version 4.
    _send(
        sub_a_reconnected,
        cmd="table_edit",
        eid="expt",
        win="win_0",
        op="edit_cell",
        version=conflicts[0]["version"],
        data={"row": 0, "col": 1, "value": "merged"},
    )
    assert app.state["expt"]["jsons"]["win_0"]["version"] == 4
    assert app.state["expt"]["jsons"]["win_0"]["content"]["rows"][0][1] == "merged"


def test_readonly_server_drops_current_and_stale_table_edits():
    app = Application(env_path=None, readonly=True)
    _seed_env(app, version=2)
    sub = _make_polling_sub(app)
    assert sub.readonly is True

    for version in (2, 1):
        _send(
            sub,
            cmd="table_edit",
            eid="expt",
            win="win_0",
            op="edit_cell",
            version=version,
            data={"row": 0, "col": 0, "value": "blocked"},
        )

    pane = app.state["expt"]["jsons"]["win_0"]
    assert pane["version"] == 2
    assert pane["content"]["rows"][0][0] == "alpha"
    assert app.dirty_envs == {}
    assert list(sub.messages) == []


def test_readonly_table_pane_drops_current_and_stale_table_edits(app):
    _seed_env(app, version=2, editable=False)
    sub = _make_polling_sub(app)

    for version in (2, 1):
        _send(
            sub,
            cmd="table_edit",
            eid="expt",
            win="win_0",
            op="edit_cell",
            version=version,
            data={"row": 0, "col": 0, "value": "blocked"},
        )

    pane = app.state["expt"]["jsons"]["win_0"]
    assert pane["version"] == 2
    assert pane["content"]["rows"][0][0] == "alpha"
    assert app.dirty_envs == {}
    assert list(sub.messages) == []


def test_table_version_persists_across_store_save_and_reload(tmp_path):
    app_1 = Application(env_path=str(tmp_path))
    _seed_env(app_1, eid="persisted", version=1)
    sub_1 = _make_polling_sub(app_1, eid="persisted")

    _send(
        sub_1,
        cmd="table_edit",
        eid="persisted",
        win="win_0",
        op="edit_cell",
        version=1,
        data={"row": 0, "col": 1, "value": "saved_v2"},
    )
    assert app_1.state["persisted"]["jsons"]["win_0"]["version"] == 2
    app_1.storage.save_env("persisted", snapshot_env(app_1.state["persisted"]))

    # Spin up a fresh Application backed by the same env_path.
    app_2 = Application(env_path=str(tmp_path))
    sub_2 = _make_polling_sub(app_2, eid="persisted")

    # Stale v1 edit after restart must be rejected against persisted v2.
    _send(
        sub_2,
        cmd="table_edit",
        eid="persisted",
        win="win_0",
        op="edit_cell",
        version=1,
        data={"row": 0, "col": 1, "value": "stale_after_restart"},
    )
    conflicts = _messages_of_command(sub_2, "table_edit_conflict")
    assert len(conflicts) == 1
    assert conflicts[0]["version"] == 2
    assert conflicts[0]["pane"]["content"]["rows"][0][1] == "saved_v2"
    assert app_2.state["persisted"]["jsons"]["win_0"]["version"] == 2

    # Current v2 edit succeeds and advances to v3.
    _send(
        sub_2,
        cmd="table_edit",
        eid="persisted",
        win="win_0",
        op="edit_cell",
        version=2,
        data={"row": 0, "col": 1, "value": "saved_v3"},
    )
    assert app_2.state["persisted"]["jsons"]["win_0"]["version"] == 3
    app_2.storage.save_env("persisted", snapshot_env(app_2.state["persisted"]))
    reloaded = JSONStore(str(tmp_path)).load_env("persisted")
    assert reloaded["jsons"]["win_0"]["version"] == 3
    assert reloaded["jsons"]["win_0"]["content"]["rows"][0][1] == "saved_v3"


class TestTableEditConcurrencyHTTPPolling(VisdomHTTPTestCase):
    def get_app(self):
        app = Application(env_path=None, use_frontend_client_polling=True)
        _seed_env(app, eid="poll_env", version=1)
        return app

    def _open_poller(self):
        resp = self.fetch("/socket_wrap")
        body = json.loads(resp.body)
        assert body["success"] is True
        sid = body["sid"]
        self._app.subs[sid].eid = "poll_env"
        self._app.subs[sid].messages.clear()
        return sid

    def _poll_send(self, sid, payload):
        resp = self.fetch(
            "/socket_wrap",
            method="POST",
            body=json.dumps(
                {
                    "message_type": "send",
                    "sid": sid,
                    "message": json.dumps(payload),
                }
            ),
        )
        assert json.loads(resp.body)["success"] is True

    def _poll_query(self, sid):
        resp = self.fetch(
            "/socket_wrap",
            method="POST",
            body=json.dumps({"message_type": "query", "sid": sid}),
        )
        body = json.loads(resp.body)
        assert body["success"] is True
        return [json.loads(m) for m in body["messages"]]

    def test_polling_endpoint_returns_deterministic_conflict(self):
        sid_a = self._open_poller()
        sid_b = self._open_poller()

        self._poll_send(
            sid_a,
            {
                "cmd": "table_edit",
                "eid": "poll_env",
                "win": "win_0",
                "op": "edit_cell",
                "version": 1,
                "data": {"row": 0, "col": 1, "value": "winner"},
            },
        )
        self._poll_send(
            sid_b,
            {
                "cmd": "table_edit",
                "eid": "poll_env",
                "win": "win_0",
                "op": "edit_cell",
                "version": 1,
                "data": {"row": 0, "col": 1, "value": "loser"},
            },
        )

        msgs_a = self._poll_query(sid_a)
        msgs_b = self._poll_query(sid_b)

        assert not [m for m in msgs_a if m.get("command") == "table_edit_conflict"]
        assert [
            m["version"] for m in msgs_a if m.get("command") == "window_update"
        ] == [2]

        conflicts_b = [m for m in msgs_b if m.get("command") == "table_edit_conflict"]
        assert len(conflicts_b) == 1
        assert conflicts_b[0]["reason"] == "version_mismatch"
        assert conflicts_b[0]["expected_version"] == 1
        assert conflicts_b[0]["version"] == 2
        assert conflicts_b[0]["pane"]["content"]["rows"][0][1] == "winner"
