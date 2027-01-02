# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors

"""Read compact results from one authorized workspace."""

from concurrent.futures import Executor
from dataclasses import dataclass
from functools import cached_property

import tornado.web

from visdom.data_model import DataStore, JSONStore
from visdom.experiments import DEFAULT_SORT_FIELD, ExperimentStore
from visdom.experiments import read_views as views
from visdom.server.handlers.base_handlers import BaseHandler, _decode_json_body
from visdom.utils.server_utils import (
    check_auth,
    LazyEnvData,
    hold_envs,
    env_is_deleting,
    escape_eid,
    run_on_storage_executor,
    watch_env_deletes,
    watch_env_list_deletes,
)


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


def _window_index(panes):
    """Expose string IDs for compact reads without changing live pane keys."""
    windows = panes
    for key in panes:
        if isinstance(key, str):
            continue
        # /win_data can leave numeric keys alongside literal "19" or "#19".
        # Copy only for these dashboards so literal names always take precedence.
        if windows is panes:
            windows = panes.copy()
        name = str(key)
        while name in windows:
            name = "#" + name
        windows[name] = windows.pop(key)
    return windows


def _window(win, pane):
    if not isinstance(pane, dict):
        return {"win": win, "title": "", "type": None}
    return {"win": win, "title": pane.get("title", ""), "type": pane.get("type")}


def _trace_points(trace):
    if not isinstance(trace, dict):
        return None
    values = trace.get("y")
    if trace.get("type", "scatter") in ("scatter", "scattergl", "bar") and isinstance(
        values, list
    ):
        return values
    return None


def _point_count(trace):
    if not isinstance(trace, dict):
        return None
    kind = trace.get("type", "scatter")
    if kind in (
        "scatter",
        "scattergl",
        "scatter3d",
        "bar",
        "histogram",
        "box",
        "violin",
    ):
        axes = ("y", "x", "z")
    elif kind in ("pie", "sunburst", "treemap", "funnelarea", "icicle"):
        axes = ("values", "labels")
    else:
        return None
    for axis in axes:
        values = trace.get(axis)
        if isinstance(values, list):
            return len(values)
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
    panes = env.get("jsons")
    if not isinstance(panes, dict):
        raise ValueError("Invalid environment window data")
    if win is None or win not in panes:
        panes = _window_index(panes)
    if win is None:
        keys = sorted(panes)
        rows = (_window(key, panes[key]) for key in keys[offset : offset + limit])
        return views.page("windows", rows, len(keys), offset)
    if win not in panes:
        raise KeyError("Window not found")
    pane = panes[win]
    window = _window(win, pane)
    content = pane.get("content") if window["type"] == "plot" else None
    traces = content.get("data") if isinstance(content, dict) else None
    if not isinstance(traces, list):
        traces = []
    if index is None:
        rows = (
            {
                "index": i,
                "name": trace.get("name") if isinstance(trace, dict) else None,
                "point_count": _point_count(trace),
            }
            for i, trace in enumerate(traces[offset : offset + limit], offset)
        )
        return views.page("traces", rows, len(traces), offset, **window)
    if index >= len(traces):
        raise KeyError("Trace not found")
    trace = traces[index]
    ys = _trace_points(trace)
    if ys is None:
        raise ValueError("Trace does not contain a numeric curve")
    xs = trace.get("x")
    if not isinstance(xs, list):
        xs = []
    rows = []
    for i in range(offset, min(offset + limit, len(ys))):
        value = ys[i]
        if value is not None and type(value) not in (float, int):
            raise ValueError("Trace does not contain a numeric curve")
        rows.append({"x": xs[i] if i < len(xs) else None, "y": value})
    return views.page("points", rows, len(ys), offset)


def _load_saved_environment(storage, eid):
    # Ordinary loads can move a damaged file aside. A viewer cannot repair
    # files, and changing the shared store would affect concurrent writers.
    if isinstance(storage, JSONStore) and not storage.readonly:
        storage = JSONStore(storage.env_path, readonly=True)
    env = storage.load_env(eid)
    if not env and not storage.env_exists(eid):
        return None
    if not env:
        raise ValueError("Invalid environment window data")
    return env


def _saved_environment(storage, eid, args):
    if eid is None:
        return _environment_view(storage.list_envs(), None, args)
    return _environment_view(None, _load_saved_environment(storage, eid), args)


@dataclass(frozen=True)
class _ColdReadState:
    """Expose only the selected store and shared services, never default panes."""

    storage: DataStore
    storage_executor: Executor
    login_enabled: bool
    readonly: bool = True


class CompactReadHandler(BaseHandler):
    """Use existing workspace data without creating a workspace's default main."""

    always_compact = False

    @cached_property
    def arguments(self):
        return _decode_json_body(self.request.body)

    @property
    def is_compact(self):
        return self.request.method == "POST" and (
            self.always_compact or self.arguments.get("view") == "summary"
        )

    async def prepare(self):
        await super().prepare()
        if (
            not self._finished
            and self.workspace_id is None
            and self.request.headers.get("X-Visdom-Workspace")
            and self.is_compact
        ):
            self.set_status(403)
            self.finish(
                {"error": "This server could not resolve the requested workspace."}
            )

    def bind_workspace(self, workspace_id, slug=None):
        if not self.is_compact:
            return super().bind_workspace(workspace_id, slug)
        manager = self.workspace_env_manager
        if manager is None:
            raise tornado.web.HTTPError(403, reason="Workspace storage is unavailable")
        self.workspace_id = workspace_id
        loaded = manager.loaded_space(workspace_id, slug=slug or self.workspace_slug)
        if loaded is not None:
            self.server_state = loaded
            return
        # The normal state constructor would create main on a read.
        self.server_state = _ColdReadState(
            manager.workspace_storage(workspace_id),
            self.storage_executor,
            self.login_enabled,
        )

    def compact_result(self, func, *args):
        read = run_on_storage_executor(self, func, self.storage, self.arguments, *args)
        return self._finish_read(read)

    async def _read_environment(self):
        eid = _text(self.arguments, "eid")
        if eid is not None:
            eid = escape_eid(eid)
        if isinstance(self.server_state, _ColdReadState):
            return await run_on_storage_executor(
                self, _saved_environment, self.storage, eid, self.arguments
            )
        if eid is None:
            with watch_env_list_deletes(self) as deleted:
                saved = await run_on_storage_executor(self, self.storage.list_envs)
            saved_ids = set(saved) - deleted
            ids = (saved_ids | self.state.keys()) - self.deleting_envs.keys()
            return _environment_view(ids, None, self.arguments)
        if env_is_deleting(self, eid):
            raise KeyError("Environment not found")
        env = self.state.get(eid)
        if env is None or (isinstance(env, LazyEnvData) and not env.is_loaded):
            with watch_env_deletes(self, eid) as watch, hold_envs(self, [eid]):
                saved = await run_on_storage_executor(
                    self, _load_saved_environment, self.storage, eid
                )
            if watch.deleted:
                raise KeyError("Environment not found")
            current = self.state.get(eid)
            if current is not env:
                # A concurrent load or replacement wins over the snapshot.
                if isinstance(current, LazyEnvData) and not current.is_loaded:
                    raise KeyError("Environment changed during read")
                return _environment_view(None, current, self.arguments)
            if env is None or saved is None:
                return _environment_view(None, saved, self.arguments)
            if not env.is_loaded:
                env.prime(saved)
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
            self.set_header(views.VERSION_HEADER, views.VERSION)
            if self.workspace_slug is not None:
                self.set_header("X-Visdom-Workspace", self.workspace_slug)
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
