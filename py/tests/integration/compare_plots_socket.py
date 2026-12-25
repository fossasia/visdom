#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Integration tests for ``create_compare_pane`` and ``update_compare_pane``."""

import asyncio
import copy
import json

import jsonpatch
import pytest

from visdom.server.handlers.web_handlers import CloseHandler, DataHandler, UpdateHandler
from visdom.utils import server_utils
from visdom.utils.server_utils import LazyEnvData, MAX_COMPARE_SOURCES

from testutils import commands, last, open_sub, sent
from testutils.http import VisdomHTTPTestCase

pytestmark = pytest.mark.integration


def send(sock, **msg):
    asyncio.run(sock.on_message(json.dumps(msg)))


def plot_pane(win, title, traces, i=0):
    return {
        "id": win,
        "i": i,
        "type": "plot",
        "title": title,
        "contentID": f"cid_{win}",
        "version": 1,
        "content": {"data": traces, "layout": {"title": {"text": title}}},
    }


@pytest.fixture
def env(app):
    app.state["expt"] = {
        "jsons": {
            "w1": plot_pane(
                "w1",
                "Metric 1",
                [{"type": "scatter", "name": "m1", "x": [0, 1], "y": [1, 2]}],
                i=0,
            ),
            "w2": plot_pane(
                "w2",
                "Metric 2",
                [{"type": "scatter", "name": "m2", "x": [0, 1], "y": [3, 4]}],
                i=1,
            ),
        },
        "reload": {},
    }
    return app


def test_create_compare_pane_persists_and_broadcasts(env):
    sub = open_sub(env)
    sub.eid = "expt"
    other_sub = open_sub(env)
    other_sub.eid = "main"
    before_other = len(sent(other_sub))

    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        title="M1 vs M2",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )

    created = [
        p
        for p in env.state["expt"]["jsons"].values()
        if p.get("type") == "compare_plot"
    ]
    assert len(created) == 1
    pane = created[0]
    assert pane["title"] == "M1 vs M2"
    assert pane["sources"] == [
        {"win": "w1", "traceIdx": 0, "traceName": "m1"},
        {"win": "w2", "traceIdx": 0, "traceName": "m2"},
    ]
    assert [t["name"] for t in pane["content"]["data"]] == ["m1", "m2"]
    assert "expt" in env.dirty_envs

    msg = last(sub, "window")
    assert msg["id"] == pane["id"]
    assert msg["eid"] == "expt"
    assert msg["type"] == "compare_plot"
    assert len(sent(other_sub)) == before_other


def test_create_compare_pane_escapes_eid_and_loads_lazy_env(
    app_factory, inline_executor
):
    first = app_factory()
    first.state["a_b"] = {
        "jsons": {
            "w1": plot_pane("w1", "A", [{"type": "scatter", "name": "a", "y": [1]}]),
            "w2": plot_pane("w2", "B", [{"type": "scatter", "name": "b", "y": [2]}]),
        },
        "reload": {},
    }
    first.shutdown_storage()

    lazy_app = app_factory(eager_data_loading=False)
    assert isinstance(lazy_app.state["a_b"], LazyEnvData)
    sub = open_sub(lazy_app)
    sub.eid = "a_b"
    send(
        sub,
        cmd="create_compare_pane",
        eid="a/b",
        title="Slash Env",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )

    compare_panes = [
        p
        for p in lazy_app.state["a_b"]["jsons"].values()
        if p.get("type") == "compare_plot"
    ]
    assert len(compare_panes) == 1
    assert compare_panes[0]["title"] == "Slash Env"
    lazy_app.shutdown_storage()


def test_create_compare_pane_survives_save_and_reload(app_factory, inline_executor):
    first = app_factory()
    first.state["expt"] = {
        "jsons": {
            "w1": plot_pane("w1", "A", [{"type": "scatter", "name": "a", "y": [1]}]),
            "w2": plot_pane("w2", "B", [{"type": "scatter", "name": "b", "y": [2]}]),
        },
        "reload": {},
    }
    sub = open_sub(first)
    sub.eid = "expt"
    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        title="Reload Test",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    created_id = next(
        p["id"]
        for p in first.state["expt"]["jsons"].values()
        if p.get("type") == "compare_plot"
    )
    # Simulate a later live append to w1 before saving to disk.
    first.state["expt"]["jsons"]["w1"]["content"]["data"][0]["y"].append(99)
    first.shutdown_storage()

    reloaded = app_factory()
    reloaded_panes = reloaded.state["expt"]["jsons"]
    compare_panes = [
        p for p in reloaded_panes.values() if p.get("type") == "compare_plot"
    ]
    assert len(compare_panes) == 1
    assert compare_panes[0]["id"] == created_id
    assert compare_panes[0]["title"] == "Reload Test"
    assert [t["name"] for t in compare_panes[0]["content"]["data"]] == ["a", "b"]
    assert compare_panes[0]["content"]["data"][0]["y"] == [1, 99]
    reloaded.shutdown_storage()


