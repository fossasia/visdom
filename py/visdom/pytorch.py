#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import datetime
import re
import warnings

from visdom.utils import rank_utils

_STATUS_MARKER_RE = re.compile(
    r"(?:"
    r"<title>[^<]*?\b(\d{3})\b"
    r"|<span[^>]*\bstatus-badge\b[^>]*>\s*(\d{3})\s*</span>"
    r"|<h1>\s*(\d{3})\b"
    r"|^\s*(?:HTTP/\S+\s+)?(\d{3})(?:\s*[:\-]|\s+[A-Za-z]|$)"
    r")",
    re.IGNORECASE,
)

_REJECTION_PHRASES = (
    "readonly",
    "read-only",
    "already finished",
    "terminal state",
    "experiment logging is disabled",
    "writes are disabled",
    "forbidden",
    "unauthorized",
    "permission denied",
    "invalid api key",
    "expired api key",
    "rejected",
)


def _extract_http_status(text):
    """Extract an HTTP status code from a status line or HTML error page."""
    for match in _STATUS_MARKER_RE.finditer(text):
        for group in match.groups():
            if group is not None:
                return int(group)
    return None


def _is_rejection_status(status):
    """Return True if HTTP ``status`` is a clear non-transient 4xx rejection."""
    return 400 <= status < 500 and status not in (408, 429)


def _is_rejected_reply(reply, status=None):
    """Return True only when ``reply`` (and optional HTTP ``status``) clearly rejects the write."""
    if reply is True or reply is False or reply is None:
        return False
    if type(status) is int:
        if status >= 500 or status in (408, 429):
            return False
        if _is_rejection_status(status):
            return True
    if isinstance(reply, dict):
        if "env_id" in reply:
            return False
        reply_status = reply.get("status", reply.get("status_code"))
        if type(reply_status) is int:
            if reply_status >= 500 or reply_status in (408, 429):
                return False
            if _is_rejection_status(reply_status):
                return True
        detail = reply.get("error") or reply.get("detail") or reply.get("message")
        if isinstance(detail, str):
            code = _extract_http_status(detail)
            if code is not None:
                return _is_rejection_status(code)
        return True
    if not isinstance(reply, str):
        return False
    code = _extract_http_status(reply)
    if code is not None:
        return _is_rejection_status(code)
    lowered = reply.lower()
    return any(phrase in lowered for phrase in _REJECTION_PHRASES)


