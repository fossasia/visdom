#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""
Handlers for the different types of socket events. Mostly handles parsing and
processing the web events themselves and interfacing with the server as
necessary, but defers underlying manipulations of the server's data to
the data_model itself.
"""

import json
import logging
import time
import types
from collections import deque
from collections.abc import Mapping
from enum import Enum

import tornado.ioloop
import tornado.escape
import tornado.web
from visdom.server.handlers.base_handlers import (
    BaseWebSocketHandler,
    BaseHandler,
    _decode_json_body,
)
from visdom.server.workspace_manager import WorkspaceAuthError
from visdom.server import scalar_history
from visdom.utils.shared_utils import get_new_window_id, get_rand_id, NanSafeEncoder
from visdom.utils.server_utils import (
    check_auth,
    broadcast_envs,
    send_to_sources,
    broadcast,
    count_deleted_off_loop,
    delete_env_off_loop,
    ensure_env_loaded,
    escape_eid,
    hold_envs,
    metadata_write_lock,
    push_deleted_off_loop,
    pop_deleted_off_loop,
    broadcast_undo_state,
    notify,
    fire_and_forget_save_all,
    save_env_off_loop,
    save_layouts_off_loop,
    snapshot_env,
)
from visdom.experiments import retarget_experiment

# RFC 6455 close codes, so a denied client can tell refusal from a dropped link.
WS_POLICY_VIOLATION = 1008
WS_TRY_AGAIN_LATER = 1013
WS_REASON_BYTES = 123

POLL_QUEUE_OVERFLOW = "Polling queue limit exceeded"


def _message_size(msg):
    """Return the approximate wire byte size of a queued polling message."""
    if isinstance(msg, (bytes, bytearray)):
        return len(msg)
    if not isinstance(msg, str):
        msg = str(msg)
    return len(msg) if msg.isascii() else len(msg.encode("utf-8"))


STORAGE_LIMITED_CMDS = (
    "save",
    "save_all",
    "save_layouts",
    "undo",
    "layout_item_update",
    "update_plot_layout",
    "update_comment",
)
STORAGE_LIMITED_TABLE_OPS = ("edit_cell", "edit_header", "add_row", "add_col")

# TODO move the logic that actually parses environments and layouts to
# new classes in the data_model folder.
# TODO Try to standardize the code between the client-server and
# visdom-server socket edges.


# ============== #
# About & Naming #
# ============== #

# 1. *Handler- & *Wrap-classes are intended to have the same functionality
#   - *Handler (e.g. VisSocketHandler) use WebSockets
#   - *Wrap (e.g. VisSocketWrap) use polling-based connections instead
#   - *Wrapper (e.g. VisSocketWrapper) is just a helper class for the respective *Wrap-class
#     to process the current state (instead of the state at the time of polling)
# 2. VisSocket* classes (VisSocketHandler, VisSocketWrap & VisSocketWrapper)
#   Their goal is to register clients with write access of actual data.
# 3. Socket* classes (SocketHandler, SocketWrap & SocketWrapper)
#   Their goal is to register clients with read access of data.
#   Write access is limited to data and view organization (i.e. layout settings, env removal and env saving)


def close_reason(message):
    return message.encode("utf-8")[:WS_REASON_BYTES].decode("utf-8", "ignore")


def _decode_socket_message(message):
    try:
        msg = tornado.escape.json_decode(tornado.escape.to_basestring(message))
    except (TypeError, ValueError, UnicodeDecodeError, RecursionError):
        logging.warning("ignoring malformed socket message")
        return None
    if not isinstance(msg, dict):
        logging.warning("ignoring non-object socket message")
        return None
    return msg


class AnySocketHandlerOrWrapper(BaseWebSocketHandler):
    def __init__(self, *args, **kwargs):
        self.polling = False
        super().__init__(*args, **kwargs)

    def open(self, register_to="sources"):
        self.sid = get_rand_id()
        # Scope this socket to its workspace before it registers, so its env list
        # and every broadcast it sends/receives stay within that workspace.
        try:
            resolved = self.resolve_workspace()
        except WorkspaceAuthError as exc:
            code = WS_TRY_AGAIN_LATER if exc.status_code >= 500 else WS_POLICY_VIOLATION
            self.refusal = exc.message
            self.close(code, close_reason(exc.message))
            return False
        if resolved is not None:
            workspace_id, self.workspace_role = resolved
            self.bind_workspace(workspace_id)
        register_list = self.sources if register_to == "sources" else self.subs
        if self not in list(register_list.values()):
            self.eid = "main"
            register_list[self.sid] = self
        return True

    def broadcast_layouts(self, target_subs=None):
        """Push the saved layouts to subscribers.

        Lives on the base class because ``save_layouts`` is handled here, for
        every kind of socket: a source connection sending it used to reach an
        override that only subscriber sockets had, and raise ``ValueError`` out
        of the message loop. Layouts are a view concern either way, so the
        recipients are always the subscribers.
        """
        if target_subs is None:
            target_subs = self.subs.values()
        # Materialized before the emptiness check: a generator is truthy even
        # when it yields nothing, so checking it as handed over would let an
        # empty broadcast pay for the encode below and only then discover it
        # has no recipients.
        target_subs = list(target_subs)
        if not target_subs:
            return
        # Built once rather than once per subscriber. ``initialize`` calls this
        # with no argument, so every new connection sends the layouts to every
        # subscriber already registered: encoding per recipient made opening the
        # Nth tab re-encode the layouts for the N-1 tabs whose layouts had not
        # changed. (``open`` sends to ``[self]`` and was never the problem.)
        message = json.dumps(
            {"command": "layout_update", "data": self.server_state.get_layouts()},
            cls=NanSafeEncoder,
        )
        for sub in target_subs:
            sub.write_message(message)

    async def on_message(self, message):
        """Dispatch one socket command, keeping its disk work off the loop.

        Tornado awaits a coroutine ``on_message`` before it reads the next
        frame from the same connection, so commands still land one after the
        other in the order the client sent them -- only now a save or an undo
        yields the loop to everyone else while the file is being written.
        """
        logging.info(f"from visdom client: {message}")
        msg = _decode_socket_message(message)
        if msg is None:
            return

        cmd = msg.get("cmd")
        if self.readonly:
            return
        refusal = (
            self.storage_refusal()
            if (
                cmd in STORAGE_LIMITED_CMDS
                or (cmd == "table_edit" and msg.get("op") in STORAGE_LIMITED_TABLE_OPS)
            )
            else None
        )
        if refusal:
            notify(self, refusal, type="error", target_subs=[self])
            refused_data = {
                "cmd": cmd,
                "eid": msg.get("eid"),
                "win": msg.get("win"),
                "op": msg.get("op"),
            }
            seq = msg.get("seq")
            if isinstance(seq, int) and not isinstance(seq, bool):
                refused_data["seq"] = seq
            if cmd == "save":
                refused_data["prev_eid"] = msg.get("prev_eid")
                raw_eid = msg.get("eid")
                escaped_eid = escape_eid(raw_eid) if isinstance(raw_eid, str) else None
                refused_data["env_exists"] = bool(
                    escaped_eid and escaped_eid in self.state
                )
                if escaped_eid is not None:
                    refused_data["canonical_eid"] = escaped_eid
            elif cmd == "table_edit":
                payload = msg.get("data")
                if isinstance(payload, dict):
                    for field in ("row", "col"):
                        val = payload.get(field)
                        if isinstance(val, int) and not isinstance(val, bool):
                            refused_data[field] = val
                        elif isinstance(val, str):
                            try:
                                refused_data[field] = int(val)
                            except ValueError:
                                pass
            elif cmd == "layout_item_update":
                raw_eid = msg.get("eid")
                raw_win = msg.get("win")
                escaped_eid = (
                    escape_eid(raw_eid) if isinstance(raw_eid, str) else raw_eid
                )
                if (
                    isinstance(escaped_eid, str)
                    and escaped_eid in self.state
                    and isinstance(raw_win, (str, int, float))
                    and not isinstance(raw_win, bool)
                ):
                    try:
                        env_state = await ensure_env_loaded(self, escaped_eid)
                    except ValueError as err:
                        logging.warning(
                            "layout_item_update: env %r could not be loaded"
                            " for refusal (%s), sending refusal without item",
                            escaped_eid,
                            err,
                        )
                        env_state = None
                    if (
                        env_state is not None
                        and isinstance(env_state["reload"], dict)
                        and raw_win in env_state["reload"]
                    ):
                        refused_data["item"] = env_state["reload"][raw_win]
            self.write_message(
                json.dumps(
                    {"command": "storage_refused", "data": refused_data},
                    cls=NanSafeEncoder,
                )
            )
            if cmd == "save_layouts":
                if self.server_state.get_layouts():
                    self.broadcast_layouts(target_subs=[self])
                else:
                    self.write_message(
                        json.dumps(
                            {"command": "layout_update", "data": "{}"},
                            cls=NanSafeEncoder,
                        )
                    )
            return

        elif cmd == "close":
            if "data" in msg and "eid" in msg:
                logging.info(f"closing window {msg['data']}")
                eid = escape_eid(msg["eid"])
                # One pop, under the escaped id. Popping a second time under the
                # raw id used to blank out p_data before the event was built, so
                # sources always saw pane_data: None -- and when the raw id was
                # not itself a key in state, the lookup returned None and the
                # close was never announced at all.
                env = await scalar_history.settled_env(self, eid, msg["data"])
                if env is None:
                    return
                with hold_envs(self, [eid]):
                    p_data = env["jsons"].pop(msg["data"], None)
                    if p_data is not None:
                        undo_count = await push_deleted_off_loop(
                            self, eid, msg["data"], p_data
                        )
                    else:
                        # Closing a pane that is already gone still reports the
                        # depth, and reading it here would put the file back on the
                        # loop the push it replaces was just taken off.
                        undo_count = await count_deleted_off_loop(self, eid)
                if self.state.get(eid) is not env:
                    # A delete_env landed while the undo stack was being
                    # written. The env this close belongs to is gone -- along
                    # with the files behind the depth just read -- so there is
                    # nothing left to mark for saving or to announce.
                    return
                if p_data is not None:
                    self.mark_dirty(eid)
                event = {
                    "event_type": "close",
                    "target": msg["data"],
                    "eid": eid,
                    "pane_data": p_data,
                }
                send_to_sources(self, event)
                broadcast_undo_state(self, eid, self.storage, undo_count)

        elif cmd == "undo":
            if "eid" in msg:
                eid = escape_eid(msg["eid"])
                env_before = await ensure_env_loaded(self, eid)
                if env_before is None:
                    return
                with hold_envs(self, [eid]):
                    popped, undo_count = await pop_deleted_off_loop(self, eid)
                if self.state.get(eid) is not env_before:
                    # delete_env ran while the stack was being popped; putting
                    # the pane back would have raised on an env that is no
                    # longer in ``state``, or restored it into its replacement.
                    return
                if popped:
                    win_id, p_data = popped
                    env = self.state[eid]["jsons"]
                    if win_id in env:
                        # A window was created under this id since the close,
                        # usually by an append to it. Restoring over it would
                        # lose that window, so the pane comes back under a new id.
                        win_id = p_data["id"] = get_new_window_id()
                    max_i = max((p.get("i", -1) for p in env.values()), default=-1)
                    p_data["i"] = max_i + 1
                    env[win_id] = p_data
                    broadcast_msg = dict(p_data)
                    broadcast_msg["eid"] = eid
                    broadcast(
                        self,
                        json.dumps(broadcast_msg, cls=NanSafeEncoder),
                        eid,
                    )
                    self.mark_dirty(eid)
                broadcast_undo_state(self, eid, self.storage, undo_count)

        elif cmd == "save":
            # save localStorage window metadata
            if "data" in msg and "eid" in msg:
                msg["eid"] = escape_eid(msg["eid"])
                if not isinstance(msg["data"], Mapping):
                    # Saved as the env's ``reload``, which every reader of the
                    # env assumes is an object.
                    logging.warning(
                        f"save: layout for env {msg['eid']!r} is not an object,"
                        " dropping save"
                    )
                    notify(
                        self,
                        f"Environment '{msg['eid']}' was not saved: its layout"
                        " is not an object.",
                        type="error",
                        target_subs=[self],
                    )
                    return
                prev_eid = escape_eid(msg["prev_eid"]) if msg.get("prev_eid") else None
                if prev_eid not in self.state:
                    return
                # Saving under a new eid clones the env, metadata blob and all,
                # so retarget the copy rather than leave it recording the env
                # it was cloned from. The source is read off the loop first:
                # copying a cold env carries its source's id rather than its
                # data, and the retarget below would then reach for the file
                # from here, on the loop. It waits for a pending metadata save,
                # so a change that is rolled back is not cloned.
                async with metadata_write_lock(self, prev_eid):
                    source = await scalar_history.settled_env(self, prev_eid)
                    if source is None:
                        # the env being saved under a new id was deleted while
                        # it was being read; there is nothing left to copy.
                        return
                    if prev_eid != msg["eid"]:
                        source = snapshot_env(source)
                        scalar_history.detach(source["jsons"])
                    self.state[msg["eid"]] = retarget_experiment(source, msg["eid"])
                self.state[msg["eid"]]["reload"] = msg["data"]
                self.eid = msg["eid"]
                await save_env_off_loop(self, self.eid)

        elif cmd == "save_all":
            fire_and_forget_save_all(self)

        elif cmd == "delete_env":
            if "eid" in msg:
                eid = escape_eid(msg["eid"])
                if eid == "main":
                    return
                logging.info(f"closing environment {eid}")
                self.state.pop(eid, None)
                removal = delete_env_off_loop(self, eid)
                broadcast_envs(self)
                # subscribers hear about the shorter env list at once, but the
                # command is not finished until the files are gone: the polling
                # bridge answers by returning from here, and a client told the
                # env was deleted must not find it on the next listing.
                await removal

        elif cmd == "save_layouts":
            if "data" in msg:
                layouts = msg.get("data")
                if not isinstance(layouts, str):
                    logging.warning(
                        f"save_layouts: expected str payload, got"
                        f" {type(layouts).__name__!r}, dropping save"
                    )
                    notify(
                        self,
                        "Layouts were not saved: layout data must be a string.",
                        type="error",
                        target_subs=[self],
                    )
                    return
                try:
                    await save_layouts_off_loop(self, layouts)
                except Exception as exc:
                    logging.error(f"save_layouts: failed to save layouts: {exc}")
                    notify(
                        self,
                        "Layouts could not be saved due to a storage error.",
                        type="error",
                        target_subs=[self],
                    )
                    return
                self.server_state.set_layouts(layouts)
                self.broadcast_layouts()

        elif cmd == "forward_to_vis":
            packet = msg.get("data")
            if not isinstance(packet, dict):
                logging.warning(
                    f"forward_to_vis: expected dict payload, got {type(packet).__name__!r}, dropping event"
                )
                return
            eid = packet.get("eid")
            target = packet.get("target")
            if eid is None or target is None:
                logging.warning(
                    f"forward_to_vis: malformed packet (eid={eid!r},"
                    f" target={target!r}), dropping event"
                )
                return
            environment = self.state.get(eid)
            if environment is None:
                logging.warning(
                    f"forward_to_vis: env {eid!r} not found, dropping event"
                )
                notify(
                    self,
                    f"Environment '{eid}' not found.",
                    type="warning",
                    target_subs=[self],
                )
                return
            if packet.get("pane_data") is not False:
                environment = await ensure_env_loaded(self, eid)
                if environment is None:
                    return
                pane = environment["jsons"].get(target)
                if pane is None:
                    logging.warning(
                        f"forward_to_vis: pane {target!r} not found"
                        f" in env {eid!r}, dropping event"
                    )
                    notify(
                        self,
                        f"Pane '{target}' not found in environment '{eid}'.",
                        type="warning",
                        target_subs=[self],
                    )
                    return
                packet["pane_data"] = pane
            send_to_sources(self, msg.get("data"))

        elif cmd == "layout_item_update":
            eid = msg.get("eid")
            win = msg.get("win")
            if eid is None or win is None or eid not in self.state:
                logging.warning(
                    f"layout_item_update: env {eid!r} or win {win!r}"
                    f" not found, dropping event"
                )
                return
            environment = await ensure_env_loaded(self, eid)
            if environment is None:
                return
            environment["reload"][win] = msg.get("data")
            self.mark_dirty(eid)

        elif cmd == "update_plot_layout":
            eid = msg.get("eid")
            win = msg.get("win")
            frame = msg.get("frame")
            patch = msg.get("data")
            if eid is None or win is None or eid not in self.state:
                logging.warning(
                    f"update_plot_layout: env {eid!r} or win {win!r}"
                    f" not found, dropping event"
                )
                return
            if not isinstance(patch, dict):
                logging.warning(
                    f"update_plot_layout: expected dict patch, got"
                    f" {type(patch).__name__!r}, dropping event"
                )
                return

            environment = await scalar_history.settled_env(self, eid, win)
            if environment is None:
                return
            env = environment["jsons"]
            if win not in env:
                logging.warning(
                    f"update_plot_layout: pane {win!r} not found"
                    f" in env {eid!r}, dropping event"
                )
                return

            p = env[win]

            if p.get("type") == "plot_history":
                content_list = p.get("content")
                # The range check has to come after a type check: a string or
                # list frame from a client otherwise raises TypeError out of the
                # message loop. bool is excluded because True would index as 1.
                if (
                    not isinstance(content_list, list)
                    or not isinstance(frame, int)
                    or isinstance(frame, bool)
                    or not (0 <= frame < len(content_list))
                ):
                    logging.warning(
                        f"update_plot_layout: invalid frame {frame!r}"
                        f" for plot_history pane {win!r}, dropping event"
                    )
                    return
                layout = content_list[frame].setdefault("layout", {})
            else:
                content = p.get("content")
                if not isinstance(content, dict):
                    logging.warning(
                        f"update_plot_layout: pane {win!r} has no plot"
                        f" content, dropping event"
                    )
                    return
                layout = content.setdefault("layout", {})

            layout.update(patch)
            p["version"] = p.get("version", 1) + 1
            p["contentID"] = get_rand_id()

            if p.get("type") == "plot_history":
                layout_path = f"/content/{frame}/layout"
            else:
                layout_path = "/content/layout"

            diff_packet = [
                {"op": "add", "path": layout_path, "value": layout},
                {"op": "replace", "path": "/version", "value": p["version"]},
                {"op": "replace", "path": "/contentID", "value": p["contentID"]},
            ]
            broadcast_packet = {
                "command": "window_update",
                "win": win,
                "eid": eid,
                "content": diff_packet,
                "version": p["version"],
            }
            broadcast(self, json.dumps(broadcast_packet, cls=NanSafeEncoder), eid)
            self.mark_dirty(eid)

        elif cmd == "update_comment":
            if self.readonly:
                logging.warning("update_comment: rejected, server is in readonly mode")
                return

            eid = msg.get("eid")
            win = msg.get("win")
            comment = msg.get("data")
            if eid is None or win is None or eid not in self.state:
                logging.warning(
                    f"update_comment: env {eid!r} or win {win!r}"
                    f" not found, dropping event"
                )
                return
            if not isinstance(comment, str):
                logging.warning(
                    f"update_comment: expected str data, got"
                    f" {type(comment).__name__!r}, dropping event"
                )
                return

            environment = await scalar_history.settled_env(self, eid, win)
            if environment is None:
                return
            env = environment["jsons"]
            if win not in env:
                logging.warning(
                    f"update_comment: pane {win!r} not found"
                    f" in env {eid!r}, dropping event"
                )
                return

            p = env[win]
            p["comment"] = comment
            p["version"] = p.get("version", 1) + 1

            diff_packet = [
                {"op": "add", "path": "/comment", "value": comment},
                {"op": "replace", "path": "/version", "value": p["version"]},
            ]
            broadcast_packet = {
                "command": "window_update",
                "win": win,
                "eid": eid,
                "content": diff_packet,
                "version": p["version"],
            }
            broadcast(self, json.dumps(broadcast_packet, cls=NanSafeEncoder), eid)
            self.mark_dirty(eid)

        elif cmd == "table_edit":
            if self.readonly:
                logging.warning("table_edit: rejected, server is in readonly mode")
                return

            eid = msg.get("eid")
            win = msg.get("win")
            op = msg.get("op")
            payload = msg.get("data")
            if eid is None or win is None or eid not in self.state:
                logging.warning(
                    f"table_edit: env {eid!r} or win {win!r}"
                    f" not found, dropping event"
                )
                return
            if not isinstance(payload, dict):
                logging.warning(
                    f"table_edit: expected dict data, got"
                    f" {type(payload).__name__!r}, dropping event"
                )
                return

            environment = await ensure_env_loaded(self, eid)
            if environment is None:
                return
            env = environment["jsons"]
            p = env.get(win)
            if p is None or p.get("type") != "table":
                logging.warning(
                    f"table_edit: pane {win!r} not found or not a table"
                    f" pane in env {eid!r}, dropping event"
                )
                return
            if p.get("editable") is False:
                logging.warning(
                    f"table_edit: pane {win!r} is read-only, dropping event"
                )
                return

            content = p.get("content")
            if (
                not isinstance(content, dict)
                or not isinstance(content.get("headers"), list)
                or not isinstance(content.get("rows"), list)
            ):
                logging.warning(
                    f"table_edit: pane {win!r} has malformed table content,"
                    f" dropping event"
                )
                return
            headers, rows = content["headers"], content["rows"]

            if (
                not isinstance(headers, list)
                or not isinstance(rows, list)
                or not all(isinstance(r, list) for r in rows)
            ):
                logging.warning(
                    f"table_edit: pane {win!r} has non-list headers/rows, dropping event"
                )
                return

            def _as_int(v):
                if isinstance(v, bool):
                    return None
                if isinstance(v, int):
                    return v
                if isinstance(v, str):
                    try:
                        return int(v)
                    except ValueError:
                        return None
                return None

            patch = []

            if op == "edit_cell":
                r, c = _as_int(payload.get("row")), _as_int(payload.get("col"))
                value = payload.get("value")
                if (
                    r is None
                    or c is None
                    or not (0 <= r < len(rows))
                    or not isinstance(rows[r], list)
                    or not (0 <= c < len(headers))
                    or not (0 <= c < len(rows[r]))
                ):
                    logging.warning(
                        f"table_edit: edit_cell out of range (row={r}, "
                        f"col={c}, row_len={len(rows[r]) if r is not None and 0 <= r < len(rows) else 'n/a'}), "
                        f"dropping event"
                    )
                    return
                rows[r][c] = value
                patch = [
                    {"op": "replace", "path": f"/content/rows/{r}/{c}", "value": value}
                ]

            elif op == "edit_header":
                c = _as_int(payload.get("col"))
                value = payload.get("value")
                if c is None or not (0 <= c < len(headers)):
                    logging.warning(
                        f"table_edit: edit_header out of range (col={c}),"
                        f" dropping event"
                    )
                    return
                headers[c] = value
                patch = [
                    {"op": "replace", "path": f"/content/headers/{c}", "value": value}
                ]

            elif op == "add_row":
                raw_values = payload.get("values")
                new_row = [""] * len(headers) if raw_values is None else raw_values
                if not isinstance(new_row, list) or len(new_row) != len(headers):
                    logging.warning(
                        "table_edit: add_row values must be a list matching"
                        " headers length, dropping event"
                    )
                    return
                rows.append(new_row)
                patch = [{"op": "add", "path": "/content/rows/-", "value": new_row}]

            elif op == "delete_row":
                r = _as_int(payload.get("row"))
                if r is None or not (0 <= r < len(rows)):
                    logging.warning(
                        f"table_edit: delete_row out of range (row={r}),"
                        f" dropping event"
                    )
                    return
                rows.pop(r)
                patch = [{"op": "remove", "path": f"/content/rows/{r}"}]

            elif op == "add_col":
                name = str(payload.get("name") or f"Column {len(headers) + 1}")
                default = payload.get("default")
                if default is None:
                    default = ""
                headers.append(name)
                patch = [{"op": "add", "path": "/content/headers/-", "value": name}]
                for i, row in enumerate(rows):
                    if not isinstance(row, list):
                        continue
                    row.append(default)
                    patch.append(
                        {"op": "add", "path": f"/content/rows/{i}/-", "value": default}
                    )

            elif op == "delete_col":
                c = _as_int(payload.get("col"))
                if c is None or not (0 <= c < len(headers)):
                    logging.warning(
                        f"table_edit: delete_col out of range (col={c}),"
                        f" dropping event"
                    )
                    return
                if len(headers) <= 1:
                    logging.warning(
                        "table_edit: refusing to delete the last remaining"
                        " column, dropping event"
                    )
                    return
                headers.pop(c)
                patch = [{"op": "remove", "path": f"/content/headers/{c}"}]
                for i, row in enumerate(rows):
                    if isinstance(row, list) and c < len(row):
                        row.pop(c)
                        patch.append({"op": "remove", "path": f"/content/rows/{i}/{c}"})

            else:
                logging.warning(f"table_edit: unknown op {op!r}, dropping event")
                return

            p["version"] = p.get("version", 1) + 1
            patch.append({"op": "replace", "path": "/version", "value": p["version"]})
            p["contentID"] = get_rand_id()
            patch.append(
                {"op": "replace", "path": "/contentID", "value": p["contentID"]}
            )

            broadcast_packet = {
                "command": "window_update",
                "win": win,
                "eid": eid,
                "content": patch,
                "version": p["version"],
            }
            broadcast(self, json.dumps(broadcast_packet, cls=NanSafeEncoder), eid)

            send_to_sources(
                self,
                {
                    "event_type": "TableEdit",
                    "target": win,
                    "eid": eid,
                    "op": op,
                    "data": payload,
                },
            )
            self.mark_dirty(eid)

        elif cmd == "pop_embeddings_pane":
            packet = msg.get("data")
            if not isinstance(packet, dict):
                logging.warning(
                    f"pop_embeddings_pane: expected dict payload,"
                    f" got {type(packet).__name__!r}, dropping event"
                )
                return
            eid = packet.get("eid")
            win = packet.get("target")
            if eid is None or win is None:
                logging.warning(
                    f"pop_embeddings_pane: malformed packet"
                    f" (eid={eid!r}, target={win!r}), dropping event"
                )
                return
            env = await ensure_env_loaded(self, eid)
            if env is None:
                logging.warning(
                    f"pop_embeddings_pane: env {eid!r} not found, dropping event"
                )
                return
            if win not in env["jsons"]:
                logging.warning(
                    f"pop_embeddings_pane: pane {win!r} not found"
                    f" in env {eid!r}, dropping event"
                )
                return
            p = env["jsons"][win]
            old_content = p.get("old_content")
            if not old_content:
                # Nothing left to drill back to. Popping regardless raised
                # IndexError (or KeyError, for a pane that never had a history)
                # straight out of the socket's message callback.
                logging.warning(
                    f"pop_embeddings_pane: pane {win!r} in env {eid!r} has no"
                    f" previous content, dropping event"
                )
                return
            p["content"]["selected"] = None
            p["content"]["data"] = old_content.pop()
            if len(old_content) == 0:
                p["content"]["has_previous"] = False
            p["contentID"] = get_rand_id()
            # Attach eid so the frontend can filter stale messages after env switch.
            broadcast_msg = dict(p)
            broadcast_msg["eid"] = eid
            broadcast(self, json.dumps(broadcast_msg, cls=NanSafeEncoder), eid)
            self.mark_dirty(eid)


class AnySocketWrapper(AnySocketHandlerOrWrapper):
    _poll_closed = False
    queued_bytes = 0

    def __init__(self, *args, **kwargs):
        self.polling = True
        super().__init__(*args, **kwargs)

    def initialize(self, server_state):
        super().initialize(server_state)

        self.messages = deque()
        self.queued_bytes = 0
        self.last_read_time = time.time()
        self.open()
        if not self._poll_closed:
            self.server_state.ensure_socket_monitor()

    def socket_wrap_monitor_thread(self):
        """Compatibility entry point for the ServerState polling reaper."""
        return self.server_state.reap_stale_connections()

    def close(self, code=None, reason=None):
        self._poll_closed = True
        self.messages.clear()
        self.queued_bytes = 0
        self.on_close()

    def write_message(self, msg):
        # A handshake or environment load can keep writing after overflow.
        if self._poll_closed:
            return
        max_bytes = self.server_state.max_poll_queue_bytes
        max_messages = self.server_state.max_poll_queue_messages
        size = _message_size(msg) if max_bytes else 0
        if (max_messages and len(self.messages) >= max_messages) or (
            max_bytes and self.queued_bytes + size > max_bytes
        ):
            # Discarding individual patches would leave a connected viewer
            # applying updates against the wrong version. Fail the handshake
            # too if the initial state itself exceeds the limit.
            self.refusal = POLL_QUEUE_OVERFLOW
            logging.warning("%s, closing session", self.refusal)
            self.close(code=WS_TRY_AGAIN_LATER, reason=self.refusal)
            return
        self.messages.append(msg)
        self.queued_bytes += size

    def get_messages(self):
        to_send = []
        while len(self.messages) > 0:
            message = self.messages.popleft()
            to_send.append(message)
        self.queued_bytes = 0
        self.last_read_time = time.time()
        return to_send


class VisSocketHandlerOrWrapper(AnySocketHandlerOrWrapper):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

    def open(self):
        logging.info(
            f'{"Mocking" if self.polling else "Opened"} visdom source socket from ip: {self.request.remote_ip}'
        )
        if self.login_enabled and not self.current_user:
            self.close()
            return
        if not super().open("sources"):
            return
        self.write_message(
            json.dumps({"command": "alive", "data": "vis_alive"}, cls=NanSafeEncoder)
        )

    def on_close(self):
        if self in list(self.sources.values()):
            self.sources.pop(self.sid, None)

    async def on_message(self, message):
        msg = _decode_socket_message(message)
        if msg is None:
            return
        cmd = msg.get("cmd")

        if cmd == "echo":
            logging.info(f"from visdom client: {message}")
            target_sources = list(self.sources.values())
            if not target_sources:
                return
            # Every source gets the same payload, so encode it once here
            # instead of once per source: an echo fanned out to N connected
            # clients used to run N identical encodes of the same message.
            echo_message = json.dumps(msg, cls=NanSafeEncoder)
            for sub in target_sources:
                sub.write_message(echo_message)
            return

        await super().on_message(message)


class VisSocketHandler(VisSocketHandlerOrWrapper):
    pass


class VisSocketWrapper(VisSocketHandlerOrWrapper, AnySocketWrapper):
    # this ignores tornados initialization
    def __init__(self):
        self.polling = True
        pass


class SocketHandlerOrWrapper(AnySocketHandlerOrWrapper):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

    def open(self):
        logging.info(
            f'{"Mocking" if self.polling else "Opened"} visdom sub socket from ip: {self.request.remote_ip}'
        )

        if self.login_enabled and not self.current_user:
            print("AUTH Failed in SocketHandler")
            self.close()
            return

        if not super().open("subs"):
            return

        self.write_message(
            json.dumps(
                {
                    "command": "register",
                    "data": self.sid,
                    "readonly": self.readonly,
                    "envList": sorted(list(self.state.keys())),
                },
                cls=NanSafeEncoder,
            )
        )
        self.broadcast_layouts([self])
        broadcast_envs(self, [self])

    def initialize(self, server_state):
        super().initialize(server_state)
        self.broadcast_layouts()

    def on_close(self):
        if self in list(self.subs.values()):
            self.subs.pop(self.sid, None)


class SocketHandler(SocketHandlerOrWrapper):
    pass


class SocketWrapper(SocketHandlerOrWrapper, AnySocketWrapper):
    # this ignores tornados initialization
    def __init__(self):
        self.polling = True
        self.batch = 0
        self.batch_messages = []

    def read_batch(self, batch):
        # The next number acknowledges dispatch of the previous batch. A
        # timed-out query can repeat its number without draining newer events.
        if type(batch) is not int or batch < 1:
            return None
        if batch == self.batch + 1:
            self.batch_messages = self.get_messages()
            self.batch = batch
        if batch != self.batch:
            return None
        self.last_read_time = time.time()
        return self.batch_messages


class SocketFailureReason(Enum):
    """Failure reason codes for the HTTP polling socket protocol."""

    CONNECTION_CLOSED = (
        "closed",
        "No active socket found for the given sid; "
        "it may have been closed or never existed",
    )
    MISSING_MESSAGE = (
        "no msg",
        "POST body must include a 'message' field when message_type is 'send'",
    )
    INVALID_MESSAGE_TYPE = (
        "invalid",
        "Unrecognized message_type; expected 'query', 'heartbeat' or 'send'",
    )

    def __new__(cls, value, detail=""):
        obj = object.__new__(cls)
        obj._value_ = value
        obj._detail = detail
        return obj

    @property
    def detail(self):
        return self._detail

    def to_failure_response(self, message=""):
        resp = {"success": False, "reason": self.value, "detail": self.detail}
        if message:
            resp["message"] = message
        return resp


def _spawn_socket(cls, server_state, request, application):
    """Construct a polling socket wrapper using shared server state."""
    wrapper = cls()
    wrapper.request = request
    # Signed-cookie verification needs the application before open() runs.
    wrapper.application = application
    wrapper.initialize(server_state)
    return wrapper


def _spawned(wrapper):
    refusal = getattr(wrapper, "refusal", None)
    if refusal is not None:
        return SocketFailureReason.CONNECTION_CLOSED.to_failure_response(refusal)
    return {"success": True, "sid": wrapper.sid}


def WrapSocketWrapper(BaseWrapper):
    class WrappedSocketWrap(BaseHandler):
        @check_auth
        async def post(self):
            """Either write a message to the socket, or query what's there

            Dispatch is a coroutine now, so a polling client's send is awaited
            here the way the WebSocket edge awaits it: the response still goes
            out only once the command has been carried out.
            """
            args = _decode_json_body(
                self.request.body, blank_body_reason="request body must be valid JSON"
            )
            msg_type = args.get("message_type")
            sid = args.get("sid")
            if sid is not None and not isinstance(sid, str):
                raise tornado.web.HTTPError(400, reason="invalid field: 'sid'")

            if msg_type == "send" and "message" in args:
                msg = args["message"]
                if not isinstance(msg, str):
                    raise tornado.web.HTTPError(
                        400, reason="'message' must be a JSON-encoded string"
                    )
                _decode_json_body(
                    msg,
                    blank_body_reason="'message' must be valid JSON",
                    label="'message'",
                )

            if BaseWrapper == VisSocketWrapper and sid is None and msg_type != "send":
                # open() logs the peer it is mocking a socket for, so the
                # wrapper needs a request the same way the subscriber path
                # below gives it one. Without it every polling client raised
                # AttributeError here and never got a sid back.
                new_sub = _spawn_socket(
                    VisSocketWrapper,
                    self.server_state,
                    self.request,
                    self.application,
                )
                self.write(json.dumps(_spawned(new_sub)))
                return

            socket_wrap = (
                self.subs if BaseWrapper == SocketWrapper else self.sources
            ).get(sid)

            if socket_wrap is None:
                self.write(
                    json.dumps(
                        SocketFailureReason.CONNECTION_CLOSED.to_failure_response(
                            f"sid={sid!r}"
                        )
                    )
                )
                return

            if msg_type == "query":
                if BaseWrapper == SocketWrapper and "batch" in args:
                    messages = socket_wrap.read_batch(args["batch"])
                    if messages is None:
                        self.write({"success": False, "reason": "invalid batch"})
                        return
                else:
                    messages = socket_wrap.get_messages()
                self.write(json.dumps({"success": True, "messages": messages}))
            elif msg_type == "heartbeat":
                # A browser can still be reading the previous query's body.
                # Renew its lease without draining the next ordered batch.
                socket_wrap.last_read_time = time.time()
                self.write(json.dumps({"success": True}))
            elif msg_type == "send":
                if "message" not in args:
                    self.write(
                        json.dumps(
                            SocketFailureReason.MISSING_MESSAGE.to_failure_response()
                        )
                    )
                else:
                    await socket_wrap.on_message(args["message"])
                    self.write(json.dumps({"success": True}))
            else:
                self.write(
                    json.dumps(
                        SocketFailureReason.INVALID_MESSAGE_TYPE.to_failure_response(
                            f"message_type={msg_type!r}"
                        )
                    )
                )

    if BaseWrapper == SocketWrapper:

        @check_auth
        def _get(self):
            """Create a new socket wrapper for this requester, return the id"""
            new_sub = _spawn_socket(
                SocketWrapper, self.server_state, self.request, self.application
            )
            self.write(json.dumps(_spawned(new_sub)))

        WrappedSocketWrap.get = _get
        # Each GET registers a new polling subscriber.
        WrappedSocketWrap.get_changes_state = True

    return WrappedSocketWrap


SocketWrap = WrapSocketWrapper(SocketWrapper)
VisSocketWrap = WrapSocketWrapper(VisSocketWrapper)
