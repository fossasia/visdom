#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""
``POST /restore_run`` -- the server-side counterpart to ``Visdom.restore_run``
(see ``visdom.tracking.restore``). Reads a tracked run's recorded files and
replays its plots directly into this server's own state, without needing a
Python client in between.
"""

import asyncio
import json
import os
from typing import Optional

import tornado.escape
import tornado.web

from visdom.server.handlers.base_handlers import BaseHandler
from visdom.tracking.core import DEFAULT_OUT_DIR
from visdom.tracking.restore import (
    SUPPORTED_REPLAY_ENDPOINTS,
    RunRestoreError,
    _iter_calls_from_event,
    default_target_eid,
    iter_run_events,
    load_run_file,
    resolve_run_events_path,
    resolve_under_root,
    retarget_calls,
    run_event_consistency_warning,
    validate_calls_for_replay,
    validate_delay,
)
from visdom.utils.server_utils import (
    LazyEnvData,
    broadcast_envs,
    check_auth,
    check_readonly_message,
    ensure_env_loaded,
    escape_eid,
    hold_envs,
    run_on_storage_executor,
    save_env_off_loop,
    watch_env_deletes,
)

#: Root directory for run files. Override with ``VISDOM_TRACKING_DIR``.
TRACKING_ROOT = os.environ.get("VISDOM_TRACKING_DIR", os.path.abspath(DEFAULT_OUT_DIR))

#: Maximum delay between calls. Override with
#: ``VISDOM_MAX_RESTORE_DELAY_SECONDS``.
MAX_DELAY_SECONDS = float(os.environ.get("VISDOM_MAX_RESTORE_DELAY_SECONDS", "60"))

#: Maximum calls per request. Override with ``VISDOM_MAX_RESTORE_CALLS``.
MAX_RESTORE_CALLS = int(os.environ.get("VISDOM_MAX_RESTORE_CALLS", "20000"))

#: Maximum size of each run file. Override with
#: ``VISDOM_MAX_RESTORE_FILE_BYTES``.
MAX_RESTORE_FILE_BYTES = int(
    os.environ.get("VISDOM_MAX_RESTORE_FILE_BYTES", str(256 * 1024 * 1024))
)

#: Maximum total pacing time per request. Override with
#: ``VISDOM_MAX_RESTORE_TOTAL_SECONDS``.
MAX_TOTAL_REPLAY_SECONDS = float(
    os.environ.get("VISDOM_MAX_RESTORE_TOTAL_SECONDS", str(15 * 60))
)


class _CaptureHandler:
    """Absorb dispatch responses while forwarding state to the real handler.

    Restore dispatches many calls in one request, so each call's response
    must not finish the HTTP response.
    """

    def __init__(self, handler):
        self._handler = handler
        self.status_code = 200
        self.written = []

    def __getattr__(self, name):
        return getattr(self._handler, name)

    def write(self, chunk):
        self.written.append(chunk)

    def write_text(self, body):
        self.written.append(body)

    def write_json(self, payload):
        self.written.append(payload)

    def set_status(self, status_code, reason=None):
        self.status_code = status_code

    def get_status(self):
        return self.status_code

    def reset(self):
        """Clear the prior dispatch response before handling another call."""
        self.status_code = 200
        self.written.clear()


async def _replay_calls_paced(calls, send, delay=None, *, check_target):
    """Replay calls with async delays so the Tornado loop stays responsive."""
    delay = validate_delay(delay)
    errors = []
    replayed = 0
    last_index = len(calls) - 1
    for index, call in enumerate(calls):
        check_target()
        # Calls are validated up front. Await each dispatch so the next append
        # sees the pane published by the preceding archive write.
        msg, endpoint = call["msg"], call["endpoint"]
        try:
            await send(msg, endpoint)
        except _RunTargetChangedError:
            raise
        except Exception as exc:
            errors.append(
                f"{endpoint} (win={msg['win']!r}) failed: {type(exc).__name__}: {exc}"
            )
        else:
            replayed += 1
        check_target()
        if delay and index < last_index:
            await asyncio.sleep(delay)
    return {
        "total": len(calls),
        "replayed": replayed,
        "failed": len(errors),
        "errors": errors,
    }


class _RunTooLargeError(RunRestoreError):
    """Raised when a run exceeds the endpoint's size or call limit."""


class _RunWorkspaceMismatchError(RunRestoreError):
    """Raised when a run belongs to a different workspace."""


class _RunTargetChangedError(RunRestoreError):
    """Raised when the target environment is deleted or replaced during replay."""


def _check_run_workspace_ownership(
    metadata: dict, workspace_slug: Optional[str]
) -> None:
    """Reject runs owned by another workspace before reading event data.

    Unscoped requests skip this check. Scoped requests require a recorded
    workspace match; runs without one are refused.
    """
    if workspace_slug is None:
        return
    if metadata.get("workspace") != workspace_slug:
        raise _RunWorkspaceMismatchError("run does not belong to the current workspace")


