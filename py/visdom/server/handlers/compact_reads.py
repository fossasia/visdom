# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors

"""Read compact results from one authorized workspace."""

from functools import cached_property

import tornado.escape
import tornado.web

from visdom.experiments import DEFAULT_SORT_FIELD, ExperimentStore
from visdom.experiments import read_views as views
from visdom.server.handlers.base_handlers import BaseHandler
from visdom.utils.server_utils import (
    check_auth,
    ensure_env_loaded,
    escape_eid,
    run_on_storage_executor,
)


def decode_body(body):
    try:
        args = tornado.escape.json_decode(
            tornado.escape.to_basestring(body).strip() or "{}"
        )
    except ValueError as error:
        raise tornado.web.HTTPError(
            400, reason="request body must be valid JSON"
        ) from error
    if not isinstance(args, dict):
        raise tornado.web.HTTPError(400, reason="request body must be an object")
    return args


def _text(args, field, required=False):
    value = args.get(field)
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError(f"Invalid {field}")
    return value


def _paging(args, points=False):
    default, maximum = (
        (views.POINT_DEFAULT, views.POINT_MAX)
        if points
        else (views.ROW_DEFAULT, views.ROW_MAX)
    )
    limit = args.get("limit", default)
    offset = args.get("offset", 0)
    if type(limit) is not int or not 1 <= limit <= maximum:
        raise ValueError(f"limit must be between 1 and {maximum}")
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a nonnegative integer")
    return offset, limit


def search(storage, args, max_window):
    query = _text(args, "query")
    sort_by = _text(args, "sort_by") or DEFAULT_SORT_FIELD
    descending = args.get("descending", True)
    if type(descending) is not bool:
        raise ValueError("descending must be a boolean")
    offset, limit = _paging(args)
    if offset + limit > max_window:
        raise ValueError("Search window exceeded. Narrow the query.")
    return views.search(
        ExperimentStore(storage), query, sort_by, descending, offset, limit
    )


def compare(storage, args):
    ids = args.get("env_ids")
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= 10
        or not all(
            isinstance(eid, str) and eid.strip() and escape_eid(eid) == eid
            for eid in ids
        )
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("env_ids must contain 1 to 10 distinct environment IDs")
    runs = ExperimentStore(storage).get_experiments(ids)
    return views.compare(
        runs, args.get("metric"), args.get("statistic"), args.get("order")
    )


def history(storage, args):
    eid = escape_eid(_text(args, "eid", required=True))
    metric = _text(args, "metric", required=True)
    offset, limit = _paging(args, points=True)
    run = ExperimentStore(storage).get_experiment(eid)
    if run is None:
        raise KeyError("Run not found")
    return views.history(run, metric, offset, limit)


def _window(win, pane):
    return {"win": win, "title": pane.get("title", ""), "type": pane.get("type")}


def _trace_points(trace):
    values = trace.get("y")
    if trace.get("type", "scatter") in ("scatter", "scattergl", "bar") and isinstance(
        values, list
    ):
        return values
    return None


def _environment_view(ids, env, args):
    win = _text(args, "win")
    index = args.get("trace_index")
    offset, limit = _paging(args, points=index is not None)
    if index is not None and (type(index) is not int or index < 0 or win is None):
        raise ValueError("trace_index needs a window and a nonnegative integer")
    if ids is not None:
        if win is not None:
            raise ValueError("win requires eid")
        names = sorted(ids)
        return views.page(
            "environments", names[offset : offset + limit], len(names), offset
        )
    if env is None:
        raise KeyError("Environment not found")
    panes = env.get("jsons", {})
    if win is None:
        keys = sorted(panes)
        rows = (_window(key, panes[key]) for key in keys[offset : offset + limit])
        return views.page("windows", rows, len(keys), offset)
    if win not in panes:
        raise KeyError("Window not found")
    pane = panes[win]
    traces = (
        pane.get("content", {}).get("data", []) if pane.get("type") == "plot" else []
    )
    if index is None:
        rows = (
            {
                "index": i,
                "name": trace.get("name"),
                "point_count": len(_trace_points(trace) or []),
            }
            for i, trace in enumerate(traces[offset : offset + limit], offset)
        )
        return views.page("traces", rows, len(traces), offset, **_window(win, pane))
    if index >= len(traces):
        raise KeyError("Trace not found")
    trace = traces[index]
    ys = _trace_points(trace)
    if ys is None:
        raise ValueError("Trace does not contain a numeric curve")
    xs = trace.get("x") or []
    rows = []
    for i in range(offset, min(offset + limit, len(ys))):
        value = ys[i]
        if value is not None and type(value) not in (float, int):
            raise ValueError("Trace does not contain a numeric curve")
        rows.append({"x": xs[i] if i < len(xs) else None, "y": value})
    return views.page("points", rows, len(ys), offset)


def _saved_environment(storage, eid, args):
    if eid is None:
        return _environment_view(storage.list_envs(), None, args)
    env = storage.load_env(eid)
    if not env and not storage.env_exists(eid):
        raise KeyError("Environment not found")
    return _environment_view(None, env, args)


class CompactReadHandler(BaseHandler):
    """Use existing workspace data without creating a workspace's default main."""

    always_compact = False
    cold_storage = None

    @cached_property
    def arguments(self):
        return decode_body(self.request.body)

    def bind_workspace(self, workspace_id, slug=None):
        compact = self.request.method == "POST" and (
            self.always_compact or self.arguments.get("view") == "summary"
        )
        if not compact:
            return super().bind_workspace(workspace_id, slug)
        manager = self.workspace_env_manager
        self.workspace_id = workspace_id
        loaded = manager.loaded_space(workspace_id)
        if loaded is None:
            self.cold_storage = manager.workspace_storage(workspace_id)
        else:
            self.server_state = loaded

    def compact_result(self, func, *args):
        storage = self.cold_storage if self.cold_storage is not None else self.storage
        read = run_on_storage_executor(self, func, storage, self.arguments, *args)
        return self._finish_read(read)

    async def _read_environment(self):
        eid = _text(self.arguments, "eid")
        if eid is not None:
            eid = escape_eid(eid)
        if self.cold_storage is not None:
            return await run_on_storage_executor(
                self, _saved_environment, self.cold_storage, eid, self.arguments
            )
        if eid is None:
            return _environment_view(self.state.keys(), None, self.arguments)
        env = await ensure_env_loaded(self, eid)
        return _environment_view(None, env, self.arguments)

    async def _finish_read(self, read):
        try:
            result = await read
        except views.ResultTooLarge:
            self.set_status(422)
            self.write_json({"error": "result_too_large"})
        except KeyError as error:
            self.set_status(404)
            self.write_json({"error": str(error.args[0])})
        except ValueError as error:
            self.set_status(400)
            self.write_json({"error": str(error)})
        else:
            self.set_header("Content-Type", "application/json; charset=UTF-8")
            self.set_header("X-Content-Type-Options", "nosniff")
            self.finish(views.encode(result))

    async def compact_environment(self):
        await self._finish_read(self._read_environment())


class ExperimentHistoryHandler(CompactReadHandler):
    always_compact = True

    @check_auth
    async def post(self):
        await self.compact_result(history)
