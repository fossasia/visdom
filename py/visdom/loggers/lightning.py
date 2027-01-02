#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import datetime
from enum import Enum
import json
import math
from pathlib import PurePath
import uuid
import warnings

from visdom.tracking.graphs import _send_accepted

try:
    from lightning.pytorch.loggers import Logger
    from lightning.pytorch.loggers.logger import rank_zero_experiment
    from lightning.pytorch.utilities import rank_zero_only
except ImportError:
    try:
        from pytorch_lightning.loggers import Logger
        from pytorch_lightning.loggers.logger import rank_zero_experiment
        from pytorch_lightning.utilities import rank_zero_only
    except ImportError:
        raise ImportError(
            "lightning is required for VisdomLightningLogger. Install with: "
            "pip install lightning (or pip install pytorch-lightning)"
        )


class VisdomLightningLogger(Logger):
    """Plots PyTorch Lightning metrics to Visdom as training runs.

    Implements Lightning's Logger protocol. Lightning aggregates every
    ``self.log()`` / ``self.log_dict()`` call in a LightningModule and
    hands the result to ``log_metrics(metrics, step)``, so there is no
    separate history dict to read and no change to the training loop --
    the user passes one ``logger=`` argument to ``Trainer``.

    Each metric key gets its own window -- one key, one line chart, with
    no train/val name parsing. The bookkeeping ``epoch`` key Lightning
    mixes into the dict is not plotted. Values that do not convert to a
    float (non-numeric strings, multi-element tensors, ``None``) are
    skipped with a warning rather than raising.

    How often ``log_metrics`` fires is controlled entirely by Lightning
    (``Trainer(log_every_n_steps=...)`` for step metrics, once per epoch
    for epoch metrics) -- this logger adds no throttling of its own. Each
    call to ``viz.line()`` is a synchronous network request made on the
    thread Lightning calls from, so a very small ``log_every_n_steps``
    with many metrics can stall training while it waits on the server.

    Gradient norms come from Lightning, not this logger. Add to your
    LightningModule::

        from lightning.pytorch.utilities import grad_norm

        def on_before_optimizer_step(self, optimizer):
            self.log_dict(grad_norm(self, norm_type=2))

    Lightning computes the norms with its own utility and they arrive
    through ``log_metrics`` like any other metric.

    When training ends (success or failure) ``finalize`` makes a
    best-effort request to mark the experiment ``"finished"`` or
    ``"failed"`` (when tracking started or was attempted without a
    confirmed pre-write server refusal) and saves the env on the server
    so the run can be reloaded later. The pending-finish state is
    retained until a terminal reply is confirmed so a subsequent
    ``finalize`` call can retry if an earlier finish failed (for example,
    before a delayed first write committed). Note that Lightning calls
    ``finalize("success")`` before profiler reporting, and
    ``ExperimentStore`` treats terminal statuses as immutable, so a
    failure raised during profiler teardown after ``"finished"`` is
    already confirmed cannot overwrite that status.

    Experiment tracking via Visdom's Experiments API (``viz.experiment``,
    ``viz.log_metrics``, ``viz.finish_experiment``) is enabled by default
    (``track_experiment=True``) so Lightning runs are queryable via
    ``viz.search_experiments()`` / ``viz.compare_experiments()``. Only
    finite numeric metrics are recorded to experiment tracking (``NaN``
    and ``inf`` values may still plot to charts, but are excluded from
    experiment metrics and comparisons). Pass ``track_experiment=False``
    to log only charts and properties panes.

    Multi-GPU: ``log_metrics``, ``log_hyperparams`` and ``finalize`` run
    on rank zero only. Use one logger instance and a distinct ``env``
    per tracked ``Trainer`` run. Not thread-safe: ``_wins``/``_step``
    have no locking.

    Usage::

        import lightning.pytorch as pl
        import visdom
        from visdom.loggers import VisdomLightningLogger

        viz = visdom.Visdom()
        logger = VisdomLightningLogger(viz, env="lightning_run")

        trainer = pl.Trainer(max_epochs=20, logger=logger,
                             log_every_n_steps=5)
        trainer.fit(model, train_loader, val_loader)
    """

    def __init__(self, viz, env=None, track_experiment=True):
        super().__init__()
        if not isinstance(track_experiment, bool):
            raise TypeError(
                "track_experiment must be a bool, got {!r}".format(track_experiment)
            )
        self.viz = viz
        _viz_env = getattr(viz, "env", None)
        self.env = (
            env
            or (_viz_env if _viz_env and _viz_env != "main" else None)
            or "lightning_{}_{}".format(
                datetime.datetime.now().strftime("%Y%m%d_%H%M%S"),
                uuid.uuid4().hex[:8],
            )
        )
        self.track_experiment = track_experiment
        self._tracking = track_experiment
        self._experiment_started = False
        self._experiment_start_attempted = False
        self._wins = {}
        self._hparam_win = None
        self._step = 0

    @property
    def name(self):
        return "visdom"

    @property
    def version(self):
        return self.env

    @property
    @rank_zero_experiment
    def experiment(self):
        return self.viz

    @staticmethod
    def _check_experiment_reply(reply, action):
        """Warn if the server rejected an experiment-tracking call."""
        if reply is True:
            return True
        if not isinstance(reply, dict) or "env_id" not in reply:
            warnings.warn(
                "VisdomLightningLogger failed to {}: {}".format(action, reply)
            )
            return False
        return True

    @staticmethod
    def _is_confirmed_refusal(reply):
        """Return True only for server replies guaranteed to precede any write."""
        if reply == "readonly":
            return True
        if isinstance(reply, dict):
            error = reply.get("error")
            return isinstance(error, str) and bool(error.strip())
        return False

    def _call_tracking(self, call, action):
        """Send an experiment-tracking request and update lifecycle state."""
        try:
            reply = call()
        except Exception as e:
            self._experiment_start_attempted = True
            warnings.warn("VisdomLightningLogger failed to {}: {}".format(action, e))
            self._tracking = False
            return
        if self._check_experiment_reply(reply, action):
            self._experiment_started = True
            self._experiment_start_attempted = True
        else:
            if not self._is_confirmed_refusal(reply):
                self._experiment_start_attempted = True
            self._tracking = False

    @staticmethod
    def _is_already_terminal_reply(reply):
        """Return True when a finish reply indicates the run is already terminal."""
        if isinstance(reply, dict):
            reply = reply.get("error", "")
        if not isinstance(reply, str):
            return False
        text = reply.lower()
        return (
            "visdom - error 409" in text
            or "409 - conflict" in text
            or "409 conflict" in text
            or "already finished" in text
            or "already failed" in text
        )

    @staticmethod
    def _json_default(value):
        if isinstance(value, (set, frozenset)):
            return sorted(value, key=lambda item: (type(item).__qualname__, str(item)))
        return str(value)

    @staticmethod
    def _sanitize_param_value(value):
        """Convert a hyperparameter value into a JSON-safe scalar, or None."""
        if value is None:
            return None
        if isinstance(value, Enum):
            value = value.value
        if isinstance(value, PurePath):
            return str(value)
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return value if math.isfinite(value) else None
        if isinstance(value, str):
            return value
        item = getattr(value, "item", None)
        if callable(item):
            try:
                return VisdomLightningLogger._sanitize_param_value(item())
            except Exception:
                return str(value)
        if isinstance(value, (list, tuple, dict, set, frozenset)):
            try:
                return json.dumps(
                    value,
                    default=VisdomLightningLogger._json_default,
                    sort_keys=True,
                )
            except (TypeError, ValueError):
                return str(value)
        return str(value)

    @staticmethod
    def _to_float(value):
        """Coerce a logged value to a plottable float, or None if it is
        not numeric (a string, None, a multi-element array, ...)."""
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _plot(self, key, x, value):
        win = self._wins.get(key)
        if win:
            self.viz.line(
                X=[x],
                Y=[value],
                win=win,
                env=self.env,
                update="append",
            )
            return
        self.viz._last_response_status = None
        win = self.viz.line(
            X=[x],
            Y=[value],
            env=self.env,
            opts={"title": key, "xlabel": "step", "ylabel": key},
        )
        if win and _send_accepted(self.viz, win):
            self._wins[key] = win

    @rank_zero_only
    def log_metrics(self, metrics, step=None):
        if not metrics:
            return
        if step is None:
            x = self._step
            self._step += 1
        else:
            try:
                x = int(step)
            except (TypeError, ValueError):
                x = self._step
                self._step += 1
        numeric_logs = {}
        for key, value in metrics.items():
            if key == "epoch":
                continue
            y = self._to_float(value)
            if y is None:
                warnings.warn(
                    "VisdomLightningLogger skipping non-numeric metric {}".format(key)
                )
                continue
            if math.isfinite(y):
                numeric_logs[key] = y
            try:
                self._plot(key, x, y)
            except Exception as e:
                warnings.warn(
                    "VisdomLightningLogger failed to log {}: {}".format(key, e)
                )
        if self._tracking and numeric_logs:
            self._call_tracking(
                lambda: self.viz.log_metrics(numeric_logs, step=x, env=self.env),
                "log step {} metrics to experiment tracking".format(x),
            )

    @rank_zero_only
    def log_hyperparams(self, params, *args, **kwargs):
        if params is None:
            return
        if not isinstance(params, dict):
            params = dict(params) if hasattr(params, "items") else vars(params)
        if not params:
            return
        content = [
            {"type": "text", "name": str(k), "value": str(v)} for k, v in params.items()
        ]
        try:
            if self._hparam_win:
                self.viz.properties(
                    content,
                    win=self._hparam_win,
                    env=self.env,
                    opts={"title": "hyperparameters"},
                )
            else:
                self.viz._last_response_status = None
                win = self.viz.properties(
                    content, env=self.env, opts={"title": "hyperparameters"}
                )
                if win and _send_accepted(self.viz, win):
                    self._hparam_win = win
        except Exception as e:
            warnings.warn(
                "VisdomLightningLogger failed to log hyperparameters: {}".format(e)
            )
        if self._tracking:
            try:
                sanitized = {
                    str(k): self._sanitize_param_value(v) for k, v in params.items()
                }
            except Exception as e:
                warnings.warn(
                    "VisdomLightningLogger failed to record hyperparameters to "
                    "experiment tracking: {}".format(e)
                )
                self._tracking = False
            else:
                self._call_tracking(
                    lambda: self.viz.experiment(params=sanitized, env=self.env),
                    "record hyperparameters to experiment tracking",
                )

    @rank_zero_only
    def finalize(self, status):
        if self._experiment_started or self._experiment_start_attempted:
            self._tracking = False
            exp_status = "finished" if status in ("success", "finished") else "failed"
            confirmed = False
            try:
                reply = self.viz.finish_experiment(status=exp_status, env=self.env)
                if self._is_already_terminal_reply(reply):
                    confirmed = True
                else:
                    confirmed = self._check_experiment_reply(
                        reply, "finish experiment tracking"
                    )
            except Exception as e:
                warnings.warn(
                    "VisdomLightningLogger failed to finish experiment "
                    "tracking: {}".format(e)
                )
            if confirmed:
                self._experiment_started = False
                self._experiment_start_attempted = False
        try:
            self.viz.save([self.env])
        except Exception as e:
            warnings.warn("VisdomLightningLogger failed to save env: {}".format(e))
