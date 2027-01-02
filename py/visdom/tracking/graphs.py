#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Wrap Visdom chart methods and record their updates with a RunTracker."""

from __future__ import annotations

import threading
import warnings
import weakref
from typing import Any

from visdom.tracking.core import RunAlreadyFinishedError

GRAPH_METHODS = frozenset(
    {
        "line",
        "scatter",
        "bar",
        "heatmap",
        "histogram",
        "histogram2d",
        "boxplot",
        "pie",
        "stem",
        "surf",
        "contour",
        "quiver",
        "mesh",
        "violin",
        "dual_axis_lines",
        "parallel_coordinates",
        "sunburst",
        "sankey",
        "roc_curve",
        "pr_curve",
        "calibration_curve",
        "confusion_matrix",
        "learning_curve",
        "graph",
        "embeddings",
        "plotlyplot",
    }
)


NON_GRAPH_METHODS = frozenset(
    {
        "audio",
        "gif",
        "html_table",
        "image",
        "image_heatmap",
        "image_select",
        "images",
        "matplot",
        "properties",
        "svg",
        "table",
        "text",
        "update_image_slider",
        "video",
        "check_connection",
        "clear_event_handlers",
        "close",
        "delete_env",
        "delete_envs",
        "fork_env",
        "get_env_list",
        "get_env_state",
        "get_window_data",
        "get_window_history",
        "register_event_handler",
        "replay_log",
        "restore_run",
        "save",
        "save_plotly_figure",
        "set_window_data",
        "setup_polling",
        "setup_socket",
        "show",
        "update_window_opts",
        "win_exists",
        "compare_experiments",
        "experiment",
        "finish_experiment",
        "get_tags",
        "hparams",
        "log_metrics",
        "search_experiments",
        "set_tags",
        "suggest_experiment",
        "update_hparams",
    }
)


# A per-client lock keeps concurrent capture hooks from overwriting each
# other. Weak keys let unused clients and locks be collected.
_hook_lock_registry_lock = threading.Lock()
_hook_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _hook_lock_for(vis) -> threading.RLock:
    with _hook_lock_registry_lock:
        lock = _hook_locks.get(vis)
        if lock is None:
            lock = threading.RLock()
            _hook_locks[vis] = lock
        return lock


def _send_accepted(vis: Any, result: Any) -> bool:
    """Whether the server took the plot call that returned ``result``.

    A dropped connection returns ``False`` or ``None`` when the client was
    built with ``raise_exceptions=False``, and a refused write still returns
    the server's error body as a string, so the request's HTTP status is what
    tells a refusal apart from a window id. Callers reset
    ``vis._last_response_status`` before the call.
    """
    if result is None or result is False:
        return False
    status = getattr(vis, "_last_response_status", None)
    return not (isinstance(status, int) and status >= 400)


def _resolve_win(result: Any, kwargs: dict) -> Any:
    """Best-effort figure out which window a call actually touched.

    Every wrapped method returns the resolved window id as a string on
    success -- including when the caller passed ``win=None`` and the server
    auto-generated a name (visdom's own examples rely on this: the common
    ``win = viz.line(...)`` pattern reuses that return value on later
    calls). That return value is authoritative, so it's preferred over
    whatever the caller passed in.

    Falls back to an explicit ``win=`` keyword argument if the return value
    isn't a usable string. Returns ``None`` if neither is available, which
    tells the caller to skip logging rather than record a guess. A failed
    send never gets here: ``_send_accepted`` turns it away first.

    Does not attempt to recover a positional ``win`` argument -- if a
    caller passes it positionally *and* the call didn't return a usable
    win, the update simply won't be auto-logged. Passing ``win=`` by
    keyword (as every visdom example does) avoids this entirely.
    """
    if isinstance(result, str) and result:
        return result
    win = kwargs.get("win")
    if isinstance(win, str) and win:
        return win
    return None


