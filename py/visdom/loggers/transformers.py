#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import datetime
import warnings

from visdom.utils.server_utils import escape_eid
from visdom.utils.shared_utils import get_rand_id

try:
    from transformers import TrainerCallback
except ImportError:
    raise ImportError(
        "transformers is required for VisdomCallback. "
        "Install with: pip install transformers"
    )


class VisdomCallback(TrainerCallback):
    """Logs a Hugging Face ``Trainer`` run to Visdom.

    Pass an instance via ``callbacks=`` to ``Trainer``, or to any trainer
    built on it, such as TRL's. Every number the Trainer logs is plotted
    against the global step, one window per metric, including the learning
    rate. ``eval_<name>`` and ``test_<name>`` share the window for ``<name>``
    with separate "eval" and "test" traces. How often that happens is set by
    ``TrainingArguments`` (``logging_steps``, ``eval_strategy``).

    Pass ``params={}`` to opt into experiment tracking. This records
    ``TrainingArguments``, scalar fields of ``model.config`` (prefixed
    ``model.``) and metrics, including the unplotted final summary.
    Check these values for secrets before enabling tracking. Transformers
    masks arguments ending in ``_token``, but other credentials can remain.

    Use a fresh env for each tracked run. Online, the callback warns and
    only plots if the env already exists or a lookup fails. The check does
    not reserve the name, so give concurrent jobs distinct names. Offline
    clients skip the check. Subsequent tracked calls to ``train()`` use
    separate envs, including hyperparameter search trials.
    Finishing the experiment and saving the env are best-effort. If training
    raises or the finish request fails, the experiment may stay running.

    Only the world-zero process logs. Visdom failures are warnings, never
    errors, but each send is a synchronous request on the training thread.

    Usage::

        from visdom.loggers import VisdomCallback

        trainer = Trainer(..., callbacks=[VisdomCallback(viz, env="finetune")])
        trainer.train()
    """

    def __init__(self, viz=None, env=None, params=None):
        """``viz`` defaults to a new ``visdom.Visdom()``. Passing a dict as
        ``params`` enables experiment tracking. Its entries take precedence
        over recorded config fields with the same name."""
        if params is not None and not isinstance(params, dict):
            raise TypeError("params must be a dict of {name: value}")
        if viz is None:
            import visdom

            viz = visdom.Visdom()
        self.viz = viz
        client_env = getattr(viz, "env", None)
        self._base_env = env or (client_env if client_env != "main" else None)
        self.env = self._base_env or self._new_env()
        self._params = None if params is None else dict(params)
        self._wins = {}
        self._trained = False
        self._tracking = False

    def _new_env(self):
        base = self._base_env or datetime.datetime.now().strftime(
            "transformers_%Y%m%d_%H%M%S"
        )
        return f"{base}_{get_rand_id()[:8]}"

    def _can_track(self):
        """Avoid merging into another run. The server does not reserve names."""
        if self.viz.offline:
            return True
        try:
            eid = escape_eid(self.env)
            quoted = eid.replace('"', r"\"")
            reply = self.viz.search_experiments(query=f'env_id = "{quoted}"', limit=0)
            total = reply["total"]
            if type(total) is not int or total < 0:
                raise ValueError("invalid experiment count")
            if total:
                reason = "This environment already has an experiment."
            else:
                # Search only sees persisted runs. The server lists resident
                # envs but cannot tell us whether they hold an untagged run.
                envs = self.viz.get_env_list()
                if not isinstance(envs, list) or not all(
                    isinstance(e, str) for e in envs
                ):
                    raise ValueError("invalid environment list")
                if eid not in envs:
                    return True
                reason = "This environment already exists and may have an experiment."
        except Exception:
            reason = "VisdomCallback failed to check for an existing experiment."
        warnings.warn(
            f"{reason} Skipping tracking for this run. "
            "Choose a fresh env to track a new experiment."
        )
        return False

    @staticmethod
    def _model_params(model):
        config = getattr(model, "config", None)
        if not hasattr(config, "to_dict"):
            return {}
        # Nested values (id2label, architectures) don't fit a param.
        return {
            "model." + key: value
            for key, value in config.to_dict().items()
            if not key.startswith("_") and isinstance(value, (bool, int, float, str))
        }

    def _track(self, action, method, *args, **kwargs):
        """Call an experiment method, returning True if it was recorded.

        A rejection (readonly server, finished experiment) or a server that is
        down comes back as an ordinary reply rather than an exception. Success
        is the stored experiment dict, or True from an offline client.
        """
        try:
            reply = method(*args, env=self.env, **kwargs)
        except Exception as e:
            reason = e
        else:
            if reply is True or (isinstance(reply, dict) and "env_id" in reply):
                return True
            # Not echoed: a rejection's reply is a whole HTML error page.
            reason = (
                "the server is unreachable or rejected it (readonly, or env "
                "{!r} already holds a finished run)".format(self.env)
            )
        warnings.warn("VisdomCallback failed to {}: {}".format(action, reason))
        return False

    def _plot(self, key, step, value):
        if key.startswith(("eval_", "test_")):
            trace, title = key.split("_", 1)
        else:
            title, trace = key, "train"
        win = self._wins.get(title)
        if win:
            reply = self.viz.line(
                X=[step],
                Y=[value],
                win=win,
                env=self.env,
                name=trace,
                update="append",
            )
        else:
            reply = self.viz.line(
                X=[step],
                Y=[value],
                env=self.env,
                name=trace,
                opts={
                    "title": title,
                    "xlabel": "step",
                    "ylabel": title,
                    "showlegend": True,
                },
            )
        # A failed request returns False or the server's error page.
        if not str(reply).startswith("window_"):
            raise RuntimeError("the server did not accept the data")
        self._wins[title] = reply

    def on_train_begin(self, args, state, control, **kwargs):
        if not state.is_world_process_zero:
            return
        # The step count restarts, so a second train() needs its own windows.
        # Not on the first, which would orphan an earlier evaluate()'s.
        if self._trained:
            self._wins = {}
            if self._params is not None:
                # The previous experiment is terminal and rejects new writes.
                self.env = self._new_env()
        self._trained = True
        self._tracking = False
        if self._params is None or not self._can_track():
            return
        params = {k: v for k, v in args.to_sanitized_dict().items() if v != "None"}
        params.update(self._model_params(kwargs.get("model")))
        params.update(self._params)
        self._tracking = self._track(
            "record the run config", self.viz.experiment, params=params
        )

    def on_log(self, args, state, control, logs=None, **kwargs):
        if not state.is_world_process_zero or not logs:
            return
        metrics = {}
        for key, value in logs.items():
            if key == "epoch":
                continue
            numel = getattr(value, "numel", None)
            if callable(numel):
                try:
                    count = numel()
                except Exception:
                    count = None
                if isinstance(count, int) and not isinstance(count, bool):
                    if count != 1:
                        continue
            is_complex = getattr(value, "is_complex", None)
            if callable(is_complex):
                try:
                    if is_complex() is True:
                        continue
                except Exception:
                    pass
            try:
                metrics[key] = float(value)
            except (TypeError, ValueError, OverflowError):
                continue
        if not metrics:
            return
        # total_flos only appears in the end-of-training summary, whose
        # single values would each make a window with one point.
        if "total_flos" not in metrics:
            for key, value in metrics.items():
                try:
                    self._plot(key, state.global_step, value)
                except Exception as e:
                    warnings.warn("VisdomCallback failed to plot {}: {}".format(key, e))
        if self._tracking:
            self._track(
                "record metrics",
                self.viz.log_metrics,
                metrics,
                step=state.global_step,
            )

    def on_train_end(self, args, state, control, **kwargs):
        if not state.is_world_process_zero:
            return
        if self._tracking:
            self._track("finish the experiment", self.viz.finish_experiment)
            self._tracking = False
        try:
            reply = self.viz.save([self.env])
            # The saved env ids as JSON ("[]" if none), or True when offline.
            if reply is not True and not str(reply).startswith('["'):
                raise RuntimeError("the server did not save it")
        except Exception as e:
            warnings.warn("VisdomCallback failed to save env: {}".format(e))
