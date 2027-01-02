#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""
Handlers for the different types of web request events. Mostly handles parsing
and processing the web events themselves and interfacing with the server as
necessary, but defers underlying manipulations of the server's data to
the data_model itself.
"""

import asyncio
import getpass
import hmac
import json
import jsonpatch
import logging
import math
import os
import posixpath
import re
import threading
import uuid
from collections import OrderedDict
from decimal import Decimal, DecimalException

from collections.abc import Mapping, Sequence

import tornado.escape
import tornado.web
from visdom.utils.shared_utils import (
    copy_json_data,
    get_rand_id,
    _coerce_image_slider_index,
    _is_missing_value,
    NanSafeEncoder,
)
from visdom.utils.server_utils import (
    CONTENT_PANE_TYPES,
    check_auth,
    check_readonly,
    create_args_for_append,
    delete_env_off_loop,
    ensure_env_loaded,
    ensure_env_present,
    metadata_write_lock,
    hold_envs,
    check_readonly_message,
    reject_readonly,
    extract_eid,
    run_on_storage_executor,
    save_env_off_loop,
    save_envs_off_loop,
    snapshot_env,
    warm_env,
    window,
    register_window,
    _coordinate_rows,
    broadcast_envs,
    broadcast_tags,
    env_is_valid,
    broadcast_undo_state,
    escape_eid,
    compare_envs,
    load_env,
    broadcast,
    is_legend,
    update_window,
    scene_update_is_noop,
    hash_password_off_loop,
    push_deleted_many_off_loop,
    forget_closed_panes,
    notify,
    send_to_sources,
    LazyEnvData,
    check_max_points,
    trim_plot_points,
    with_default_colorscale,
)
from visdom.server import internal, metrics, scalar_history
from visdom.experiments.read_views import VERSION_HEADER, VERSION
from visdom.server.handlers import compact_reads
from visdom.server.handlers.compact_reads import CompactReadHandler
from visdom.server.handlers.base_handlers import BaseHandler, _decode_json_body
from visdom.experiments import alerts as alert_rules
from visdom.experiments import (
    DEFAULT_SORT_FIELD,
    Experiment,
    ExperimentStore,
    ExperimentFinishedError,
    METADATA_KEY,
    QueryParseError,
    retarget_experiment,
    STATUS_FINISHED,
    tags_to_mapping,
)

logger = logging.getLogger(__name__)


_MAX_SAFE_FLOAT_INT = 1 << 53
_INVALID_ID_DECIMAL = object()
_JSON_WS = " \t\r\n"
_NUMBER_CHARS = set("0123456789+-eE.")
_JSON_STRUCTURAL_RE = re.compile(r'["{}\[\]]')


def _parse_id_decimal(value):
    """Parse JSON floats with exact Decimal precision when checking IDs."""
    try:
        return Decimal(value)
    except DecimalException:
        return _INVALID_ID_DECIMAL


def _skip_json_value(text, idx):
    """Advance past one valid JSON value starting at ``idx``."""
    length = len(text)
    if idx >= length:
        return length
    ch = text[idx]
    if ch == '"':
        _, idx = json.decoder.scanstring(text, idx + 1)
        return idx
    if ch in "{[":
        depth = 1
        idx += 1
        while depth:
            match = _JSON_STRUCTURAL_RE.search(text, idx)
            if match is None:
                return length
            tok = match.group()
            idx = match.end()
            if tok == '"':
                _, idx = json.decoder.scanstring(text, idx)
            elif tok in "{[":
                depth += 1
            else:
                depth -= 1
        return idx
    while idx < length and text[idx] not in ",}] \t\r\n":
        idx += 1
    return idx


def _extract_top_level_float_literals(text, fields):
    """Parse Decimal values only for top-level JSON float IDs."""
    raw_values = {}
    length = len(text)
    idx = 0
    while idx < length and text[idx] in _JSON_WS:
        idx += 1
    if idx >= length or text[idx] != "{":
        return raw_values
    idx += 1
    while idx < length:
        while idx < length and text[idx] in _JSON_WS:
            idx += 1
        if idx >= length or text[idx] != '"':
            break
        key, idx = json.decoder.scanstring(text, idx + 1)
        while idx < length and text[idx] in _JSON_WS:
            idx += 1
        if idx >= length or text[idx] != ":":
            break
        idx += 1
        while idx < length and text[idx] in _JSON_WS:
            idx += 1
        if (
            key in fields
            and idx < length
            and (
                text[idx] in "0123456789"
                or (
                    text[idx] == "-"
                    and idx + 1 < length
                    and text[idx + 1] in "0123456789"
                )
            )
        ):
            start = idx
            while idx < length and text[idx] in _NUMBER_CHARS:
                idx += 1
            literal = text[start:idx]
            if "." in literal or "e" in literal or "E" in literal:
                raw_values[key] = _parse_id_decimal(literal)
            else:
                raw_values.pop(key, None)
        else:
            idx = _skip_json_value(text, idx)
        while idx < length and text[idx] in _JSON_WS:
            idx += 1
        if idx < length and text[idx] == ",":
            idx += 1
            continue
        break
    return raw_values


def _check_id_float_precision(body, args, fields=("win", "eid")):
    """Reject JSON float ID literals that lose precision in IEEE-754."""
    float_fields = [field for field in fields if isinstance(args.get(field), float)]
    if not float_fields:
        return
    try:
        text = tornado.escape.to_basestring(body)
        raw_args = _extract_top_level_float_literals(text, set(float_fields))
    except (ValueError, TypeError, RecursionError) as error:
        raise tornado.web.HTTPError(
            400, reason="request body must be valid JSON"
        ) from error
    for field in float_fields:
        raw_val = raw_args.get(field)
        if raw_val is _INVALID_ID_DECIMAL or (
            isinstance(raw_val, Decimal)
            and (
                not raw_val.is_finite()
                or raw_val.copy_abs() > _MAX_SAFE_FLOAT_INT
                or raw_val != Decimal(str(args[field]))
            )
        ):
            raise tornado.web.HTTPError(
                400, reason=f"'{field}' float value exceeds safe precision"
            )


def _validate_win(win, allow_empty=False):
    """Validate that win is a string or safe finite int/float (not a bool)."""
    if (
        win is None
        or isinstance(win, bool)
        or not isinstance(win, (str, int, float))
        or (
            isinstance(win, float)
            and (math.isnan(win) or math.isinf(win) or abs(win) > _MAX_SAFE_FLOAT_INT)
        )
        or (
            isinstance(win, str) and not win.strip() and not (allow_empty and win == "")
        )
    ):
        raise tornado.web.HTTPError(400, reason="invalid required field: win")


_CANONICAL_INT_STR = re.compile(r"0|-?[1-9][0-9]*")


def _canonical_win_key(win):
    """Return canonical string key for a new numeric or string window ID."""
    if isinstance(win, float) and win.is_integer():
        return str(int(win))
    return str(win)


def _existing_legacy_numeric_key(env_jsons, win):
    """If win is a canonical numeric string matching a legacy int/float key, return it."""
    if not isinstance(win, str):
        return None
    if _CANONICAL_INT_STR.fullmatch(win) and len(win) <= 4300:
        int_val = int(win)
        if int_val in env_jsons:
            return int_val
    elif "." in win or "e" in win.lower():
        try:
            flt_val = float(win)
        except ValueError:
            return None
        if (
            math.isfinite(flt_val)
            and abs(flt_val) <= _MAX_SAFE_FLOAT_INT
            and not flt_val.is_integer()
            and str(flt_val) == win
            and flt_val in env_jsons
        ):
            return flt_val
    return None


def _resolve_win_key(env_jsons, win, allow_empty=False):
    """Return the key in env_jsons matching win, or win itself.

    String IDs match verbatim so distinct panes like ``"42"`` and ``"042"``
    never alias each other. Finite numeric ``int``/``float`` IDs resolve to
    matching legacy keys when present (preferring exact ``str(win)`` for floats
    so pre-existing ``"42.0"`` or ``"-0.0"`` panes remain reachable), then to
    their canonical integer/string equivalents.
    """
    if win is None:
        return None
    _validate_win(win, allow_empty=allow_empty)
    if isinstance(win, str):
        return win

    if isinstance(win, int):
        if win in env_jsons:
            return win
        int_str = str(win)
        if int_str in env_jsons:
            return int_str
    elif isinstance(win, float):
        if math.isfinite(win) and abs(win) <= _MAX_SAFE_FLOAT_INT:
            float_str = str(win)
            if win.is_integer():
                if float_str in env_jsons:
                    return float_str
                int_val = int(win)
                int_str = str(int_val)
                if int_str in env_jsons:
                    return int_str
                if int_val in env_jsons:
                    return int_val
            else:
                if win in env_jsons:
                    return win
                if float_str in env_jsons:
                    return float_str

    return win


# TODO move the logic that actually parses environments and layouts to
# new classes in the data_model folder.
def _validated_create_traces(args):
    data = args.get("data")
    if not isinstance(data, Sequence) or isinstance(data, (str, bytes)) or not data:
        raise tornado.web.HTTPError(
            400, reason="'data' must be a non-empty list of traces"
        )
    if not isinstance(data[0], Mapping) or not isinstance(data[0].get("type"), str):
        raise tornado.web.HTTPError(
            400,
            reason="the first entry of 'data' must be an object with a string 'type'",
        )
    return data


class PostHandler(BaseHandler):
    @check_auth
    @check_readonly
    async def post(self):
        req = _decode_json_body(self.request.body)
        _check_id_float_precision(self.request.body, req)
        if req.get("win") is not None:
            _validate_win(req["win"], allow_empty=True)

        if req.get("func") is not None:
            raise Exception(
                "Support for Lua Torch was deprecated following `v0.1.8.4`. "
                "If you'd like to use torch support, you'll need to download "
                "that release. You can follow the usage instructions there, "
                "but it is no longer officially supported."
            )

        data = _validated_create_traces(req)
        if "opts" in req and not isinstance(req["opts"], Mapping):
            raise tornado.web.HTTPError(400, reason="'opts' must be an object")

        is_visdom_content_pane = (
            data[0]["type"] in CONTENT_PANE_TYPES and "content" in data[0]
        )
        if (
            data[0]["type"] == "embeddings"
            and "content" in data[0]
            and not isinstance(data[0]["content"], Mapping)
        ):
            raise tornado.web.HTTPError(
                400, reason="'content' must be an object for embeddings requests"
            )
        if not is_visdom_content_pane:
            layout = req.get("layout")
            if layout is not None and not isinstance(layout, Mapping):
                raise tornado.web.HTTPError(
                    400, reason="'layout' must be an object for plot requests"
                )

        eid = _validated_eid(req)
        await ensure_env_loaded(self, eid)
        target_key = None
        if req.get("win") is not None:
            env_jsons = self.state[eid]["jsons"] if eid in self.state else {}
            win_key = _resolve_win_key(env_jsons, req["win"], allow_empty=True)
            if win_key in env_jsons:
                target_key = win_key
            else:
                legacy_key = _existing_legacy_numeric_key(env_jsons, win_key)
                if legacy_key is not None:
                    target_key = legacy_key
            req = dict(
                req,
                win=(
                    target_key
                    if isinstance(target_key, str)
                    else _canonical_win_key(req["win"])
                ),
            )

        await self.dispatch(self, req, eid, target_key=target_key)

    @staticmethod
    async def dispatch(handler, args, eid, *, target_key=None):
        if await scalar_history.write_if_archived(
            handler, args, eid, target_key=target_key
        ):
            return
        p = window(args)
        if target_key is not None and target_key != p["id"] and eid in handler.state:
            env_jsons = handler.state[eid]["jsons"]
            if p["id"] not in env_jsons and target_key in env_jsons:
                existing = dict(env_jsons.pop(target_key))
                if "i" not in existing:
                    existing["i"] = (
                        max((w.get("i", -1) for w in env_jsons.values()), default=-1)
                        + 1
                    )
                env_jsons[p["id"]] = existing
        register_window(handler, p, eid)


class ExistsHandler(BaseHandler):
    @staticmethod
    def wrap_func(handler, args):
        """Check if a window exists within the specified environment."""
        if not isinstance(args, Mapping):
            raise tornado.web.HTTPError(400, reason="request body must be an object")
        if "win" not in args:
            raise tornado.web.HTTPError(400, reason="missing required field: win")
        eid = extract_eid(args)
        win = args["win"]
        if win is None:
            handler.write("false")
            return
        _validate_win(win, allow_empty=True)
        if eid in handler.state:
            env_jsons = handler.state[eid]["jsons"]
            if _resolve_win_key(env_jsons, win, allow_empty=True) in env_jsons:
                handler.write("true")
                return
        handler.write("false")

    @check_auth
    async def post(self):
        """Handle POST request to check window existence."""
        args = _decode_json_body(self.request.body)
        _check_id_float_precision(self.request.body, args)
        await ensure_env_loaded(self, _validated_eid(args))
        self.wrap_func(self, args)


def _heatmap_labels_overlap(existing, incoming):
    """Check batch labels in linear time, retaining legacy unhashable labels."""
    if len(incoming) > 1:
        try:
            # Index only the new batch, not the growing stored axis.
            return not set(incoming).isdisjoint(existing)
        except TypeError:
            pass
    return any(label in existing for label in incoming)


class UpdateHandler(BaseHandler):
    #: Trace types whose append is a plain push onto the end of each axis.
    #: ``heatmap`` is not one of them: its own branch rewrites ``z`` and the
    #: axis labels rather than extending a series.
    APPENDABLE_TRACE_TYPES = frozenset(("scatter", "scatter3d", "scattergl", "custom"))

    #: Plotly.js's default layout.colorway, also used when no template supplies it.
    PLOTLY_COLORWAY = (
        "#1f77b4",
        "#ff7f0e",
        "#2ca02c",
        "#d62728",
        "#9467bd",
        "#8c564b",
        "#e377c2",
        "#7f7f7f",
        "#bcbd22",
        "#17becf",
    )

    #: Per-point properties as (parent key, property, fill for a missing value).
    #: The color fill is resolved separately for each trace.
    POINT_PROPS = (
        (None, "text", ""),
        ("marker", "size", 6),
        ("marker", "color", None),
    )

    #: Line properties an update can restyle. The client leaves them out unless
    #: the caller chose them, so a missing one never resets an existing trace.
    LINE_STYLE_PROPS = ("color", "dash")

    @staticmethod
    def point_prop(trace, parent, prop):
        """Read a per-point property, or None when the trace does not have it."""
        owner = trace if parent is None else trace.get(parent)
        return owner.get(prop) if isinstance(owner, dict) else None

    @staticmethod
    def trace_color_defaults(traces, layout):
        """Find each trace's palette color and default styles from its template."""
        layout = layout if isinstance(layout, dict) else {}
        template = layout.get("template")
        template = template if isinstance(template, dict) else {}
        template_layout = template.get("layout")
        template_traces = template.get("data")
        template_traces = template_traces if isinstance(template_traces, dict) else {}
        template_colorway = (
            template_layout.get("colorway")
            if isinstance(template_layout, dict)
            else None
        )
        palette = UpdateHandler.PLOTLY_COLORWAY
        for colors in (layout.get("colorway"), template_colorway):
            if (
                isinstance(colors, list)
                and colors
                and all(isinstance(color, str) and color for color in colors)
            ):
                palette = colors
                break

        palette_index = 0
        type_counts = {}
        for trace in traces:
            trace_type = trace.get("type", "scatter")
            templates = template_traces.get(trace_type)
            style = {}
            if isinstance(templates, list) and templates:
                type_index = type_counts.get(trace_type, 0)
                style = templates[type_index % len(templates)]
                style = style if isinstance(style, dict) else {}
                type_counts[trace_type] = type_index + 1
            yield palette[palette_index % len(palette)], style
            # An explicitly hidden trace does not consume a Plotly palette slot.
            if trace.get("visible") is not False:
                palette_index += 1

    @staticmethod
    def point_count(trace):
        """Number of points in a trace, counting a multicategory axis by row."""
        # A trace placed by ``x0``/``dx`` has no ``x`` of its own.
        rows = _coordinate_rows(trace, "x") or _coordinate_rows(trace, "y")
        return len(rows[0][1]) if rows else 0

    @staticmethod
    def is_explicit(args, opt):
        """Whether the caller chose ``opt`` rather than getting its default.

        Clients that don't send ``explicit_opts`` are taken to have chosen
        nothing, so a default they filled in never restyles an existing trace.
        """
        explicit = args.get("explicit_opts")
        return isinstance(explicit, list) and opt in explicit

    @staticmethod
    def updated_mode(trace, new_trace, args):
        """The display mode ``trace`` should have once ``new_trace`` is applied."""
        current, new = trace.get("mode"), new_trace.get("mode")
        if not isinstance(new, str) or new == current:
            return current
        if UpdateHandler.is_explicit(args, "mode"):
            return new
        # First labels on a trace: show them without dropping its lines/markers.
        if (
            isinstance(new_trace.get("text"), list)
            and trace.get("text") is None
            and "text" in new.split("+")
        ):
            if not isinstance(current, str) or current in ("", "none"):
                return new
            if "text" not in current.split("+"):
                return current + "+text"
        return current

    @staticmethod
    def changed_line_style(trace, new_trace):
        """The line color and dash of ``new_trace`` that differ from ``trace``."""
        new, current = new_trace.get("line"), trace.get("line")
        if not isinstance(new, dict):
            return {}
        if not isinstance(current, dict):
            current = {}
        return {
            prop: new[prop]
            for prop in UpdateHandler.LINE_STYLE_PROPS
            if isinstance(new.get(prop), str) and new[prop] != current.get(prop)
        }

    @staticmethod
    def point_props_are_appendable(target, new_trace, args):
        """Whether per-point arrays can grow without changing earlier entries."""
        mode = UpdateHandler.updated_mode(target, new_trace, args)
        if mode != target.get("mode"):
            return False
        plotted = UpdateHandler.point_count(target)
        resized = UpdateHandler.is_explicit(args, "markersize")
        marker = new_trace.get("marker") or {}
        if not isinstance(marker, dict):
            return False
        if "color" in marker and not isinstance(marker["color"], list):
            return False
        for parent, prop, _ in UpdateHandler.POINT_PROPS:
            current = UpdateHandler.point_prop(target, parent, prop)
            new = UpdateHandler.point_prop(new_trace, parent, prop)
            if isinstance(current, list):
                if len(current) != plotted:
                    return False
            elif isinstance(new, list):
                return False
            elif prop == "size" and resized and new != current:
                return False
        return True

    @staticmethod
    def coordinates_are_appendable(target, new_trace):
        """Whether every axis is a list on both sides, so extending cannot fail."""
        axes = ("x", "y", "z") if target.get("type") == "scatter3d" else ("x", "y")
        return all(
            isinstance(trace.get(axis), list)
            for trace in (target, new_trace)
            for axis in axes
        )

    @staticmethod
    def update_point_props(trace, idx, new_trace, args, color_defaults, record_ops):
        """Align per-point properties before the coordinates change."""
        append = args.get("append")
        mode = UpdateHandler.updated_mode(trace, new_trace, args)
        if mode != trace.get("mode"):
            trace["mode"] = mode
        resized = UpdateHandler.is_explicit(args, "markersize")
        plotted = UpdateHandler.point_count(trace)
        added = UpdateHandler.point_count(new_trace)
        marker = new_trace.get("marker") or {}
        if append and "color" in marker and marker["color"] is None:
            raise tornado.web.HTTPError(400, reason="Cannot append a null marker color")
        for parent, prop, default in UpdateHandler.POINT_PROPS:
            if prop == "color" and not append:
                # A replacement may explicitly clear the color with null.
                if "color" in marker:
                    if not isinstance(trace.get("marker"), dict):
                        trace["marker"] = {}
                    trace["marker"]["color"] = marker["color"]
                continue
            new = UpdateHandler.point_prop(new_trace, parent, prop)
            current = UpdateHandler.point_prop(trace, parent, prop)
            chosen = new is not None and (
                prop == "color" or (prop == "size" and resized)
            )
            if not isinstance(new, list) and not isinstance(current, list):
                if not chosen or new == current:
                    continue
            owner = trace if parent is None else trace.get(parent)
            if not isinstance(owner, dict):
                owner = trace[parent] = {}
            if prop == "color":
                palette_color, template = color_defaults
                line_color = UpdateHandler.point_prop(trace, "line", "color")
                template_marker = UpdateHandler.point_prop(template, "marker", "color")
                template_line = UpdateHandler.point_prop(template, "line", "color")
                default = next(
                    (
                        color
                        for color in (current, template_marker, line_color)
                        if isinstance(color, str) and color
                    ),
                    palette_color,
                )
                # A line can inherit a scalar marker color, but an array would
                # make it revert to the palette. Keep the inherited stroke.
                if (
                    isinstance(current, str)
                    and current
                    and not (line_color or template_line)
                    and (not isinstance(mode, str) or "lines" in mode.split("+"))
                ):
                    line = trace.get("line")
                    if not isinstance(line, dict):
                        line = trace["line"] = {}
                    line["color"] = current
                if current is None and isinstance(template_marker, list):
                    current = [
                        default if value is None else value
                        for value in template_marker[:plotted]
                    ]
                    owner[prop] = current
            if isinstance(new, list):
                values = new[:added]
                if prop == "color":
                    values = [default if value is None else value for value in values]
                values += [default] * (added - len(values))
            elif append:
                values = [default if new is None else new] * added
            elif chosen:
                owner[prop] = new
                continue
            elif plotted != added:
                # The old values no longer line up with the points.
                owner.pop(prop)
                if new is not None:
                    owner[prop] = new
                continue
            else:
                # Kept, but a plot saved out of step is brought back in line.
                values = current[:added] + [default] * (added - len(current))
            if not append:
                owner[prop] = values
                continue
            if not isinstance(current, list):
                # Points already plotted keep the value they were sharing.
                current = [default if current is None else current] * plotted
                owner[prop] = current
            # A plot saved with shorter or longer arrays can be out of step.
            del current[plotted:]
            current += [default] * (plotted - len(current))
            if record_ops is not None:
                path = "/content/data/%d/%s" % (
                    idx,
                    prop if parent is None else parent + "/" + prop,
                )
                for at, value in enumerate(values, plotted):
                    record_ops.append(
                        {"op": "add", "path": "%s/%d" % (path, at), "value": value}
                    )
            current += values

    @staticmethod
    def resolve_trace_idxs(pdata, name):
        """Which traces of ``pdata`` an update naming ``name`` applies to.

        An unnamed update applies to every trace in order, a named one to the
        traces carrying that name. O(traces) either way, so the append fast
        path can ask the question before anything has been mutated.
        """
        if name is None:
            return list(range(len(pdata)))
        return [i for i in range(len(pdata)) if pdata[i].get("name") == name]

    @staticmethod
    def _heatmap_background_index(traces):
        """Recognize the two-layer shape emitted by Visdom.heatmap.

        A hidden colorbar alone says nothing about a trace's role. The client
        draws an all-zero, flat-color layer before the data, with the same
        name, matrix shape and axis labels. Reject ambiguous pairs instead
        of treating an independent heatmap as a disposable background.
        """
        if len(traces) != 2 or any(t.get("type") != "heatmap" for t in traces):
            return None
        background, data = traces
        if any(background.get(key) != data.get(key) for key in ("name", "x", "y")):
            return None

        bg_z, data_z = background.get("z"), data.get("z")
        if not isinstance(bg_z, list) or not isinstance(data_z, list):
            return None
        if len(bg_z) != len(data_z) or any(
            not isinstance(bg_row, list)
            or not isinstance(data_row, list)
            or len(bg_row) != len(data_row)
            for bg_row, data_row in zip(bg_z, data_z)
        ):
            return None

        def is_background(trace):
            scale = trace.get("colorscale")
            return (
                trace.get("showscale") is False
                and isinstance(scale, list)
                and len(scale) == 2
                and all(isinstance(stop, list) and len(stop) == 2 for stop in scale)
                and scale[0][0] == 0
                and scale[1][0] == 1
                and scale[0][1] == scale[1][1]
                and all(value == 0 for row in trace["z"] for value in row)
            )

        # The client always places the background first. If both traces
        # resemble a background, there is no reliable way to choose one.
        if is_background(background) and not is_background(data):
            return 0
        return None

    @staticmethod
    def _validate_heatmap_update(plot, new_data, updateDir):
        """Check one heatmap trace's update is consistent with its plot.

        Returns ``(True, updateNames)`` if the update may proceed --
        ``updateNames`` says whether the axis labels should be carried over
        -- or ``(False, None)`` after logging why it was rejected.
        """
        if updateDir == "replace":
            return True, False

        dz = new_data["z"]
        if updateDir in ("appendRow", "prependRow"):
            checkdir = "y"
            if len(plot["z"][0]) != len(dz[0]):
                logging.error(
                    "ERROR: There is a mismatch between the number of columns in existing plot ('%i') and new data ('%i')."
                    % (len(plot["z"][0]), len(dz[0]))
                )
                return False, None
        else:
            checkdir = "x"
            if len(plot["z"]) != len(dz):
                logging.error(
                    "ERROR: There is a mismatch between the number of rows in existing plot ('%i') and new data ('%i')."
                    % (len(plot["z"]), len(dz))
                )
                return False, None

        if plot[checkdir] is not None and new_data[checkdir] is not None:
            if _heatmap_labels_overlap(plot[checkdir], new_data[checkdir]):
                logging.error(
                    "ERROR: The new column names appear already in the plot. Please make sure to specify unique column names."
                )
                return False, None
            return True, True
        elif plot[checkdir] is not None:
            logging.error(
                "ERROR: The column names have been specified in plot, however the requested update does not specify column names."
            )
            return False, None
        elif new_data[checkdir] is not None:
            logging.error(
                "ERROR: The column names have been specified for update, however the plot to update does not specify column names."
            )
            return False, None
        return True, False

    @staticmethod
    def _apply_heatmap_update(plot, new_data, updateDir, updateNames, append):
        """Apply one already-validated heatmap trace update in place."""
        dz = new_data["z"]
        if updateDir != "replace":
            del new_data["z"]

            if updateDir == "appendRow":
                plot["z"] += dz
                if updateNames:
                    plot["y"] += new_data["y"]

            elif updateDir == "prependRow":
                plot["z"] = dz + plot["z"]
                if updateNames:
                    plot["y"] = new_data["y"] + plot["y"]

            elif updateDir == "appendColumn":
                for i, dzi in enumerate(dz):
                    plot["z"][i] += dzi
                if updateNames:
                    plot["x"] += new_data["x"]

            elif updateDir == "prependColumn":
                for i, dzi in enumerate(dz):
                    plot["z"][i] = dzi + plot["z"][i]
                if updateNames:
                    plot["x"] = new_data["x"] + plot["x"]

        # update opts
        # note: if we are appending, we do not want to modify the labels, as they have already been altered above
        if append:
            if "x" in new_data:
                del new_data["x"]
            if "y" in new_data:
                del new_data["y"]
        for k in new_data:
            if new_data[k] is not None or not append:
                plot[k] = new_data[k]

    @staticmethod
    def window_args_are_noops(p, args):
        """Whether ``update_window`` would leave the pane exactly as it is.

        It writes every non-``None`` ``opts`` entry onto the pane and every
        non-``None`` ``layout`` entry into the pane's layout, and ``legend``
        renames traces on top of that. A value already equal to what the pane
        holds writes the same bytes back, so it produces no patch operation --
        which is the case every append after the first one hits, because the
        client resends the same ``opts`` each time. ``legend`` has to clear
        both halves of what it does, so it is asked about separately.
        """
        content = p.get("content")
        if isinstance(content, dict) and isinstance(content.get("layout"), dict):
            current = content["layout"]
            for key, val in (args.get("layout") or {}).items():
                if val is None:
                    continue
                if key == "scene":
                    if not scene_update_is_noop(content, val, args.get("opts")):
                        return False
                elif current.get(key) != val:
                    return False
        for key, val in (args.get("opts") or {}).items():
            if val is None:
                continue
            if key == "legend" and not is_legend(val):
                continue
            if key == "caption":
                if not isinstance(content, dict) or content.get("caption") != val:
                    return False
                continue
            if p.get(key) != val:
                return False
            if key == "legend" and not UpdateHandler.legend_renames_nothing(p, args):
                return False
        return True

    @staticmethod
    def legend_renames_nothing(p, args):
        """Whether ``update_window``'s ``legend`` pass leaves every name as it is.

        A legend equal to the one already on the pane still has to be walked
        against the traces: the two are written at different times -- the opts
        loop stores ``legend`` on the pane, the pass below copies its entries
        onto ``name`` -- so a pane can carry the legend while a trace added
        since does not carry its name. Only when the pass would write back the
        names already there is the append still a pure append.

        Mirrors ``update_window`` exactly, including the named form's "rename
        the traces called ``name``", so the answer cannot drift from what the
        rename actually does.
        """
        content = p.get("content")
        if p.get("type") != "plot" or not isinstance(content, dict):
            return True
        pdata = content.get("data")
        if not isinstance(pdata, list):
            return True
        legend = args["opts"]["legend"]
        if not is_legend(legend):
            return True
        name = args.get("name")
        if name is not None:
            if not legend:
                return True
            return all(
                d.get("name") == legend[0] for d in pdata if d.get("name") == name
            )
        return all(
            d.get("name") == legend[i] for i, d in enumerate(pdata) if i < len(legend)
        )

    @staticmethod
    def appendable(p, args):
        """Whether ``args`` appends to ``p`` in a way whose patch is predictable.

        True only for a pure append: new points pushed onto the end of traces
        that already exist, with nothing else about the pane changing. Every
        check is O(traces), never O(points), so asking costs nothing against
        the deepcopy and the diff it saves.

        An update that also changes an opt, a layout entry or a trace name
        takes the general path below. The first append after a plot is created
        is one of those -- the client's ``opts`` carry keys the fresh pane does
        not have yet -- and every append after it is not, which is the case
        that matters for a plot being appended to in a loop.
        """
        if not args.get("append") or args.get("delete"):
            return False
        new_data = args.get("data")
        if not isinstance(new_data, list) or not new_data:
            return False
        content = p.get("content")
        if p.get("type") != "plot" or not isinstance(content, dict):
            return False
        pdata = content.get("data")
        if not isinstance(pdata, list) or not pdata:
            return False
        if not UpdateHandler.window_args_are_noops(p, args):
            return False
        name = args.get("name")
        if name is not None and len(new_data) != 1:
            # ``update`` answers this with a 400; leave the rejecting to it.
            return False
        idxs = UpdateHandler.resolve_trace_idxs(pdata, name)
        if not idxs:
            # Nothing matched, so ``update`` injects a new trace rather than
            # appending to an existing one.
            return False
        # ``update`` walks ``zip(idxs, new_data)``, so only these traces are
        # actually touched.
        for i, new_trace in zip(idxs, new_data):
            target = pdata[i]
            if not isinstance(target, dict) or not isinstance(new_trace, dict):
                return False
            if target.get("type") not in UpdateHandler.APPENDABLE_TRACE_TYPES:
                return False
            if not UpdateHandler.coordinates_are_appendable(target, new_trace):
                return False
            if not UpdateHandler.point_props_are_appendable(target, new_trace, args):
                return False
            if UpdateHandler.changed_line_style(target, new_trace):
                # A restyle is a change of its own, so let the diff describe it.
                return False
            for key in ("error_x", "error_y", "error_z"):
                incoming = new_trace.get(key)
                if not isinstance(incoming, dict):
                    continue
                existing = target.get(key)
                for prop in ("array", "arrayminus"):
                    if isinstance(incoming.get(prop), list) and (
                        not isinstance(existing, dict)
                        or not isinstance(existing.get(prop), list)
                    ):
                        # Creating error containers/arrays needs parent add ops
                        # from the general path, as with new marker properties.
                        return False
        return True

    @staticmethod
    def bump_version(p):
        """Advance the pane's broadcast sequence number and return the new value.

        The frontend applies an incremental patch only when the message carries
        exactly ``pane.version + 1`` (``updateWindow`` in ``js/main.js``); any
        other value makes it discard the patch and re-request the whole
        environment. Every path that broadcasts a ``window_update`` therefore has
        to move this counter.

        It lives here rather than in ``update_window()`` because
        ``UpdateHandler.update()`` returns before that helper for text,
        image_history, plot_history and table panes, and the embeddings route
        never calls it at all. Those types stayed pinned at version 1 while the
        server kept broadcasting updates, so the client's check could never pass
        and every update cost a full environment reload.

        Reads through ``get`` rather than ``+= 1`` so that an environment
        persisted before panes carried a version still updates instead of raising
        ``KeyError`` out of a request.
        """
        p["version"] = p.get("version", 1) + 1
        return p["version"]

    @staticmethod
    def update_packet(
        p, args, max_text_lines, max_old_content, max_image_history, max_plot_history
    ):
        # A pure append's patch is known before the append happens: it adds the
        # new points at the end of the traces they belong to. Building it
        # directly skips both the deepcopy of the pane and the diff of the two
        # copies, which are the two costs in #1805 that grow with the data
        # already plotted. Everything else keeps the general path below.
        check_max_points(args.get("opts") or {})
        if UpdateHandler.appendable(p, args):
            ops = []
            p = UpdateHandler.update(
                p,
                args,
                max_text_lines,
                max_old_content,
                max_image_history,
                max_plot_history,
                record_ops=ops,
            )
            # An append whose axis lists are empty, or hold nothing but missing
            # values, appends no points: ``update`` skips the trace and records
            # no op. Nothing about the pane changed, so there is no revision to
            # announce -- bumping the version and rerolling ``contentID`` for
            # one makes the frontend redraw a pane it already has, and marks the
            # environment dirty for a write that would save nothing. The diffed
            # path below says nothing at all for an update it applied nothing
            # of; this one has to agree, or ``vis.line(X=[], Y=[],
            # update="append")`` in a loop repaints on every empty batch.
            trim_plot_points(p, ops)
            if not ops:
                return p, []
            # ``update_window`` does not advance the version; ``update_packet``
            # does it once per accepted update, so the fast path has to as well
            # -- and the patch has to carry the new value, or the frontend
            # discards it and reloads the whole environment (``bump_version``).
            # ``bump_version`` creates the field on a pane persisted before
            # panes carried one, and JSON Patch ``replace`` requires the path to
            # already exist on the client's copy -- so that pane needs the
            # ``add`` the diffed path would have emitted, or its first append
            # arrives as a patch that cannot be applied.
            version_existed = "version" in p
            version = UpdateHandler.bump_version(p)
            p["contentID"] = get_rand_id()
            ops.append({"op": "replace", "path": "/contentID", "value": p["contentID"]})
            ops.append(
                {
                    "op": "replace" if version_existed else "add",
                    "path": "/version",
                    "value": version,
                }
            )
            return p, ops

        # Shallow copy the packet to dynamically capture changes to top-level keys.
        old_p = p.copy()

        # Deep-copy only the nested structures known to be mutated in-place,
        # and as JSON rather than as arbitrary objects: a pane's content is
        # what the client posted, so there is nothing in it for
        # ``copy.deepcopy``'s generality to protect.
        if "content" in p:
            old_p["content"] = copy_json_data(p["content"])
        if "old_content" in p:
            old_p["old_content"] = copy_json_data(p["old_content"])

        try:
            p = UpdateHandler.update(
                p,
                args,
                max_text_lines,
                max_old_content,
                max_image_history,
                max_plot_history,
            )
        except Exception:
            # Undo a half-applied update, since browsers are never told about it.
            p.clear()
            p.update(old_p)
            raise
        # ``update()`` hands the pane straight back when it turns an update
        # down: a ``/update`` aimed at a table, an image slider move on a pane
        # holding no frames, a heatmap append whose shape does not line up with
        # the plot it is aimed at. ``old_p`` deep-copied everything ``update()``
        # mutates in place, so an unchanged pane here means nothing was applied.
        # A rejected update has no revision to announce: bumping for one spends
        # a version on a patch that carries no change and rerolls ``contentID``
        # to make the frontend redraw the pane it already has. Leave both alone
        # and hand back an empty patch, which ``wrap_func`` declines to send.
        trim_plot_points(p)
        if p == old_p:
            return p, []

        # Bumped before the patch is computed so the diff carries the new
        # version to the client, keeping its copy in step for the next update.
        UpdateHandler.bump_version(p)
        p["contentID"] = get_rand_id()

        patch = jsonpatch.make_patch(old_p, p)
        return p, patch.patch

    @staticmethod
    def update_embeddings_packet(p, args, max_old_content):
        data = args.get("data")
        if not isinstance(data, dict):
            raise tornado.web.HTTPError(
                400, reason="embeddings update data must be an object"
            )
        if "update_type" not in data:
            raise tornado.web.HTTPError(
                400, reason="embeddings update data must include update_type"
            )
        update_type = data["update_type"]
        if update_type == "EntitySelected":
            if "selected" not in data:
                raise tornado.web.HTTPError(
                    400, reason="EntitySelected update must include selected"
                )
            content_id = get_rand_id()
            selected = data["selected"]
            p["content"]["selected"] = selected
            p["contentID"] = content_id
            version = UpdateHandler.bump_version(p)
            # `selected` may not exist yet on the first selection, so use "add"
            # (which also overwrites when the key is already present).
            return [
                {"op": "add", "path": "/content/selected", "value": selected},
                {"op": "replace", "path": "/contentID", "value": content_id},
                {"op": "replace", "path": "/version", "value": version},
            ]
        if update_type == "RegionSelected":
            if "points" not in data:
                raise tornado.web.HTTPError(
                    400, reason="RegionSelected update must include points"
                )
            content_id = get_rand_id()
            old_data = p["content"]["data"]
            new_data = data["points"]
            p["old_content"].append(old_data)
            # Cap retained history to prevent unbounded in-memory growth (#1320).
            if len(p["old_content"]) > max_old_content:
                p["old_content"] = p["old_content"][-max_old_content:]
            p["content"]["data"] = new_data
            p["content"]["has_previous"] = True
            p["content"]["selected"] = None
            p["contentID"] = content_id
            version = UpdateHandler.bump_version(p)
            return [
                {"op": "replace", "path": "/content/data", "value": new_data},
                {"op": "add", "path": "/content/has_previous", "value": True},
                {"op": "add", "path": "/content/selected", "value": None},
                {"op": "replace", "path": "/contentID", "value": content_id},
                {"op": "replace", "path": "/version", "value": version},
            ]
        # An unrecognised update_type changed nothing, so there is no version to
        # announce and no patch to send.
        return []

    @staticmethod
    def update(
        p,
        args,
        max_text_lines,
        max_old_content,
        max_image_history,
        max_plot_history,
        *,
        record_ops=None,
    ):
        """Apply ``args`` to pane ``p`` in place.

        ``record_ops``, when given a list, collects the JSON Patch operations
        describing an append as it is performed -- see ``appendable``, which is
        what decides whether the caller may ask for them.
        """
        if not args.get("data") and not args.get("delete") and args.get("name") is None:
            # opts/layout-only update (e.g. update_window_opts): works for
            # any pane type. A delete/named update also carries no data but
            # is a content change, so it must reach the branches below.
            return update_window(p, args)
        # A delete/named update with no data, or an empty data list -- the
        # opts-only case already returned above. These types have no
        # delete/name semantics and would otherwise crash indexing
        # args["data"], or (embeddings) silently empty every point instead
        # of being rejected.
        if not args.get("data") and p["type"] in (
            "text",
            "image_history",
            "plot_history",
            "embeddings",
        ):
            raise tornado.web.HTTPError(
                400,
                reason="{} panes do not support delete/name updates".format(p["type"]),
            )
        # Update text in window, separated by a line break
        if p["type"] == "text":
            p["content"] += "<br>" + args["data"][0]["content"]
            lines = p["content"].rsplit("<br>", max_text_lines)
            if len(lines) > max_text_lines:
                p["content"] = "<br>".join(lines[-max_text_lines:])
            return p
        if p["type"] == "image_history":
            utype = args["data"][0]["type"]
            if utype == "image_history":
                p["content"].append(args["data"][0]["content"])
                if len(p["content"]) > max_image_history:
                    p["content"] = p["content"][-max_image_history:]
                p["selected"] = len(p["content"]) - 1
            elif utype == "image_update_selected":
                if not p["content"]:
                    return p
                selected = _coerce_image_slider_index(args["data"][0]["selected"])
                selected = min(max(0, selected), len(p["content"]) - 1)
                p["selected"] = selected
            return p
        if p["type"] == "plot_history":
            utype = args["data"][0]["type"]
            if utype == "plot_history":
                p["content"].append(args["data"][0]["content"])
                # A plot frame is a whole figure, so an unbounded history grows
                # the env until the process runs out of memory. Keep the newest
                # ``max_plot_history`` frames, as image history already does.
                if len(p["content"]) > max_plot_history:
                    p["content"] = p["content"][-max_plot_history:]
                p["selected"] = len(p["content"]) - 1
            elif utype == "plot_update_selected":
                selected = args["data"][0]["selected"]
                selected_not_neg = max(0, selected)
                selected_exists = min(len(p["content"]) - 1, selected_not_neg)
                p["selected"] = selected_exists
            return p
        if p["type"] == "table":
            logging.warning(
                "update(): ignoring /update call on win %r, which is a "
                "'table' pane; use vis.table() to replace its content "
                "instead",
                p.get("id"),
            )
            return p

        pdata = p["content"]["data"]

        new_data = args.get("data")
        name = args.get("name")
        delete = args.get("delete")
        idxs = UpdateHandler.resolve_trace_idxs(pdata, name)
        heatmap_update = False
        old_background = new_background = None
        if not delete and new_data:
            new_background = UpdateHandler._heatmap_background_index(new_data)
            heatmap_update = bool(idxs) and all(
                pdata[i].get("type") == "heatmap" for i in idxs
            )
            if new_background is not None and idxs and not heatmap_update:
                raise tornado.web.HTTPError(
                    400, reason="a nancolor update must select only heatmap layers"
                )
            if heatmap_update:
                if any(t.get("type") != "heatmap" for t in new_data):
                    raise tornado.web.HTTPError(
                        400, reason="cannot update a heatmap with non-heatmap data"
                    )
                old_background = UpdateHandler._heatmap_background_index(
                    [pdata[i] for i in idxs]
                )
                if (len(idxs) != 1 and old_background is None) or (
                    len(new_data) != 1 and new_background is None
                ):
                    raise tornado.web.HTTPError(
                        400,
                        reason="heatmap update requires a data trace and optional background",
                    )
            elif any(pdata[i].get("type") == "heatmap" for i in idxs) and (
                any(t.get("type") == "heatmap" for t in new_data)
                or any(
                    pdata[i].get("type") == "heatmap" for i, _ in zip(idxs, new_data)
                )
            ):
                # A positional update must not fall through to the scatter
                # path and modify the axes of an unrelated heatmap.
                raise tornado.web.HTTPError(
                    400, reason="a heatmap update must select only its own layers"
                )

        if (
            name is not None
            and not delete
            and (not new_data or len(new_data) != 1)
            and new_background is None
        ):
            raise tornado.web.HTTPError(
                400, reason="a named trace update takes exactly one data entry"
            )

        # Resolve and validate against the original names before update_window
        # can rename traces through the legend. Heatmaps validate both layers
        # before applying any window options.
        if not heatmap_update:
            p = update_window(p, args)
        append = args.get("append")

        # Delete a trace
        if delete:
            idxs_set = set(idxs)
            p["content"]["data"] = [e for i, e in enumerate(pdata) if i not in idxs_set]
            return p

        # Restore both layers after a delete, or add them under a new name.
        if not idxs and new_data[0]["type"] == "heatmap":
            for entry in new_data:
                trace = dict(with_default_colorscale(entry))
                if name is not None:
                    trace["name"] = name
                pdata.append(trace)
            return p

        # Match the data and optional nancolor background by role.
        if heatmap_update:
            data_plot_idx = (
                idxs[0] if old_background is None else idxs[1 - old_background]
            )
            background_plot_idx = (
                None if old_background is None else idxs[old_background]
            )
            data_new = new_data[0 if new_background is None else 1 - new_background]
            background_new = (
                None if new_background is None else new_data[new_background]
            )
            updateDir = args["updateDir"]

            # Keep the existing background for directional updates, but remove
            # it when a replacement no longer requests nancolor.
            remove_background = (
                background_plot_idx is not None
                and background_new is None
                and updateDir == "replace"
            )
            background_to_add = None
            if background_plot_idx is not None and background_new is None:
                if not remove_background:
                    # Copy labels so the two layers never share mutable axes.
                    background_new = {
                        "z": [[0] * len(row) for row in data_new["z"]],
                        "x": (
                            list(data_new["x"])
                            if data_new.get("x") is not None
                            else None
                        ),
                        "y": (
                            list(data_new["y"])
                            if data_new.get("y") is not None
                            else None
                        ),
                    }
            elif background_plot_idx is None and background_new is not None:
                # Initialize a new background from the current data shape.
                existing = pdata[data_plot_idx]
                background_to_add = {
                    "type": "heatmap",
                    "showscale": False,
                    "colorscale": background_new.get("colorscale"),
                    "z": [[0] * len(row) for row in existing["z"]],
                    "x": (
                        list(existing["x"]) if existing.get("x") is not None else None
                    ),
                    "y": (
                        list(existing["y"]) if existing.get("y") is not None else None
                    ),
                }

            data_plot = pdata[data_plot_idx]
            pairs = [(data_plot, data_new)]
            if background_plot_idx is not None and background_new is not None:
                pairs.append((pdata[background_plot_idx], background_new))
            elif background_to_add is not None:
                pairs.append((background_to_add, background_new))

            # Validate both layers before changing either one.
            validations = []
            for plot, new_trace in pairs:
                ok, updateNames = UpdateHandler._validate_heatmap_update(
                    plot, new_trace, updateDir
                )
                if not ok:
                    return p
                validations.append(updateNames)

            p = update_window(p, args)
            for (plot, new_trace), updateNames in zip(pairs, validations):
                UpdateHandler._apply_heatmap_update(
                    plot, new_trace, updateDir, updateNames, append
                )
                # The explicit request name takes precedence over payload names.
                if name is not None:
                    plot["name"] = name

            # An unnamed update can add a background to an already named
            # heatmap. Keep both layers in the same logical trace group.
            if len(pairs) == 2:
                background = pairs[1][0]
                if "name" in data_plot:
                    background["name"] = data_plot["name"]
                else:
                    background.pop("name", None)

            if remove_background:
                del pdata[background_plot_idx]
            elif background_to_add is not None:
                pdata.insert(data_plot_idx, background_to_add)
            return p

        # Inject a new trace. This used to clone ``pdata[0]`` before overwriting
        # every key of the clone, which raised IndexError once a plot had all of
        # its traces deleted. The clone was dead work anyway, so build the trace
        # from the update alone.
        if len(idxs) == 0:
            trace = dict(new_data[0])
            trace["name"] = name
            pdata.append(trace)
            return p

        # Update traces. An unnamed update may carry fewer entries than the plot
        # has traces, so walk only as far as the data reaches instead of
        # indexing past the end of it.
        colors = (
            list(
                UpdateHandler.trace_color_defaults(
                    pdata, p["content"].get("layout") or {}
                )
            )
            if append
            else None
        )
        for idx, new_trace in zip(idxs, new_data):
            # Archived gaps occupy a position in both the file and the live tail.
            if not p.get("archive_history") and all(
                _is_missing_value(i) for i in new_trace["x"]
            ):
                continue
            UpdateHandler.update_point_props(
                pdata[idx],
                idx,
                new_trace,
                args,
                colors[idx] if append else None,
                record_ops,
            )
            line_style = UpdateHandler.changed_line_style(pdata[idx], new_trace)
            if line_style:
                line = pdata[idx].get("line")
                if not isinstance(line, dict):
                    line = pdata[idx]["line"] = {}
                line.update(line_style)
            previous_points = len(pdata[idx]["x"]) if append else 0
            # handle data for plotting
            axes = ["x", "y"]
            if pdata[idx]["type"] == "scatter3d":
                axes.append("z")
            for axis in axes:
                if not append:
                    pdata[idx][axis] = new_trace[axis]
                    continue
                series = pdata[idx][axis]
                if record_ops is not None:
                    path = "/content/data/%d/%s" % (idx, axis)
                    for at, value in enumerate(new_trace[axis], len(series)):
                        record_ops.append(
                            {
                                "op": "add",
                                "path": "%s/%d" % (path, at),
                                "value": value,
                            }
                        )
                # ``series = series + new_trace[axis]`` reallocated the whole
                # series and copied every existing point on every append, an
                # O(n^2) of its own on top of the diff #1805 measured. ``+=``
                # extends a list in place, and still rebinds anything else
                # exactly as the concatenation did.
                series += new_trace[axis]

            if append:
                for key in ("error_x", "error_y", "error_z"):
                    incoming = new_trace.get(key)
                    if not isinstance(incoming, dict):
                        continue
                    for prop in ("array", "arrayminus"):
                        values = incoming.get(prop)
                        if not isinstance(values, list):
                            continue
                        errors = pdata[idx].get(key)
                        if not isinstance(errors, dict):
                            errors = pdata[idx][key] = {
                                k: v
                                for k, v in incoming.items()
                                if k not in ("array", "arrayminus")
                            }
                        if not isinstance(errors.get(prop), list):
                            errors[prop] = []
                        series = errors[prop]
                        # Missing earlier errors must not shift this batch's
                        # values onto points from before the append. Ignore
                        # excess values so they cannot shift a later batch.
                        additions = [None] * max(
                            0, previous_points - len(series)
                        ) + values[: len(new_trace["x"])]
                        if record_ops is not None:
                            path = f"/content/data/{idx}/{key}/{prop}"
                            record_ops.extend(
                                {"op": "add", "path": f"{path}/{at}", "value": value}
                                for at, value in enumerate(additions, len(series))
                            )
                        series.extend(additions)

        return p

    @staticmethod
    def window_update_message(args, eid, p, diff_packet):
        """Encode the patch broadcast for ``p``, ready to put on the wire.

        Split out from ``broadcast_window_update`` so a caller that has to know
        how large the patch is can measure the string it is about to send
        instead of serialising the pane a second time to estimate it.
        """
        broadcast_packet = {
            "command": "window_update",
            "win": args["win"],
            "eid": eid,
            "content": diff_packet,
            "version": p.get("version", 1),
        }
        return json.dumps(broadcast_packet, cls=NanSafeEncoder)

    @staticmethod
    def broadcast_window_update(handler, args, eid, p, diff_packet):
        broadcast(
            handler,
            UpdateHandler.window_update_message(args, eid, p, diff_packet),
            eid,
        )

    @staticmethod
    def pane_min_bytes(p):
        """A lower bound on the encoded size of ``p``, without encoding it.

        In a ``json.dumps`` array every element costs at least one character
        and every element after the first also carries a separator. That
        separator is ``", "`` -- two characters, the default whenever no
        ``separators`` argument is passed, which is how both broadcast encodes
        call it -- so a trace array of ``k`` values cannot encode to fewer than
        ``3k - 2`` characters. That bounds the pane from below in O(traces)
        where encoding it is O(points). Every element type clears the one-char
        floor (``null`` is four, ``""`` and ``[]`` are two), and the pane's
        keys, layout and envelope are ignored, so the bound only ever
        understates -- which costs an exact comparison that could have been
        skipped, never a wrong answer.

        The one-character elements an array of small integers is made of --
        ``[0, 1, 2]`` encodes to ``3k - 2`` characters between the brackets --
        are where the bound is exactly tight rather than loose. Compact
        separators would make it an overestimate instead, and an overestimate
        here is a real bug: it would skip the encode of a pane that was in fact
        smaller than the patch. ``test_pane_min_bytes_is_tight_for_one_char_values``
        pins that, so the assumption fails loudly rather than silently.

        A pane with no trace arrays to count -- text, HTML, an image, anything
        whose ``content`` is not a dict of traces -- bounds to zero, which is
        the same understatement and simply leaves the comparison exact.
        """
        content = p.get("content")
        traces = content.get("data") if isinstance(content, dict) else None
        if not isinstance(traces, (list, tuple)):
            return 0
        total = 0
        for trace in traces:
            if not isinstance(trace, dict):
                continue
            for value in trace.values():
                if isinstance(value, (list, tuple)) and value:
                    total += 3 * len(value) - 2
        return total

    @staticmethod
    def existing_window_args(args):
        create_only = args.get("opts_create")
        if create_only and isinstance(args.get("opts"), dict):
            # Defaults for creating the window; it exists, so they must not
            # rename it. A client also sends them in opts for older servers.
            opts = {k: v for k, v in args["opts"].items() if k not in create_only}
            args = dict(args, opts=opts)
        return args

    @staticmethod
    def validate_request(args):
        if not isinstance(args, Mapping):
            raise tornado.web.HTTPError(400, reason="request body must be an object")
        if "win" not in args:
            raise tornado.web.HTTPError(400, reason="missing required field: win")
        if "data" not in args and args.get("append"):
            raise tornado.web.HTTPError(400, reason="missing required field: data")
        if "data" not in args and "layout" not in args and "opts" not in args:
            raise tornado.web.HTTPError(
                400, reason="request must include one of: data, layout, or opts"
            )
        if "data" in args and args["data"] is not None:
            is_valid_list = isinstance(args["data"], Sequence) and not isinstance(
                args["data"], (str, bytes)
            )
            if not (is_valid_list or isinstance(args["data"], Mapping)):
                raise tornado.web.HTTPError(
                    400, reason="'data' must be a list of traces or an object"
                )
        if (
            "layout" in args
            and args["layout"] is not None
            and not isinstance(args["layout"], Mapping)
        ):
            raise tornado.web.HTTPError(400, reason="'layout' must be an object")
        if (
            "opts" in args
            and args["opts"] is not None
            and not isinstance(args["opts"], Mapping)
        ):
            raise tornado.web.HTTPError(400, reason="'opts' must be an object")
        if not isinstance(args.get("layout_create", {}), dict):
            raise tornado.web.HTTPError(400, reason="layout_create must be an object")
        if not isinstance(args.get("opts_create", {}), dict):
            raise tornado.web.HTTPError(400, reason="opts_create must be an object")
        _validate_win(args["win"], allow_empty=True)

    @staticmethod
    def wrap_func(handler, args):
        UpdateHandler.validate_request(args)
        win = args["win"]
        eid = extract_eid(args)
        env_exists = eid in handler.state
        env_jsons = handler.state[eid]["jsons"] if env_exists else {}
        win_key = _resolve_win_key(env_jsons, win, allow_empty=True)
        migrate_from = None
        target_win = None
        if win_key not in env_jsons and args.get("append"):
            legacy_key = _existing_legacy_numeric_key(env_jsons, win_key)
            if legacy_key is not None:
                canonical_key = _canonical_win_key(win)
                if canonical_key != legacy_key and canonical_key not in env_jsons:
                    migrate_from = legacy_key
                    target_win = canonical_key
                win_key = legacy_key
        if win_key in env_jsons:
            args = dict(args, win=win_key)
        else:
            # Append to a window that doesn't exist attempts to create
            # that window
            if args.get("append"):
                _validated_create_traces(args)
                if not env_exists:
                    handler.state[eid] = {"jsons": {}, "reload": {}}
                args = dict(args, win=_canonical_win_key(win))
                created = create_args_for_append(args)
                name = args.get("name")
                traces = created.get("data")
                if (
                    name is not None
                    and traces
                    and all(t.get("type") == "heatmap" for t in traces)
                    and (
                        len(traces) == 1
                        or UpdateHandler._heatmap_background_index(traces) is not None
                    )
                ):
                    # Repeated named updates must find both created layers.
                    created["data"] = [dict(trace, name=name) for trace in traces]
                p = window(created)
                register_window(handler, p, eid)
            else:
                if not env_exists:
                    handler.state[eid] = {"jsons": {}, "reload": {}}
                handler.write("win does not exist")
            return

        p = handler.state[eid]["jsons"][win_key]
        args = UpdateHandler.existing_window_args(args)
        data = args.get("data")
        is_image_slider_update = isinstance(data, list) and any(
            isinstance(entry, dict) and entry.get("type") == "image_update_selected"
            for entry in data
        )

        if is_image_slider_update and p["type"] != "image_history":
            handler.set_status(400)
            handler.write("win is not image_history; was {}".format(p["type"]))
            return

        is_content_update = (
            args.get("data") or args.get("delete") or args.get("name") is not None
        )
        content_data = (
            p["content"].get("data") if isinstance(p["content"], dict) else None
        )
        if is_content_update and not (
            p["type"] == "text"
            or p["type"] == "image_history"
            or p["type"] == "plot_history"
            or p["type"] == "embeddings"
            or p["type"] == "table"
            or (
                isinstance(content_data, list)
                and (
                    len(content_data) == 0
                    or content_data[0]["type"]
                    in ["scatter", "scatter3d", "scattergl", "custom", "heatmap"]
                )
            )
        ):
            handler.set_status(400)
            handler.write(
                "win is not scatter, heatmap, custom, image_history, plot_history, embeddings, or text; "
                "was {}".format(
                    content_data[0]["type"]
                    if isinstance(content_data, list) and len(content_data) > 0
                    else "empty"
                )
            )
            return

        if p["type"] == "embeddings" and args.get("data") not in (None, []):
            diff_packet = UpdateHandler.update_embeddings_packet(
                p, args, handler.max_old_content
            )
            # An empty patch means the update_type was not recognised and the
            # pane is unchanged. Broadcasting it anyway would send a version the
            # client cannot reconcile, costing it a full environment reload for a
            # no-op.
            if diff_packet:
                if (
                    migrate_from is not None
                    and target_win not in env_jsons
                    and migrate_from in env_jsons
                ):
                    env_jsons.pop(migrate_from, None)
                    p["id"] = target_win
                    if "i" not in p:
                        p["i"] = (
                            max(
                                (w.get("i", -1) for w in env_jsons.values()),
                                default=-1,
                            )
                            + 1
                        )
                    env_jsons[target_win] = p
                    args = dict(args, win=target_win)
                UpdateHandler.broadcast_window_update(
                    handler, args, eid, p, diff_packet
                )
                handler.mark_dirty(eid)
            handler.write_text(_canonical_win_key(p["id"]))
            return

        try:
            p, diff_packet = UpdateHandler.update_packet(
                p,
                args,
                handler.max_text_lines,
                handler.max_old_content,
                handler.max_image_history,
                handler.max_plot_history,
            )
        except (TypeError, ValueError) as exc:
            if is_image_slider_update:
                handler.set_status(400)
                handler.write(str(exc))
                return
            raise
        if (
            diff_packet
            and migrate_from is not None
            and target_win not in env_jsons
            and migrate_from in env_jsons
        ):
            env_jsons.pop(migrate_from, None)
            p["id"] = target_win
            if "i" not in p:
                p["i"] = (
                    max((w.get("i", -1) for w in env_jsons.values()), default=-1) + 1
                )
            env_jsons[target_win] = p
            args = dict(args, win=target_win)
        UpdateHandler.publish_update(handler, args, eid, p, diff_packet)

    @staticmethod
    def publish_update(handler, args, eid, p, diff_packet):
        # An empty patch means ``update_packet`` refused the update and left the
        # pane on the version the browser already holds. A ``window_update``
        # repeating that version fails the frontend's "exactly one ahead" check
        # and sends it back for the whole environment, so say nothing at all --
        # there is no change to save either. The pane id below is still the
        # ack, as it is for an update that did land.
        if diff_packet:
            # Send the smaller of the patch and the updated pane. The pane is
            # only encoded when it could actually win: pane_min_bytes bounds its
            # encoded size from below, so a patch already shorter than that
            # bound cannot be beaten and the encode -- the one whose cost grows
            # with the data already plotted -- is skipped. Every other update
            # compares for real.
            msg = UpdateHandler.window_update_message(args, eid, p, diff_packet)
            if UpdateHandler.pane_min_bytes(p) < len(msg):
                broadcast_msg = dict(p)
                broadcast_msg["eid"] = eid
                pane_msg = json.dumps(broadcast_msg, cls=NanSafeEncoder)
                if len(pane_msg) <= len(msg):
                    msg = pane_msg
            broadcast(handler, msg, eid)
            handler.mark_dirty(eid)
        handler.write_text(_canonical_win_key(p["id"]))

    @check_auth
    @check_readonly
    async def post(self):
        if self.login_enabled and not self.current_user:
            self.set_status(400)
            return
        args = _decode_json_body(self.request.body)
        _check_id_float_precision(self.request.body, args)
        eid = extract_eid(args)
        await ensure_env_loaded(self, eid)
        await self.dispatch(self, args, eid)

    @staticmethod
    async def dispatch(handler, args, eid):
        UpdateHandler.validate_request(args)
        env_jsons = handler.state.get(eid, {}).get("jsons", {})
        win_key = _resolve_win_key(env_jsons, args["win"], allow_empty=True)
        target_key = None
        if win_key not in env_jsons and args.get("append"):
            legacy_key = _existing_legacy_numeric_key(env_jsons, win_key)
            if legacy_key is not None:
                target_key = legacy_key
                win_key = _canonical_win_key(args["win"])
        if target_key is not None or win_key in env_jsons:
            resolved_args = dict(args, win=win_key)
        elif args.get("append"):
            resolved_args = dict(args, win=_canonical_win_key(args["win"]))
        else:
            resolved_args = args
        if not await scalar_history.write_if_archived(
            handler,
            resolved_args,
            eid,
            update_handler=UpdateHandler,
            target_key=target_key,
        ):
            UpdateHandler.wrap_func(handler, args)


