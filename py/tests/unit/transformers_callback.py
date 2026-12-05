#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for VisdomCallback (Hugging Face Transformers).

Drives ``on_train_begin``, ``on_log``, and ``on_train_end`` directly against
a mocked ``viz`` client -- no model download or training loop is required. When
``transformers`` is not installed in the test environment, a minimal
``TrainerCallback`` stub is used at import time so the callback logic is still
covered by ``pytest -m unit``.
"""

from enum import Enum
import importlib
from importlib.util import find_spec
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pytest

pytestmark = pytest.mark.unit


def _load_callback_class():
    if find_spec("transformers") is not None:
        from visdom.loggers.transformers import VisdomCallback

        return VisdomCallback

    stub = ModuleType("transformers")

    class _TrainerCallback:
        pass

    stub.TrainerCallback = _TrainerCallback
    prev_transformers = sys.modules.get("transformers")
    prev_module = sys.modules.pop("visdom.loggers.transformers", None)
    sys.modules["transformers"] = stub
    try:
        module = importlib.import_module("visdom.loggers.transformers")
        return module.VisdomCallback
    finally:
        if prev_transformers is None:
            sys.modules.pop("transformers", None)
        else:
            sys.modules["transformers"] = prev_transformers
        if prev_module is not None:
            sys.modules["visdom.loggers.transformers"] = prev_module


VisdomCallback = _load_callback_class()


def _mock_viz(env="main"):
    viz = Mock()
    viz.env = env
    viz.line.side_effect = lambda *a, **kw: Mock()
    viz.experiment.side_effect = lambda *a, **kw: {"env_id": kw.get("env", "test_env")}
    viz.log_metrics.side_effect = lambda *a, **kw: {"env_id": kw.get("env", "test_env")}
    viz.finish_experiment.side_effect = lambda *a, **kw: {
        "env_id": kw.get("env", "test_env"),
        "status": "finished",
    }
    return viz


def _callback(**kwargs):
    kwargs.setdefault("env", "hf_test")
    viz = kwargs.pop("viz", None) or _mock_viz()
    return VisdomCallback(viz, **kwargs)


def _state(global_step=1, is_world_process_zero=True):
    return SimpleNamespace(
        global_step=global_step,
        is_world_process_zero=is_world_process_zero,
    )


class _DummyEnum(Enum):
    STEPS = "steps"


class TestOptionalDependency(unittest.TestCase):
    def test_missing_transformers_raises_helpful_import_error(self):
        prev_module = sys.modules.pop("visdom.loggers.transformers", None)
        try:
            with patch.dict(sys.modules, {"transformers": None}):
                with self.assertRaises(ImportError) as ctx:
                    importlib.import_module("visdom.loggers.transformers")
                self.assertIn("pip install transformers", str(ctx.exception))
        finally:
            sys.modules.pop("visdom.loggers.transformers", None)
            if prev_module is not None:
                sys.modules["visdom.loggers.transformers"] = prev_module


class TestInit(unittest.TestCase):
    def test_explicit_env_is_kept(self):
        self.assertEqual(_callback(env="my_run").env, "my_run")

    def test_falls_back_to_viz_env(self):
        viz = _mock_viz(env="from_viz")
        self.assertEqual(VisdomCallback(viz).env, "from_viz")

    def test_viz_env_main_is_ignored(self):
        viz = _mock_viz(env="main")
        self.assertTrue(VisdomCallback(viz).env.startswith("transformers_"))

    def test_non_dict_params_raises(self):
        with self.assertRaises(TypeError):
            _callback(params=[("lr", 1e-4)])


class TestOnTrainBegin(unittest.TestCase):
    def test_records_sanitized_training_args_and_model_config(self):
        cb = _callback()
        args = SimpleNamespace(
            to_sanitized_dict=lambda: {
                "learning_rate": 5e-5,
                "num_train_epochs": 3,
                "evaluation_strategy": _DummyEnum.STEPS,
                "output_dir": Path("/tmp/out"),
                "label_names": ["labels"],
                "unused": None,
                "_private": "skip",
            }
        )
        model = SimpleNamespace(
            config=SimpleNamespace(
                to_dict=lambda: {
                    "model_type": "bert",
                    "hidden_size": 768,
                    "id2label": {0: "NEG", 1: "POS"},
                }
            )
        )
        cb.on_train_begin(args, _state(), None, model=model)
        cb.viz.experiment.assert_called_once()
        kwargs = cb.viz.experiment.call_args.kwargs
        self.assertEqual(kwargs["env"], "hf_test")
        params = kwargs["params"]
        self.assertEqual(params["learning_rate"], 5e-5)
        self.assertEqual(params["num_train_epochs"], 3)
        self.assertEqual(params["evaluation_strategy"], "steps")
        self.assertEqual(params["output_dir"], str(Path("/tmp/out")))
        self.assertEqual(params["label_names"], '["labels"]')
        self.assertNotIn("unused", params)
        self.assertNotIn("_private", params)
        self.assertEqual(params["model.model_type"], "bert")
        self.assertEqual(params["model.hidden_size"], 768)
        self.assertNotIn("model.id2label", params)
        self.assertTrue(cb._tracking)

    def test_user_params_override_extracted_config(self):
        cb = _callback(params={"learning_rate": 1e-4, "dataset": "sst2"})
        args = SimpleNamespace(to_dict=lambda: {"learning_rate": 5e-5})
        cb.on_train_begin(args, _state(), None)
        params = cb.viz.experiment.call_args.kwargs["params"]
        self.assertEqual(params["learning_rate"], 1e-4)
        self.assertEqual(params["dataset"], "sst2")

    def test_non_rank_zero_is_noop(self):
        cb = _callback()
        args = SimpleNamespace(to_dict=lambda: {"learning_rate": 5e-5})
        cb.on_train_begin(args, _state(is_world_process_zero=False), None)
        cb.viz.experiment.assert_not_called()
        self.assertFalse(cb._tracking)

    def test_experiment_rejection_disables_tracking_with_warning(self):
        cb = _callback()
        cb.viz.experiment.side_effect = None
        cb.viz.experiment.return_value = "readonly"
        args = SimpleNamespace(to_dict=lambda: {"learning_rate": 5e-5})
        with self.assertWarns(UserWarning):
            cb.on_train_begin(args, _state(), None)
        self.assertFalse(cb._tracking)

    def test_offline_mode_true_reply_keeps_tracking_enabled(self):
        cb = _callback()
        cb.viz.experiment.side_effect = None
        cb.viz.experiment.return_value = True
        args = SimpleNamespace(to_dict=lambda: {"learning_rate": 5e-5})
        cb.on_train_begin(args, _state(), None)
        self.assertTrue(cb._tracking)


class TestOnLog(unittest.TestCase):
    def setUp(self):
        self.cb = _callback()

    def test_empty_logs_is_noop(self):
        self.cb.on_log(None, _state(), None, logs=None)
        self.cb.on_log(None, _state(), None, logs={})
        self.cb.viz.line.assert_not_called()

    def test_non_rank_zero_is_noop(self):
        self.cb.on_log(
            None,
            _state(global_step=10, is_world_process_zero=False),
            None,
            logs={"loss": 0.5},
        )
        self.cb.viz.line.assert_not_called()

    def test_first_log_creates_windows_and_skips_epoch(self):
        self.cb.on_log(
            None,
            _state(global_step=10),
            None,
            logs={"loss": 0.5, "learning_rate": 5e-5, "epoch": 0.5},
        )
        self.assertEqual(self.cb.viz.line.call_count, 2)
        self.assertIn("loss", self.cb._wins)
        self.assertIn("learning_rate", self.cb._wins)
        self.assertNotIn("epoch", self.cb._wins)
        for call in self.cb.viz.line.call_args_list:
            self.assertEqual(call.kwargs["X"], [10])
            self.assertEqual(call.kwargs["env"], "hf_test")

    def test_eval_metric_shares_window_with_train_counterpart(self):
        self.cb.on_log(None, _state(global_step=10), None, logs={"loss": 0.5})
        loss_win = self.cb._wins["loss"]
        self.cb.on_log(None, _state(global_step=10), None, logs={"eval_loss": 0.4})
        self.assertEqual(list(self.cb._wins), ["loss"])
        kwargs = self.cb.viz.line.call_args.kwargs
        self.assertEqual(kwargs["win"], loss_win)
        self.assertEqual(kwargs["name"], "eval")
        self.assertEqual(kwargs["update"], "append")

    def test_subsequent_steps_append_and_reused_run_replaces(self):
        args = SimpleNamespace(to_dict=lambda: {"learning_rate": 5e-5})
        self.cb.on_train_begin(args, _state(global_step=0), None)
        self.cb.on_log(None, _state(global_step=10), None, logs={"loss": 0.9})
        win = self.cb._wins["loss"]
        self.cb.on_log(None, _state(global_step=20), None, logs={"loss": 0.7})
        self.assertEqual(self.cb.viz.line.call_args.kwargs["update"], "append")
        self.assertEqual(self.cb.viz.line.call_args.kwargs["win"], win)

        # Second trainer.train() run reusing the same callback
        self.cb.on_train_begin(args, _state(global_step=0), None)
        self.cb.on_log(None, _state(global_step=10), None, logs={"loss": 0.8})
        self.assertEqual(self.cb.viz.line.call_args.kwargs["update"], "replace")
        self.assertEqual(self.cb.viz.line.call_args.kwargs["win"], win)
        self.cb.on_log(None, _state(global_step=20), None, logs={"loss": 0.6})
        self.assertEqual(self.cb.viz.line.call_args.kwargs["update"], "append")

    def test_forwards_numeric_logs_to_experiment_tracking(self):
        args = SimpleNamespace(to_dict=lambda: {"learning_rate": 5e-5})
        self.cb.on_train_begin(args, _state(global_step=0), None)
        self.cb.on_log(
            None,
            _state(global_step=10),
            None,
            logs={"loss": 0.5, "learning_rate": 5e-5, "epoch": 0.5},
        )
        self.cb.viz.log_metrics.assert_called_once_with(
            {"loss": 0.5, "learning_rate": 5e-5},
            step=10,
            env="hf_test",
        )

    def test_non_numeric_and_non_finite_metrics_warn_and_skip(self):
        with self.assertWarns(UserWarning):
            self.cb.on_log(
                None,
                _state(global_step=5),
                None,
                logs={"bad": "nan-str", "inf": float("inf"), "ok": 1.25},
            )
        self.cb.viz.line.assert_called_once()
        self.assertIn("ok", self.cb._wins)
        self.assertNotIn("bad", self.cb._wins)
        self.assertNotIn("inf", self.cb._wins)

    def test_failed_window_creation_recovers_on_next_step(self):
        self.cb.viz.line.side_effect = lambda *a, **kw: False
        self.cb.on_log(None, _state(global_step=5), None, logs={"loss": 0.5})
        self.assertNotIn("loss", self.cb._wins)

        self.cb.viz.line.side_effect = lambda *a, **kw: Mock()
        self.cb.on_log(None, _state(global_step=10), None, logs={"loss": 0.4})
        self.assertNotIn("win", self.cb.viz.line.call_args.kwargs)
        self.assertIn("loss", self.cb._wins)

    def test_line_exception_is_swallowed_and_warned(self):
        self.cb.viz.line.side_effect = RuntimeError("boom")
        with self.assertWarns(UserWarning):
            self.cb.on_log(None, _state(global_step=5), None, logs={"loss": 0.5})


class TestOnTrainEnd(unittest.TestCase):
    def test_finishes_experiment_and_saves_env(self):
        cb = _callback()
        args = SimpleNamespace(to_dict=lambda: {"learning_rate": 5e-5})
        cb.on_train_begin(args, _state(global_step=0), None)
        cb.on_train_end(args, _state(global_step=20), None)
        cb.viz.finish_experiment.assert_called_once_with(env="hf_test")
        cb.viz.save.assert_called_once_with(["hf_test"])
        self.assertFalse(cb._tracking)

    def test_non_rank_zero_is_noop(self):
        cb = _callback()
        cb._tracking = True
        cb.on_train_end(None, _state(is_world_process_zero=False), None)
        cb.viz.finish_experiment.assert_not_called()
        cb.viz.save.assert_not_called()

    def test_exceptions_warn_without_raising(self):
        cb = _callback()
        cb._tracking = True
        cb.viz.finish_experiment.side_effect = RuntimeError("finish failed")
        cb.viz.save.side_effect = RuntimeError("save failed")
        with self.assertWarns(UserWarning):
            cb.on_train_end(None, _state(), None)


if __name__ == "__main__":
    unittest.main()