def test_closing_source_plot_syncs_compare_snapshot(env, inline_executor):
    sub = open_sub(env)
    sub.eid = "expt"
    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        title="Sync on Close",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    cmp_id = next(
        wid
        for wid, p in env.state["expt"]["jsons"].items()
        if p.get("type") == "compare_plot"
    )

    # Simulate an append to w1 after compare pane creation, then close w1 via socket.
    env.state["expt"]["jsons"]["w1"]["content"]["data"][0]["y"].append(42)
    send(sub, cmd="close", eid="expt", data="w1")

    cmp_pane = env.state["expt"]["jsons"][cmp_id]
    assert cmp_pane["content"]["data"][0]["y"] == [1, 2, 42]
    assert cmp_pane["version"] == 2
    patch_msg = last(sub, "window_update")
    assert patch_msg["win"] == cmp_id
    assert patch_msg["version"] == 2

    # Same sync works when closed through HTTP CloseHandler.
    env.state["expt"]["jsons"]["w2"]["content"]["data"][0]["y"].append(88)
    asyncio.run(CloseHandler.wrap_func(sub, {"eid": "expt", "win": "w2"}))
    assert cmp_pane["content"]["data"][1]["y"] == [3, 4, 88]
    assert cmp_pane["version"] == 3


def test_update_compare_pane_patches_pane_and_preserves_layout(env):
    env.state["expt"]["jsons"]["w3"] = plot_pane(
        "w3", "Metric 3", [{"type": "scatter", "name": "m3", "y": [5]}], i=2
    )
    sub = open_sub(env)
    sub.eid = "expt"

    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        title="Initial",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    pane = next(
        p
        for p in env.state["expt"]["jsons"].values()
        if p.get("type") == "compare_plot"
    )
    initial_client_copy = copy.deepcopy(pane)
    send(
        sub,
        cmd="update_plot_layout",
        eid="expt",
        win=pane["id"],
        data={"annotations": [{"text": "note", "x": 0, "y": 1}]},
    )
    initial_client_copy = jsonpatch.apply_patch(
        initial_client_copy, last(sub, "window_update")["content"]
    )

    send(
        sub,
        cmd="update_compare_pane",
        eid="expt",
        win=pane["id"],
        title="Updated",
        sources=[
            {"win": "w1", "traceIdx": 0},
            {"win": "w3", "traceIdx": 0},
            {"win": pane["id"], "traceIdx": 0},
        ],
    )

    updated = env.state["expt"]["jsons"][pane["id"]]
    assert updated["title"] == "Updated"
    assert updated["version"] == 3
    assert updated["sources"] == [
        {"win": "w1", "traceIdx": 0, "traceName": "m1"},
        {"win": "w3", "traceIdx": 0, "traceName": "m3"},
    ]
    assert [t["name"] for t in updated["content"]["data"]] == ["m1", "m3"]
    assert updated["content"]["layout"]["annotations"] == [
        {"text": "note", "x": 0, "y": 1}
    ]

    patch_msg = last(sub, "window_update")
    assert patch_msg["eid"] == "expt"
    assert patch_msg["win"] == pane["id"]
    assert patch_msg["version"] == 3
    patched = jsonpatch.apply_patch(initial_client_copy, patch_msg["content"])
    assert patched["title"] == "Updated"
    assert [t["name"] for t in patched["content"]["data"]] == ["m1", "m3"]


