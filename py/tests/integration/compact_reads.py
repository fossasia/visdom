# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors

import json
from pathlib import Path

import pytest

from integration.workspace_routing import Gateway, with_gateway
from testutils.http import VisdomHTTPTestCase
from visdom.experiments import ExperimentStore

pytestmark = pytest.mark.integration


class TestWorkspaceReads(VisdomHTTPTestCase):
    def get_app(self):
        return with_gateway(super().get_app(), Gateway())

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

    def test_first_reads_create_nothing_then_writer_can_initialize(self):
        assert self.fetch("/health").headers["X-Visdom-Read-Version"] == "1"
        manager = self._app.workspace_env_manager
        directory = Path(manager.workspace_storage("ws-a").env_path)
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