class CloseHandler(BaseHandler):
    @staticmethod
    async def wrap_func(handler, args):
        """Close one pane, or every pane in an env, recording the undo off the loop.

        The panes leave ``state`` here, on the loop, before anything is
        awaited, so a close is still all-or-nothing as far as any other request
        can tell -- and a pane that was already gone is still announced, as it
        always was. Their undo entries then go to the storage worker as one
        write rather than one per pane: closing an env with many panes used to
        read and rewrite its undo file once per pane, inline.

        If that write fails the panes go back where they came from: the only
        copy of a closed pane between the pop and the write is the one this
        call is holding, so a close that cannot be recorded has to be a close
        that did not happen rather than one nothing can undo. A close that did
        not happen also leaves no undo entry, so whatever the write may still
        manage to record for the panes that came back is taken out again.

        What is announced is decided after that write, against the env as it
        stands then: the loop kept serving while the undo stack was written, so
        a pane id this close popped may have been written again in the
        meantime. Announcing its close would take that new pane off every
        client while the server still holds it.
        """
        if not isinstance(args, Mapping):
            raise tornado.web.HTTPError(400, reason="request body must be an object")
        eid = extract_eid(args)
        win = args.get("win")
        if win is not None:
            _validate_win(win, allow_empty=True)
        if win is None:
            env = await scalar_history.settled_env(handler, eid, None)
        else:
            settled_keys = set()
            while True:
                pre_env = await ensure_env_loaded(handler, eid)
                if pre_env is None:
                    return
                lock_win = _resolve_win_key(pre_env["jsons"], win, allow_empty=True)
                if lock_win not in pre_env["jsons"]:
                    lock_win = _canonical_win_key(win)
                env = await scalar_history.settled_env(handler, eid, lock_win)
                if env is None:
                    return
                win_key = _resolve_win_key(env["jsons"], win, allow_empty=True)
                if win_key == lock_win or win_key not in env["jsons"]:
                    break
                if win_key in settled_keys or lock_win in settled_keys:
                    env = await scalar_history.settled_env(handler, eid, None)
                    break
                settled_keys.add(lock_win)
        if env is None:
            return
        if win is None:
            keys = list(env["jsons"].keys())
        else:
            win_key = _resolve_win_key(env["jsons"], win, allow_empty=True)
            keys = [win_key] if win_key in env["jsons"] else [win]
        closed = []
        for key in keys:
            p_data = env["jsons"].pop(key, None)
            closed.append((key, p_data))
            if p_data is not None:
                handler.mark_dirty(eid)

        panes = [(key, p_data) for key, p_data in closed if p_data is not None]
        if panes:
            try:
                with hold_envs(handler, [eid]):
                    undo_count = await push_deleted_many_off_loop(handler, eid, panes)
            except BaseException:
                # ``BaseException`` because a cancelled request loses the panes
                # exactly as a failed write does: the await is where the close
                # is interrupted either way, and the handler is the only thing
                # holding them. Nothing is swallowed -- every one is re-raised.
                #
                # The panes are already out of ``state``: the only copy of
                # them left is the one in this frame. Dropping it loses them
                # for good -- the close is not announced, so clients keep
                # showing panes the server no longer has, and the next autosave
                # writes the env without them. They go back instead, and the
                # env is marked so that save records the env as it still is.
                #
                # Only ids that are still missing are restored. A pane written
                # back under one of them while this write was out is newer than
                # what the close popped, and overwriting it here would undo a
                # live window. If the env itself is gone, there is nothing to
                # restore it into.
                restored = []
                if handler.state.get(eid) is env:
                    for key, p_data in panes:
                        if env["jsons"].setdefault(key, p_data) is p_data:
                            restored.append((key, p_data))
                    handler.mark_dirty(eid)
                if restored:
                    # Cancelling the future above does not stop the worker: the
                    # push can still be queued, or running, and land after this
                    # -- leaving the pane back in the env and recorded as
                    # closed both, for an undo to restore over whatever holds
                    # its id by then. The entries go back out behind the write
                    # that may yet make them, which the single worker orders
                    # for us. Only for the panes that actually came back: an id
                    # taken by a newer window keeps the close that took it,
                    # because the undo stack is then the one place the pane it
                    # closed still exists.
                    forget_closed_panes(handler, eid, restored)
                raise
            if handler.state.get(eid) is not env:
                # A delete_env landed while the undo stack was being written:
                # the env these panes belonged to is gone, along with the file
                # just written, so there is nothing left to announce.
                return

        for key, p_data in closed:
            if p_data is not None:
                event = {
                    "event_type": "close",
                    "target": key,
                    "eid": eid,
                    # A script can close a whole env, and encoding every pane
                    # here would block the loop.
                    "pane_data": None,
                }
                send_to_sources(handler, event)
            if key in env["jsons"]:
                # A pane was written back under this id while the undo stack
                # was: the window there now is a new one, not the one this
                # close popped, and it is not this close's to announce.
                continue
            broadcast(handler, json.dumps({"command": "close", "data": key}), eid)
        if panes:
            broadcast_undo_state(handler, eid, handler.storage, undo_count)

    @check_auth
    @check_readonly
    async def post(self):
        # A blank body is not a close. Decoded as an empty object it would
        # name the default env and no window, which every close reads as
        # "every pane", and the request would take them all with it. The
        # refusal is made where the body is decoded, so nothing can differ
        # between the bodies the guard refuses and the ones the decoder reads.
        args = _decode_json_body(
            self.request.body, blank_body_reason="request body must be valid JSON"
        )
        _check_id_float_precision(self.request.body, args)
        await self.wrap_func(self, args)


