# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Disk history for a single append-only scalar trace in a rolling plot."""

import asyncio
import logging
import math
import os
from contextlib import AsyncExitStack
from functools import lru_cache

from tornado.web import HTTPError

from visdom.server.history_store import ScalarHistoryStore
from visdom.utils.server_utils import (
    check_max_points,
    create_args_for_append,
    ensure_env_loaded,
    hold_envs,
    publish_window,
    run_on_storage_executor,
    save_env_off_loop,
    watch_env_deletes,
    window,
)
from visdom.utils.shared_utils import copy_json_data, get_rand_id

# Keep seek hints between requests, bounded across workspaces. Check the
# history directory on every access, even when a store is already cached.
_cached_store = lru_cache(maxsize=8)(ScalarHistoryStore)


def _store(root):
    # Resolve paths only on the storage worker. The archive root itself must
    # stay under the current workspace, including when purging an environment.
    if os.path.islink(os.path.join(root, "history")):
        raise OSError("Refusing a symlinked history directory")
    return _cached_store(os.path.realpath(root))


def delete_history(root, eid):
    if root and eid:
        _store(root).delete_env(eid)


def detach(panes):
    """Copies contain just the live points. Never let a copy write to the original file."""
    if isinstance(panes, dict):
        for pane in panes.values():
            if isinstance(pane, dict):
                pane.pop("history_id", None)
                pane.pop("archive_history", None)


def _lock_sort_key(lock_key):
    """Total order for (eid, win) lock keys across mixed int/float/str IDs."""
    return (type(lock_key[1]).__name__, repr(lock_key[1]))


async def settled_env(handler, eid, win=None):
    """Wait for archive writes before closing, copying or editing a pane.

    A close must put the published pane on the undo stack, not the one from
    before its points reached disk. For an entire environment take the locks
    in canonical ``_lock_sort_key`` order; if a newly discovered key sorts
    before a lock already held, release and retry so acquisition never
    deadlocks with multi-key writers such as ``write_if_archived``.
    The caller can use the result until its next await on the same event loop.
    """
    env = await ensure_env_loaded(handler, eid)
    locks = getattr(handler, "history_locks", None)
    if env is None or not locks:
        return env
    with hold_envs(handler, [eid]):
        while True:
            restart = False
            async with AsyncExitStack() as stack:
                held_keys = set()
                max_order = None
                while True:
                    pending = sorted(
                        (
                            (lk, lock)
                            for lk, lock in list(locks.items())
                            if lk[0] == eid
                            and (win is None or lk[1] == win)
                            and lk not in held_keys
                        ),
                        key=lambda item: _lock_sort_key(item[0]),
                    )
                    if not pending:
                        break
                    if (
                        max_order is not None
                        and _lock_sort_key(pending[0][0]) < max_order
                    ):
                        restart = True
                        break
                    for lk, lock in pending:
                        await stack.enter_async_context(lock)
                        held_keys.add(lk)
                        max_order = _lock_sort_key(lk)
            if not restart:
                break
            await asyncio.sleep(0)
    if handler.state.get(eid) is env:
        return env


def _trace(data):
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        raise HTTPError(400, reason="archive_history requires one scalar trace")
    trace = data[0]
    x, y = trace.get("x"), trace.get("y")
    if (
        trace.get("type") not in ("scatter", "scattergl")
        or trace.get("meta") == "mesh"
        or "content" in trace
        or not isinstance(x, list)
        or not isinstance(y, list)
        or len(x) != len(y)
        or not x
    ):
        raise HTTPError(400, reason="expected paired numeric x and y values")
    # The client sends null for gaps. Raw HTTP and recorded calls can also
    # contain nonfinite floats. Normalize before building the live pane/patch.
    for axis in (x, y):
        for index, value in enumerate(axis):
            if value is None or type(value) is int:
                continue
            if type(value) is not float:
                raise HTTPError(400, reason="expected numeric coordinates or null")
            if not math.isfinite(value):
                axis[index] = None
    return trace


def _append(root, eid, key, name, trace):
    _store(root).append(eid, key, name, trace["x"], trace["y"])


def _pane(handler, eid, win):
    return handler.state.get(eid, {}).get("jsons", {}).get(win)


