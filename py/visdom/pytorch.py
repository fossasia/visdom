#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import datetime
import warnings

from visdom.tracking.core import RunAlreadyFinishedError
from visdom.tracking.graphs import _send_accepted
from visdom.utils import rank_utils
from visdom.utils.shared_utils import get_rand_id


class VisdomLogger:
    """Context manager for logging scalar metrics to Visdom from a raw PyTorch
    training loop.

    Handles window creation, step tracking, and log_every throttling
    automatically. The user calls log(name, value) for every metric — no
    viz.line() arguments needed.

    Passing params opts into experiment tracking: the run is recorded in
    the ExperimentStore (viz.experiment() on enter, viz.log_metrics()
    alongside every plotted point, viz.finish_experiment() on exit) so it
    becomes queryable via viz.search_experiments() / viz.compare_experiments().
    Without params, VisdomLogger only ever calls viz.line() — same as
    before this existed. status is "failed" if the with-block raised,
    "finished" otherwise.
    When env is omitted and params is set, a random suffix is appended to
    the default timestamped env name so runs created in the same second do
    not collide in ExperimentStore.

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

    Pass a visdom.tracking.RunTracker as run to also record every plotted
    point on that run, as a "metric" event with its name, value, x, xlabel
    and window. Only points the server accepted are recorded, and only on
    the main process. Open the run outside the logger, so the values
    flushed on exit are recorded before the run finishes. To also keep the
    plots replayable, pass run.track(viz) as viz: that records the plot
    calls, which are separate events, so nothing is recorded twice.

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

        # with every plotted point also recorded on a RunTracker
        with RunTracker("exp1", params={"lr": 0.01}) as run:
            with VisdomLogger(viz, env="run_1", run=run) as tracker:
                for epoch in range(num_epochs):
                    tracker.log("Train Loss", train_loss)
    """

    def __init__(
        self, viz, env=None, log_every=1, params=None, is_main_process=None, run=None
    ):
        self.viz = viz

        if is_main_process is not None and not isinstance(is_main_process, bool):
            raise TypeError(
                "is_main_process must be True, False or None, got {!r}".format(
                    is_main_process
                )
            )
        self._main_override = is_main_process

        if env:
            self.env = env
        else:
            self.env = datetime.datetime.now().strftime("run_%Y%m%d_%H%M%S")
            if params is not None:
                # Runs created in the same second must not share an experiment.
                self.env += f"_{get_rand_id()}"

        self.log_every = int(log_every)
        if self.log_every < 1:
            raise ValueError("log_every must be >= 1, got {}".format(log_every))
        self._params = params
        self._tracking = params is not None
        if run is not None and not callable(getattr(run, "log_event", None)):
            raise TypeError(
                "run must be a visdom.tracking.RunTracker, got {!r}".format(run)
            )
        self._run = run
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
        self._tracking = self._params is not None and self._is_main
        if self._tracking:
            try:
                reply = self.viz.experiment(params=self._params, env=self.env)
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
        return False

    def _plot(self, name, x_val, value, xlabel):
        """Plot one point and record it. Returns whether it was plotted."""
        win = None
        try:
            # Reset first, so a refusal is never read from an earlier request.
            self.viz._last_response_status = None
            if name not in self._wins:
                win = self.viz.line(
                    X=[x_val],
                    Y=[value],
                    env=self.env,
                    opts={"title": name, "xlabel": xlabel, "ylabel": name},
                )
            else:
                win = self.viz.line(
                    X=[x_val],
                    Y=[value],
                    win=self._wins[name],
                    env=self.env,
                    update="append",
                )
            if not _send_accepted(self.viz, win):
                # A refused write returns the server's error body: keep it out
                # of _wins and keep the point pending.
                return False
            self._wins.setdefault(name, win)
            if self._run is not None:
                self._record_on_run(name, x_val, value, xlabel, win)
            if self._tracking:
                reply = self.viz.log_metrics({name: value}, step=x_val, env=self.env)
                self._check_experiment_reply(reply, "log metric {!r}".format(name))
        except Exception as e:
            warnings.warn("VisdomLogger failed to log {!r}: {}".format(name, e))
        return bool(win)

    def _record_on_run(self, name, x_val, value, xlabel, win):
        """Record a plotted point on the run, never failing the plot itself."""
        try:
            self._run.log_event(
                "metric", name=name, value=value, x=x_val, xlabel=xlabel, win=win
            )
        except RunAlreadyFinishedError:
            pass
        except Exception as e:
            warnings.warn(
                "VisdomLogger failed to record {!r} on the run: {}".format(name, e),
                RuntimeWarning,
            )

    def log(self, name, value, x=None, xlabel="epoch"):
        """Log a scalar value under the given metric name.

        Call once per epoch outside the batch loop. The x-axis auto-increments
        from 1 so graphs read "epoch 1 ... N" with no extra arguments needed.

        Args:
            name: metric name, used as the window title and y-axis label.
            value: scalar value to plot.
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
        if not isinstance(value, (int, float)):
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