class DeleteEnvHandler(BaseHandler):
    @staticmethod
    def wrap_func(handler, args):
        """Drop an env, answering with the future for its removal from disk.

        The env leaves memory and the subscribers hear about it here; the files
        it owns -- its undo stack as well as the env itself -- are handed to
        the storage worker, so callers that need the disk to be settled -- the
        request handler below, and tests -- await what comes back. ``None``
        means there was nothing to delete.
        """
        if not isinstance(args, Mapping):
            raise tornado.web.HTTPError(400, reason="request body must be an object")
        eid = args.get("eid")
        if eid is None:
            return None
        eid = extract_eid(args)
        if eid == "main":
            return None
        handler.state.pop(eid, None)
        removal = delete_env_off_loop(handler, eid)
        broadcast_envs(handler)
        return removal

    @check_auth
    @check_readonly
    async def post(self):
        """Handle POST request to delete an environment."""
        args = _decode_json_body(self.request.body)
        _check_id_float_precision(self.request.body, args, fields=("eid",))
        removal = self.wrap_func(self, args)
        if removal is not None:
            await removal


class EnvStateHandler(CompactReadHandler):
    @staticmethod
    def wrap_func(handler, args):
        """Handle request for environment state or list of environments."""
        if not isinstance(args, Mapping):
            raise tornado.web.HTTPError(400, reason="request body must be an object")
        eid = args.get("eid")
        if eid is not None:
            eid = extract_eid(args)
            if eid not in handler.state:
                handler.set_status(404)
                handler.write_json({"error": "env '{}' not found".format(eid)})
                return
            handler.write_json(handler.state[eid]["jsons"])
        else:
            all_eids = list(handler.state.keys())
            handler.write_json(all_eids)

    @check_auth
    async def post(self):
        """Handle POST request for environment state."""
        if self.arguments.get("view") == "summary":
            return await self.compact_environment()
        args = self.arguments
        _check_id_float_precision(self.request.body, args, fields=("eid",))
        eid = args.get("eid")
        if eid is not None:
            await ensure_env_loaded(self, extract_eid(args))
        self.wrap_func(self, args)


