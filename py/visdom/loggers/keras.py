#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import datetime
import time
import warnings

from visdom.tracking.graphs import _send_accepted
from visdom.utils.shared_utils import get_rand_id

try:
    from tensorflow.keras.callbacks import Callback
except ImportError:
    try:
        from keras.callbacks import Callback
    except ImportError:
        raise ImportError(
            "tensorflow or keras is required for VisdomKerasLogger. "
            "Install with: pip install tensorflow (or pip install keras)"
        )


class VisdomKerasLogger(Callback):
    """Plots Keras train/val metrics to Visdom as epochs complete.

    Implements keras's Callback protocol. on_epoch_end() receives logs
    directly from Keras after every epoch, so there is no separate
    history dict to read. A metric named val_<name> is plotted as a
    "val" trace on the same window its train counterpart <name> plots
    as a "train" trace, matching how Keras already splits train/val by
    key prefix.

    Pass an instance via callbacks= to fit(). One instance can be reused
    across multiple fit() calls; a new run's epoch 0 replaces the
    previous run's curve on the same windows in place, rather than
    opening a duplicate set of windows for every fit() call.

    Passing log_every plots every metric at batch granularity too (one
    window per metric, titled "<name> (step)"), throttled to one send
    every log_every batches so large datasets don't flood the server.
    The step count is global across the whole fit() call, not reset
    per epoch. Off by default — on_train_batch_end otherwise fires on
    every batch for every user of this logger regardless of whether
    they want step-level detail, which is not something to default on.
    When enabled, the optimizer's current learning rate is read (not
    computed — it's whatever the optimizer already has) and plotted
    alongside the batch metrics as "lr".

    Set log_epoch_duration=True to plot elapsed wall time per epoch in a
    separate window. Timing spans this callback's epoch-begin to epoch-end
    hooks, including validation and other callbacks executed between them.
    Timings are plotted only and are not recorded in experiment metrics.

    Each call to viz.line() is a synchronous network request, made on
    the training thread. Pick a log_every large enough that it doesn't
    stall training waiting on the server — 50+ is a reasonable default
    on GPU; log_every=1 sends a request every single batch.

    Not thread-safe: _step/_wins/_step_wins have no locking, so calling
    fit() on the same instance from multiple threads can race.

    Passing params opts into experiment tracking: the run is recorded in
    the ExperimentStore (viz.experiment() on train begin, viz.log_metrics()
    once per epoch, viz.finish_experiment() on train end) so it becomes
    queryable via viz.search_experiments() / viz.compare_experiments().
    Without params, this logger only ever calls viz.line() — same as
    before this existed. Only epoch metrics are recorded; per-batch
    values stay visualization-only so a run's metric history keeps the
    granularity the search and compare views read it at.

    Tracking finishes the env's experiment when fit() returns, and a
    finished experiment rejects further writes, so one env holds one
    tracked run. With the default client, create a new logger per run
    to get a distinct environment automatically. If you set an env on
    the logger or client, choose a different one for each tracked run.
    Keras reports no exception to on_train_end, so a tracked run
    is always recorded as "finished" — call viz.finish_experiment(
    status="failed", env=...) directly to record a run that did not.

    Usage::

        from visdom.loggers import VisdomKerasLogger

        logger = VisdomKerasLogger(viz)
        model.fit(x_train, y_train, validation_data=(x_val, y_val),
                  epochs=10, callbacks=[logger])

        # with per-batch logging + LR tracking, one send every 50 batches
        logger = VisdomKerasLogger(viz, log_every=50)
        model.fit(x_train, y_train, epochs=10, callbacks=[logger])

        # with experiment tracking, one env per run
        for lr in [0.1, 0.01]:
            logger = VisdomKerasLogger(
                viz, env="sweep_lr_{}".format(lr), params={"lr": lr}
            )
            model.fit(x_train, y_train, epochs=10, callbacks=[logger])
    """

    def __init__(
        self, viz, env=None, log_every=None, params=None, log_epoch_duration=False
    ):
        super().__init__()
        self.viz = viz
        client_env = getattr(viz, "env", None)
        if env:
            self.env = env
        elif client_env and client_env != "main":
            self.env = client_env
        else:
            self.env = datetime.datetime.now().strftime("keras_%Y%m%d_%H%M%S")
            if params is not None:
                # Runs created in the same second must not share an experiment.
                self.env += f"_{get_rand_id()}"
        if log_every is not None:
            log_every = int(log_every)
            if log_every < 1:
                raise ValueError("log_every must be >= 1, got {}".format(log_every))
        self.log_every = log_every
        if not isinstance(log_epoch_duration, bool):
            raise TypeError("log_epoch_duration must be a bool")
        self.log_epoch_duration = log_epoch_duration
        self._epoch_started = None
        self._duration_win = None
        self._duration_needs_replace = False
        if params is not None and not isinstance(params, dict):
            raise TypeError("params must be a dict of {name: value}")
        self._params = params
        self._wins = {}
        # Trace names ("train"/"val") drawn on each epoch window, so a new
        # run can remove the ones its own epoch 0 does not redraw.
        self._traces = {}
        # (window, trace) pairs from a previous run that have not been
        # redrawn or removed yet; retried on each epoch until they are.
        self._pending_removals = set()
        self._step_wins = {}
        self._step = 0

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
        was rejected, so on_train_begin can stop retrying after a failed
        handshake.
        """
        if reply is True:
            return True
        if not isinstance(reply, dict) or "env_id" not in reply:
            warnings.warn("VisdomKerasLogger failed to {}: {}".format(action, reply))
            return False
        return True

    def on_train_begin(self, logs=None):
        self._step = 0
        self._epoch_started = None
        self._duration_needs_replace = self._duration_win is not None
        if self._params is not None:
            try:
                reply = self.viz.experiment(params=self._params, env=self.env)
                if not self._check_experiment_reply(reply, "start experiment tracking"):
                    self._params = None
            except Exception as e:
                warnings.warn(
                    "VisdomKerasLogger failed to start experiment "
                    "tracking: {}".format(e)
                )
                self._params = None

    def _line(self, **kwargs):
        """Return the window id, or None if the server did not take the plot."""
        self.viz._last_response_status = None
        win = self.viz.line(**kwargs)
        return win if _send_accepted(self.viz, win) else None

    def on_epoch_begin(self, epoch, logs=None):
        if self.log_epoch_duration:
            self._epoch_started = (epoch, time.perf_counter())

    def on_epoch_end(self, epoch, logs=None):
        started, self._epoch_started = self._epoch_started, None
        if self.log_epoch_duration and started is not None and started[0] == epoch:
            duration = time.perf_counter() - started[1]
            try:
                if self._duration_win is None:
                    win = self._line(
                        X=[epoch],
                        Y=[duration],
                        env=self.env,
                        name="duration",
                        opts={
                            "title": "Epoch duration",
                            "xlabel": "epoch",
                            "ylabel": "seconds",
                        },
                    )
                    if win:
                        self._duration_win = win
                        self._duration_needs_replace = False
                else:
                    update = "replace" if self._duration_needs_replace else "append"
                    reply = self._line(
                        X=[epoch],
                        Y=[duration],
                        win=self._duration_win,
                        env=self.env,
                        name="duration",
                        update=update,
                    )
                    if reply:
                        self._duration_needs_replace = False
            except Exception as e:
                warnings.warn(
                    "VisdomKerasLogger failed to log epoch duration: {}".format(e)
                )
        if not logs:
            return
        if epoch == 0:
            # A new run. Every trace the previous run drew stays pending
            # until this run redraws it (replace) or removes it, so the
            # cleanup survives a send that fails or raises part way through.
            for win_name, traces in self._traces.items():
                self._pending_removals.update((win_name, t) for t in traces)
        tried = set()
        try:
            for key, value in logs.items():
                if key.startswith("val_"):
                    win_name = key[len("val_") :]
                    trace_name = "val"
                else:
                    win_name = key
                    trace_name = "train"
                pending = (win_name, trace_name)
                tried.add(pending)
                if (
                    epoch != 0
                    and pending in self._pending_removals
                    and not self._remove_trace(win_name, trace_name)
                ):
                    # Appending now would extend the previous run's trace,
                    # so skip this point until the removal gets through.
                    continue
                self._traces.setdefault(win_name, set()).add(trace_name)
                if win_name not in self._wins:
                    # No window, so nothing of an earlier run to clean up.
                    self._pending_removals.discard(pending)
                    win = self._line(
                        X=[epoch],
                        Y=[value],
                        env=self.env,
                        name=trace_name,
                        opts={
                            "title": win_name,
                            "xlabel": "epoch",
                            "ylabel": win_name,
                            "showlegend": True,
                        },
                    )
                    if win:
                        self._wins[win_name] = win
                elif epoch == 0:
                    # New run reusing an old window, or a val_ trace
                    # appearing on a window its train_ counterpart just
                    # created this epoch — seed the trace, don't append.
                    reply = self._line(
                        X=[epoch],
                        Y=[value],
                        win=self._wins[win_name],
                        env=self.env,
                        name=trace_name,
                        update="replace",
                    )
                    if reply:
                        self._pending_removals.discard(pending)
                else:
                    self._line(
                        X=[epoch],
                        Y=[value],
                        win=self._wins[win_name],
                        env=self.env,
                        name=trace_name,
                        update="append",
                    )
            # Remove what is still pending and was not tried above: the
            # previous run's traces this run has not logged (e.g. "val" under
            # validation_freq > 1 or with no validation data), and any
            # earlier removal that failed. Retried on every epoch until it
            # gets through; a later append recreates the trace.
            for win_name, trace_name in sorted(self._pending_removals - tried):
                self._remove_trace(win_name, trace_name)
        except Exception as e:
            warnings.warn(
                "VisdomKerasLogger failed to log epoch {}: {}".format(epoch, e)
            )
        if self._params is not None:
            try:
                reply = self.viz.log_metrics(logs, step=epoch, env=self.env)
                self._check_experiment_reply(
                    reply, "log epoch {} metrics to experiment tracking".format(epoch)
                )
            except Exception as e:
                warnings.warn(
                    "VisdomKerasLogger failed to log epoch {} metrics to "
                    "experiment tracking: {}".format(epoch, e)
                )

    def on_train_end(self, logs=None):
        if self._params is not None:
            try:
                reply = self.viz.finish_experiment(env=self.env)
                self._check_experiment_reply(reply, "finish experiment tracking")
            except Exception as e:
                warnings.warn(
                    "VisdomKerasLogger failed to finish experiment "
                    "tracking: {}".format(e)
                )

    def _remove_trace(self, win_name, trace_name):
        """Remove a previous run's trace from its epoch window.

        Returns True once the trace is gone, or when its window was never
        created. A send that fails without raising returns False, and the
        removal stays pending, so it is retried on the next epoch and
        before the trace is appended to. A raising send also leaves it
        pending.
        """
        pending = (win_name, trace_name)
        self._pending_removals.add(pending)
        win = self._wins.get(win_name)
        if win:
            reply = self._line(
                X=None,
                Y=None,
                win=win,
                env=self.env,
                name=trace_name,
                update="remove",
            )
            if not reply:
                return False
        self._pending_removals.discard(pending)
        self._traces.get(win_name, set()).discard(trace_name)
        return True

    def _plot_step(self, win_name, value, replace):
        if win_name not in self._step_wins:
            win = self._line(
                X=[self._step],
                Y=[value],
                env=self.env,
                opts={
                    "title": "{} (step)".format(win_name),
                    "xlabel": "step",
                    "ylabel": win_name,
                },
            )
            if win:
                self._step_wins[win_name] = win
        elif replace:
            self._line(
                X=[self._step],
                Y=[value],
                win=self._step_wins[win_name],
                env=self.env,
                update="replace",
            )
        else:
            self._line(
                X=[self._step],
                Y=[value],
                win=self._step_wins[win_name],
                env=self.env,
                update="append",
            )

    def _read_lr(self):
        optimizer = getattr(self.model, "optimizer", None)
        if optimizer is None:
            return None
        lr = getattr(optimizer, "learning_rate", None)
        if lr is None:
            return None
        if callable(lr):
            # LearningRateSchedule — evaluate at the optimizer's own
            # step counter, the same value it uses internally.
            lr = lr(getattr(optimizer, "iterations", self._step))
        if hasattr(lr, "numpy"):
            lr = lr.numpy()
        return float(lr)

    def on_train_batch_end(self, batch, logs=None):
        if self.log_every is None or not logs:
            return
        is_new_run = self._step == 0
        try:
            if is_new_run or self._step % self.log_every == 0:
                for key, value in logs.items():
                    self._plot_step(key, value, replace=is_new_run)
                lr = self._read_lr()
                if lr is not None:
                    self._plot_step("lr", lr, replace=is_new_run)
        except Exception as e:
            warnings.warn(
                "VisdomKerasLogger failed to log step {}: {}".format(self._step, e)
            )
        self._step += 1