def test_update_comment_and_update_handler_on_compare_pane(env):
    sub = open_sub(env)
    sub.eid = "expt"
    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        title="Commentable",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    pane = next(
        p
        for p in env.state["expt"]["jsons"].values()
        if p.get("type") == "compare_plot"
    )
    send(
        sub,
        cmd="update_comment",
        eid="expt",
        win=pane["id"],
        data="compare note",
    )
    assert pane["comment"] == "compare note"

    before = copy.deepcopy(pane)
    UpdateHandler.update(
        pane,
        {"data": [{"type": "scatter", "x": [9], "y": [9]}], "append": True},
        max_text_lines=500,
        max_old_content=50,
        max_image_history=4,
        max_plot_history=4,
    )
    # Opts/layout-only /update calls must also leave compare_plot untouched.
    UpdateHandler.update(
        pane,
        {"opts": {"title": "Hijacked"}, "layout": {"title": {"text": "Hijacked"}}},
        max_text_lines=500,
        max_old_content=50,
        max_image_history=4,
        max_plot_history=4,
    )
    assert pane == before


def test_compare_pane_close_and_undo_round_trip(env, inline_executor):
    sub = open_sub(env)
    sub.eid = "expt"

    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        title="Undoable",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    win_id = next(
        wid
        for wid, p in env.state["expt"]["jsons"].items()
        if p.get("type") == "compare_plot"
    )

    send(sub, cmd="close", eid="expt", data=win_id)
    assert win_id not in env.state["expt"]["jsons"]
    assert last(sub, "undo_state")["count"] == 1

    send(sub, cmd="undo", eid="expt")
    assert win_id in env.state["expt"]["jsons"]
    assert env.state["expt"]["jsons"][win_id]["type"] == "compare_plot"
    assert last(sub, "undo_state")["count"] == 0
    restored = last(sub, "window")
    assert restored["eid"] == "expt"
    assert restored["type"] == "compare_plot"


def test_compare_pane_enforces_limits_storage_refusal_and_load_errors(
    app_factory, monkeypatch
):
    app = app_factory()
    app.state["expt"] = {
        "jsons": {
            "w1": plot_pane("w1", "M1", [{"type": "scatter", "name": "m1", "y": [1]}]),
            "w2": plot_pane("w2", "M2", [{"type": "scatter", "name": "m2", "y": [2]}]),
        },
        "reload": {},
    }
    sub = open_sub(app)
    sub.eid = "expt"

    # Workspace storage_refusal blocks creation and notifies subscriber.
    monkeypatch.setattr(
        sub, "storage_refusal", lambda: "workspace storage quota exceeded"
    )
    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    assert last(sub, "notification")["data"]["type"] == "error"
    assert len(app.state["expt"]["jsons"]) == 2
    monkeypatch.setattr(sub, "storage_refusal", lambda: None)

    # Fewer than 2 resolved traces notifies and creates nothing.
    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "missing", "traceIdx": 0}],
    )
    assert last(sub, "notification")["data"]["type"] == "warning"
    assert len(app.state["expt"]["jsons"]) == 2

    # More than MAX_COMPARE_SOURCES notifies and creates nothing.
    too_many = [{"win": f"w{i}", "traceIdx": 0} for i in range(MAX_COMPARE_SOURCES + 1)]
    send(sub, cmd="create_compare_pane", eid="expt", sources=too_many)
    assert "more than" in last(sub, "notification")["data"]["message"]

    # Exceeding byte limit notifies and creates nothing.
    monkeypatch.setattr(server_utils, "MAX_COMPARE_DATA_BYTES", 20)
    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    assert "size limit" in last(sub, "notification")["data"]["message"]
    assert len(app.state["expt"]["jsons"]) == 2

    # Cold env load error notifies subscriber cleanly.
    async def fail_load(_handler, _eid):
        raise OSError("disk read failed")

    monkeypatch.setattr(
        "visdom.server.handlers.socket_handlers.ensure_env_loaded", fail_load
    )
    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    assert "Could not load environment" in last(sub, "notification")["data"]["message"]