class ForkEnvHandler(BaseHandler):
    @staticmethod
    async def wrap_func(handler, args):
        if not isinstance(args, Mapping):
            raise tornado.web.HTTPError(400, reason="request body must be an object")
        prev_eid = args.get("prev_eid")
        eid = args.get("eid")
        if not isinstance(prev_eid, str) or not isinstance(eid, str):
            raise tornado.web.HTTPError(
                400, reason="both 'prev_eid' and 'eid' must be strings"
            )
        prev_eid = escape_eid(prev_eid)
        eid = escape_eid(eid)
        if not eid:
            raise tornado.web.HTTPError(400, reason="'eid' must not be empty")
        if not prev_eid:
            raise tornado.web.HTTPError(400, reason="'prev_eid' must not be empty")

        if prev_eid not in handler.state:
            # the eid stays out of the reason: it is echoed on the status line,
            # which is latin-1 only, and eids are free-form unicode.
            raise tornado.web.HTTPError(400, reason="env to be forked doesn't exist")

        # the source is read before it is copied: deep-copying a cold
        # LazyEnvData copied its source's id rather than its data, so the fork
        # had nothing of its own to write out and went on reading whatever the
        # env it was forked from held. The copy also carries the source env's
        # experiment metadata, whose env_id still names the env it was forked
        # from; retarget it so the fork does not answer to its parent's id.
        #
        # Wait for a pending metadata save, so a change that is rolled back
        # is not copied into the fork.
        async with metadata_write_lock(handler, prev_eid):
            source = await scalar_history.settled_env(handler, prev_eid)
            if source is None:
                # the source was deleted while it was being read
                raise tornado.web.HTTPError(
                    400, reason="env to be forked doesn't exist"
                )
            forked_env = retarget_experiment(snapshot_env(source), eid)
            if prev_eid != eid:
                scalar_history.detach(forked_env["jsons"])
        # Read only tags, and capture them before another write can replace
        # the live metadata while the fork's own snapshot is being saved.
        metadata = forked_env.get("experiment")
        raw_tags = metadata.get("tags") if isinstance(metadata, Mapping) else None
        tags = {}
        if isinstance(raw_tags, list):
            for tag in raw_tags:
                if isinstance(tag, Mapping) and isinstance(tag.get("key"), str):
                    value = tag.get("value", "")
                    # The dashboard interpolates tag values into text labels.
                    if value is None or isinstance(value, (str, int, float, bool)):
                        tags[tag["key"]] = value
        handler.state[eid] = forked_env
        await save_env_off_loop(handler, eid)
        broadcast_envs(handler)
        # A pending tag snapshot may still refer to the previous use of this ID.
        if handler.state.get(eid) is forked_env:
            broadcast_tags(handler, eid, tags)

        handler.write(eid)

    @check_auth
    @check_readonly
    async def post(self):
        try:
            args = tornado.escape.json_decode(
                tornado.escape.to_basestring(self.request.body)
            )
        except (ValueError, TypeError):
            raise tornado.web.HTTPError(
                400, reason="request body must be valid JSON"
            ) from None
        await self.wrap_func(self, args)


