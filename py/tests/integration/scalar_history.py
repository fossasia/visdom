# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Check scalar archives and the live rolling window through the HTTP API."""

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from testutils import VisdomHTTPTestCase, open_sub, plot_data, window_args
from visdom.server import scalar_history
from visdom.server.handlers.web_handlers import CloseHandler
from visdom.server.history_store import ScalarHistoryStore

pytestmark = pytest.mark.integration


class TestScalarHistory(VisdomHTTPTestCase):
    def archive(self, trace, eid="main"):
        win = self.create_window(
            [trace],
            eid=eid,
            win="loss",
            opts={"max_points": 2, "archive_history": True},
        )
        assert win == "loss"

    def page(self, offset=0, limit=1000):
        response = self.post_json(
            "/win_data",
            {
                "eid": "main",
                "win": "loss",
                "history": {"offset": offset, "limit": limit},
            },
        )
        assert response.code == 200
        return json.loads(response.body)

    def test_archive_includes_initial_and_appended_points_before_trimming(self):
        self.archive(plot_data(name="train"))
        assert self.get_win_data("loss")["content"]["data"][0]["x"] == [2, 3]
        response = self.update(
            "loss",
            [plot_data(x=[4, 5, 6], y=[7, 8, 9], name="train")],
            name="train",
            append=True,
        )
        assert response.body == b"loss"
        live = self.get_win_data("loss")["content"]["data"][0]
        assert (live["x"], live["y"]) == ([5, 6], [8, 9])

        points = [{"trace": "train", "x": i, "y": i + 3} for i in range(1, 7)]
        assert self.page(0, 3) == {"offset": 0, "points": points[:3], "has_more": True}
        assert self.page(3, 3) == {"offset": 3, "points": points[3:], "has_more": False}
        assert self.page(6, 1) == {"offset": 6, "points": [], "has_more": False}

    def test_max_points_alone_does_not_archive(self):
        win = self.create_window([plot_data()], opts={"max_points": 2})
        assert self.update(win, [plot_data(x=[4], y=[7])], append=True).code == 200
        assert self.get_win_data(win)["content"]["data"][0]["x"] == [3, 4]
        assert not list(Path(self.env_path).rglob("*.jsonl"))
        response = self.post_json(
            "/win_data", {"eid": "main", "win": win, "history": {}}
        )
        assert response.code == 400

    def test_replot_replaces_only_its_own_archive(self):
        self.archive(plot_data(name="other"), eid="other")
        other = set(Path(self.env_path).rglob("*.jsonl"))
        assert len(other) == 1
        for x in (7, 8, 9):
            self.archive(plot_data("scattergl", x=[x], y=[0.25]))
            assert self.page()["points"] == [{"trace": "", "x": x, "y": 0.25}]
            files = set(Path(self.env_path).rglob("*.jsonl"))
            assert other < files and len(files) == 2
        self.create_text_window(win="loss")
        assert set(Path(self.env_path).rglob("*.jsonl")) == other

    def test_failed_replot_keeps_the_previous_archive(self):
        self.archive(plot_data())
        original = self.page()
        with patch.object(ScalarHistoryStore, "append", side_effect=OSError("full")):
            body = window_args(
                data=[plot_data(x=[7], y=[8])],
                win="loss",
                opts={"max_points": 2, "archive_history": True},
            )
            assert self.post_json("/events", body).code == 500
        assert self.page() == original

    def test_failed_replot_save_preserves_the_last_saved_archive(self):
        self.archive(plot_data())
        assert self.save(["main"]).code == 200
        saved = self._app.storage.load_env("main")["jsons"]["loss"]
        with patch.object(self._app.storage, "save_env", side_effect=OSError("full")):
            body = window_args(data=[plot_data()], win="loss")
            assert self.post_json("/events", body).code == 500
        store = ScalarHistoryStore(self.env_path)
        assert store.count("main", saved["history_id"]) == 3

    def test_replot_does_not_leave_saved_pane_pointing_at_deleted_history(self):
        self.archive(plot_data())
        assert self.save(["main"]).code == 200
        self.archive(plot_data(x=[4], y=[7]))
        saved = self._app.storage.load_env("main")["jsons"]["loss"]
        assert saved["history_id"] == self.get_win_data("loss")["history_id"]
        self._app.shutdown_storage()
        self._app = self.get_app()
        self.http_server.request_callback = self._app
        assert self.page()["points"] == [{"trace": "", "x": 4, "y": 7}]

    def test_damaged_final_line_does_not_freeze_the_live_plot(self):
        self.archive(plot_data())
        (path,) = Path(self.env_path).rglob("*.jsonl")
        with path.open("ab") as archive:
            archive.write(b"{broken\n")
        assert self.update("loss", [plot_data(x=[4], y=[7])], append=True).code == 200
        assert self.get_win_data("loss")["content"]["data"][0]["x"] == [3, 4]
        assert [p["x"] for p in self.page()["points"]] == [1, 2, 3, 4]

    def test_archive_creation_returns_the_window_id_as_plain_text(self):
        body = window_args(
            data=[plot_data()],
            win="loss<train>",
            opts={"max_points": 2, "archive_history": True},
        )
        response = self.post_json("/events", body)
        assert response.code == 200
        assert response.body == b"loss<train>"
        assert response.headers["Content-Type"].startswith("text/plain")
        assert response.headers["X-Content-Type-Options"] == "nosniff"

    def test_append_can_create_an_archived_plot(self):
        response = self.update(
            "loss",
            [plot_data()],
            append=True,
            opts_create={"archive_history": True, "max_points": 2},
        )
        assert response.body == b"loss"
        assert self.get_win_data("loss")["content"]["data"][0]["x"] == [2, 3]
        assert [p["x"] for p in self.page()["points"]] == [1, 2, 3]

    def test_concurrent_appends_keep_live_and_archived_points_in_sync(self):
        self.archive(plot_data())

        def send(x):
            body = {"win": "loss", "append": True, "data": [plot_data(x=[x], y=[-x])]}
            return self.http_client.fetch(
                self.get_url("/update"), method="POST", body=json.dumps(body)
            )

        batch = range(4, 10)
        self.io_loop.run_sync(lambda: asyncio.gather(*(send(x) for x in batch)))
        # Request order can vary, but each point must occur exactly once and
        # the last two archived points must agree with the visible window.
        points = self.page()["points"][3:]
        assert sorted((p["x"], p["y"]) for p in points) == [(x, -x) for x in batch]
        live = self.get_win_data("loss")["content"]["data"][0]
        for axis in ("x", "y"):
            assert live[axis] == [p[axis] for p in points[-2:]]

    def test_page_can_require_the_archive_shown_by_the_viewer(self):
        self.archive(plot_data())
        history = {"history_id": self.get_win_data("loss")["history_id"]}
        request = {"eid": "main", "win": "loss", "history": history}
        response = self.post_json("/win_data", request)
        assert response.code == 200
        assert json.loads(response.body) == {**self.page(), **history}

        self.archive(plot_data(x=[8], y=[2]))
        with patch.object(scalar_history, "_read") as read:
            response = self.post_json("/win_data", request)
            assert response.code == 409
            read.assert_not_called()
        # Existing clients can still request the current archive by window.
        assert [p["x"] for p in self.page()["points"]] == [8]

    def test_page_detects_a_closed_or_no_longer_archived_window(self):
        for action in ("close", "replace"):
            with self.subTest(action=action):
                self.archive(plot_data())
                history = {"history_id": self.get_win_data("loss")["history_id"]}
                if action == "close":
                    assert self.close_window("loss").code == 200
                else:
                    assert self.create_window([plot_data()], win="loss") == "loss"

                request = {"eid": "main", "win": "loss", "history": history}
                with patch.object(scalar_history, "_read") as read:
                    assert self.post_json("/win_data", request).code == 409
                    request["history"] = {}
                    assert self.post_json("/win_data", request).code == 400
                    read.assert_not_called()

    def test_page_rejects_replot_but_allows_append_during_read(self):
        self.archive(plot_data())
        submit = scalar_history.run_on_storage_executor

        async def change_during_read(*args):
            points = await submit(*args)
            if args[1] is scalar_history._read:
                await self.http_client.fetch(
                    self.get_url(endpoint), method="POST", body=json.dumps(change)
                )
            return points

        change = window_args(win="loss", data=[plot_data(x=[4], y=[7])])
        endpoint = "/update"
        change["append"] = True
        with patch.object(
            scalar_history, "run_on_storage_executor", change_during_read
        ):
            assert [p["x"] for p in self.page()["points"]] == [1, 2, 3]
        assert [p["x"] for p in self.page()["points"]] == [1, 2, 3, 4]

        endpoint = "/events"
        change = window_args(
            win="loss",
            data=[plot_data(x=[8], y=[2])],
            opts={"max_points": 2, "archive_history": True},
        )
        with patch.object(
            scalar_history, "run_on_storage_executor", change_during_read
        ):
            response = self.post_json(
                "/win_data", {"eid": "main", "win": "loss", "history": {}}
            )
        assert response.code == 409
        assert [p["x"] for p in self.page()["points"]] == [8]

    def test_cold_page_allows_a_save_between_chunks_and_reuses_offsets(self):
        xs = list(range(9000))
        self.archive(plot_data(x=xs, y=xs))
        scalar_history._cached_store.cache_clear()
        submit = scalar_history.run_on_storage_executor
        steps = []

        async def save_during_scan(*args):
            result = await submit(*args)
            steps.append(args[-1])
            if len(steps) == 1:
                assert result is None
                saved = await self.http_client.fetch(
                    self.get_url("/save"), method="POST", body='{"data": ["main"]}'
                )
                assert saved.code == 200
            return result

        with patch.object(scalar_history, "run_on_storage_executor", save_during_scan):
            page = self.page(8998, 2)
            assert [p["x"] for p in page["points"]] == [8998, 8999]
            assert steps == [0, 1, 2]
            assert self.page(8998, 2) == page
            assert steps[-1] == 0 and len(steps) == 4

    def test_delete_during_archive_write_does_not_recreate_environment(self):
        self.archive(plot_data(), eid="other")
        submit = scalar_history.run_on_storage_executor

        async def delete_before_publish(*args):
            result = await submit(*args)
            await self.http_client.fetch(
                self.get_url("/delete_env"), method="POST", body='{"eid": "other"}'
            )
            return result

        with patch.object(
            scalar_history, "run_on_storage_executor", delete_before_publish
        ):
            response = self.update(
                "loss", [plot_data(x=[4], y=[7])], eid="other", append=True
            )
        assert response.code == 409
        assert "other" not in self.get_envs()
        assert not list(Path(self.env_path).rglob("*.jsonl"))

    def append_during(self, operation):
        """Start an operation after the write, before publishing its live points."""
        submit = scalar_history.run_on_storage_executor
        pending = None

        async def before_publish(*args):
            nonlocal pending
            result = await submit(*args)
            pending = asyncio.create_task(operation)
            # Run it to its first await while the append still owns its lock.
            await asyncio.sleep(0)
            return result

        with patch.object(scalar_history, "run_on_storage_executor", before_publish):
            response = self.update("loss", [plot_data(x=[4], y=[7])], append=True)
        self.io_loop.run_sync(lambda: pending)
        assert response.code == 200

    def test_close_undo_restores_the_latest_archived_points(self):
        socket = open_sub(self._app)
        for target in ("loss", None, "socket"):
            with self.subTest(target=target):
                self.archive(plot_data())
                if target == "socket":
                    close = socket.on_message(
                        '{"cmd":"close","eid":"main","data":"loss"}'
                    )
                else:
                    close = CloseHandler.wrap_func(socket, {"win": target})
                self.append_during(close)
                assert not self.win_exists("loss")
                self.io_loop.run_sync(
                    lambda: socket.on_message('{"cmd":"undo","eid":"main"}')
                )
                live = self.get_win_data("loss")["content"]["data"][0]
                assert live["x"] == [3, 4]
                assert [p["x"] for p in self.page()["points"]] == [1, 2, 3, 4]

    def test_same_environment_save_captures_the_inflight_append(self):
        self.archive(plot_data())
        socket = open_sub(self._app)
        self.append_during(
            socket.on_message('{"cmd":"save","eid":"main","prev_eid":"main","data":{}}')
        )
        saved = self._app.storage.load_env("main")["jsons"]["loss"]
        assert saved == self.get_win_data("loss")
        assert saved["content"]["data"][0]["x"] == [3, 4]
        assert [p["x"] for p in self.page()["points"]] == [1, 2, 3, 4]

    def test_socket_edits_survive_an_inflight_append(self):
        socket = open_sub(self._app)
        for cmd, data in (
            ("update_comment", "ok"),
            ("update_plot_layout", {"height": 120}),
        ):
            with self.subTest(cmd=cmd):
                self.archive(plot_data())
                msg = {"cmd": cmd, "data": data, "win": "loss", "eid": "main"}
                self.append_during(socket.on_message(json.dumps(msg)))
                pane = self.get_win_data("loss")
                assert pane["version"] == 3
                assert pane["content"]["data"][0]["x"] == [3, 4]
                if cmd == "update_comment":
                    assert pane["comment"] == data
                else:
                    assert pane["content"]["layout"] == data

    def test_reload_preserves_history_and_continues_archiving(self):
        self.archive(plot_data())
        # Reuse the test listener with a fresh app over the same storage.
        self._app.shutdown_storage()
        self._app = self.get_app()
        self.http_server.request_callback = self._app
        assert self.update("loss", [plot_data(x=[4], y=[7])], append=True).code == 200
        assert self.get_win_data("loss")["content"]["data"][0]["x"] == [3, 4]
        assert self.page()["points"] == [
            {"trace": "", "x": i, "y": i + 3} for i in range(1, 5)
        ]

    def test_delete_env_removes_only_its_own_archive(self):
        self.archive(plot_data())
        self.archive(plot_data(), eid="other")
        assert self.save(["other"]).code == 200
        files = set(Path(self.env_path).rglob("*.jsonl"))
        assert len(files) == 2
        assert self.post_json("/delete_env", {"eid": "other"}).code == 200
        remaining = set(Path(self.env_path).rglob("*.jsonl"))
        assert len(remaining) == 1 and remaining < files
        assert len(self.page()["points"]) == 3

    def test_rejects_invalid_pages(self):
        self.archive(plot_data())
        for history in (
            None,
            True,
            {"limit": 0},
            {"limit": 10001},
            {"limit": True},
            {"limit": 1.0},
            {"offset": -1},
            {"offset": False},
            {"offset": 0.5},
        ):
            with self.subTest(history=history):
                response = self.post_json(
                    "/win_data", {"eid": "main", "win": "loss", "history": history}
                )
                assert response.code == 400
        assert len(self.page(0, 10000)["points"]) == 3

    def test_rejects_invalid_archives_before_creating_a_pane(self):
        for data, cap in (
            ([plot_data()], None),
            ([plot_data(), plot_data()], 2),
            ([plot_data("scatter3d")], 2),
            ([plot_data(x=[1], y=[2, 3])], 2),
            ([plot_data(x=[True], y=[1])], 2),
            ([plot_data(x=[1], y=["bad"])], 2),
        ):
            with self.subTest(data=data, cap=cap):
                opts = {"archive_history": True, "max_points": cap}
                body = window_args(data=data, win="loss", eid="main", opts=opts)
                assert self.post_json("/events", body).code == 400
                assert not self.win_exists("loss")
        assert not list(Path(self.env_path).rglob("*.jsonl"))

    def test_gaps_preserve_live_points_and_archive_offsets(self):
        self.archive(plot_data(x=[0, 1, 2], y=[0, float("nan"), 2]))
        assert self.get_win_data("loss")["content"]["data"][0]["y"] == [None, 2]
        batch = plot_data(x=[3, 4, 5, 6], y=[float("inf"), None, float("-inf"), 6])
        assert self.update("loss", [batch], append=True).code == 200
        assert self.get_win_data("loss")["content"]["data"][0]["y"] == [None, 6]
        assert [p["y"] for p in self.page()["points"]] == [
            0,
            None,
            2,
            None,
            None,
            None,
            6,
        ]
        missing_x = plot_data(x=[float("nan")], y=[7])
        assert self.update("loss", [missing_x], append=True).code == 200
        assert self.get_win_data("loss")["content"]["data"][0]["x"] == [6, None]
        assert self.page(7)["points"] == [{"trace": "", "x": None, "y": 7}]

    def test_rejected_append_leaves_live_and_archived_data_unchanged(self):
        self.archive(plot_data())
        live, page = self.get_win_data("loss"), self.page()
        response = self.update("loss", [plot_data(x=[4], y=["bad"])], append=True)
        assert response.code == 400
        with patch.object(
            ScalarHistoryStore, "append", side_effect=OSError("disk full")
        ):
            response = self.update("loss", [plot_data(x=[4], y=[7])], append=True)
        assert response.code == 500
        assert self.get_win_data("loss") == live
        assert self.page() == page

    def test_copies_do_not_share_the_original_archive(self):
        self.archive(plot_data())
        pane = self.get_win_data("loss")
        assert (
            self.post_json("/fork_env", {"prev_eid": "main", "eid": "copy"}).code == 200
        )
        assert "history_id" not in self.get_win_data("loss", eid="copy")
        assert (
            self.post_json("/win_data", {"win": "clone", "data": json.dumps(pane)}).code
            == 200
        )
        assert "history_id" not in self.get_win_data("clone")
        assert self.update("clone", [plot_data(x=[4], y=[7])], append=True).code == 200
        assert len(self.page()["points"]) == 3

    def test_import_never_accepts_a_history_id_on_its_own(self):
        self.archive(plot_data())
        pane = self.get_win_data("loss")
        pane.pop("archive_history")
        response = self.post_json(
            "/win_data", {"win": "copy", "data": json.dumps(pane)}
        )
        assert response.code == 200
        assert "history_id" not in self.get_win_data("copy")

    def test_named_update_without_data_is_rejected(self):
        self.archive(plot_data(name="train"))
        msg = {"win": "loss", "name": "train", "opts": {"title": "ignored"}}
        assert self.post_json("/update", msg).code == 400
        assert self.get_win_data("loss")["title"] == ""

    def test_malformed_updates_never_write_archive(self):
        self.archive(plot_data())
        batch = {"append": True, "data": [plot_data(x=[4], y=[7])]}
        for extra in (
            {"opts_create": 1},
            {"layout_create": []},
            {"opts": {"max_points": 0}},
            {"opts": {"store_history": True}},
            {"name": "other"},
            {"delete": True},
            {"opts": {"archive_history": False}},
        ):
            with self.subTest(extra=extra):
                assert (
                    self.post_json("/update", dict(batch, win="loss", **extra)).code
                    == 400
                )
        assert (
            self.post_json(
                "/update", dict(batch, opts={"archive_history": True, "max_points": 1})
            ).code
            == 400
        )
        assert (
            self.post_json(
                "/win_data", {"win": "loss", "history": {}, "data": "{}"}
            ).code
            == 400
        )
        assert len(self.page()["points"]) == 3
