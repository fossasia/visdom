# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors

"""Run the compact Visdom tools over stdio."""

import asyncio
import json
from typing import Annotated, Any, Literal

from visdom.mcp.reader import Reader


def create_server(reader):
    from mcp.server.fastmcp import FastMCP
    from mcp.types import CallToolResult, TextContent, ToolAnnotations
    from pydantic import Field

    server = FastMCP("Visdom")
    read_only = ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
    row_limit = Annotated[int, Field(ge=1, le=50)]
    point_limit = Annotated[int, Field(ge=1, le=500)]
    offset_type = Annotated[int, Field(ge=0)]
    read_result = Annotated[CallToolResult, dict[str, Any]]

    async def read(route, arguments, field=None):
        data = await asyncio.to_thread(reader.read, route, arguments)
        if field is not None:
            data = data[field]
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        return CallToolResult(
            content=[TextContent(type="text", text=text)], structuredContent=data
        )

    @server.tool(annotations=read_only)
    async def search_runs(
        query: str | None = None,
        sort_by: str | None = None,
        descending: bool = True,
        offset: offset_type = 0,
        limit: row_limit = 20,
    ) -> read_result:
        """Find tracked runs by status, tag, date, settings or latest metric. Follow next_offset to page."""
        return await read(
            "experiments/search",
            dict(
                query=query,
                sort_by=sort_by,
                descending=descending,
                offset=offset,
                limit=limit,
            ),
        )

    @server.tool(annotations=read_only)
    async def get_run(env_id: str) -> read_result:
        """Read one tracked run's settings, tags, status and latest metric samples."""
        return await read("experiments/compare", {"env_ids": [env_id]}, field="run")

    @server.tool(annotations=read_only)
    async def get_metric_history(
        env_id: str, metric: str, offset: offset_type = 0, limit: point_limit = 100
    ) -> read_result:
        """Read a page of one metric in logging order, with recorded steps and times."""
        return await read(
            "experiments/history",
            dict(eid=env_id, metric=metric, offset=offset, limit=limit),
        )

    @server.tool(annotations=read_only)
    async def compare_runs(
        env_ids: Annotated[list[str], Field(min_length=2, max_length=10)],
        metric: str | None = None,
        statistic: Literal["last", "min", "max"] | None = None,
        order: Literal["ascending", "descending"] | None = None,
    ) -> read_result:
        """Compare named runs. Supply metric, statistic and order together for a ranking with supporting samples."""
        return await read(
            "experiments/compare",
            dict(env_ids=env_ids, metric=metric, statistic=statistic, order=order),
        )

    @server.tool(annotations=read_only)
    async def list_environments(
        offset: offset_type = 0, limit: row_limit = 20
    ) -> read_result:
        """List dashboard environment IDs, including environments containing only plots."""
        return await read("env_state", dict(offset=offset, limit=limit))

    @server.tool(annotations=read_only)
    async def inspect_environment(
        env_id: str,
        window_id: str | None = None,
        trace_index: offset_type | None = None,
        offset: offset_type = 0,
        limit: point_limit | None = None,
    ) -> read_result:
        """List windows, inspect a window's traces, or read one numeric trace's plotted x/y values."""
        args = dict(eid=env_id, win=window_id, trace_index=trace_index, offset=offset)
        if limit is not None:
            args["limit"] = limit
        return await read("env_state", args)

    return server


def main():
    try:
        reader = Reader.from_environment()
    except ValueError as error:
        raise SystemExit(str(error)) from error
    try:
        try:
            server = create_server(reader)
        except ModuleNotFoundError as error:
            if error.name == "mcp":
                raise SystemExit(
                    "Install the optional tools with pip install 'visdom[mcp]'"
                ) from error
            raise
        server.run(transport="stdio")
    finally:
        reader.close()