class EnvHandler(BaseHandler):
    @check_auth
    def get(self, eid):
        eid = escape_eid(eid)
        if eid not in self.state:
            raise tornado.web.HTTPError(404, reason=f"Environment '{eid}' not found")
        self.render(
            "index.html",
            wrap_socket=self.wrap_socket,
        )

    @check_auth
    async def post(self, args):
        msg_args = _decode_json_body(self.request.body)
        # Check both fields before acting on either: a sid loads an environment
        # and an eid creates one, so a bad eid must not slip in after a good sid.
        sid = msg_args.get("sid")
        if msg_args.keys() == {"sid"} and sid is None:
            # The dashboard can ask for its environment before its socket has
            # registered. It asks again once it has a sid, so do nothing here.
            return
        if "sid" in msg_args and not isinstance(sid, str):
            raise tornado.web.HTTPError(400, reason="sid must be a string")
        if "eid" in msg_args:
            new_eid = msg_args["eid"]
            if not isinstance(new_eid, str) or not new_eid.strip():
                raise tornado.web.HTTPError(
                    400, reason="eid must be a non-empty string"
                )
        if "sid" in msg_args:
            # A queue overflow can unregister this viewer while warm_env runs.
            # Keep the original socket, which ignores writes once closed.
            socket = self.subs.get(sid)
            if socket is not None:
                eid = escape_eid(args)
                try:
                    with hold_envs(self, [eid]):
                        undo_count = await warm_env(self, eid)
                    load_env(
                        self.state,
                        eid,
                        socket,
                        self.storage,
                        undo_count,
                        warmed=True,
                    )
                except ValueError:
                    notify(
                        self,
                        "Could not load environment: invalid environment JSON format",
                        type="error",
                        target_subs=[socket],
                    )
                    return
        if "eid" in msg_args:
            eid = escape_eid(new_eid)
            if eid not in self.state:
                if self.readonly:
                    reject_readonly(self)
                    return
                refusal = self.storage_refusal()
                if refusal:
                    self.set_status(402)
                    self.finish({"error": refusal})
                    return
                self.state[eid] = {"jsons": {}, "reload": {}}
                broadcast_envs(self)


class CompareHandler(BaseHandler):
    @check_auth
    def get(self, eids):
        for raw_eid in eids.split("+"):
            eid = escape_eid(raw_eid)
            if eid not in self.state:
                raise tornado.web.HTTPError(
                    404, reason=f"Environment '{eid}' not found"
                )
        self.render(
            "index.html",
            wrap_socket=self.wrap_socket,
        )

    @check_auth
    async def post(self, args):
        """Send environment comparison data to a subscriber socket.

        Expects a JSON object with a ``sid`` string identifying the target
        subscriber session, or null representing an uninitialized client
        session that is handled as a no-op. Returns HTTP 400 if the request
        body is not valid JSON, is not an object, or contains an invalid
        ``sid`` type. When ``sid`` is unknown, the request safely returns
        HTTP 200 without dispatching comparison data.
        """
        try:
            body = tornado.escape.json_decode(
                tornado.escape.to_basestring(self.request.body)
            )
        except ValueError:
            raise tornado.web.HTTPError(400, reason="request body must be valid JSON")

        if not isinstance(body, Mapping):
            raise tornado.web.HTTPError(400, reason="request body must be an object")

        if "sid" not in body:
            raise tornado.web.HTTPError(400, reason="missing required field: 'sid'")

        sid = body["sid"]
        if sid is not None and (not isinstance(sid, str) or not sid.strip()):
            raise tornado.web.HTTPError(400, reason="invalid required field: 'sid'")

        show_all = body.get("show_all", False)
        socket = self.subs.get(sid) if sid else None
        if socket is not None:
            eids = [escape_eid(eid) for eid in args.split("+")]
            try:
                # comparison reads every named env in full, and reads it from
                # state -- so each one is brought into memory here, where the
                # read costs a worker thread rather than the loop.
                with hold_envs(self, eids):
                    for eid in eids:
                        await ensure_env_present(self, eid)
                    compare_envs(
                        self.state,
                        eids,
                        socket,
                        self.storage,
                        show_all=show_all,
                        warmed=True,
                    )
            except ValueError:
                notify(
                    self,
                    "Could not compare environments: invalid environment JSON format",
                    type="error",
                    target_subs=[socket],
                )
                return


def _validated_eid(args):
    """Return the eid a request names, or ``main`` when it names none.

    Delegates to ``extract_eid`` so ``ensure_env_loaded`` and every route
    handler accept and reject the exact same ``eid`` types (strings and finite
    numbers, rejecting booleans, NaN/Inf, and structured values with HTTP 400).
    """
    return extract_eid(args)


class SaveHandler(BaseHandler):
    @staticmethod
    async def wrap_func(handler, args):
        """Validate payload parameters, filter invalid env IDs, and persist valid environments."""
        if "data" not in args:
            raise tornado.web.HTTPError(400, reason="missing required field: 'data'")
        envs = args["data"]
        if not isinstance(envs, Sequence) or isinstance(envs, (str, bytes)):
            raise tornado.web.HTTPError(
                400, reason="'data' must be a list of environment ids"
            )
        valid_envs = [
            escape_eid(eid) for eid in envs if isinstance(eid, str) and eid.strip()
        ]
        # this drops invalid env ids
        ret = await save_envs_off_loop(handler, valid_envs)
        handler.write(json.dumps(ret))

    @check_auth
    @check_readonly
    async def post(self):
        """Decode JSON request body and save environments."""
        await self.wrap_func(self, _decode_json_body(self.request.body))


class DataHandler(BaseHandler):
    @staticmethod
    def wrap_func(handler, args):
        if not isinstance(args, Mapping):
            raise tornado.web.HTTPError(400, reason="request body must be an object")
        eid = extract_eid(args)
        if "win" not in args:
            raise tornado.web.HTTPError(400, reason="missing required field: win")
        win = args.get("win")

        if "data" in args:
            # Load data from client. This is the one write behind an endpoint
            # that also reads, so it cannot be refused by the decorator.
            if handler.readonly:
                reject_readonly(handler)
                return

            if win is not None:
                _validate_win(win, allow_empty=True)

            refusal = handler.storage_refusal()
            if refusal:
                handler.set_status(402)
                handler.finish({"error": refusal})
                return

            # The pane arrives as a JSON-encoded string. Everything that can be
            # wrong with it is wrong before anything is written, so the env
            # below is never created by a request that fails here. Non-finite
            # values inside the pane payload remain accepted so callers can
            # save them; ``NanSafeEncoder`` serializes them as RFC 8259 null.
            try:
                data = json.loads(args["data"])
            except (TypeError, ValueError, RecursionError) as error:
                raise tornado.web.HTTPError(
                    400, reason="invalid required field: data"
                ) from error

            # A pane is a mapping of its fields, and a whole-env write is a
            # mapping of panes. Anything else decodes fine but corrupts
            # ``jsons``, where every reader -- update, close, the frontend
            # reload -- assumes each pane is a dict.
            if win is None:
                pane_shape = isinstance(data, Mapping) and all(
                    isinstance(pane, Mapping) for pane in data.values()
                )
            else:
                pane_shape = isinstance(data, Mapping)
            if not pane_shape:
                raise tornado.web.HTTPError(400, reason="invalid required field: data")
            if win is None:
                for map_key in data:
                    _validate_win(map_key, allow_empty=True)

            if eid not in handler.state:
                handler.state[eid] = {"jsons": {}, "reload": {}}

            scalar_history.detach(data if win is None else {win: data})
            if win is None:
                handler.state[eid]["jsons"] = data
            else:
                env_jsons = handler.state[eid]["jsons"]
                win_key = _resolve_win_key(env_jsons, win, allow_empty=True)
                if win_key not in env_jsons:
                    legacy_key = _existing_legacy_numeric_key(env_jsons, win_key)
                    canonical_key = _canonical_win_key(win_key)
                    if legacy_key is not None and legacy_key != canonical_key:
                        env_jsons.pop(legacy_key, None)
                    win_key = canonical_key
                env_jsons[win_key] = data

            handler.mark_dirty(eid)
            broadcast_envs(handler)
        else:
            # Dump data to client
            if win is not None:
                _validate_win(win, allow_empty=True)
            if eid not in handler.state:
                if win is None:
                    handler.write(json.dumps({}, cls=NanSafeEncoder))
                    return
                # Keep eid out of reason: status reason must be ASCII-safe,
                # and eids are free-form unicode
                raise tornado.web.HTTPError(
                    404,
                    reason="environment not found",
                )
            if win is None:
                handler.write(
                    json.dumps(handler.state[eid]["jsons"], cls=NanSafeEncoder)
                )
            else:
                win_key = _resolve_win_key(
                    handler.state[eid]["jsons"], win, allow_empty=True
                )
                if win_key not in handler.state[eid]["jsons"]:
                    raise tornado.web.HTTPError(
                        400, reason="window doesn't exist in this env"
                    )
                handler.write(
                    json.dumps(handler.state[eid]["jsons"][win_key], cls=NanSafeEncoder)
                )

    @check_auth
    async def post(self):
        args = _decode_json_body(self.request.body)
        _check_id_float_precision(self.request.body, args)
        eid = _validated_eid(args)
        await ensure_env_loaded(self, eid)
        if "history" in args:
            if "data" in args:
                raise tornado.web.HTTPError(400, reason="history is read-only")
            if "win" not in args:
                raise tornado.web.HTTPError(400, reason="missing required field: win")
            _validate_win(args["win"], allow_empty=True)
            env_jsons = self.state.get(eid, {}).get("jsons", {})
            win_key = _resolve_win_key(env_jsons, args["win"], allow_empty=True)
            await scalar_history.read_page(self, eid, win_key, args["history"])
            return
        self.wrap_func(self, args)


class IndexHandler(BaseHandler):
    def initialize(self, server_state):
        super().initialize(server_state)
        self.base_url = (
            self.server_state.base_url if self.server_state.base_url != "" else "/"
        )

    def get(self, args, **kwargs):
        if (not self.login_enabled) or self.current_user:
            """self.current_user is an authenticated user provided by Tornado,
            available when we set self.get_current_user in BaseHandler,
            and the default value of self.current_user is None
            """
            if args not in ("", "/"):
                raise tornado.web.HTTPError(
                    404, reason=f"Path '{self.request.path}' not found"
                )
            self.render(
                "index.html",
                wrap_socket=self.wrap_socket,
            )
        elif self.login_enabled:
            # No env listing is passed: ``login.html`` has never rendered one,
            # and building it here read the environment directory on the loop
            # for every unauthenticated request that reached the server.
            self.render(
                "login.html",
                user=getpass.getuser(),
                base_url=self.base_url,
            )

    async def post(self, arg, **kwargs):
        json_obj = tornado.escape.json_decode(self.request.body)
        username = json_obj["username"]
        stored = self.user_credential["password"]
        salt = stored.split("$")[0]
        password = await hash_password_off_loop(json_obj["password"], salt)

        # Constant-time comparison: `==` on the derived key returns as soon as
        # two characters differ, so response timing tells an attacker how much
        # of a guess was right. Both halves are always compared, which keeps a
        # wrong username costing the same as a wrong password.
        username_ok = hmac.compare_digest(
            str(username).encode("utf-8"),
            self.user_credential["username"].encode("utf-8"),
        )
        password_ok = hmac.compare_digest(
            password.encode("utf-8"), stored.encode("utf-8")
        )

        if username_ok and password_ok:
            # Secure only over https; a direct TLS connection ignores the header.
            scheme = self.request.protocol
            if scheme != "https":
                forwarded = self.request.headers.get("X-Forwarded-Proto", "")
                scheme = forwarded.split(",")[0].strip().lower() or scheme
            self.set_secure_cookie(
                "user_password",
                self.application.session_token,
                httponly=True,
                samesite="Lax",
                secure=scheme == "https",
            )
        else:
            self.set_status(400)


class UserSettingsHandler(BaseHandler):
    def get(self, path):
        if path == "style.css":
            self.set_status(200)
            self.set_header("Content-type", "text/css")
            self.write(self.user_settings["user_css"])


class ErrorHandler(BaseHandler):
    def get(self, text):
        if not text or not text.strip().isdigit():
            raise tornado.web.HTTPError(400, reason="Invalid status code")

        status_code = int(text.strip())

        if not 400 <= status_code <= 599:
            raise tornado.web.HTTPError(400, reason="Invalid status code")

        raise tornado.web.HTTPError(status_code)


#: Maximum serialized size (100 MiB) shared by ``/download_env`` and ``/upload_env``.
MAX_ENV_JSON_BYTES = 100 * 1024 * 1024


def _format_env_size_limit(max_bytes):
    if max_bytes >= 1024 * 1024 and max_bytes % (1024 * 1024) == 0:
        return f"{max_bytes // (1024 * 1024)}MB"
    return f"{max_bytes} bytes"


