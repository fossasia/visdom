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
import warnings

try:
    from transformers import TrainerCallback
except ImportError:
    raise ImportError(
        "transformers is required for VisdomCallback. "
        "Install with: pip install transformers"
    )


class VisdomCallback(TrainerCallback):
    """Logs Hugging Face Transformers ``Trainer`` runs to Visdom.

    Implements ``transformers.TrainerCallback`` so ``Trainer`` (and TRL
    trainers built on top of it) reports training metrics, evaluation
    metrics, learning rate, and run configuration to Visdom without any
    changes to the training loop.

    On ``on_train_begin``, the ``TrainingArguments`` (and ``model.config``
    if available, merged with any explicit ``params``) are sanitized to
    scalars and recorded through Visdom's experiments API
    (``viz.experiment``). On ``on_log``, numeric metrics are plotted as
    line charts keyed by ``state.global_step`` and appended to the
    experiment record via ``viz.log_metrics``. Metrics prefixed with
    ``eval_`` share a window with their unprefixed counterpart as an
    ``"eval"`` trace alongside the ``"train"`` trace. On ``on_train_end``,
    the experiment is marked ``"finished"`` and the environment is saved.

    Only global rank 0 (``state.is_world_process_zero``) writes to Visdom,
    so distributed runs do not emit duplicate plots. Network and server
    errors are reported as warnings rather than interrupting training.

    Usage::

        from transformers import Trainer, TrainingArguments
        import visdom
        from visdom.loggers import VisdomCallback

        viz = visdom.Visdom()
        callback = VisdomCallback(viz, env="hf_finetune")

        trainer = Trainer(
            model=model,
            args=TrainingArguments(output_dir="./out", logging_steps=10),
            train_dataset=train_ds,
            eval_dataset=eval_ds,
            callbacks=[callback],
        )
        trainer.train()
    """

    def __init__(self, viz=None, env=None, params=None):
        super().__init__()
        if viz is None:
            import visdom as _visdom

            viz = _visdom.Visdom()
        if params is not None and not isinstance(params, dict):
            raise TypeError("params must be a dict of {name: value}")
        self.viz = viz
        _viz_env = getattr(viz, "env", None)
        self.env = (
            env
            or (_viz_env if _viz_env and _viz_env != "main" else None)
            or "transformers_{}".format(
                datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            )
        )
        self._params = dict(params) if params is not None else None
        self._wins = {}
        self._seen_traces = set()
        self._replace_pending = set()
        self._tracking = False
        self._step = 0

    @staticmethod
    def _is_main_process(state):
        return bool(getattr(state, "is_world_process_zero", True))

    @staticmethod
    def _to_float(value):
        """Coerce a logged value to a finite float, or None if not plottable."""
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        return number

    @staticmethod
    def _sanitize_param_value(value):
        """Convert a config attribute into a JSON-safe scalar value, or None."""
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
                return VisdomCallback._sanitize_param_value(item())
            except Exception:
                return str(value)
        if isinstance(value, (list, tuple, dict, set)):
            try:
                return json.dumps(value, default=str, sort_keys=True)
            except TypeError:
                return str(value)
        return str(value)

    @classmethod
    def _extract_mapping(cls, obj):
        if obj is None:
            return {}
        if isinstance(obj, dict):
            raw = obj
        elif callable(getattr(obj, "to_sanitized_dict", None)):
            raw = obj.to_sanitized_dict()
        elif callable(getattr(obj, "to_dict", None)):
            raw = obj.to_dict()
        elif hasattr(obj, "__dict__"):
            raw = vars(obj)
        else:
            return {}
        if not isinstance(raw, dict):
            return {}
        result = {}
        for key, value in raw.items():
            if str(key).startswith("_"):
                continue
            cleaned = cls._sanitize_param_value(value)
            if cleaned is not None:
                result[str(key)] = cleaned
        return result

    def _extract_config(self, args, kwargs):
        config = self._extract_mapping(args)
        model = kwargs.get("model") if kwargs else None
        model_config = getattr(model, "config", None)
        for key, value in self._extract_mapping(model_config).items():
            # Keep only compact scalar/short fields from model.config by default
            # unless not already present, prefixed to avoid colliding with args.
            if key in ("id2label", "label2id"):
                continue
            config["model.{}".format(key)] = value
        if self._params:
            for key, value in self._params.items():
                cleaned = self._sanitize_param_value(value)
                if cleaned is not None:
                    config[str(key)] = cleaned
        return config

    @staticmethod
    def _check_experiment_reply(reply, action):
        """Warn if the server rejected an experiment-tracking call."""
        if reply is True:
            return True
        if not isinstance(reply, dict) or "env_id" not in reply:
            warnings.warn("VisdomCallback failed to {}: {}".format(action, reply))
            return False
        return True

    @staticmethod
    def _resolve_metric_target(key):
        if key.startswith("eval_") and len(key) > len("eval_"):
            return key[len("eval_") :], "eval"
        return key, "train"

    def _plot(self, win_name, trace_name, step, value):
        if win_name not in self._wins:
            win = self.viz.line(
                X=[step],
                Y=[value],
                env=self.env,
                name=trace_name,
                opts={
                    "title": win_name,
                    "xlabel": "step",
                    "ylabel": win_name,
                    "showlegend": True,
                },
            )
            if win:
                self._wins[win_name] = win
                self._seen_traces.add((win_name, trace_name))
                self._replace_pending.discard((win_name, trace_name))
            return
        update = (
            "replace" if (win_name, trace_name) in self._replace_pending else "append"
        )
        self.viz.line(
            X=[step],
            Y=[value],
            win=self._wins[win_name],
            env=self.env,
            name=trace_name,
            update=update,
        )
        self._seen_traces.add((win_name, trace_name))
        self._replace_pending.discard((win_name, trace_name))

    def on_train_begin(self, args, state, control, **kwargs):
        if not self._is_main_process(state):
            return
        self._step = 0
        self._replace_pending = set(self._seen_traces)
        self._tracking = False
        config = self._extract_config(args, kwargs)
        if config:
            try:
                reply = self.viz.experiment(params=config, env=self.env)
                self._tracking = self._check_experiment_reply(
                    reply, "start experiment tracking"
                )
            except Exception as e:
                warnings.warn(
                    "VisdomCallback failed to start experiment tracking: {}".format(e)
                )
                self._tracking = False

    def on_log(self, args, state, control, logs=None, **kwargs):
        if not self._is_main_process(state) or not logs:
            return
        raw_step = getattr(state, "global_step", None) if state is not None else None
        if raw_step is None:
            step = self._step
            self._step += 1
        else:
            try:
                step = int(raw_step)
            except (TypeError, ValueError):
                step = self._step
                self._step += 1

        numeric_logs = {}
        for key, value in logs.items():
            if key == "epoch":
                continue
            y = self._to_float(value)
            if y is None:
                warnings.warn(
                    "VisdomCallback skipping non-numeric metric {}".format(key)
                )
                continue
            numeric_logs[key] = y
            win_name, trace_name = self._resolve_metric_target(key)
            try:
                self._plot(win_name, trace_name, step, y)
            except Exception as e:
                warnings.warn("VisdomCallback failed to log {}: {}".format(key, e))

        if self._tracking and numeric_logs:
            try:
                reply = self.viz.log_metrics(numeric_logs, step=step, env=self.env)
                self._check_experiment_reply(
                    reply, "log step {} metrics to experiment tracking".format(step)
                )
            except Exception as e:
                warnings.warn(
                    "VisdomCallback failed to log step {} metrics to "
                    "experiment tracking: {}".format(step, e)
                )

    def on_train_end(self, args, state, control, **kwargs):
        if not self._is_main_process(state):
            return
        if self._tracking:
            try:
                reply = self.viz.finish_experiment(env=self.env)
                self._check_experiment_reply(reply, "finish experiment tracking")
            except Exception as e:
                warnings.warn(
                    "VisdomCallback failed to finish experiment tracking: {}".format(e)
                )
            self._tracking = False
        try:
            self.viz.save([self.env])
        except Exception as e:
            warnings.warn("VisdomCallback failed to save env: {}".format(e))