def test_compare_pane_rejects_readonly_and_malformed_requests(app_factory):
    app = app_factory()
    app.state["expt"] = {
        "jsons": {
            "w1": plot_pane("w1", "M1", [{"type": "scatter", "name": "m1", "y": [1]}]),
            "w2": plot_pane("w2", "M2", [{"type": "scatter", "name": "m2", "y": [2]}]),
        },
        "reload": {},
    }
    sub = open_sub(app)
    sub.eid = "expt"

    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        title="Valid",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    cmp_id = next(
        wid
        for wid, p in app.state["expt"]["jsons"].items()
        if p.get("type") == "compare_plot"
    )
    send(
        sub,
        cmd="update_compare_pane",
        eid="expt",
        win=cmp_id,
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "missing", "traceIdx": 0}],
    )
    assert "notification" in commands(sub)
    assert app.state["expt"]["jsons"][cmp_id]["version"] == 1

    before = len(sent(sub))
    send(sub, cmd="create_compare_pane", eid="expt", sources="not-a-list")
    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        sources=[{"win": "w1", "traceIdx": 0}],
    )
    send(
        sub,
        cmd="create_compare_pane",
        eid="   ",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        title=123,
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    send(
        sub,
        cmd="create_compare_pane",
        eid="ghost",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    send(
        sub,
        cmd="update_compare_pane",
        eid="expt",
        win="w1",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    send(
        sub,
        cmd="update_compare_pane",
        eid="expt",
        win="",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    send(
        sub,
        cmd="update_compare_pane",
        eid="expt",
        win=cmp_id,
        sources=[{"win": cmp_id, "traceIdx": 0}, {"win": "w1", "traceIdx": 0}],
    )
    assert len(sent(sub)) == before

    ro_app = app_factory(readonly=True)
    ro_app.state["expt"] = {
        "jsons": {
            "w1": plot_pane("w1", "M1", [{"type": "scatter", "name": "m1", "y": [1]}]),
            "w2": plot_pane("w2", "M2", [{"type": "scatter", "name": "m2", "y": [2]}]),
            "cmp": {
                "id": "cmp",
                "type": "compare_plot",
                "title": "Existing",
                "sources": [{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
                "content": {"data": [], "layout": {}},
                "version": 1,
            },
        },
        "reload": {},
    }
    ro_sub = open_sub(ro_app)
    ro_sub.eid = "expt"
    send(
        ro_sub,
        cmd="create_compare_pane",
        eid="expt",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    send(
        ro_sub,
        cmd="update_compare_pane",
        eid="expt",
        win="cmp",
        title="Should Not Apply",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    assert len(ro_app.state["expt"]["jsons"]) == 3
    assert ro_app.state["expt"]["jsons"]["cmp"]["title"] == "Existing"


class TestComparePanePollingParity(VisdomHTTPTestCase):
    app_kwargs = {"use_frontend_client_polling": True}

    def test_create_and_update_compare_pane_over_polling(self):
        self._app.state["main"]["jsons"] = {
            "w1": plot_pane(
                "w1", "Loss", [{"type": "scatter", "name": "loss", "y": [1]}]
            ),
            "w2": plot_pane(
                "w2", "Acc", [{"type": "scatter", "name": "acc", "y": [2]}], i=1
            ),
        }
        sid = json.loads(self.fetch("/socket_wrap").body)["sid"]
        self.post_json("/env/main", {"sid": sid})
        self.post_json("/socket_wrap", {"sid": sid, "message_type": "query"})

        create_resp = json.loads(
            self.post_json(
                "/socket_wrap",
                {
                    "sid": sid,
                    "message_type": "send",
                    "message": json.dumps(
                        {
                            "cmd": "create_compare_pane",
                            "eid": "main",
                            "title": "Polling Compare",
                            "sources": [
                                {"win": "w1", "traceIdx": 0},
                                {"win": "w2", "traceIdx": 0},
                            ],
                        }
                    ),
                },
            ).body
        )
        self.assertTrue(create_resp["success"])

        polled = json.loads(
            self.post_json("/socket_wrap", {"sid": sid, "message_type": "query"}).body
        )
        msgs = [json.loads(m) for m in polled["messages"]]
        created = [m for m in msgs if m.get("type") == "compare_plot"]
        self.assertEqual(len(created), 1)
        win_id = created[0]["id"]
        self.assertEqual(created[0]["title"], "Polling Compare")

        update_resp = json.loads(
            self.post_json(
                "/socket_wrap",
                {
                    "sid": sid,
                    "message_type": "send",
                    "message": json.dumps(
                        {
                            "cmd": "update_compare_pane",
                            "eid": "main",
                            "win": win_id,
                            "title": "Polling Updated",
                            "sources": [
                                {"win": "w2", "traceIdx": 0},
                                {"win": "w1", "traceIdx": 0},
                            ],
                        }
                    ),
                },
            ).body
        )
        self.assertTrue(update_resp["success"])

        polled_after = json.loads(
            self.post_json("/socket_wrap", {"sid": sid, "message_type": "query"}).body
        )
        updates = [
            json.loads(m)
            for m in polled_after["messages"]
            if json.loads(m).get("command") == "window_update"
        ]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["win"], win_id)
        self.assertEqual(updates[0]["version"], 2)


def test_update_compare_pane_retains_kept_snapshot_and_rejects_partial_resolution(env):
    env.state["expt"]["jsons"]["w3"] = plot_pane(
        "w3", "Metric 3", [{"type": "scatter", "name": "m3", "y": [5, 6]}], i=2
    )
    sub = open_sub(env)
    sub.eid = "expt"

    # Reject create when any of 3 requested sources cannot resolve.
    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        sources=[
            {"win": "w1", "traceIdx": 0},
            {"win": "w2", "traceIdx": 0},
            {"win": "missing", "traceIdx": 0},
        ],
    )
    assert last(sub, "notification")["data"]["type"] == "warning"
    assert not any(
        p.get("type") == "compare_plot" for p in env.state["expt"]["jsons"].values()
    )

    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        title="Three Sources",
        sources=[
            {"win": "w1", "traceIdx": 0, "traceName": "m1"},
            {"win": "w2", "traceIdx": 0, "traceName": "m2"},
            {"win": "w3", "traceIdx": 0, "traceName": "m3"},
        ],
    )
    cmp_id = next(
        wid
        for wid, p in env.state["expt"]["jsons"].items()
        if p.get("type") == "compare_plot"
    )

    # Simulate w1 closed after comparison creation.
    env.state["expt"]["jsons"].pop("w1")

    # Renaming while keeping closed w1 retains w1's snapshot cleanly.
    send(
        sub,
        cmd="update_compare_pane",
        eid="expt",
        win=cmp_id,
        title="Renamed Keeping Closed Snapshot",
        sources=[
            {"win": "w1", "traceIdx": 0, "traceName": "m1"},
            {"win": "w2", "traceIdx": 0, "traceName": "m2"},
            {"win": "w3", "traceIdx": 0, "traceName": "m3"},
        ],
    )
    cmp_pane = env.state["expt"]["jsons"][cmp_id]
    assert cmp_pane["title"] == "Renamed Keeping Closed Snapshot"
    assert [s["win"] for s in cmp_pane["sources"]] == ["w1", "w2", "w3"]
    assert cmp_pane["content"]["data"][0]["y"] == [1, 2]

    # Requesting a non-existent trace that has no existing snapshot rejects update.
    send(
        sub,
        cmd="update_compare_pane",
        eid="expt",
        win=cmp_id,
        title="Should Reject",
        sources=[
            {"win": "w2", "traceIdx": 0, "traceName": "m2"},
            {"win": "w3", "traceIdx": 0, "traceName": "m3"},
            {"win": "never_existed", "traceIdx": 0},
        ],
    )
    assert last(sub, "notification")["data"]["type"] == "warning"
    assert env.state["expt"]["jsons"][cmp_id]["title"] == (
        "Renamed Keeping Closed Snapshot"
    )

    # Explicitly omitting closed w1 removes it as requested.
    send(
        sub,
        cmd="update_compare_pane",
        eid="expt",
        win=cmp_id,
        title="Explicitly Removed Closed Source",
        sources=[
            {"win": "w2", "traceIdx": 0, "traceName": "m2"},
            {"win": "w3", "traceIdx": 0, "traceName": "m3"},
        ],
    )
    assert [s["win"] for s in env.state["expt"]["jsons"][cmp_id]["sources"]] == [
        "w2",
        "w3",
    ]


def test_create_compare_pane_accepts_float_trace_name_from_browser(env):
    env.state["expt"]["jsons"]["w_num"] = plot_pane(
        "w_num", "Numeric", [{"type": "scatter", "name": 1.0, "y": [10, 20]}]
    )
    sub = open_sub(env)
    sub.eid = "expt"

    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        title="Float Name",
        sources=[
            {"win": "w_num", "traceIdx": 0, "traceName": "1"},
            {"win": "w2", "traceIdx": 0, "traceName": "m2"},
        ],
    )

    cmp_pane = next(
        p
        for p in env.state["expt"]["jsons"].values()
        if p.get("type") == "compare_plot"
    )
    assert cmp_pane["sources"] == [
        {"win": "w_num", "traceIdx": 0, "traceName": "1"},
        {"win": "w2", "traceIdx": 0, "traceName": "m2"},
    ]
    assert [t["name"] for t in cmp_pane["content"]["data"]] == ["Numeric (1)", "m2"]


def test_close_all_and_undo_preserves_refreshed_compare_snapshot(env, inline_executor):
    sub = open_sub(env)
    sub.eid = "expt"
    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        title="All Closed",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    cmp_id = next(
        wid
        for wid, p in env.state["expt"]["jsons"].items()
        if p.get("type") == "compare_plot"
    )
    before_msgs = len(sent(sub))

    # Append via state (simulating /update, which does not eagerly refresh cmp_pane).
    env.state["expt"]["jsons"]["w1"]["content"]["data"][0]["y"].append(77)

    # Close all panes: closing comparison refreshes its snapshot without window_update.
    asyncio.run(CloseHandler.wrap_func(sub, {"eid": "expt", "win": None}))
    assert env.state["expt"]["jsons"] == {}
    close_phase_msgs = sent(sub)[before_msgs:]
    assert not any(m.get("command") == "window_update" for m in close_phase_msgs)

    # Undo restores the comparison first while sources remain closed.
    send(sub, cmd="undo", eid="expt")
    restored = env.state["expt"]["jsons"][cmp_id]
    assert restored["type"] == "compare_plot"
    assert restored["content"]["data"][0]["y"] == [1, 2, 77]


@pytest.mark.parametrize("exc_cls", [RuntimeError, asyncio.CancelledError])
def test_failed_undo_write_rolls_back_compare_versions_on_close(
    env, monkeypatch, exc_cls
):
    sub = open_sub(env)
    sub.eid = "expt"
    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        title="Rollback Check",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    cmp_id = next(
        wid
        for wid, p in env.state["expt"]["jsons"].items()
        if p.get("type") == "compare_plot"
    )
    cmp_pane = env.state["expt"]["jsons"][cmp_id]
    orig_cid = cmp_pane["contentID"]
    orig_content = copy.deepcopy(cmp_pane["content"])

    # Mutate w1 so closing w1 triggers a snapshot refresh.
    env.state["expt"]["jsons"]["w1"]["content"]["data"][0]["y"].append(55)

    async def fail_many(*_args, **_kwargs):
        raise exc_cls("undo write failed")

    async def fail_one(*_args, **_kwargs):
        raise exc_cls("undo write failed")

    monkeypatch.setattr(
        "visdom.server.handlers.web_handlers.push_deleted_many_off_loop", fail_many
    )
    monkeypatch.setattr(
        "visdom.server.handlers.web_handlers.forget_closed_panes",
        lambda *_a, **_kw: None,
    )
    with pytest.raises(exc_cls):
        asyncio.run(CloseHandler.wrap_func(sub, {"eid": "expt", "win": "w1"}))
    assert "w1" in env.state["expt"]["jsons"]
    assert cmp_pane["version"] == 1
    assert cmp_pane["contentID"] == orig_cid
    assert cmp_pane["content"] == orig_content

    monkeypatch.setattr(
        "visdom.server.handlers.socket_handlers.push_deleted_off_loop", fail_one
    )
    monkeypatch.setattr(
        "visdom.server.handlers.socket_handlers.forget_closed_panes",
        lambda *_a, **_kw: None,
    )
    with pytest.raises(exc_cls):
        send(sub, cmd="close", eid="expt", data="w1")
    assert "w1" in env.state["expt"]["jsons"]
    assert cmp_pane["version"] == 1
    assert cmp_pane["contentID"] == orig_cid
    assert cmp_pane["content"] == orig_content


def test_malformed_compare_sources_do_not_break_data_load_or_shutdown(
    app_factory, inline_executor
):
    app = app_factory()
    sub = open_sub(app)
    payload = {
        "w1": plot_pane("w1", "M1", [{"type": "scatter", "name": "m1", "y": [1, 2]}]),
        "w2": plot_pane("w2", "M2", [{"type": "scatter", "name": "m2", "y": [3, 4]}]),
        "cmp_bad": {
            "id": "cmp_bad",
            "type": "compare_plot",
            "title": "Malformed",
            "sources": [{}],
            "content": {"data": [], "layout": {}},
        },
        "cmp_ok": {
            "id": "cmp_ok",
            "type": "compare_plot",
            "title": "Valid",
            "sources": [
                {"win": "w1", "traceIdx": 0, "traceName": "m1"},
                {"win": "w2", "traceIdx": 0, "traceName": "m2"},
            ],
            "content": {
                "data": [
                    {"type": "scatter", "name": "m1", "y": [1]},
                    {"type": "scatter", "name": "m2", "y": [3]},
                ],
                "layout": {"title": {"text": "Valid"}, "showlegend": True},
            },
        },
    }
    DataHandler.wrap_func(
        sub, {"eid": "expt", "win": None, "data": json.dumps(payload)}
    )
    assert app.state["expt"]["jsons"]["cmp_ok"]["content"]["data"][0]["y"] == [1, 2]
    app.shutdown_storage()


def test_update_compare_pane_preserves_duplicate_named_closed_snapshots(env):
    env.state["expt"]["jsons"]["w_dup"] = plot_pane(
        "w_dup",
        "DupPlot",
        [
            {"type": "scatter", "name": "train", "y": [11]},
            {"type": "scatter", "name": "train", "y": [22]},
        ],
    )
    sub = open_sub(env)
    sub.eid = "expt"
    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        title="Dup Snapshots",
        sources=[
            {"win": "w_dup", "traceIdx": 0, "traceName": "train"},
            {"win": "w_dup", "traceIdx": 1, "traceName": "train"},
            {"win": "w2", "traceIdx": 0, "traceName": "m2"},
        ],
    )
    cmp_id = next(
        wid
        for wid, p in env.state["expt"]["jsons"].items()
        if p.get("type") == "compare_plot"
    )
    env.state["expt"]["jsons"].pop("w_dup")

    send(
        sub,
        cmd="update_compare_pane",
        eid="expt",
        win=cmp_id,
        title="Dup Snapshots Renamed",
        sources=[
            {"win": "w_dup", "traceIdx": 0, "traceName": "train"},
            {"win": "w_dup", "traceIdx": 1, "traceName": "train"},
            {"win": "w2", "traceIdx": 0, "traceName": "m2"},
        ],
    )
    assert [t["y"] for t in env.state["expt"]["jsons"][cmp_id]["content"]["data"]] == [
        [11],
        [22],
        [3, 4],
    ]


def test_close_publish_survives_concurrent_comment_and_concurrent_closes(env):
    sub = open_sub(env)
    sub.eid = "expt"
    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        title="Concurrent Close",
        sources=[{"win": "w1", "traceIdx": 0}, {"win": "w2", "traceIdx": 0}],
    )
    cmp_id = next(
        wid
        for wid, p in env.state["expt"]["jsons"].items()
        if p.get("type") == "compare_plot"
    )
    cmp_pane = env.state["expt"]["jsons"][cmp_id]
    env_obj = env.state["expt"]

    # 1) Unrelated comment during pending close must not block snapshot publication.
    env_obj["jsons"]["w1"]["content"]["data"][0]["y"].append(55)
    pending_a = server_utils.prepare_compare_panes_for_close(env_obj["jsons"], {"w1"})
    env_obj["jsons"].pop("w1")
    send(sub, cmd="update_comment", eid="expt", win=cmp_id, data="mid-close note")
    assert cmp_pane["version"] == 2
    server_utils.publish_compare_close_refreshes(sub, "expt", env_obj, pending_a)
    assert cmp_pane["version"] == 3
    assert cmp_pane["comment"] == "mid-close note"
    assert cmp_pane["content"]["data"][0]["y"] == [1, 2, 55]
    assert last(sub, "window_update")["version"] == 3

    # 2) Concurrent close A fails while close B holds newer snapshot -> A rollback must not clobber B.
    env_obj["jsons"]["w1"] = plot_pane(
        "w1", "Metric 1", [{"type": "scatter", "name": "m1", "y": [1, 2, 99]}]
    )
    pending_a = server_utils.prepare_compare_panes_for_close(env_obj["jsons"], {"w1"})
    env_obj["jsons"].pop("w1")
    env_obj["jsons"]["w2"]["content"]["data"][0]["y"].append(88)
    pending_b = server_utils.prepare_compare_panes_for_close(env_obj["jsons"], {"w2"})
    env_obj["jsons"].pop("w2")

    server_utils.rollback_compare_close_refreshes(env_obj, pending_a)
    assert cmp_pane["content"]["data"][1]["y"] == [3, 4, 88]
    server_utils.publish_compare_close_refreshes(sub, "expt", env_obj, pending_b)
    assert cmp_pane["version"] == 4
    assert cmp_pane["content"]["data"][1]["y"] == [3, 4, 88]

    # 3) Concurrent close A commits first, then close B fails -> B rollback publishes A.
    env_obj["jsons"]["w1"] = plot_pane(
        "w1", "Metric 1", [{"type": "scatter", "name": "m1", "y": [1, 2, 101]}]
    )
    env_obj["jsons"]["w2"] = plot_pane(
        "w2", "Metric 2", [{"type": "scatter", "name": "m2", "y": [3, 4, 88]}]
    )
    pending_a = server_utils.prepare_compare_panes_for_close(env_obj["jsons"], {"w1"})
    env_obj["jsons"].pop("w1")
    env_obj["jsons"]["w2"]["content"]["data"][0]["y"].append(202)
    pending_b = server_utils.prepare_compare_panes_for_close(env_obj["jsons"], {"w2"})
    env_obj["jsons"].pop("w2")

    server_utils.publish_compare_close_refreshes(sub, "expt", env_obj, pending_a)
    assert cmp_pane["version"] == 4
    server_utils.rollback_compare_close_refreshes(env_obj, pending_b)
    assert cmp_pane["version"] == 5
    assert cmp_pane["content"]["data"][0]["y"] == [1, 2, 101]
    assert cmp_pane["content"]["data"][1]["y"] == [3, 4, 88]
    assert last(sub, "window_update")["version"] == 5


def test_unnamed_trace_preserved_across_source_trace_removal_and_close(
    env, inline_executor
):
    from visdom.server.handlers.web_handlers import UpdateHandler

    env.state["expt"]["jsons"]["w_unnamed"] = plot_pane(
        "w_unnamed",
        "Mixed Traces",
        [
            {"type": "scatter", "name": "drop_me", "x": [0, 1], "y": [1, 2]},
            {"type": "scatter", "name": "", "x": [0, 1], "y": [10, 20]},
            {"type": "scatter", "name": "other", "x": [0, 1], "y": [90, 99]},
        ],
    )
    sub = open_sub(env)
    sub.eid = "expt"
    send(
        sub,
        cmd="create_compare_pane",
        eid="expt",
        title="Unnamed Identity",
        sources=[{"win": "w_unnamed", "traceIdx": 1}, {"win": "w2", "traceIdx": 0}],
    )
    cmp_id = next(
        wid
        for wid, p in env.state["expt"]["jsons"].items()
        if p.get("type") == "compare_plot"
    )
    cmp_pane = env.state["expt"]["jsons"][cmp_id]
    assert cmp_pane["sources"] == [
        {"win": "w_unnamed", "traceIdx": 1, "unnamedIdx": 0},
        {"win": "w2", "traceIdx": 0, "traceName": "m2"},
    ]

    # Remove drop_me via UpdateHandler.update so `other` shifts into index 1.
    UpdateHandler.update(
        env.state["expt"]["jsons"]["w_unnamed"],
        {"name": "drop_me", "delete": True, "data": []},
        max_text_lines=500,
        max_old_content=50,
        max_image_history=4,
        max_plot_history=4,
    )
    assert [
        t["name"] for t in env.state["expt"]["jsons"]["w_unnamed"]["content"]["data"]
    ] == [
        "",
        "other",
    ]

    # Closing w_unnamed refreshes cmp_pane's snapshot using the shifted unnamed trace.
    send(sub, cmd="close", eid="expt", data="w_unnamed")
    assert cmp_pane["sources"] == [
        {"win": "w_unnamed", "traceIdx": 0, "unnamedIdx": 0},
        {"win": "w2", "traceIdx": 0, "traceName": "m2"},
    ]
    assert [t["y"] for t in cmp_pane["content"]["data"]] == [[10, 20], [3, 4]]
    assert cmp_pane["content"]["data"][0]["name"] == "Mixed Traces (trace 0)"

    # Editing title preserves closed unnamed trace snapshot by unnamedIdx.
    send(
        sub,
        cmd="update_compare_pane",
        eid="expt",
        win=cmp_id,
        title="Unnamed Identity Renamed",
        sources=[
            {"win": "w_unnamed", "traceIdx": 1, "unnamedIdx": 0},
            {"win": "w2", "traceIdx": 0, "traceName": "m2"},
        ],
    )
    assert cmp_pane["title"] == "Unnamed Identity Renamed"
    assert [t["y"] for t in cmp_pane["content"]["data"]] == [[10, 20], [3, 4]]