class DownloadEnvHandler(BaseHandler):
    @check_auth
    async def get(self):
        # Require the exact ID shown in the selector. Normalizing a missing ID
        # could otherwise serve a different environment (e.g. a/b -> a_b).
        requested = self.get_query_argument("eid", "", strip=False)
        eid = escape_eid(requested)
        if not eid or eid != requested:
            raise tornado.web.HTTPError(404)

        env = await ensure_env_loaded(self, eid)
        if env is None:
            raise tornado.web.HTTPError(404)

        # Only export the two fields consumed by UploadEnvHandler.
        payload = snapshot_env({"jsons": env["jsons"], "reload": env["reload"]})
        body = await asyncio.to_thread(
            json.dumps, payload, cls=NanSafeEncoder, separators=(",", ":")
        )
        max_bytes = MAX_ENV_JSON_BYTES
        if len(body.encode("utf-8")) > max_bytes:
            self.set_status(413)
            self.set_header("Content-Type", "application/json; charset=UTF-8")
            self.set_header("Cache-Control", "no-store")
            self.write(
                {
                    "success": False,
                    "error": (
                        "Environment JSON is too large to restore via upload. "
                        f"Max {_format_env_size_limit(max_bytes)}"
                    ),
                }
            )
            return
        name = re.sub(r"[^a-zA-Z0-9_-]", "_", eid)[:200]
        self.set_header("Content-Type", "application/json; charset=UTF-8")
        self.set_header(
            "Content-Disposition", f'attachment; filename="visdom-{name}.json"'
        )
        self.set_header("Cache-Control", "no-store")
        self.write(body)


class UploadEnvHandler(BaseHandler):
    @check_auth
    @check_readonly_message("Uploads are disabled while the server is in readonly mode")
    async def post(self):
        max_bytes = MAX_ENV_JSON_BYTES

        if "file" not in self.request.files:
            self.set_status(400)
            self.write({"success": False, "error": "No file uploaded"})
            return

        file_info = self.request.files["file"][0]
        filename = file_info["filename"]
        body = file_info["body"]

        if len(body) > max_bytes:
            self.set_status(413)
            self.write(
                {
                    "success": False,
                    "error": (
                        f"File is too large. Max {_format_env_size_limit(max_bytes)}"
                    ),
                }
            )
            return

        try:
            data = tornado.escape.json_decode(body)
        except Exception:
            self.set_status(400)
            self.write({"success": False, "error": "Invalid JSON file"})
            return

        if not env_is_valid(data):
            self.set_status(400)
            self.write({"success": False, "error": "This is not a valid Visdom JSON"})
            return

        uid = uuid.uuid4().hex[:8]
        new_eid = f"uploaded_{uid}"
        if filename.endswith(".json"):
            suggested_name = escape_eid(
                posixpath.basename(filename[:-5]).replace(":", "_")
            )
            if suggested_name and suggested_name != "main":
                new_eid = f"uploaded_{suggested_name}_{uid}"

        scalar_history.detach(data["jsons"])
        self.state[new_eid] = {"jsons": data["jsons"], "reload": data["reload"]}

        await save_env_off_loop(self, new_eid)

        broadcast_envs(self)

        self.write(
            {
                "success": True,
                "eid": new_eid,
                "message": f"Dashboard loaded successfully as '{new_eid}'",
            }
        )


# ---- Experiment metadata, written on the loop and persisted off it ---- #


def _no_write(eid, env):
    """``ExperimentStore`` persist hook that writes nothing.

    Handed to a store whose caller does the writing itself, so the change lands
    on the env here and the file write happens where the caller puts it.
    """


def _alert_state_of(env):
    """``env``'s alert rules as they stand, in the shape they go back in.

    A copy of each rule, because the rules are folded in place: the list on the
    record is the same list the next write serialises, so holding a reference
    would hold the state after the change rather than the state before it.
    """
    blob = env.get(METADATA_KEY)
    if not isinstance(blob, dict):
        return []
    alerts = blob.get("alerts")
    if not isinstance(alerts, list):
        return []
    return [dict(rule) if isinstance(rule, dict) else rule for rule in alerts]


def _restore_alert_state(env, before, after):
    """Put ``before`` back on ``env``'s record, after a write of it failed.

    The fold runs on the loop and the write of what it produced runs off it, so
    a save that raises leaves behind a rule that has counted an observation
    nobody will ever be told about: ``observe`` fires on the streak reaching
    ``for_steps`` exactly, so a streak left standing at ``for_steps`` cannot
    fire again until something breaks it, and the notification for that run is
    gone rather than merely late. Putting the rules back means the retry the
    500 asks for folds the observation again and fires on it. A rule the failed
    request set is taken back out the same way, so a write answered with a 500
    never leaves its rule live for the next GET to read or the next write to
    persist.

    Every metadata write of one environment holds that environment's
    :func:`metadata_write_lock` from before ``before`` is read until the save
    has returned, so no other alert change can land between the two: ``before``
    is the last committed rule list, and restoring it reverts this request's
    change and nothing else. ``after`` is checked all the same, for a record
    replaced wholesale by something outside this path -- an environment
    reloaded or overwritten while the save was in flight -- where the rules on
    it are no longer this request's to put back.
    """
    blob = env.get(METADATA_KEY)
    if not isinstance(blob, dict):
        return
    live = blob.get("alerts")
    if not isinstance(live, list) or live != after:
        return
    blob["alerts"] = before


def _metadata_snapshot(env):
    """``env``'s metadata blob, and a copy of the metric series it holds.

    The series has to be copied, not referenced: an experiment read from the
    blob wraps the very list the blob holds, so the observations a request
    appends go into that list in place, and the blob it came from is changed
    by the request even though the request replaces the blob itself.
    """
    blob = env.get(METADATA_KEY)
    if not isinstance(blob, dict):
        return blob, None
    metrics = blob.get("metrics")
    return blob, (list(metrics) if isinstance(metrics, list) else None)


def _restore_metadata(env, written, snapshot):
    """Put back the metadata blob a failed save left behind, observations and all.

    ``written`` is the blob the request installed on ``env``. It is restored
    only while it is still the one installed, so a record replaced from outside
    this path is left as it is, as :func:`_restore_alert_state` leaves it.
    """
    blob, metrics = snapshot
    if env.get(METADATA_KEY) is not written:
        return
    if not isinstance(blob, dict):
        if METADATA_KEY in env:
            del env[METADATA_KEY]
        return
    if metrics is not None and isinstance(blob.get("metrics"), list):
        blob["metrics"][:] = metrics
    env[METADATA_KEY] = blob


async def _write_experiment_metadata(handler, eid, mutate):
    """Return the experiment, whether the env is new, and whether it survived the save.

    Both trips to disk stay off the loop -- the env is read through
    ``ensure_env_present`` and written through ``save_env_off_loop`` -- but the
    change itself is applied here, to the very object the server is serving.

    Applying it on the worker instead means reading the env from its file,
    editing that copy, and writing the whole file back, while the loop goes on
    editing the env it holds for the entire time the worker takes. Nothing
    reconciles the two: whichever writes the file last wins it outright, and
    everything the other one changed is gone. That is a window added while an
    experiment was being logged, or a tag set while a metric was, and no error
    is raised for either -- the losing request has already answered 200. The
    env is the unit that is written, so it is the unit that is lost.

    Applied here, every writer of an environment is back to being serialised by
    the loop, and the snapshots they produce reach the single-threaded storage
    worker in the order the loop made them. ``mutate`` runs before the env is
    filed under ``state`` and before anything is queued, so a change the store
    rejects leaves behind neither a new environment nor a write.

    A write that is attempted and *fails* is the other case: see
    :func:`_restore_metadata` for what is put back. The whole of it, from the
    read to the saved file, runs under :func:`metadata_write_lock`, so writes
    to one environment commit or roll back one at a time.
    """
    async with metadata_write_lock(handler, eid):
        is_new_env = eid not in handler.state
        await ensure_env_present(handler, eid)
        env = handler.state.get(eid)
        if env is None:
            env = {"jsons": {}, "reload": {}}

        # read before the change, so a failed write has something to put back
        alerts_before = _alert_state_of(env)
        metadata_before = _metadata_snapshot(env)

        # the env is handed over directly rather than through ``state.get``: it
        # has just been materialised, and a store that went looking for it
        # again would read the file for an env that has none -- on the loop.
        experiment = mutate(
            ExperimentStore(
                handler.storage,
                env_provider=lambda _eid, _env=env: _env,
                persist=_no_write,
            )
        )
        if experiment is None:
            return None, is_new_env, False

        # and read again after it, so the rollback can tell a record replaced
        # from outside this path from the one this request left behind
        alerts_after = _alert_state_of(env)
        metadata_after = env.get(METADATA_KEY)

        filed_here = eid not in handler.state
        if filed_here:
            handler.state[eid] = env

        # Until this save succeeds, other saves of this env copy the metadata
        # without the change. ``commit`` then adds it to those copies, which the
        # single storage worker writes after this one.
        settling = threading.Lock()
        committed = False
        rewound = []
        # Whether anything else changed this env while the save was in flight.
        edited = False

        def rewind(copied, source=None):
            nonlocal edited
            # Only a copy of this env: one a fork or a reload filed under the
            # same id meanwhile has rules of its own, not these.
            if source is not None and source is not env:
                return
            edited = edited or eid in handler.dirty_envs
            with settling:
                if committed:
                    return
                rewound.append((copied, copied.get(METADATA_KEY)))
                blob, metrics = metadata_before
                if not isinstance(blob, dict):
                    copied.pop(METADATA_KEY, None)
                    return
                restored = copy_json_data(blob)
                if metrics is not None:
                    restored["metrics"] = copy_json_data(metrics)
                # the rules are folded in place, so the blob's own list already
                # holds this request's change
                restored["alerts"] = copy_json_data(alerts_before)
                copied[METADATA_KEY] = restored

        def commit():
            nonlocal committed
            with settling:
                committed = True
                for copied, changed in rewound:
                    copied[METADATA_KEY] = changed

        def drop_unused_env():
            """Remove an env only this failed request filed, and any file of it."""
            if (
                not filed_here
                or handler.state.get(eid) is not env
                or env.get("jsons")
                or env.get("reload")
                or edited
                # One mark is this save's own: a write that fails marks its env dirty.
                or handler.dirty_envs.get(eid, 0) > 1
            ):
                return
            handler.state.pop(eid, None)
            if rewound:
                # Queued behind the overlapping save, so it removes the empty file that wrote.
                delete_env_off_loop(handler, eid, keep_undo=True)

        provisional = getattr(handler, "provisional_metadata", None)
        saving = save_env_off_loop(handler, eid, on_saved=commit)
        if provisional is not None:
            provisional[eid] = rewind
        try:
            await saving
        except Exception:
            _restore_alert_state(env, alerts_before, alerts_after)
            _restore_metadata(env, metadata_after, metadata_before)
            drop_unused_env()
            raise
        finally:
            if provisional is not None and provisional.get(eid) is rewind:
                del provisional[eid]
        return experiment, is_new_env, handler.state.get(eid) is env


# ---- Experiment reads, as they run on the storage worker ---- #
#
# Each of these reads environment files -- every one the store knows, but for
# the single-id read -- which is the whole of what the endpoints below cost.
# They take the DataStore rather than a live ``ExperimentStore`` because the
# executor is handed plain positional arguments, and they touch no server
# state, so the worker is never looking at anything the loop may be editing
# underneath it. Reading metadata from the files alone is still current: every
# endpoint that changes an experiment persists it before it answers.


def _search_experiments(store, query, sort_by, descending, offset, limit):
    """Return one page of matches and the unpaged total, as ``(page, total)``.

    Paging on the worker rather than after it keeps the memory a search costs
    set by the page asked for, so the ranking never holds every experiment on
    the server just to hand back the first few.
    """
    return ExperimentStore(store).search_page(
        query=query,
        sort_by=sort_by,
        descending=descending,
        offset=offset,
        limit=limit,
    )


def _compare_experiments(store, env_ids):
    return ExperimentStore(store).compare(env_ids)


def _read_stored_experiment(store, eid):
    """Return one environment's stored experiment, or ``None`` if it has none.

    One file rather than all of them, but a file all the same: a large
    environment is megabytes of window data in front of the few hundred bytes
    of metadata being asked for, and parsing it is exactly the work the loop
    must not be doing.
    """
    return ExperimentStore(store).get_experiment(eid)


def _stored_experiment_map(store):
    """Return every stored experiment, keyed by the environment it belongs to.

    Keyed here rather than by the caller so that what crosses back from the
    worker is already in the shape the overlay on the loop needs.
    """
    return {exp.env_id: exp for exp in ExperimentStore(store).list_experiments()}


class ExperimentLogHandler(BaseHandler):
    """POST ``/experiments/log`` — record experiment metadata for an environment.

    The JSON body carries an ``action`` selecting one of three operations:

    * ``"log"`` (default) — create or update the experiment (``name``/``params``/
      ``tags``/``description``); repeated calls merge rather than replace.
    * ``"metrics"`` — append one or more ``{name: value}`` metric observations at
      an optional ``step``, creating the experiment if it does not exist yet.
    * ``"finish"`` — mark the experiment terminal (``status`` finished/failed).

    Once an experiment is terminal, every action — including a second
    ``"finish"`` — is rejected with 409 Conflict, so neither a finished run's
    recorded data nor its final status can change after the fact.

    Metadata is persisted through the server's existing ``DataStore``
    (:class:`ExperimentStore` over ``handler.storage``) and mirrored into the
    in-memory env state so a later full-env save writes it back rather than
    dropping it. The stored experiment is written back to the client as JSON.

    Each action then marks the environment on the server's live-update queue
    (:func:`~visdom.server.handlers.experiments_handler.make_live_queue`), which
    refreshes the hyper-parameter panes showing this run shortly afterwards.
    ``finish`` marks too: the status a pane displays has just changed. Marking
    only records the environment, so a run logging every step pays for a set
    insert rather than a rebuild.

    All three actions write, so the endpoint is rejected with 403 while the
    server runs in readonly mode.

    The body is decoded by the shared ``_decode_json_body``. Malformed JSON, a
    non-object body, Unicode whitespace JSON does not permit, and JSON nested
    past the decoder's recursion limit are a 400 and store nothing. An empty
    body, including one that holds only JSON whitespace, is read as ``{}`` and
    logs the default experiment on ``main``.
    """

    VALID_ACTIONS = ("log", "metrics", "finish")

    @staticmethod
    def _require_mapping(args, field):
        """Return ``args[field]`` if it is a mapping (or absent); else raise 400."""
        value = args.get(field)
        if value is not None and not isinstance(value, Mapping):
            raise tornado.web.HTTPError(
                400, reason="'{0}' must be an object".format(field)
            )
        return value

    @staticmethod
    async def wrap_func(handler, args):
        action = args.get("action", "log")
        if action not in ExperimentLogHandler.VALID_ACTIONS:
            raise tornado.web.HTTPError(
                400, reason="unknown action {0!r}".format(action)
            )

        raw_eid = args.get("eid")
        if raw_eid is not None and not isinstance(raw_eid, str):
            raise tornado.web.HTTPError(400, reason="'eid' must be a string")

        eid = extract_eid(args)

        # Alert rules these observations fire, sent once the save is queued.
        fired = []

        if action == "metrics":
            metrics = ExperimentLogHandler._require_mapping(args, "metrics")
            if not metrics:
                raise tornado.web.HTTPError(
                    400, reason="'metrics' must be a non-empty object"
                )
        elif action == "log":
            params = ExperimentLogHandler._require_mapping(args, "params")
            tags = ExperimentLogHandler._require_mapping(args, "tags")

        try:
            if action == "log":
                (
                    experiment,
                    is_new_env,
                    still_current,
                ) = await _write_experiment_metadata(
                    handler,
                    eid,
                    lambda store: store.log_experiment(
                        eid,
                        name=args.get("name"),
                        params=params,
                        tags=tags,
                        description=args.get("description"),
                    ),
                )
            elif action == "metrics":
                rejected = []

                def apply_metrics(store):
                    """Apply the request's observations, holding back a rejection.

                    The whole batch shares one read-append-write. Nothing can
                    refuse a single observation -- an experiment that will not
                    read, or one already finished, refuses the request before
                    any of them is appended -- so either every observation in
                    it is recorded or none is and nothing is written.

                    The refusal is held rather than raised out of the mutation
                    so that a refused request leaves the environment exactly
                    as every other refused write leaves it: unfiled, unqueued,
                    and answered from the one place that chooses a status.

                    The alert rules watching these metrics are folded in by
                    the same call, which is what keeps their state in the
                    write this request was already making. ``fired`` collects
                    what went off; nothing is dispatched from in here, because
                    a notification sent from inside the mutation would have
                    announced a record that a later rejection never stored.
                    """
                    try:
                        return store.log_metrics(
                            eid, metrics, args.get("step"), fired=fired
                        )
                    except (
                        ExperimentFinishedError,
                        TypeError,
                        ValueError,
                    ) as error:
                        rejected.append(error)
                        return None

                (
                    experiment,
                    is_new_env,
                    still_current,
                ) = await _write_experiment_metadata(handler, eid, apply_metrics)
                if rejected:
                    raise rejected[0]
            else:
                (
                    experiment,
                    is_new_env,
                    still_current,
                ) = await _write_experiment_metadata(
                    handler,
                    eid,
                    lambda store: store.finish_experiment(
                        eid, args.get("status", STATUS_FINISHED)
                    ),
                )
        except ExperimentFinishedError as e:
            raise tornado.web.HTTPError(409, reason=str(e))
        except KeyError:
            raise tornado.web.HTTPError(
                404, reason="no experiment logged for env {0!r}".format(eid)
            )
        except ValueError as e:
            raise tornado.web.HTTPError(400, reason=str(e))

        # the store wrote the blob into the env the server is holding, so there
        # is nothing left to mirror here; the env is marked so the autosave
        # covers it too, whatever else on it has changed since.
        handler.mark_dirty(eid)
        if is_new_env:
            broadcast_envs(handler)
        if still_current and action == "log" and tags is not None:
            broadcast_tags(handler, eid, tags_to_mapping(experiment.tags))

        live_updates = getattr(handler, "live_updates", None)
        if live_updates is not None:
            live_updates.mark(eid)

        ExperimentLogHandler._dispatch_alerts(handler, eid, fired)

        handler.write_json(experiment.to_dict())

    @staticmethod
    def _dispatch_alerts(handler, eid, fired):
        """Deliver the notifications for the rules that just fired.

        Dispatched here rather than from inside the mutation so that a toast
        is only ever sent for a record the server has committed to writing: a
        request that is refused after a rule matched sends nothing, and the
        rule's streak goes unwritten with the rest of the refused record.

        ``notify`` already reaches both WebSocket and polling clients, and
        scoping the broadcast to ``eid`` means the people watching this run
        hear about it rather than everyone with a browser open. A socket that
        has gone away between the append and here must not take the request
        down with it -- the observation is already recorded, and the caller
        asked for a metric to be logged, not for an audience.
        """
        for event in fired:
            message = alert_rules.describe(event, env_id=eid)
            try:
                notify(handler, message, type="warning", eid=eid)
            except Exception:
                logger.warning(
                    "could not deliver the alert %r for env %r",
                    message,
                    eid,
                    exc_info=True,
                )

    @check_auth
    @check_readonly_message(
        "Experiment logging is disabled while the server is in readonly mode"
    )
    async def post(self):
        await self.wrap_func(self, _decode_json_body(self.request.body))