def _check_file_size(path: str, max_bytes: int, label: str) -> None:
    """Reject files larger than ``max_bytes`` before reading them."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return
    if size > max_bytes:
        raise _RunTooLargeError(
            "{0} {1!r} is {2} bytes, over this server's limit of {3}; "
            "set VISDOM_MAX_RESTORE_FILE_BYTES to raise it".format(
                label, path, size, max_bytes
            )
        )


def _load_calls_bounded(json_path, max_calls, max_bytes, workspace_slug):
    """Load replay calls off-loop while enforcing size, count, and ownership limits.

    Check metadata size and ownership before reading the events file, then
    stream events and stop when the call limit is exceeded. Return metadata,
    event count, and calls.
    """
    _check_file_size(json_path, max_bytes, "run file")
    metadata = load_run_file(json_path)
    _check_run_workspace_ownership(metadata, workspace_slug)
    events_path = resolve_run_events_path(json_path, metadata)
    if events_path is not None:
        _check_file_size(events_path, max_bytes, "events file")
    calls = []
    event_count = 0
    for event in iter_run_events(json_path, metadata):
        event_count += 1
        for call in _iter_calls_from_event(event):
            calls.append(call)
            if len(calls) > max_calls:
                raise _RunTooLargeError(
                    "{0!r} has more than {1} recorded calls, over this "
                    "server's limit; set VISDOM_MAX_RESTORE_CALLS to raise "
                    "it".format(json_path, max_calls)
                )
    return metadata, event_count, calls


def _validate_calls_for_server_replay(calls):
    """Validate call endpoints and required fields before dispatch.

    This prevents a malformed later call from being discovered only after
    earlier calls have already changed the target environment. Semantic
    errors that pass these structural checks are reported during dispatch.
    """
    validate_calls_for_replay(calls)
    for index, call in enumerate(calls):
        endpoint = call.get("endpoint")
        msg = call.get("msg")
        if (
            not isinstance(msg, dict)
            or not isinstance(msg.get("win"), str)
            or not msg.get("win")
        ):
            raise RunRestoreError(
                "recorded call {0} is missing a valid window id".format(index)
            )
        if endpoint == "events":
            data = msg.get("data")
            if (
                not isinstance(data, list)
                or not data
                or not isinstance(data[0], dict)
                or "type" not in data[0]
            ):
                raise RunRestoreError(
                    "recorded call {0} is missing valid plot data".format(index)
                )
        elif endpoint == "update":
            # Match UpdateHandler's checks before any calls are dispatched.
            if "data" not in msg and "layout" not in msg and "opts" not in msg:
                raise RunRestoreError(
                    "recorded call {0} (update) has none of data, layout, "
                    "or opts".format(index)
                )
            if "data" not in msg and msg.get("append"):
                raise RunRestoreError(
                    "recorded call {0} (update) has append set but no "
                    "data".format(index)
                )
            for key in ("layout_create", "opts_create"):
                if not isinstance(msg.get(key, {}), dict):
                    raise RunRestoreError(
                        "recorded call {0} (update) has a non-object "
                        "{1}".format(index, key)
                    )


class RestoreRunHandler(BaseHandler):
    """Replay recorded plots from a run file."""

    @check_auth
    @check_readonly_message(
        "Restoring a run is disabled while the server is in readonly mode"
    )
    async def post(self):
        try:
            args = tornado.escape.json_decode(
                tornado.escape.to_basestring(self.request.body)
            )
        except (ValueError, UnicodeDecodeError):
            self.set_status(400)
            self.write_json({"error": "request body must be JSON"})
            return
        if not isinstance(args, dict):
            self.set_status(400)
            self.write_json({"error": "request body must be a JSON object"})
            return

        rel_path = args.get("path")
        if not rel_path or not isinstance(rel_path, str):
            self.set_status(400)
            self.write_json({"error": "missing required field: path"})
            return

        try:
            delay = validate_delay(args.get("delay"))
        except ValueError as e:
            self.set_status(400)
            self.write_json({"error": str(e)})
            return
        if delay is not None and delay > MAX_DELAY_SECONDS:
            self.set_status(400)
            self.write_json(
                {
                    "error": (
                        "delay must be <= {0!r} seconds on this endpoint, "
                        "got {1!r}".format(MAX_DELAY_SECONDS, delay)
                    )
                }
            )
            return

        eid = args.get("eid")
        if eid is not None and not isinstance(eid, str):
            self.set_status(400)
            self.write_json({"error": "eid must be a string, got {0!r}".format(eid)})
            return

        try:
            json_path = resolve_under_root(TRACKING_ROOT, rel_path)
        except RunRestoreError as e:
            self.set_status(400)
            self.write_json({"error": str(e)})
            return

        if not os.path.isfile(json_path):
            self.set_status(404)
            self.write_json({"error": "no run file found at {0!r}".format(rel_path)})
            return

        try:
            metadata, event_count, calls = await run_on_storage_executor(
                self,
                _load_calls_bounded,
                json_path,
                MAX_RESTORE_CALLS,
                MAX_RESTORE_FILE_BYTES,
                self.workspace_slug,
            )
        except _RunWorkspaceMismatchError:
            # Do not reveal whether another workspace owns this run.
            self.set_status(404)
            self.write_json({"error": "no run file found at {0!r}".format(rel_path)})
            return
        except _RunTooLargeError as e:
            self.set_status(413)
            self.write_json({"error": str(e)})
            return
        except RunRestoreError as e:
            self.set_status(400)
            self.write_json({"error": str(e)})
            return

        if not calls:
            self.set_status(422)
            self.write_json(
                {
                    "error": (
                        "{0!r} has no replayable plot data recorded. Only "
                        "runs tracked with RunTracker(..., record_data=True) "
                        "capture what restore_run needs.".format(rel_path)
                    )
                }
            )
            return

        if delay and len(calls) > 1:
            total_replay_seconds = (len(calls) - 1) * delay
            if total_replay_seconds > MAX_TOTAL_REPLAY_SECONDS:
                self.set_status(400)
                self.write_json(
                    {
                        "error": (
                            "replaying {0} calls with delay={1!r} would take "
                            "about {2:.0f}s total, over this server's limit "
                            "of {3:.0f}s; set VISDOM_MAX_RESTORE_TOTAL_SECONDS "
                            "to raise it, or request fewer calls/a shorter "
                            "delay".format(
                                len(calls),
                                delay,
                                total_replay_seconds,
                                MAX_TOTAL_REPLAY_SECONDS,
                            )
                        )
                    }
                )
                return

        try:
            _validate_calls_for_server_replay(calls)
        except RunRestoreError as e:
            self.set_status(422)
            self.write_json({"error": str(e)})
            return

        eid = escape_eid(eid or default_target_eid(calls, metadata, None))
        calls = retarget_calls(calls, eid)

        try:
            # A paced replay yields to other requests. Keep the watch even
            # after a delete completes so subsequent calls cannot resurrect it.
            with watch_env_deletes(self, eid) as delete_watch, hold_envs(self, [eid]):
                target = self.state.get(eid)
                # /win_data can replace all panes without replacing the env.
                panes = None
                # Read the marker without materialising a cold env on the loop.
                pane_revision = (
                    target.pane_map_revision
                    if isinstance(target, LazyEnvData)
                    else None
                )

                def check_target():
                    if delete_watch.deleted:
                        raise _RunTargetChangedError(
                            "target environment was deleted during replay"
                        )
                    if (
                        self.state.get(eid) is not target
                        or (
                            pane_revision is not None
                            and target.pane_map_revision != pane_revision
                        )
                        or (panes is not None and target["jsons"] is not panes)
                    ):
                        raise _RunTargetChangedError(
                            "target environment was replaced during replay"
                        )

                async def dispatch(msg, endpoint):
                    nonlocal target, panes
                    try:
                        response = await self._dispatch_call(
                            capture, msg, endpoint, eid, check_target
                        )
                    except _RunTargetChangedError:
                        raise
                    except Exception:
                        # A synchronous rejection can still create an empty env.
                        # An async failure with no response cannot claim one.
                        if target is None and capture.written:
                            target = self.state.get(eid)
                            if target is not None:
                                panes = target["jsons"]
                        else:
                            check_target()
                        raise
                    if target is None:
                        target = self.state.get(eid)
                        if target is not None:
                            panes = target["jsons"]
                    return response

                await ensure_env_loaded(self, eid)
                check_target()
                if target is not None:
                    panes = target["jsons"]
                capture = _CaptureHandler(self)
                summary = await _replay_calls_paced(
                    calls,
                    dispatch,
                    delay=delay,
                    check_target=check_target,
                )
                check_target()
                if target is not None:
                    await save_env_off_loop(self, eid)
                    check_target()
        except _RunTargetChangedError as e:
            self.set_status(409)
            self.write_json({"error": str(e), "eid": eid})
            return
        broadcast_envs(self)

        summary.update(
            {
                "run_id": metadata.get("run_id"),
                "name": metadata.get("name"),
                "status": metadata.get("status"),
                "eid": eid,
                "warning": run_event_consistency_warning(metadata, event_count),
            }
        )
        self.write_json(summary)

    async def _dispatch_call(self, capture, msg, endpoint, eid, check_target):
        """Dispatch one captured call through the normal server handlers."""
        from visdom.server.handlers.web_handlers import PostHandler, UpdateHandler

        capture.reset()
        msg = dict(msg, eid=eid)
        dispatcher = {"events": PostHandler, "update": UpdateHandler}[endpoint]
        await dispatcher.dispatch(capture, msg, eid, check_target=check_target)

        expected_win = msg.get("win")
        response = capture.written[-1] if capture.written else None
        if capture.status_code >= 400 or response != expected_win:
            raise RuntimeError(
                "replayed {0} for window {1!r} was rejected ({2}): {3}".format(
                    endpoint, expected_win, capture.status_code, capture.written
                )
            )
        return response