class TrackedVisdom:
    """Transparent proxy around a ``Visdom`` instance with auto-logged charts.

    Every attribute access other than the chart methods listed in
    ``GRAPH_METHODS`` passes straight through to the wrapped instance
    unchanged -- ``tvis.env``, ``tvis.image(...)``, ``tvis.close(...)`` all
    behave exactly as if you'd called them on ``vis`` directly. Only the
    charting calls get the extra logging.

    Delegation is safe against double-logging: several chart methods build
    on another one internally (``histogram`` calls ``self.bar``, ``stem``
    and ``quiver`` call ``self.scatter``, ``line`` calls ``self.scatter``,
    ``surf``/``contour`` share ``self._surface``, ``learning_curve`` calls
    ``self.line``) -- but that ``self`` is always the *real* ``Visdom``
    instance, never this proxy, so calling ``tvis.histogram(...)`` logs
    exactly one ``histogram`` event, not a ``histogram`` plus a ``bar``.

    Tracking failures never break plotting: if logging an update raises
    (e.g. the run already finished), the exception is swallowed and the
    plot call's own result is still returned untouched. A failure in the
    *plot* call itself is different -- that exception always propagates,
    and is logged as a ``plot_error`` event first (best-effort) so it shows
    up in the run's record too.
    """

    def __init__(self, vis, run):
        object.__setattr__(self, "_vis", vis)
        object.__setattr__(self, "_run", run)
        object.__setattr__(self, "_wrapped_cache", {})
        # Populated for the duration of one wrapped call when
        # `run.record_data` is set -- see `_wrap`/`_capture_send`.
        object.__setattr__(self, "_captured_calls", None)

    def __getattr__(self, item):
        if item in GRAPH_METHODS:
            cached = self._wrapped_cache.get(item)
            if cached is not None:
                return cached
            attr = getattr(self._vis, item)
            if not callable(attr):
                return attr
            wrapped = self._wrap(item, attr)
            self._wrapped_cache[item] = wrapped
            return wrapped
        return getattr(self._vis, item)

    def __setattr__(self, key, value):
        setattr(self._vis, key, value)

    def __repr__(self):
        return "TrackedVisdom({0!r}, run={1!r})".format(self._vis, self._run.run_id)

    def _capture_send(self, msg, endpoint):
        """Record replayable wire messages sent by the current plot call."""
        calls = self._captured_calls
        if calls is not None and endpoint in {"events", "update"}:
            calls.append({"endpoint": endpoint, "msg": msg})

    def _wrap(self, method_name, bound_method):
        def wrapper(*args, **kwargs):
            record_data = bool(getattr(self._run, "record_data", False))
            # Keep the call active until its tracking event is written so
            # finish() cannot mark the run terminal first.
            began = self._run._begin_call()
            hook_lock = _hook_lock_for(self._vis) if record_data else None
            if hook_lock is not None:
                # The hook belongs to the shared client, so serialize
                # capture calls until it has been restored.
                hook_lock.acquire()
            try:
                if record_data:
                    captured_calls = []
                    prev_captured = self._captured_calls
                    object.__setattr__(self, "_captured_calls", captured_calls)
                    prev_hook = self._vis._on_send
                    owner = threading.current_thread()

                    def capture(msg, endpoint):
                        nonlocal prev_hook
                        # Untracked plots on the same client bypass the hook lock.
                        if threading.current_thread() is not owner:
                            if prev_hook is not None:
                                prev_hook(msg, endpoint)
                            return
                        if endpoint in {"events", "update"}:
                            captured_calls.append({"endpoint": endpoint, "msg": msg})
                        hook = prev_hook
                        if hook is not None:
                            # Expose the user hook while it runs so nested calls
                            # do not record into this outer call or re-enter capture.
                            self._vis._on_send = hook
                            try:
                                hook(msg, endpoint)
                            finally:
                                # Keep whatever hook the user left installed, then
                                # reinstall capture so later sends in this call are
                                # still recorded.
                                prev_hook = self._vis._on_send
                                self._vis._on_send = capture

                    self._vis._on_send = capture
                try:
                    try:
                        self._vis._last_response_status = None
                        result = bound_method(*args, **kwargs)
                    except Exception as e:
                        self._log_best_effort(
                            "plot_error",
                            win=kwargs.get("win"),
                            method=method_name,
                            error="{0}: {1}".format(type(e).__name__, e),
                        )
                        raise
                finally:
                    if record_data and self._vis._on_send is capture:
                        self._vis._on_send = prev_hook

                win = (
                    _resolve_win(result, kwargs)
                    if _send_accepted(self._vis, result)
                    else None
                )
                if win is not None:
                    self._log_best_effort(
                        "plot_update",
                        win=win,
                        method=method_name,
                        update=kwargs.get("update"),
                        calls=captured_calls if record_data else None,
                    )
                return result
            finally:
                if record_data:
                    object.__setattr__(self, "_captured_calls", prev_captured)
                    capture = None
                if hook_lock is not None:
                    hook_lock.release()
                if began:
                    self._run._end_call()

        wrapper.__name__ = getattr(bound_method, "__name__", method_name)
        wrapper.__doc__ = getattr(bound_method, "__doc__", None)
        return wrapper

    def _log_best_effort(self, kind, win, method, calls=None, **extra):
        """Record tracking events without changing plot-call behavior."""
        try:
            if kind == "plot_update":
                if calls:
                    extra["calls"] = calls
                self._run.log_plot_update(method, win, **extra)
            else:
                self._run.log_event(kind, win=win, method=method, **extra)
        except RunAlreadyFinishedError:
            pass
        except Exception as e:
            warnings.warn(
                "visdom.tracking: failed to record {0!r} for window {1!r} "
                "({2}: {3}) -- the plot call itself still succeeded "
                "normally, only the tracking record is affected.".format(
                    kind, win, type(e).__name__, e
                ),
                RuntimeWarning,
                stacklevel=3,
            )