class ExperimentSearchHandler(CompactReadHandler):
    """POST ``/experiments/search`` — find experiments across all environments.

    The JSON body carries a ``query`` in the syntax of
    :mod:`~visdom.experiments.query` (``"lr < 0.01 AND acc > 90"``); an absent or
    blank query matches every experiment. Queries are parsed into a predicate and
    evaluated in Python — never eval'd — so a hostile query is a parse error, not
    an execution.

    Results are sorted (``sort_by``/``descending``, newest first by default) and
    then paged with ``limit``/``offset``, and the reply reports the unpaged
    ``total`` so a caller can page through it:

        {"experiments": [...], "total": 42, "limit": 100, "offset": 0, "query": ""}

    Experiments are read back through the server's ``DataStore``, which means a
    server running with ``env_path=None`` — where nothing is persisted at all —
    has nothing to search and returns no results.

    A reply is capped at ``MAX_LIMIT`` experiments. A larger ``limit``, or a
    ``null`` one, is coerced down rather than refused, and the reply reports the
    ``limit`` it actually applied, so a caller can always see what it got; the
    ``total`` is unaffected and remains the count of every match. Without a cap
    one request could ask the server to serialize everything it stores.

    Paging depth is capped too: a page at ``offset`` is found by ranking every
    match down to ``offset + limit`` and discarding all but the last ``limit``
    of them, so a deep page costs the server its whole depth even though it
    returns one page. ``MAX_WINDOW`` bounds that depth, and a request past it is
    refused with a 400 rather than coerced — a coerced ``limit`` returns fewer
    experiments and says so, but a coerced ``offset`` would return a *different*
    page than the one asked for, and the caller could not tell. Reaching further
    than the window means narrowing the query, not paging deeper.
    """

    DEFAULT_LIMIT = 100
    MAX_LIMIT = 1000
    MAX_WINDOW = 10000

    @staticmethod
    def _require_index(args, field, default, maximum=None):
        """Return ``args[field]`` as a non-negative int, capped at ``maximum``.

        A JSON body has no int/float distinction, so a client that sends ``10.0``
        means the index 10; anything with a fractional part is a mistake.

        ``None`` means "as many as allowed" where there is a ``maximum``, and
        becomes that maximum. Without one (``offset``) it means the field was
        left unset, and becomes ``default``: returning ``None`` there left the
        caller adding it to an int, which raised and answered with a 500. A
        value above ``maximum`` is coerced down rather than rejected, so raising
        a page size can never turn a working request into a failing one.
        """
        value = args.get(field, default)
        if value is None:
            return default if maximum is None else maximum
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        if isinstance(value, bool) or not isinstance(value, int):
            raise tornado.web.HTTPError(
                400, reason="'{0}' must be an integer".format(field)
            )
        if value < 0:
            raise tornado.web.HTTPError(
                400, reason="'{0}' must not be negative".format(field)
            )
        if maximum is not None and value > maximum:
            return maximum
        return value

    @staticmethod
    def _require_window(offset, limit):
        """Raise 400 if the page at ``offset`` reaches past ``MAX_WINDOW``.

        ``offset`` is checked against ``limit`` rather than on its own because
        the cost is the pair: the store ranks ``offset + limit`` matches to
        answer either. Capping ``limit`` alone would leave a one-experiment page
        at a large enough ``offset`` costing more than the whole-store reply the
        ``limit`` cap exists to prevent.
        """
        window = offset + limit
        if window > ExperimentSearchHandler.MAX_WINDOW:
            raise tornado.web.HTTPError(
                400,
                reason=(
                    "'offset' + 'limit' must not exceed {0} (got {1}); "
                    "narrow the query instead of paging further".format(
                        ExperimentSearchHandler.MAX_WINDOW, window
                    )
                ),
            )

    @staticmethod
    def _require_text(args, field):
        """Return ``args[field]`` if it is a string (or absent); else raise 400."""
        value = args.get(field)
        if value is not None and not isinstance(value, str):
            raise tornado.web.HTTPError(
                400, reason="'{0}' must be a string".format(field)
            )
        return value

    @staticmethod
    def _require_flag(args, field, default):
        """Return ``args[field]`` as a bool; else raise 400.

        Deliberately not ``bool(value)``: JSON has real booleans, so a client
        sending the *string* ``"false"`` means false, and coercing it would
        truthily flip the result to its opposite without a word.
        """
        value = args.get(field, default)
        if not isinstance(value, bool):
            raise tornado.web.HTTPError(
                400, reason="'{0}' must be a boolean".format(field)
            )
        return value

    @staticmethod
    async def wrap_func(handler, args):
        query = ExperimentSearchHandler._require_text(args, "query")
        sort_by = ExperimentSearchHandler._require_text(args, "sort_by")
        limit = ExperimentSearchHandler._require_index(
            args,
            "limit",
            ExperimentSearchHandler.DEFAULT_LIMIT,
            maximum=ExperimentSearchHandler.MAX_LIMIT,
        )
        offset = ExperimentSearchHandler._require_index(args, "offset", 0)
        descending = ExperimentSearchHandler._require_flag(args, "descending", True)
        ExperimentSearchHandler._require_window(offset, limit)

        try:
            # searching reads every environment on disk -- the longest read the
            # server makes, and the one it must not make on the loop.
            page, total = await run_on_storage_executor(
                handler,
                _search_experiments,
                handler.storage,
                query,
                sort_by or DEFAULT_SORT_FIELD,
                descending,
                offset,
                limit,
            )
        except QueryParseError as e:
            raise tornado.web.HTTPError(400, reason=str(e))

        handler.write_json(
            {
                "experiments": [e.to_dict() for e in page],
                "total": total,
                "limit": limit,
                "offset": offset,
                "query": query or "",
            }
        )

    @check_auth
    async def post(self):
        if self.arguments.get("view") == "summary":
            return await self.compact_result(compact_reads.search, self.MAX_WINDOW)
        await self.wrap_func(self, self.arguments)


class ExperimentCompareHandler(CompactReadHandler):
    """POST ``/experiments/compare`` — diff the named experiments field by field.

    The JSON body names the runs to compare::

        {"env_ids": ["run-a", "run-b"]}

    Every id must have an experiment — a 404 names the ones that do not, since
    quietly comparing the remainder would answer a question the caller did not
    ask. Finding the runs is ``/experiments/search``'s job: it answers "which runs
    match?", this answers "how do these runs differ?". A caller comparing a
    query's matches searches first and passes the ids on.

    The reply carries the compared runs (``env_ids``, ``experiments``) and a diff
    per section, each listing the union of ``fields``, the ``shared`` ones every
    run agrees on, the ``differing`` rest, and the per-run ``values``::

        {"env_ids": [...], "experiments": [...],
         "params": {"fields": [...], "shared": {...},
                    "differing": [...], "values": {...}},
         "metrics": {...}, "tags": {...}}

    Experiments are read through the server's ``DataStore``, so as with search a
    server running with ``env_path=None`` has nothing to compare. The body is
    decoded by the shared ``_decode_json_body``, so the two endpoints
    answer malformed JSON and non-object bodies with the same 400; unlike
    search, an empty body is not a valid request here, since ``env_ids`` is
    required and there is no comparison to make without it.

    At most ``MAX_ENV_IDS`` runs are compared in one request: every named run is
    loaded and echoed back in full, so the reply grows with the list. The list
    is refused rather than truncated, for the same reason a missing run is a 404
    — a diff of some of the runs asked for is a different answer, not a smaller
    one, and nothing in the reply would reveal the difference. The cap matches
    search's ``MAX_LIMIT``, so any single page of search results can be handed
    straight to compare; a longer list is compared in batches.
    """

    MAX_ENV_IDS = 1000

    @staticmethod
    def _require_env_ids(args):
        """Return ``args["env_ids"]`` as a list of ids; raise 400 if unusable.

        A bare string is rejected rather than treated as a one-id list: it would
        otherwise be iterated character by character into a comparison of runs
        named ``"r"``, ``"u"``, ``"n"``.

        Length is checked before the ids are read, since the cost being bounded
        is loading them.
        """
        value = args.get("env_ids")
        if value is None:
            raise tornado.web.HTTPError(400, reason="'env_ids' is required")
        if not isinstance(value, list):
            raise tornado.web.HTTPError(400, reason="'env_ids' must be a list of ids")
        if not value:
            raise tornado.web.HTTPError(
                400, reason="'env_ids' must name at least one environment"
            )
        if len(value) > ExperimentCompareHandler.MAX_ENV_IDS:
            raise tornado.web.HTTPError(
                400,
                reason=(
                    "'env_ids' must not name more than {0} environments "
                    "(got {1}); compare them in batches".format(
                        ExperimentCompareHandler.MAX_ENV_IDS, len(value)
                    )
                ),
            )
        if not all(isinstance(env_id, str) for env_id in value):
            raise tornado.web.HTTPError(400, reason="'env_ids' must contain strings")
        return value

    @staticmethod
    async def wrap_func(handler, args):
        env_ids = ExperimentCompareHandler._require_env_ids(args)
        try:
            comparison = await run_on_storage_executor(
                handler, _compare_experiments, handler.storage, env_ids
            )
        except KeyError as e:
            raise tornado.web.HTTPError(404, reason=str(e.args[0]))

        handler.write_json(comparison)

    @check_auth
    async def post(self):
        if self.arguments.get("view") == "summary":
            return await self.compact_result(compact_reads.compare)
        await self.wrap_func(self, self.arguments)


class ExperimentSuggestHandler(BaseHandler):
    """POST ``/experiments/suggest`` — suggest parameters for the next run.

    Reserved endpoint. Choosing the next set of hyper-parameters to try is a
    search-strategy problem (Optuna-backed) that belongs to a later release, so
    this is a stub: it accepts the request and replies ``501 Not Implemented``
    with a JSON body rather than a made-up suggestion. Wiring the route, the
    :meth:`Visdom.suggest_experiment` client method and the API docs now means
    the strategy can be dropped in later without changing the surface, and a
    caller gets a stable, decodable answer it can tell apart from a real one::

        {"status": "not_implemented", "detail": "...", "suggestion": null}

    The request body is validated and passed through like the sibling handlers
    so that shape is already in place, but it is otherwise ignored until the
    strategy lands. A body that is not a JSON object is still rejected with 400:
    a caller sending a malformed search space should hear about it now rather
    than have it silently accepted here and rejected once the strategy lands.
    """

    #: The stub reply, carrying ``suggestion: null`` so the eventual field is
    #: already named and a caller can distinguish the stub from a real result.
    NOT_IMPLEMENTED = {
        "status": "not_implemented",
        "detail": (
            "experiment suggestion is not implemented yet; the endpoint is "
            "reserved for a later release"
        ),
        "suggestion": None,
    }

    @staticmethod
    def wrap_func(handler, args):
        handler.set_status(501)
        handler.write_json(ExperimentSuggestHandler.NOT_IMPLEMENTED)

    @check_auth
    def post(self):
        self.wrap_func(self, _decode_json_body(self.request.body))


def _experiment_from_env(eid, env):
    """Return an experiment from one materialized in-memory environment."""
    blob = env.get("experiment")
    if not isinstance(blob, Mapping):
        return None
    experiment = Experiment.from_dict(blob)
    experiment.env_id = eid
    return experiment


async def _read_one_experiment(handler, eid):
    """Read one experiment without materializing unrelated environments.

    An env the server is already holding answers from memory, on the loop,
    for nothing. Only the fall-through goes to disk, and it goes there on
    the storage worker: reading it here would park the loop behind a file
    read for the whole of every other request the server has in flight.

    Shared by the two endpoints that read one environment's metadata without
    writing it -- its tags and its alert rules -- because both want exactly
    this: the live env when there is one, and the worker otherwise.
    """
    env = handler.state.get(eid)
    if env is not None and not (isinstance(env, LazyEnvData) and not env.is_loaded):
        experiment = _experiment_from_env(eid, env)
        if experiment is not None:
            return experiment
    return await run_on_storage_executor(
        handler, _read_stored_experiment, handler.storage, eid
    )


class TagsHandler(BaseHandler):
    """Read and update environment tags backed by experiment metadata."""

    VALID_ACTIONS = ("get", "set")

    @staticmethod
    async def _experiment_map(handler):
        """Return stored experiments overlaid with materialized state only.

        The overlay is applied after the read rather than before it, so an env
        the loop tagged while the worker was reading is the version that
        answers: the worker's copy is a snapshot of the files as they were when
        it started, and the live env is what the server is serving now.
        """
        experiments = await run_on_storage_executor(
            handler, _stored_experiment_map, handler.storage
        )
        for eid, env in handler.state.items():
            if isinstance(env, LazyEnvData) and not env.is_loaded:
                continue
            experiment = _experiment_from_env(eid, env)
            if experiment is not None:
                experiments[eid] = experiment
        return experiments

    @staticmethod
    async def _write_tags(handler, eid=None):
        if eid is not None:
            experiment = await _read_one_experiment(handler, eid)
            tags = tags_to_mapping(experiment.tags) if experiment else {}
            handler.write_json(tags)
            return
        experiments = await TagsHandler._experiment_map(handler)
        tag_map = {
            env_id: tags_to_mapping(experiment.tags)
            for env_id, experiment in experiments.items()
            if experiment.tags
        }
        handler.write_json(tag_map)

    @staticmethod
    async def wrap_func(handler, args):
        action = args.get("action", "set")
        if action not in TagsHandler.VALID_ACTIONS:
            raise tornado.web.HTTPError(
                400, reason="unknown action {0!r}".format(action)
            )

        if action == "get":
            raw_eid = args.get("eid")
            if raw_eid is not None and not isinstance(raw_eid, str):
                raise tornado.web.HTTPError(400, reason="invalid required field: 'eid'")
            eid = extract_eid(args) if raw_eid is not None else None
            await TagsHandler._write_tags(handler, eid)
            return

        if handler.readonly:
            handler.set_status(403)
            handler.write(
                {
                    "success": False,
                    "error": "Tag updates are disabled while the server is "
                    "in readonly mode",
                }
            )
            return

        refusal = handler.storage_refusal()
        if refusal:
            handler.set_status(402)
            handler.finish({"error": refusal})
            return

        if "tags" not in args:
            raise tornado.web.HTTPError(400, reason="'tags' is required for set action")

        raw_eid = args.get("eid")
        if raw_eid is not None and not isinstance(raw_eid, str):
            raise tornado.web.HTTPError(400, reason="invalid required field: 'eid'")
        eid = extract_eid(args)
        append = args.get("append", False)
        try:
            # tags share the environment file with the experiment they organise
            # and with every window in it, so setting one goes through the same
            # single writer as the rest: applied to the live env here, queued
            # onto the storage worker behind whatever the loop queued before it.
            experiment, is_new_env, still_current = await _write_experiment_metadata(
                handler,
                eid,
                lambda store: store.update_tags(eid, args["tags"], append=append),
            )
        except (TypeError, ValueError) as error:
            raise tornado.web.HTTPError(400, reason=str(error))

        tags = tags_to_mapping(experiment.tags)
        if is_new_env:
            broadcast_envs(handler)
        if still_current:
            broadcast_tags(handler, eid, tags)
        handler.write_json(tags)

    @check_auth
    async def get(self):
        eid = self.get_query_argument("eid", default=None)
        await self.wrap_func(self, {"action": "get", "eid": eid})

    @check_auth
    async def post(self):
        await self.wrap_func(self, _decode_json_body(self.request.body))