class VisdomLogger:
    """Context manager for logging scalar metrics to Visdom from a raw PyTorch
    training loop.

    Handles window creation, step tracking, and log_every throttling
    automatically. The user calls log(name, value) for every metric — no
    viz.line() arguments needed.

    Passing params opts into experiment tracking: the run is recorded in
    the ExperimentStore (viz.experiment() on enter, viz.log_metrics()
    alongside every plotted point, and viz.finish_experiment() on exit) so
    it becomes queryable via viz.search_experiments() /
    viz.compare_experiments(). Non-finite floats (such as nan/inf) are still
    forwarded to log_metrics() (encoded as None/null by the client) rather
    than leaving an earlier finite value as the latest metric; if the server
    clearly rejects a log_metrics() write, further metric forwarding stops
    for the rest of the run while finish_experiment() still runs on exit.
    Without params, VisdomLogger only ever calls viz.line() — same as before
    this existed. status is "failed" if the with-block raised, "finished"
    otherwise.

    Under distributed training (torchrun, SLURM, mp.spawn) only the main
    process, global rank 0, plots and tracks; every other rank only
    validates its inputs. The value plotted is whatever rank 0 logs, so
    to log a global average every rank must call dist.all_reduce and
    divide by dist.get_world_size() before calling log(). An mp.spawn
    worker has no rank to go by until init_process_group has run, so
    create the logger after it or pass is_main_process=(rank == 0).
    Pass is_main_process=True or False to choose the plotting process
    yourself, e.g. the last stage of a pipeline-parallel job, which is
    the one that holds the loss. Also pass is_main_process=True when
    SLURM starts independent runs with srun -n N, since each task gets
    its own SLURM_PROCID.

    Usage::

        from visdom.pytorch import VisdomLogger

        with VisdomLogger(viz, env="run_1") as tracker:
            for epoch in range(num_epochs):
                train_loss = run_train_epoch(model, loader)
                val_loss   = run_val_epoch(model, val_loader)

                tracker.log("Train Loss", train_loss)
                tracker.log("Val Loss",   val_loss)
                tracker.log("LR",         optimizer.param_groups[0]["lr"])

        # with experiment tracking
        with VisdomLogger(viz, env="run_1", params={"lr": 0.01}) as tracker:
            for epoch in range(num_epochs):
                tracker.log("Train Loss", train_loss)
    """

    def __init__(self, viz, env=None, log_every=1, params=None, is_main_process=None):
        self.viz = viz
        if is_main_process is not None and not isinstance(is_main_process, bool):
            raise TypeError(
                "is_main_process must be True, False or None, got {!r}".format(
                    is_main_process
                )
            )
        self._main_override = is_main_process
        self.env = env or "run_{}".format(
            datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        )
        self.log_every = int(log_every)
        if self.log_every < 1:
            raise ValueError("log_every must be >= 1, got {}".format(log_every))
        self._params = params
        self._in_context = False
        self._tracking = params is not None
        self._metric_tracking = params is not None
        self._wins = {}
        self._step = {}
        self._counter = {}
        self._pending = {}

    @property
    def _is_main(self):
        if self._main_override is not None:
            return self._main_override
        return rank_utils.is_main_process()

    @staticmethod
    def _check_experiment_reply(reply, action):
        """Warn if the server rejected an experiment-tracking call.

        Connection failures raise and are caught by the callers below, but a
        server-side rejection (readonly server, already-finished experiment,
        unknown env) comes back as an ordinary reply with no exception. A
        successful reply is always the stored experiment dict, keyed by
        "env_id"; anything else means nothing was recorded. `reply is True`
        is `_send`'s own sentinel for offline mode, where nothing was sent
        to a server at all, so it is not a rejection.

        Returns True if the call succeeded (or was offline), False if it
        was rejected, so __enter__ can stop retrying after a failed handshake.
        """
        if reply is True:
            return True
        if not isinstance(reply, dict) or "env_id" not in reply:
            warnings.warn("VisdomLogger failed to {}: {}".format(action, reply))
            return False
        return True

    def __enter__(self):
        self._in_context = True
        can_track = self._params is not None and self._is_main
        self._tracking = can_track
        self._metric_tracking = can_track
        if can_track:
            try:
                reply = self.viz.experiment(params=self._params, env=self.env)
                status = getattr(self.viz, "_last_response_status", None)
                if _is_rejected_reply(reply, status=status):
                    self._tracking = False
                    self._metric_tracking = False
                    warnings.warn(
                        "VisdomLogger failed to start experiment tracking: {}; "
                        "metric tracking has stopped".format(reply)
                    )
                else:
                    self._tracking = self._check_experiment_reply(
                        reply, "start experiment tracking"
                    )
            except Exception as e:
                warnings.warn(
                    "VisdomLogger failed to start experiment tracking: {}".format(e)
                )
                self._tracking = False
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._is_main:
            for name, (x_val, value, xlabel) in self._pending.items():
                self._plot(name, x_val, value, xlabel)
        if self._tracking:
            try:
                reply = self.viz.finish_experiment(
                    status="failed" if exc_type else "finished", env=self.env
                )
                self._check_experiment_reply(reply, "finish experiment tracking")
            except Exception as e:
                warnings.warn(
                    "VisdomLogger failed to finish experiment tracking: {}".format(e)
                )
            self._tracking = False
            self._metric_tracking = False
        self._in_context = False
        return False

    def _plot(self, name, x_val, value, xlabel):
        win = None
        try:
            if name not in self._wins:
                win = self.viz.line(
                    X=[x_val],
                    Y=[value],
                    env=self.env,
                    opts={"title": name, "xlabel": xlabel, "ylabel": name},
                )
                if win:
                    self._wins[name] = win
            else:
                win = self.viz.line(
                    X=[x_val],
                    Y=[value],
                    win=self._wins[name],
                    env=self.env,
                    update="append",
                )
        except Exception as e:
            warnings.warn("VisdomLogger failed to log {!r}: {}".format(name, e))
        if self._metric_tracking:
            try:
                reply = self.viz.log_metrics({name: value}, step=x_val, env=self.env)
                status = getattr(self.viz, "_last_response_status", None)
                if _is_rejected_reply(reply, status=status):
                    self._metric_tracking = False
                    warnings.warn(
                        "VisdomLogger failed to log metric {!r}: {}; "
                        "metric tracking has stopped".format(name, reply)
                    )
                elif self._check_experiment_reply(
                    reply, "log metric {!r}".format(name)
                ):
                    if self._in_context:
                        self._tracking = True
            except Exception as e:
                warnings.warn("VisdomLogger failed to log {!r}: {}".format(name, e))
        return bool(win)

    def log(self, name, value, x=None, xlabel="epoch"):
        """Log a numeric scalar value under the given metric name.

        Call once per epoch outside the batch loop. The x-axis auto-increments
        from 1 so graphs read "epoch 1 ... N" with no extra arguments needed.

        Args:
            name: metric name, used as the window title and y-axis label.
            value: numeric scalar value to plot (``int``, ``float``, or a
                one-element tensor/array supporting ``.item()``); ``bool``
                raises ``TypeError``.
            x: override the x-axis position. Use only when you need an
               explicit value (e.g. global batch step for per-batch logging).
            xlabel: x-axis label (default: "epoch"). Set to "step" when
               logging inside the batch loop with log_every.

        Note:
            log_every is intended for per-batch logging only. When logging
            once per epoch, leave log_every=1 — the epoch counter handles
            throttling by design. The first call for a metric is always
            plotted immediately, and any value still waiting on log_every
            when the context manager exits is flushed automatically — no
            metric is ever silently dropped.
        """
        if not isinstance(name, str) or not name:
            raise TypeError("name must be a non-empty string, got {!r}".format(name))

        if hasattr(value, "item"):
            value = value.item()
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(
                "value must be a number, got {!r}".format(type(value).__name__)
            )

        if not self._is_main:
            return

        self._counter[name] = self._counter.get(name, 0) + 1
        if x is None:
            self._step[name] = self._step.get(name, 1) + 1

        x_val = x if x is not None else self._step.get(name, 1) - 1

        if self._counter[name] > 1 and self._counter[name] % self.log_every != 0:
            self._pending[name] = (x_val, value, xlabel)
            return

        if self._plot(name, x_val, value, xlabel):
            self._pending.pop(name, None)
        else:
            self._pending[name] = (x_val, value, xlabel)
