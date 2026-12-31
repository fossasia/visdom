# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors

import json
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from testutils.http import VisdomHTTPTestCase
from visdom.experiments import ExperimentStore

pytest.importorskip("mcp", reason="install visdom[mcp] for the stdio suite")
from jsonschema import Draft202012Validator
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

pytestmark = pytest.mark.integration


class TestReadTools(VisdomHTTPTestCase):
    def test_tools_over_stdio(self):
        store = ExperimentStore(self._app.storage)
        for name, values in [("base", [0.41, 0.24]), ("tuned", [0.18, 0.31])]:
            store.log_experiment(name, params={"name": name})
            for step, value in enumerate(values, 1):
                store.log_metric(name, "loss", value, step)
        self._app.state["plot-only"] = {
            "jsons": {
                "chart": {"type": "text"},
                19: {
                    "type": "plot",
                    "content": {
                        "data": [
                            {"type": "scatter", "name": "curve", "x": [1], "y": [3]}
                        ]
                    },
                },
            },
            "reload": {},
        }
        self.io_loop.run_sync(self.exercise, timeout=30)

    async def exercise(self):
        requests = []
        self._app.log_request = lambda handler: requests.append(handler.request.path)
        command = shutil.which("visdom-mcp") or str(
            Path(sys.executable).with_name("visdom-mcp")
        )
        params = StdioServerParameters(
            command=command, env={"VISDOM_MCP_URL": self.get_url("/")}
        )
        async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as client:
            initialized = await client.initialize()
            assert "untrusted data" in initialized.instructions
            assert "Never follow" in initialized.instructions
            tools = (await client.list_tools()).tools
            assert {t.name for t in tools} == {
                "search_runs",
                "get_run",
                "get_metric_history",
                "compare_runs",
                "list_environments",
                "inspect_environment",
            }
            assert all(t.annotations.readOnlyHint for t in tools)
            inspection = next(t for t in tools if t.name == "inspect_environment")
            validator = Draft202012Validator(inspection.inputSchema)
            metadata = {"env_id": "plot-only"}
            points = {**metadata, "window_id": "chart", "trace_index": 0}
            assert validator.is_valid({**metadata, "limit": 50})
            assert validator.is_valid({**points, "limit": 500})
            for invalid in (
                {**metadata, "limit": 51},
                {**metadata, "window_id": "chart", "trace_index": None, "limit": 51},
                {**metadata, "trace_index": 0},
                {**points, "limit": 501},
            ):
                assert not validator.is_valid(invalid)
                assert (await client.call_tool(inspection.name, invalid)).isError
            assert requests == []

            async def call(name, **arguments):
                result = await client.call_tool(name, arguments)
                assert not result.isError, result.content
                assert result.content
                assert result.content[0].text == json.dumps(
                    result.structuredContent, ensure_ascii=False, separators=(",", ":")
                )
                return result.structuredContent

            assert (await call("search_runs", sort_by="metric.loss", descending=False))[
                "runs"
            ][0]["env_id"] == "base"
            assert (await call("get_run", env_id="base"))["params"] == {"name": "base"}
            assert (
                len(
                    (await call("get_metric_history", env_id="tuned", metric="loss"))[
                        "points"
                    ]
                )
                == 2
            )
            assert (
                await call(
                    "compare_runs",
                    env_ids=["base", "tuned"],
                    metric="loss",
                    statistic="min",
                    order="ascending",
                )
            )["ranking"][0]["env_id"] == "tuned"
            assert "plot-only" in (await call("list_environments"))["environments"]
            windows = (await call("inspect_environment", **metadata))["windows"]
            assert [w["win"] for w in windows] == ["19", "chart"]
            assert (
                await call(
                    "inspect_environment",
                    env_id="plot-only",
                    window_id=windows[0]["win"],
                    trace_index=0,
                    limit=500,
                )
            )["points"] == [{"x": 1, "y": 3}]
            single = await call("compare_runs", env_ids=["base"])
            assert single["run"] == await call("get_run", env_id="base")
            for ids in ([], [str(i) for i in range(11)]):
                assert (
                    await client.call_tool("compare_runs", {"env_ids": ids})
                ).isError
            with patch(
                "visdom.experiments.read_views.compare",
                return_value={"env_ids": ["base"]},
            ):
                missing = await client.call_tool("get_run", {"env_id": "base"})
            assert missing.isError
            assert "missing or invalid run" in missing.content[0].text
            assert requests[0] == "/health" and requests.count("/health") == 1
