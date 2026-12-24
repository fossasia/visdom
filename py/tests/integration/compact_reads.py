# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors

import asyncio
import json
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest
from tornado.testing import gen_test

from integration import auth
from integration.workspace_routing import Gateway, with_gateway
from testutils.http import VisdomHTTPTestCase
from visdom.experiments import ExperimentStore
from visdom.mcp.reader import Reader, ReaderError
from visdom.server.handlers import compact_reads

pytestmark = pytest.mark.integration


class TestStandaloneRead(auth.LoginTestCase):
    def test_read_endpoints_require_login(self):
        for path in (
            "/env_state",
            "/experiments/search",
            "/experiments/compare",
            "/experiments/history",
        ):
            for body in ("{}", '{"view":"summary"}'):
                assert self.fetch(path, method="POST", body=body).code == 401, path

    def test_keyed_read_requires_workspace_routing(self):
        response = self.fetch(
            "/env_state",
            method="POST",
            body='{"view":"summary"}',
            headers={
                **self.session_headers(),
                "X-Visdom-Workspace": "alpha",
                "X-API-KEY": "viewer",
            },
        )
        assert response.code == 403 and b"environments" not in response.body

    @gen_test
    async def test_reader_cannot_access_a_password_protected_server(self):
        reader = Reader(self.get_url("/"))
        try:
            with pytest.raises(ReaderError, match="401.*password login"):
                await asyncio.to_thread(reader.read, "env_state", {})
        finally:
            reader.close()


class TestReadBodies(VisdomHTTPTestCase):
    def test_empty_and_invalid_bodies(self):
        for path in ("/env_state", "/experiments/search", "/experiments/compare"):
            for body in ("", "  ", "{}"):
                expected = 400 if path == "/experiments/compare" else 200
                assert self.fetch(path, method="POST", body=body).code == expected
            for body in ("{", "[]", "null"):
                assert self.fetch(path, method="POST", body=body).code == 400

        with patch("tornado.escape.json_decode", side_effect=RecursionError):
            assert self.fetch("/env_state", method="POST", body="{}").code == 400

    def test_search_limits_by_view(self):
        for limit, applied in ((0, 0), (None, 1000), (1001, 1000), (10.0, 10)):
            response = self.post_json("/experiments/search", {"limit": limit})
            assert response.code == 200
            assert json.loads(response.body)["limit"] == applied
            compact = self.post_json(
                "/experiments/search", {"view": "summary", "limit": limit}
            )
            assert compact.code == 400


class TestWindowIds(VisdomHTTPTestCase):
    def add_plot(self, win):
        plot = {"id": win, "type": "plot", "content": {"data": [{"x": [0], "y": [7]}]}}
        response = self.post_json(
            "/win_data", {"eid": "main", "win": win, "data": json.dumps(plot)}
        )
        assert response.code == 200, response.body

    def inspect(self, **args):
        response = self.post_json(
            "/env_state", dict(view="summary", eid="main", **args)
        )
        assert response.code == 200, response.body
        return json.loads(response.body)

    def test_numeric_window_can_be_read_by_its_listed_string_id(self):
        self.add_plot(19)
        assert self.inspect()["windows"][0]["win"] == "19"
        assert self.inspect(win="19")["traces"][0]["point_count"] == 1
        assert self.inspect(win="19", trace_index=0)["points"] == [{"x": 0, "y": 7}]

    def test_mixed_ids_page_and_round_trip_without_renaming_live_windows(self):
        self.add_plot(19)
        self.create_text_window(win="19")
        assert self.inspect(win="#19")["type"] == "plot"
        self.create_text_window(win="#19")
        first = self.inspect(limit=1)
        rest = self.inspect(offset=first["next_offset"])
        windows = first["windows"] + rest["windows"]
        assert [w["win"] for w in windows] == ["##19", "#19", "19"]
        assert self.inspect(win="19")["type"] == "text"
        assert self.inspect(win="#19")["type"] == "text"
        assert self.inspect(win="##19", trace_index=0)["points"] == [{"x": 0, "y": 7}]
        assert set(self.panes()) == {19, "19", "#19"}