class AlertsHandler(BaseHandler):
    """Read, set and clear the metric alert rules attached to an environment.

    The JSON body carries an ``action``:

    * ``"get"`` (the default) -- this environment's rules, as a list. An
      unnamed environment is ``main``, as it is everywhere else; there is no
      read of every environment's rules, because a rule is something you set
      on the run you are watching rather than something you browse.
    * ``"set"`` -- define one rule, given as the ``alert`` object. A rule from
      ``"get"`` can be sent back as it is. A repeat of the same metric and
      condition replaces that rule rather than adding a second one.
    * ``"clear"`` -- drop the rules watching ``metric``, or only the one whose
      ``condition`` is named.

    Rules live on the experiment record, so they are written through the same
    single writer as every other change to an environment and are persisted,
    forked and restored with it. Reading them is allowed on a readonly server
    -- it is a read -- while defining and dropping them are not.

    A rule is evaluated where the metrics it watches arrive, in
    :class:`ExperimentLogHandler`; nothing here fires one.
    """

    VALID_ACTIONS = ("get", "set", "clear")

    # The actions that only read. Named apart from ``VALID_ACTIONS`` because
    # ``prepare`` has to tell a read from a write before the handler runs.
    READ_ACTIONS = ("get",)

    def body_writes(self):
        """Whether this POST changes anything, which is its ``action`` and nothing else.

        The endpoint is in ``WRITE_ENDPOINTS`` because two of its three actions
        write, which is what denies a viewer and a workspace that is out of
        storage the rules they must not change. Read off the path alone that
        also denies them ``action: get`` -- the read this very handler answers
        over GET, for the same caller, from the same state. A viewer reading the
        rules on a run they are watching is the whole point of their role.

        The body is decoded the same way :meth:`post` decodes it, and a body
        that cannot be decoded is treated as a write: ``post`` is about to
        refuse it with a 400, and a request nobody can read is not one to
        exempt from the role check on the strength of a guess. An action that
        is not one of :data:`READ_ACTIONS` -- including an unknown one -- is a
        write for the same reason.

        ``clear`` stays a write, so a viewer cannot drop a rule; whether a full
        workspace may still run it is :meth:`body_fills`.
        """
        action = self._body_action()
        return action is None or action not in AlertsHandler.READ_ACTIONS

    def body_fills(self):
        """Whether this write can add data: ``clear`` only removes rules.

        A full workspace still lets its writers clear a rule, as it lets them
        ``close`` a window or ``delete_env``: refusing a removal is refusing
        the cleanup the refusal asks for. ``set`` stays refused there.
        """
        return self._body_action() != "clear"

    def _body_action(self):
        """The body's ``action``, or ``None`` for a body that cannot be decoded."""
        try:
            args = _decode_json_body(self.request.body)
        except tornado.web.HTTPError:
            return None
        return args.get("action", "get")

    @staticmethod
    def _as_list(alerts):
        return [alert.to_dict() for alert in alerts]

    @staticmethod
    def _refuse(handler, status, error):
        """Answer ``status`` with the explanation in the body, not the reason.

        Every refusal here names what the caller sent -- the condition it
        could not read, the metric it asked to clear, the environment holding
        a finished run -- and all three are free-form unicode. Tornado puts
        ``HTTPError(reason=...)`` on the HTTP status line, which is latin-1
        and cannot carry a newline, so a condition written with a degree sign
        in it would turn a clean 400 into an encoding failure. The body has
        no such limit, and ``reject_readonly`` already answers in this shape.
        """
        handler.set_status(status)
        handler.write_json({"success": False, "error": str(error)})

    @staticmethod
    async def _write_alerts(handler, eid):
        """Answer with ``eid``'s rules, reading no environment it need not.

        A write still waiting on its save may yet be rolled back, so the read
        waits its turn behind it and answers only with rules that committed.
        With nothing in flight the lock is free and costs nothing.
        """
        async with metadata_write_lock(handler, eid):
            experiment = await _read_one_experiment(handler, eid)
        alerts = [] if experiment is None else experiment.get_alerts()
        handler.write_json(AlertsHandler._as_list(alerts))

    @staticmethod
    def _build(args):
        """The rule the request describes, as ``(alert, error)``."""
        spec = args.get("alert")
        if not isinstance(spec, Mapping):
            return None, "'alert' must be an object describing the rule"
        try:
            return (
                alert_rules.build_alert(
                    key=spec.get("metric"),
                    condition=spec.get("condition"),
                    threshold=spec.get("threshold"),
                    for_steps=spec.get("for_steps"),
                    patience=spec.get("patience"),
                    goal=spec.get("goal"),
                    action=spec.get("action"),
                    message=spec.get("message"),
                ),
                None,
            )
        except (TypeError, ValueError) as error:
            return None, str(error)

    @staticmethod
    def _target(args):
        """What a clear names, as ``((metric, condition), error)``.

        The condition may be absent, which names every rule on the metric.

        The metric is passed through exactly as sent, because that is what
        :class:`Alert` does with its own ``key`` and ``clear_alerts`` matches
        the two with ``==``: a rule that can be set is a rule that has to be
        clearable by the name it was set under. Trimming here while the rule
        keeps its name verbatim is what turns a padded metric name into a
        rule nobody can remove. A name that is only whitespace is still
        refused -- it names no series either way. The two halves are kept
        honest by ``test_set_and_clear_agree_on_a_metric_with_whitespace_
        around_it`` rather than by this comment.
        """
        metric = args.get("metric")
        if not isinstance(metric, str) or not metric.strip():
            return None, "'metric' is required to clear an alert"
        condition = args.get("condition")
        if condition is None:
            return (metric, None), None
        try:
            return (metric, alert_rules.condition_name(condition)), None
        except ValueError as error:
            return None, str(error)

    @staticmethod
    async def wrap_func(handler, args):
        action = args.get("action", "get")
        if action not in AlertsHandler.VALID_ACTIONS:
            AlertsHandler._refuse(handler, 400, "unknown action {0!r}".format(action))
            return

        # ``extract_eid`` would raise on a non-string and answer 500.
        if args.get("eid") is not None and not isinstance(args.get("eid"), str):
            AlertsHandler._refuse(
                handler, 400, "'eid' must be a string naming an environment"
            )
            return
        eid = extract_eid(args)

        if action == "get":
            await AlertsHandler._write_alerts(handler, eid)
            return

        if handler.readonly:
            reject_readonly(
                handler,
                "Alert rules are disabled while the server is in readonly mode",
            )
            return

        if action == "set":
            alert, error = AlertsHandler._build(args)
            if error is not None:
                AlertsHandler._refuse(handler, 400, error)
                return

            def mutate(store):
                return store.set_alert(eid, alert)

        else:
            target, error = AlertsHandler._target(args)
            if error is not None:
                AlertsHandler._refuse(handler, 400, error)
                return
            metric, condition = target

            def mutate(store):
                # ``None`` means nothing changed, so no save is queued.
                before = len(store.get_alerts(eid))
                experiment = store.clear_alerts(eid, metric, condition)
                if len(experiment.get_alerts()) == before:
                    return None
                return experiment

        try:
            experiment, is_new_env, _ = await _write_experiment_metadata(
                handler, eid, mutate
            )
        except ExperimentFinishedError as error:
            AlertsHandler._refuse(handler, 409, error)
            return
        except KeyError:
            AlertsHandler._refuse(
                handler, 404, "no experiment is logged for this environment"
            )
            return
        except (TypeError, ValueError) as error:
            AlertsHandler._refuse(handler, 400, error)
            return

        if experiment is None:
            # The clear matched nothing, so answer with the list as it stands.
            await AlertsHandler._write_alerts(handler, eid)
            return

        handler.mark_dirty(eid)
        if is_new_env:
            broadcast_envs(handler)
        handler.write_json(AlertsHandler._as_list(experiment.get_alerts()))

    @check_auth
    async def get(self):
        eid = self.get_query_argument("eid", default=None)
        await self.wrap_func(self, {"action": "get", "eid": eid})

    @check_auth
    async def post(self):
        await self.wrap_func(self, _decode_json_body(self.request.body))


class HealthHandler(BaseHandler):
    def get(self):
        self.set_header(VERSION_HEADER, VERSION)
        self.write({"status": "ok"})


class InternalHandler(BaseHandler):
    scope = internal.READ

    def allowed(self):
        return internal.is_signed(self.request, self.scope)

    def prepare(self):
        if not self.allowed():
            self.set_status(401)
            self.finish({"error": "This endpoint needs a signed request."})

    def _decode_json_object(self):
        """Decode request body as a JSON object; write 400 and return None on error."""
        try:
            payload = tornado.escape.json_decode(self.request.body or b"{}")
        except (ValueError, RecursionError):
            self.set_status(400)
            self.write({"error": "body must be JSON"})
            return None
        if not isinstance(payload, Mapping):
            self.set_status(400)
            self.write({"error": "body must be a JSON object"})
            return None
        return payload


class ActivityHandler(InternalHandler):
    """Reports who is connected to each workspace this instance currently holds.

    Only ever the instance's own share of them: the proxy hashes each workspace
    onto exactly one instance, so a caller wanting the whole deployment asks every
    instance and concatenates. Carries no environment data or plot contents, only
    counts, but it does name every workspace on the instance, so it is served only
    on the internal port, and only to a request signed with a read key.
    """

    # Registered against the application rather than a state, because it
    # reports on every workspace rather than acting inside one. Named apart from
    # the inherited accessor so it does not collide with that read-only view.
    _manager = None

    def initialize(self, app=None):
        """Take only the workspace manager, not a state to act within.

        This endpoint reports counts and never touches environments or
        rendering, so it has no use for the rest and no reason to fail if one is
        missing.
        """
        self._manager = getattr(app, "workspace_env_manager", None)

    def gather(self, stored=None):
        """Every workspace this instance can say anything about.

        Split out from get so the metrics endpoint reports the same numbers
        rather than collecting them a second way, which is how two endpoints end
        up disagreeing about the same deployment.
        """
        manager = self._manager
        workspaces = {}
        if manager is not None:
            for workspace_id, space in manager.workspace_spaces():
                entry = space.activity()
                entry["workspace_id"] = str(workspace_id)
                workspaces[entry["workspace_id"]] = entry

            # Every instance shares the env volume, so the disk pass also turns up
            # workspaces this instance does not serve. Reporting them is harmless
            # and it is what lets a caller see a workspace nobody has touched since
            # the last restart, which the socket pass alone cannot show.
            if stored is None:
                stored = manager.stored_workspaces()
            for workspace_id, on_disk in stored.items():
                entry = workspaces.setdefault(
                    workspace_id,
                    {
                        "workspace_id": workspace_id,
                        "slug": None,
                        "viewers": 0,
                        "writers": 0,
                        "last_active_at": None,
                        # Zero rather than absent. This instance counts, and a
                        # workspace it has not served since starting has had no
                        # work done on it, which is a real answer. Leaving them
                        # out would say the counters are unavailable, which is
                        # what a caller should be told about an older server.
                        "writes": 0,
                        "broadcasts": 0,
                        "broadcast_bytes": 0,
                        "active_hour": None,
                        "active_minutes_mask": 0,
                    },
                )
                entry["bytes"] = on_disk["bytes"]
                if not entry.get("last_active_at"):
                    entry["last_active_at"] = on_disk["last_active_at"]

        return list(workspaces.values())

    async def stored(self):
        if self._manager is None:
            return {}
        return await self._manager.stored_workspaces_off_loop()

    async def get(self):
        self.write({"workspaces": self.gather(await self.stored())})


class MetricsHandler(ActivityHandler):
    """The same workspace numbers, in the format a Prometheus scrape wants.

    Inherits the gathering rather than repeating it. Like the activity endpoint
    it names every workspace on the instance, so it is served only on the
    internal port. Prometheus cannot sign a request, so a metrics token is
    accepted here as well as a read signature.
    """

    def allowed(self):
        return internal.has_metrics_token(self.request) or super().allowed()

    async def get(self):
        stored = await self.stored()
        samples = [metrics.sample_from_activity(entry) for entry in self.gather(stored)]
        # The version parameter is part of the format's content type. Scrapers
        # accept a bare text/plain, but tools that inspect the header expect it.
        self.set_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.write(metrics.render(samples))


class EvictHandler(InternalHandler):
    """Closes the sockets a workspace still has open on this instance.

    The gateway calls this the moment a workspace is suspended or moved to the
    trash. Without it the refusal only takes effect at the next resolve, and a
    socket already open never resolves again, so a tab that was watching when
    the workspace was switched off carries on watching.

    Served on the internal port only, to a request signed with an admin key: it
    acts on a workspace by name and nothing outside the deployment has any
    business asking for that.
    """

    scope = internal.ADMIN
    _app = None

    def initialize(self, app=None):
        self._app = app

    def post(self):
        payload = self._decode_json_object()
        if payload is None:
            return

        raw_slug = payload.get("workspace_slug")
        if raw_slug is None:
            slug = ""
        elif not isinstance(raw_slug, str):
            self.set_status(400)
            self.write({"error": "workspace_slug must be a string"})
            return
        else:
            slug = raw_slug.strip()
        if not slug:
            self.set_status(400)
            self.write({"error": "workspace_slug is required"})
            return

        raw_reason = payload.get("reason")
        if raw_reason is None:
            reason = None
        elif not isinstance(raw_reason, str):
            self.set_status(400)
            self.write({"error": "reason must be a string"})
            return
        else:
            reason = raw_reason.strip() or None
        evict = getattr(self._app, "evict_workspace", None)
        if evict is None:
            self.set_status(503)
            self.write({"error": "this server has no workspace manager"})
            return

        closed = evict(slug, reason) if reason else evict(slug)
        self.write({"workspace_slug": slug, "closed": closed})


class RetireHandler(InternalHandler):
    """Removes the environments a workspace's plan no longer keeps.

    The gateway decides who is due and how far back their plan reaches, because
    it is the one holding plans and workspaces. This end only knows how to find
    a workspace's aged environments and remove them properly, which is why the
    retention window arrives in the request rather than being configured here.

    Internal, like the other underscore endpoints. It names a workspace and
    deletes work inside it, so it is served on the internal port only, to a
    request signed with an admin key.
    """

    scope = internal.ADMIN
    _app = None

    def initialize(self, app=None):
        self._app = app

    async def post(self):
        payload = self._decode_json_object()
        if payload is None:
            return

        raw_workspace_id = payload.get("workspace_id")
        if raw_workspace_id is None:
            workspace_id = ""
        elif not isinstance(raw_workspace_id, str):
            self.set_status(400)
            self.write({"error": "workspace_id must be a string"})
            return
        else:
            workspace_id = raw_workspace_id.strip()
        if not workspace_id:
            self.set_status(400)
            self.write({"error": "workspace_id is required"})
            return

        older_than_days = payload.get("older_than_days")
        try:
            older_than_days = float(older_than_days)
        except (TypeError, ValueError, OverflowError):
            self.set_status(400)
            self.write({"error": "older_than_days must be a number"})
            return
        if not math.isfinite(older_than_days) or older_than_days <= 0:
            self.set_status(400)
            self.write({"error": "older_than_days must be greater than zero"})
            return

        retire = getattr(self._app, "retire_workspace_off_loop", None)
        if retire is None:
            self.set_status(503)
            self.write({"error": "this server has no workspace manager"})
            return

        try:
            answer = await retire(
                workspace_id,
                older_than_days,
                dry_run=bool(payload.get("dry_run", True)),
            )
        except ValueError:
            self.set_status(400)
            self.write({"error": "invalid workspace id"})
            return
        self.write(answer)


class DropHandler(InternalHandler):
    """Removes a whole workspace from this instance, files included.

    Called by the gateway once a workspace's rows are gone for good: emptied
    from the trash, or taken with a deleted account. Internal like the other
    underscore endpoints: served on the internal port only, to a request signed
    with an admin key.
    """

    scope = internal.ADMIN
    _app = None

    def initialize(self, app=None):
        self._app = app

    async def post(self):
        payload = self._decode_json_object()
        if payload is None:
            return

        workspace_id = payload.get("workspace_id")
        if workspace_id is not None and not isinstance(workspace_id, str):
            self.set_status(400)
            self.write({"error": "workspace_id must be a string"})
            return

        drop = getattr(self._app, "drop_workspace", None)
        if drop is None:
            self.set_status(503)
            self.write({"error": "this server has no workspace manager"})
            return

        try:
            answer, pending = drop(workspace_id)
        except ValueError:
            self.set_status(400)
            self.write({"error": "workspace_id is not a workspace id"})
            return

        freed = await asyncio.wrap_future(pending)
        answer["removed"] = freed is not None
        answer["bytes"] = freed or 0
        self.write(answer)