def _delete_window(root, eid, history_id):
    _store(root).delete_window(eid, history_id)


async def _publish_replot(handler, eid, pane, old):
    """Retire only the archive displaced by a successful replot, never a close."""
    publish_window(handler, pane, eid)
    previous = old and old.get("archive_history") is True and old.get("history_id")
    if previous and previous != pane.get("history_id"):
        # A restart must not load a saved pane whose archive we just deleted.
        if await save_env_off_loop(handler, eid):
            try:
                await run_on_storage_executor(
                    handler, _delete_window, handler.env_path, eid, previous
                )
            except (OSError, ValueError):
                # The replacement is already durable. A retry would replace it again.
                logging.exception("Could not remove superseded scalar history")
    handler.write_text(pane["id"])


async def write_if_archived(
    handler, args, eid, *, update_handler=None, target_key=None
):
    """Handle an archive write, leaving ordinary plots on the synchronous path."""
    creating = update_handler is None
    opts = args.get("opts") or {}
    defaults = args.get("opts_create") or {}
    if not isinstance(opts, dict):
        raise HTTPError(400, reason="opts must be an object")
    win = args.get("win")
    if isinstance(win, (dict, list)):
        raise HTTPError(400, reason="invalid window id")
    if creating and win is not None:
        win = str(win)  # window() keys the published pane by its string id.
    locks = handler.history_locks
    key = (eid, win)
    requested = opts.get("archive_history", False)
    if type(requested) is not bool or "history_id" in opts:
        raise HTTPError(400, reason="invalid archive options")
    env_jsons = handler.state.get(eid, {}).get("jsons", {})
    lookup_key = (
        target_key
        if target_key is not None and target_key != win and win not in env_jsons
        else win
    )
    lock_keys = [key]
    if lookup_key != win:
        lock_keys = sorted((key, (eid, lookup_key)), key=_lock_sort_key)
    if not requested and all(lk not in locks for lk in lock_keys):
        current = _pane(handler, eid, lookup_key)
        if not (current and current.get("archive_history") is True) and not (
            not creating
            and isinstance(defaults, dict)
            and defaults.get("archive_history")
        ):
            return False
    if not creating:
        update_handler.validate_request(args)

    # Serialize concurrent appends to this pane across the disk await. A
    # different pane can progress while this one waits. Weak entries expire
    # once there is no holder or waiter.
    with hold_envs(handler, [eid]), watch_env_deletes(handler, eid) as watch:
        async with AsyncExitStack() as lock_stack:
            for lk in lock_keys:
                await lock_stack.enter_async_context(
                    locks.setdefault(lk, asyncio.Lock())
                )
            if watch.deleted:
                raise HTTPError(409, reason="environment was deleted")
            env_jsons = handler.state.get(eid, {}).get("jsons", {})
            lookup_key = (
                target_key
                if target_key is not None and target_key != win and win not in env_jsons
                else win
            )
            old = _pane(handler, eid, lookup_key)
            if not creating and old is None and args.get("append"):
                args = create_args_for_append(args)
                opts = args.get("opts") or {}
                creating = True
            if creating:
                if not opts.get("archive_history"):
                    if old and old.get("archive_history") is True:
                        pane = window(args)
                        if (
                            lookup_key != pane["id"]
                            and lookup_key in env_jsons
                            and pane["id"] not in env_jsons
                        ):
                            existing = dict(env_jsons.pop(lookup_key))
                            if "i" not in existing:
                                existing["i"] = (
                                    max(
                                        (w.get("i", -1) for w in env_jsons.values()),
                                        default=-1,
                                    )
                                    + 1
                                )
                            env_jsons[pane["id"]] = existing
                        await _publish_replot(handler, eid, pane, old)
                        return True
                    return False
                check_max_points(opts)
                if (
                    opts["archive_history"] is not True
                    or opts.get("max_points") is None
                    or opts.get("store_history")
                ):
                    raise HTTPError(400, reason="archive_history requires max_points")
                trace = _trace(args.get("data"))
                # window() trims its input in place. Archive the complete batch.
                pane = window(dict(args, data=copy_json_data(args["data"])))
                pane["archive_history"] = True
                pane["history_id"] = get_rand_id()
                name = trace.get("name")
            else:
                if (
                    not old
                    or not old.get("archive_history")
                    or not old.get("history_id")
                ):
                    if requested:
                        raise HTTPError(
                            400, reason="enable archive_history at creation"
                        )
                    return False
                args = update_handler.existing_window_args(args)
                opts = args.get("opts") or {}
                check_max_points(opts)
                if (
                    opts.get("archive_history", True) is not True
                    or opts.get("store_history")
                    or args.get("delete")
                    or {"id", "type", "content", "command"} & opts.keys()
                ):
                    raise HTTPError(400, reason="archived traces are append-only")
                name = old["content"]["data"][0].get("name")
                if args.get("name") not in (None, name) or opts.get(
                    "legend", [name]
                ) != [name]:
                    raise HTTPError(400, reason="archive trace name cannot change")
                if (
                    not args.get("data")
                    and not args.get("append")
                    and args.get("name") is None
                ):
                    return False
                if not args.get("append"):
                    raise HTTPError(400, reason="archived traces are append-only")
                trace = _trace(args.get("data"))
                # Apply to a bounded copy first. A rejected update or failed
                # disk write must not advance the viewer's pane or its version.
                pane, patch = update_handler.update_packet(
                    copy_json_data(old),
                    args,
                    handler.max_text_lines,
                    handler.max_old_content,
                    handler.max_image_history,
                    handler.max_plot_history,
                )
            if not handler.env_path or not eid:
                raise HTTPError(
                    400, reason="history needs persistent environment storage"
                )
            await run_on_storage_executor(
                handler, _append, handler.env_path, eid, pane["history_id"], name, trace
            )
            target_win = pane["id"] if creating else win
            if (
                watch.deleted
                or _pane(handler, eid, lookup_key) is not old
                or (
                    lookup_key != target_win
                    and target_win in handler.state.get(eid, {}).get("jsons", {})
                )
            ):
                raise HTTPError(409, reason="window changed while archiving")
            if creating:
                if (
                    old is not None
                    and lookup_key != pane["id"]
                    and pane["id"] not in handler.state[eid]["jsons"]
                ):
                    env_jsons = handler.state[eid]["jsons"]
                    existing = dict(env_jsons.pop(lookup_key))
                    if "i" not in existing:
                        existing["i"] = (
                            max(
                                (w.get("i", -1) for w in env_jsons.values()), default=-1
                            )
                            + 1
                        )
                    env_jsons[pane["id"]] = existing
                await _publish_replot(handler, eid, pane, old)
            else:
                env_jsons = handler.state[eid]["jsons"]
                target_key_out = win
                if lookup_key != win and lookup_key in env_jsons:
                    if patch:
                        env_jsons.pop(lookup_key, None)
                        pane["id"] = win
                        if "i" not in pane:
                            pane["i"] = (
                                max(
                                    (w.get("i", -1) for w in env_jsons.values()),
                                    default=-1,
                                )
                                + 1
                            )
                    else:
                        target_key_out = lookup_key
                env_jsons[target_key_out] = pane
                update_handler.publish_update(handler, args, eid, pane, patch)
            return True


def _read(root, eid, key, offset, limit, step=0):
    return _store(root).read_page_step(eid, key, offset, limit + 1, step=step)


async def read_page(handler, eid, win, options):
    if not isinstance(options, dict) or not isinstance(win, str):
        raise HTTPError(400, reason="history needs a window and page options")
    offset, limit = options.get("offset", 0), options.get("limit", 1000)
    if (
        type(offset) is not int
        or offset < 0
        or type(limit) is not int
        or not 1 <= limit <= 10000
    ):
        raise HTTPError(400, reason="invalid history page")
    pane = _pane(handler, eid, win)
    if (
        not pane
        or pane.get("archive_history") is not True
        or not pane.get("history_id")
        or not handler.env_path
    ):
        raise HTTPError(400, reason="window does not have an archive")
    # Let queued saves and appends run between chunks of a cold scan.
    step = 0
    points = None
    while points is None:
        points = await run_on_storage_executor(
            handler,
            _read,
            handler.env_path,
            eid,
            pane["history_id"],
            offset,
            limit,
            step,
        )
        step += 1
    handler.write_json(
        {"offset": offset, "points": points[:limit], "has_more": len(points) > limit}
    )