class TestWorkspaceReads(VisdomHTTPTestCase):
    def get_app(self):
        return with_gateway(super().get_app(), Gateway())

    @gen_test
    async def test_reader_uses_a_workspace_key(self):
        reader = Reader(self.get_url("/"), api_key="key-v", workspace="alpha")
        try:
            reply = await asyncio.to_thread(reader.read, "env_state", {})
            assert reply["environments"] == []
        finally:
            reader.close()

    def post_workspace(self, path, key, body):
        return self.http_client.fetch(
            self.get_url(path),
            method="POST",
            body=json.dumps(body),
            headers={"X-API-KEY": key, "X-Visdom-Workspace": "alpha"},
        )

    def read(self, path, args, key="key-v", workspace="alpha", status=200):
        response = self.fetch(
            path,
            method="POST",
            body=json.dumps(args),
            headers={
                "Content-Type": "application/json",
                "X-API-KEY": key,
                "X-Visdom-Workspace": workspace,
            },
        )
        assert response.code == status, response.body
        return json.loads(response.body) if status == 200 else None

    def test_cold_read_is_detached_and_loaded_read_refreshes_slug(self):
        manager = self._app.workspace_env_manager
        bound = []
        original = compact_reads.CompactReadHandler.bind_workspace

        def capture(handler, *args, **kwargs):
            original(handler, *args, **kwargs)
            bound.append(handler.server_state)

        with patch.object(compact_reads.CompactReadHandler, "bind_workspace", capture):
            self.read("/env_state", {"view": "summary"})
            cold = bound.pop()
            assert not hasattr(cold, "state")
            assert cold.storage.env_path == manager.workspace_storage("ws-a").env_path
            assert manager.loaded_space("ws-a") is None
            loaded = manager.space("ws-a", slug="old-name")
            self.read("/env_state", {"view": "summary"})
            assert bound.pop() is loaded
            assert loaded.slug == "alpha"

    def test_first_reads_create_nothing_then_writer_can_initialize(self):
        manager = self._app.workspace_env_manager
        directory = Path(manager.workspace_storage("ws-a").env_path)
        health = self.fetch(
            "/health", headers={"X-API-KEY": "key-v", "X-Visdom-Workspace": "alpha"}
        )
        assert health.code == 200
        assert health.headers["X-Visdom-Read-Version"] == "1"
        assert manager.loaded_space("ws-a") is None
        assert not directory.exists()
        for path, args, status in [
            ("/env_state", {}, 200),
            ("/experiments/search", {}, 200),
            ("/experiments/compare", {"env_ids": ["main"]}, 404),
            ("/experiments/history", {"eid": "main", "metric": "loss"}, 404),
            ("/env_state", {"eid": "missing"}, 404),
        ]:
            self.read(path, dict(args, view="summary"), status=status)
            assert manager.loaded_space("ws-a") is None
            assert not directory.exists()
        self.read("/experiments/log", {"eid": "fresh", "name": "fresh"}, key="key-a")
        assert (
            self.read("/experiments/search", {"view": "summary"})["runs"][0]["env_id"]
            == "fresh"
        )

    def test_same_named_runs_stay_in_their_workspace(self):
        for wid, value in (("ws-a", 1), ("ws-b", 100)):
            storage = self._app.workspace_env_manager.workspace_storage(wid)
            store = ExperimentStore(storage)
            for name in ("base", "other"):
                store.log_experiment(name, params={"workspace_value": value})
                store.log_metric(name, "loss", value, step=3)
            storage.save_env(
                "plot",
                {
                    "jsons": {
                        "w": {
                            "type": "plot",
                            "title": "L",
                            "content": {
                                "data": [{"name": "loss", "x": [3], "y": [value]}]
                            },
                        }
                    },
                    "reload": {},
                },
            )
        for key, slug, value in (("key-v", "alpha", 1), ("key-b", "beta", 100)):

            def fetch(path, **args):
                return self.read(path, dict(view="summary", **args), key, slug)

            assert (
                fetch("/experiments/search", sort_by="metric.loss")["runs"][0][
                    "sort_value"
                ]
                == value
            )
            assert (
                fetch("/experiments/history", eid="base", metric="loss")["points"][0][
                    "value"
                ]
                == value
            )
            assert (
                fetch("/experiments/compare", env_ids=["base", "other"])["metrics"][
                    "shared"
                ]["loss"]
                == value
            )
            assert fetch("/env_state", eid="plot", win="w", trace_index=0)[
                "points"
            ] == [{"x": 3, "y": value}]
            assert not (
                Path(self.env_path)
                / "workspaces"
                / ("ws-a" if slug == "alpha" else "ws-b")
                / "main.json"
            ).exists()
        self.read("/experiments/search", {"view": "summary"}, "key-v", "beta", 403)

    def test_live_plot_paging_and_legacy_replies(self):
        space = self._app.workspace_env_manager.space("ws-a")
        space.state["charts"] = {
            "jsons": {
                "image": {"type": "image", "content": "data:image/png;base64,AAAA"},
                "line": {
                    "type": "plot",
                    "title": "Loss",
                    "content": {
                        "data": [
                            {"name": "duplicate", "x": [10, 20], "y": [1, 2]},
                            {"name": "duplicate", "y": [3, 4]},
                        ]
                    },
                },
            },
            "reload": {},
        }

        def inspect(**args):
            return self.read("/env_state", dict(eid="charts", view="summary", **args))

        assert [w["win"] for w in inspect()["windows"]] == ["image", "line"]
        assert inspect(win="image")["traces"] == []
        assert inspect(win="line")["traces"][1]["index"] == 1
        assert inspect(win="line", trace_index=1, limit=1, offset=1)["points"] == [
            {"x": None, "y": 4}
        ]
        self.read(
            "/env_state",
            {"view": "summary", "eid": "charts", "win": "absent"},
            status=404,
        )
        self.read(
            "/env_state",
            {"view": "summary", "eid": "charts", "win": "line", "trace_index": -1},
            status=400,
        )
        self.read(
            "/experiments/log",
            {"eid": "base", "action": "metrics", "metrics": {"loss": 4}},
            key="key-a",
        )
        assert (
            len(self.read("/experiments/search", {})["experiments"][0]["metrics"]) == 1
        )
        assert (
            len(
                self.read("/experiments/compare", {"env_ids": ["base"]})["experiments"][
                    0
                ]["metrics"]
            )
            == 1
        )

    def test_reads_an_evicted_plot_without_rewriting_the_file(self):
        from visdom.utils.server_utils import LazyEnvData

        space = self._app.workspace_env_manager.space("ws-a")
        env = {
            "jsons": {"line": {"type": "plot", "content": {"data": [{"y": [4, 2]}]}}},
            "reload": {},
        }
        space.storage.save_env("saved", env)
        lazy = LazyEnvData(space.storage, "saved")
        space.state["saved"] = lazy
        lazy.prime(env)
        lazy.unload()
        file = Path(space.storage.env_path) / "saved.json"
        modified = file.stat().st_mtime_ns
        points = self.read(
            "/env_state",
            {"view": "summary", "eid": "saved", "win": "line", "trace_index": 0},
        )
        assert [p["y"] for p in points["points"]] == [4, 2]
        assert lazy.is_loaded
        assert file.stat().st_mtime_ns == modified

    def test_plot_metadata_survives_unreadable_traces(self):
        space = self._app.workspace_env_manager.space("ws-a")
        space.state["charts"] = {
            "jsons": {
                "empty": {"type": "plot", "content": None},
                "legacy": "unstructured pane",
                "mixed": {
                    "type": "plot",
                    "content": {
                        "data": [None, {"name": "line", "x": {"legacy": 0}, "y": [3]}]
                    },
                },
            },
            "reload": {},
        }

        def inspect(win, **args):
            return self.read(
                "/env_state", {"view": "summary", "eid": "charts", "win": win, **args}
            )

        assert inspect("empty")["traces"] == []
        legacy = inspect("legacy")
        assert legacy["type"] is None and legacy["traces"] == []
        assert [trace["index"] for trace in inspect("mixed")["traces"]] == [0, 1]
        assert inspect("mixed", trace_index=1)["points"] == [{"x": None, "y": 3}]
        self.read(
            "/env_state",
            {"view": "summary", "eid": "charts", "win": "mixed", "trace_index": 0},
            status=400,
        )

    def test_inspects_a_legacy_pane_without_opening_its_workspace(self):
        manager = self._app.workspace_env_manager
        manager.workspace_storage("ws-a").save_env(
            "charts", {"jsons": {"legacy": "unstructured pane"}, "reload": {}}
        )
        request = {"view": "summary", "eid": "charts", "win": "legacy"}
        result = self.read("/env_state", request)
        assert result["win"] == "legacy" and result["type"] is None
        assert result["traces"] == []
        self.read("/env_state", {**request, "trace_index": 0}, status=404)
        assert manager.loaded_space("ws-a") is None

    def test_limits_and_errors_on_the_wire(self):
        storage = self._app.workspace_env_manager.workspace_storage("ws-a")
        store = ExperimentStore(storage)
        store.log_experiment("large", params={"large": "Ω" * 66000})
        store.log_metric("large", "loss", 1.0, step=1)
        self.read(
            "/experiments/compare",
            {"view": "summary", "env_ids": ["large", "absent"]},
            status=404,
        )
        self.read(
            "/experiments/compare",
            {"view": "summary", "env_ids": ["large"]},
            status=422,
        )
        self.read("/experiments/search", {"view": "summary", "limit": 51}, status=400)
        self.read(
            "/experiments/history",
            {"eid": "large", "metric": "loss", "limit": 501},
            status=400,
        )
        self.read(
            "/experiments/history", {"eid": "large", "metric": "missing"}, status=404
        )

    def test_counts_samples_for_3d_scatter_and_histograms(self):
        space = self._app.workspace_env_manager.space("ws-a")
        traces = [
            {"type": "scatter3d", "x": [1, 2], "y": [3, 4], "z": [5, 6]},
            {"type": "histogram", "x": [1, 2, 3]},
            {"type": "surface", "z": [[1, 2]]},
        ]
        space.state["panes"] = {
            "jsons": {"w": {"type": "plot", "content": {"data": traces}}},
            "reload": {},
        }
        response = self.read(
            "/env_state", {"view": "summary", "eid": "panes", "win": "w"}
        )
        assert [r["point_count"] for r in response["traces"]] == [2, 3, None]

    def test_unreadable_saved_plot_is_distinct_from_an_empty_plot(self):
        manager = self._app.workspace_env_manager
        storage = manager.workspace_storage("ws-a")
        storage.save_env("empty", {"jsons": {}, "reload": {}})
        directory = Path(storage.env_path)
        (directory / "damaged.json").write_text("incomplete")
        (directory / "bad-panes.json").write_text('{"jsons":[],"reload":{}}')
        for loaded in (False, True):
            if loaded:
                manager.space("ws-a")
            assert (
                self.read("/env_state", {"view": "summary", "eid": "empty"})["windows"]
                == []
            )
            for eid in ("damaged", "bad-panes"):
                self.read("/env_state", {"view": "summary", "eid": eid}, status=400)

    def test_first_read_can_overlap_an_ordinary_write(self):
        started, release = Event(), Event()
        manager = self._app.workspace_env_manager
        open_space = manager.space
        read_env = compact_reads._saved_environment

        async def exercise():
            writer_bound = asyncio.Event()

            def slow_read(*args):
                started.set()
                if not release.wait(5):
                    raise TimeoutError("The ordinary writer did not start")
                return read_env(*args)

            def writer_space(*args, **kwargs):
                space = open_space(*args, **kwargs)
                writer_bound.set()
                return space

            with patch.object(
                compact_reads, "_saved_environment", slow_read
            ), patch.object(manager, "space", writer_space):
                reader = self.post_workspace("/env_state", "key-v", {"view": "summary"})
                try:
                    assert await asyncio.to_thread(started.wait, 5)
                    writer = self.post_workspace(
                        "/experiments/log", "key-a", {"eid": "new", "name": "new"}
                    )
                    await asyncio.wait_for(writer_bound.wait(), 5)
                finally:
                    release.set()
                await asyncio.gather(reader, writer)

        self.io_loop.run_sync(exercise, timeout=12)
        result = self.read("/experiments/search", {"view": "summary"})
        assert [run["env_id"] for run in result["runs"]] == ["new"]

    def test_loaded_workspace_includes_new_disk_only_dashboards(self):
        space = self._app.workspace_env_manager.space("ws-a")
        space.storage.save_env(
            "added", {"jsons": {"disk": {"type": "text"}}, "reload": {}}
        )
        listing = {"view": "summary"}
        details = {**listing, "eid": "added"}
        assert "added" in self.read("/env_state", listing)["environments"]
        assert self.read("/env_state", details)["windows"][0]["win"] == "disk"
        assert "added" not in space.state
        space.deleting_envs["added"] = 1
        assert "added" not in self.read("/env_state", listing)["environments"]
        self.read("/env_state", details, status=404)
        space.deleting_envs.clear()
        space.state["added"] = {"jsons": {"live": {"type": "text"}}, "reload": {}}
        assert self.read("/env_state", details)["windows"][0]["win"] == "live"
        space.deleting_envs["added"] = 1
        self.read("/env_state", details, status=404)

    @gen_test
    async def test_listing_omits_deletes_that_finish_after_the_disk_scan(self):
        space = self._app.workspace_env_manager.space("ws-a")
        space.storage.save_env("gone", {"jsons": {}, "reload": {}})
        scanned, release = asyncio.Event(), asyncio.Event()
        submit = compact_reads.run_on_storage_executor

        async def hold_listing(handler, func, *args):
            result = await submit(handler, func, *args)
            if func == space.storage.list_envs:
                scanned.set()
                await release.wait()
            return result

        with patch.object(compact_reads, "run_on_storage_executor", hold_listing):
            reader = self.post_workspace("/env_state", "key-v", {"view": "summary"})
            try:
                await scanned.wait()
                await self.post_workspace("/delete_env", "key-a", {"eid": "gone"})
                assert not space.deleting_envs
            finally:
                release.set()
            response = await reader
        assert "gone" not in json.loads(response.body)["environments"]
        assert not space.env_delete_watches

    @gen_test(timeout=12)
    async def test_experiment_reads_see_a_metric_queued_for_saving(self):
        space = self._app.workspace_env_manager.space("ws-a")
        ExperimentStore(space.storage).log_metric("run", "loss", 1, step=1)
        saving, release = Event(), Event()
        queued = asyncio.Event()
        pending = {compact_reads.search, compact_reads.compare, compact_reads.history}
        save = space.storage.save_env
        submit = compact_reads.run_on_storage_executor

        def hold_save(eid, env):
            saving.set()
            if not release.wait(8):
                raise TimeoutError("Compact reads did not reach the worker queue")
            return save(eid, env)

        def track_reads(handler, func, *args):
            future = submit(handler, func, *args)
            pending.discard(func)
            if not pending:
                queued.set()
            return future

        with patch.object(space.storage, "save_env", hold_save), patch.object(
            compact_reads, "run_on_storage_executor", track_reads
        ):
            writer = self.post_workspace(
                "/experiments/log",
                "key-a",
                {"eid": "run", "action": "metrics", "metrics": {"loss": 2}, "step": 2},
            )
            try:
                assert await asyncio.to_thread(saving.wait, 3)
                requests = [
                    self.post_workspace(
                        "/experiments/" + path, "key-v", {"view": "summary", **args}
                    )
                    for path, args in (
                        ("search", {"sort_by": "metric.loss"}),
                        ("compare", {"env_ids": ["run"]}),
                        ("history", {"eid": "run", "metric": "loss"}),
                    )
                ]
                await asyncio.wait_for(queued.wait(), 3)
            finally:
                release.set()
            _, *responses = await asyncio.gather(writer, *requests)
        search, compare, history = [json.loads(response.body) for response in responses]
        assert search["runs"][0]["sort_value"] == 2
        assert compare["run"]["metrics"]["loss"]["value"] == 2
        assert [point["value"] for point in history["points"]] == [1, 2]
