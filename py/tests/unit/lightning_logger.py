#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for VisdomLightningLogger.

VisdomLightningLogger implements Lightning's Logger protocol -- Lightning
calls log_metrics / log_hyperparams / finalize directly, so every test
below drives those methods against a mocked viz, with no LightningModule,
Trainer or training loop. viz.line / viz.properties return a fresh handle
per call so window bookkeeping can be asserted.
"""

import datetime
from enum import Enum
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import warnings

import pytest

if not any(find_spec(name) for name in ("lightning", "pytorch_lightning")):
    pytest.skip("lightning is not installed", allow_module_level=True)

from visdom.loggers.lightning import VisdomLightningLogger

pytestmark = pytest.mark.unit


def _mock_viz():
    viz = Mock()
    viz.line.side_effect = lambda *a, **kw: Mock()
    viz.properties.side_effect = lambda *a, **kw: Mock()
    viz.experiment.side_effect = lambda *a, **kw: {"env_id": kw.get("env", "test")}
    viz.log_metrics.side_effect = lambda *a, **kw: {"env_id": kw.get("env", "test")}
    viz.finish_experiment.side_effect = lambda *a, **kw: {
        "env_id": kw.get("env", "test"),
        "status": kw.get("status", "finished"),
    }
    return viz


def _logger(**kwargs):
    kwargs.setdefault("env", "lightning_test")
    return VisdomLightningLogger(_mock_viz(), **kwargs)


def _refuse(viz):
    """A send the server refuses: its error body comes back as a string."""

    def send(*args, **kwargs):
        viz._last_response_status = 503
        return "Service Unavailable"

    return send


class TestInit(unittest.TestCase):
    def test_explicit_env_is_kept(self):
        self.assertEqual(_logger(env="my_run").env, "my_run")

    def test_falls_back_to_viz_env(self):
        viz = SimpleNamespace(env="from_viz")
        self.assertEqual(VisdomLightningLogger(viz).env, "from_viz")

    def test_viz_env_main_is_ignored(self):
        viz = SimpleNamespace(env="main")
        self.assertTrue(VisdomLightningLogger(viz).env.startswith("lightning_"))

    def test_default_env_has_lightning_prefix(self):
        viz = SimpleNamespace(env=None)
        self.assertTrue(VisdomLightningLogger(viz).env.startswith("lightning_"))

    def test_auto_generated_envs_are_distinct_within_same_second(self):
        fixed = datetime.datetime(2026, 12, 4, 0, 0, 0)
        with patch("visdom.loggers.lightning.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = fixed
            logger1 = VisdomLightningLogger(SimpleNamespace(env="main"))
            logger2 = VisdomLightningLogger(SimpleNamespace(env="main"))
        self.assertTrue(logger1.env.startswith("lightning_20261204_000000_"))
        self.assertTrue(logger2.env.startswith("lightning_20261204_000000_"))
        self.assertNotEqual(logger1.env, logger2.env)

    def test_initial_state(self):
        logger = _logger()
        self.assertEqual(logger._wins, {})
        self.assertIsNone(logger._hparam_win)
        self.assertEqual(logger._step, 0)
        self.assertTrue(logger.track_experiment)
        self.assertTrue(logger._tracking)
        self.assertFalse(logger._experiment_started)
        self.assertFalse(logger._experiment_start_attempted)

    def test_non_bool_track_experiment_raises(self):
        with self.assertRaises(TypeError):
            _logger(track_experiment="yes")


class TestProperties(unittest.TestCase):
    def setUp(self):
        self.logger = _logger(env="run_x")

    def test_name_is_visdom(self):
        self.assertEqual(self.logger.name, "visdom")

    def test_version_is_the_env(self):
        self.assertEqual(self.logger.version, "run_x")

    def test_experiment_is_the_viz_client(self):
        self.assertIs(self.logger.experiment, self.logger.viz)


class TestToFloat(unittest.TestCase):
    def test_int_becomes_float(self):
        self.assertEqual(VisdomLightningLogger._to_float(3), 3.0)

    def test_numeric_string_is_parsed(self):
        self.assertEqual(VisdomLightningLogger._to_float("2.5"), 2.5)

    def test_scalar_tensor_is_unwrapped_via_dunder_float(self):
        class _Scalar:
            def __float__(self):
                return 0.25

        self.assertEqual(VisdomLightningLogger._to_float(_Scalar()), 0.25)

    def test_non_numeric_string_is_none(self):
        self.assertIsNone(VisdomLightningLogger._to_float("high"))

    def test_none_is_none(self):
        self.assertIsNone(VisdomLightningLogger._to_float(None))

    def test_multi_element_sequence_is_none(self):
        self.assertIsNone(VisdomLightningLogger._to_float([1, 2]))


class TestLogMetrics(unittest.TestCase):
    def setUp(self):
        self.logger = _logger(env="run_x")
        self.viz = self.logger.viz

    def test_empty_metrics_is_a_noop(self):
        self.logger.log_metrics({})
        self.viz.line.assert_not_called()

    def test_none_metrics_is_a_noop(self):
        self.logger.log_metrics(None)
        self.viz.line.assert_not_called()

    def test_first_metric_opens_a_window(self):
        self.logger.log_metrics({"loss": 0.5})
        self.viz.line.assert_called_once()
        kwargs = self.viz.line.call_args.kwargs
        self.assertNotIn("win", kwargs)
        self.assertEqual(kwargs["env"], "run_x")
        self.assertEqual(
            kwargs["opts"],
            {"title": "loss", "xlabel": "step", "ylabel": "loss"},
        )
        self.assertIn("loss", self.logger._wins)

    def test_second_call_appends_to_the_same_window(self):
        self.logger.log_metrics({"loss": 0.5})
        handle = self.logger._wins["loss"]
        self.logger.log_metrics({"loss": 0.4})
        kwargs = self.viz.line.call_args.kwargs
        self.assertEqual(kwargs["win"], handle)
        self.assertEqual(kwargs["update"], "append")
        self.assertNotIn("opts", kwargs)

    def test_step_none_auto_increments_from_zero(self):
        self.logger.log_metrics({"loss": 1.0})
        self.assertEqual(self.viz.line.call_args.kwargs["X"], [0])
        self.logger.log_metrics({"loss": 2.0})
        self.assertEqual(self.viz.line.call_args.kwargs["X"], [1])

    def test_explicit_step_is_used(self):
        self.logger.log_metrics({"loss": 1.0}, step=5)
        self.assertEqual(self.viz.line.call_args.kwargs["X"], [5])

    def test_explicit_step_is_coerced_to_int(self):
        self.logger.log_metrics({"loss": 1.0}, step="7")
        self.assertEqual(self.viz.line.call_args.kwargs["X"], [7])
        self.assertEqual(self.logger._step, 0)

    def test_invalid_step_falls_back_to_the_auto_counter(self):
        self.logger.log_metrics({"loss": 1.0}, step="bad")
        self.assertEqual(self.viz.line.call_args.kwargs["X"], [0])
        self.logger.log_metrics({"loss": 2.0}, step="bad")
        self.assertEqual(self.viz.line.call_args.kwargs["X"], [1])

    def test_epoch_key_is_not_plotted(self):
        self.logger.log_metrics({"epoch": 3, "loss": 0.1})
        self.viz.line.assert_called_once()
        self.assertIn("loss", self.logger._wins)
        self.assertNotIn("epoch", self.logger._wins)

    def test_non_numeric_metric_warns_and_is_skipped(self):
        with self.assertWarns(UserWarning):
            self.logger.log_metrics({"loss": "high"})
        self.viz.line.assert_not_called()

    def test_one_bad_metric_does_not_block_the_others(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.logger.log_metrics({"bad": None, "good": 1.0})
        self.assertIn("good", self.logger._wins)
        self.assertNotIn("bad", self.logger._wins)

    def test_plot_failure_warns_instead_of_raising(self):
        self.viz.line.side_effect = RuntimeError("boom")
        with self.assertWarns(UserWarning):
            self.logger.log_metrics({"loss": 0.5})

    def test_one_step_is_shared_across_every_key_in_a_call(self):
        self.logger.log_metrics({"a": 1.0, "b": 2.0})
        for call in self.viz.line.call_args_list:
            self.assertEqual(call.kwargs["X"], [0])
        self.viz.line.reset_mock()
        self.logger.log_metrics({"a": 1.5, "b": 2.5})
        for call in self.viz.line.call_args_list:
            self.assertEqual(call.kwargs["X"], [1])

    def test_distinct_metrics_get_distinct_windows(self):
        self.logger.log_metrics({"loss": 0.5, "acc": 0.9})
        self.assertEqual(sorted(self.logger._wins), ["acc", "loss"])


class TestLogHyperparams(unittest.TestCase):
    def setUp(self):
        self.logger = _logger(env="run_x")
        self.viz = self.logger.viz

    def test_none_is_a_noop(self):
        self.logger.log_hyperparams(None)
        self.viz.properties.assert_not_called()

    def test_empty_dict_is_a_noop(self):
        self.logger.log_hyperparams({})
        self.viz.properties.assert_not_called()

    def test_dict_params_open_a_window(self):
        self.logger.log_hyperparams({"lr": 0.1, "bs": 32})
        self.viz.properties.assert_called_once()
        args, kwargs = self.viz.properties.call_args
        content = args[0]
        self.assertEqual(
            content,
            [
                {"type": "text", "name": "lr", "value": "0.1"},
                {"type": "text", "name": "bs", "value": "32"},
            ],
        )
        self.assertEqual(kwargs["env"], "run_x")
        self.assertEqual(kwargs["opts"], {"title": "hyperparameters"})
        self.assertNotIn("win", kwargs)
        self.assertIsNotNone(self.logger._hparam_win)

    def test_namespace_params_are_converted_via_vars(self):
        self.logger.log_hyperparams(SimpleNamespace(lr=0.1))
        content = self.viz.properties.call_args.args[0]
        self.assertEqual(content, [{"type": "text", "name": "lr", "value": "0.1"}])

    def test_non_dict_mapping_is_converted(self):
        import collections.abc

        class _Mapping(collections.abc.Mapping):
            _data = {"lr": 0.1}

            def __getitem__(self, key):
                return self._data[key]

            def __iter__(self):
                return iter(self._data)

            def __len__(self):
                return len(self._data)

        self.logger.log_hyperparams(_Mapping())
        content = self.viz.properties.call_args.args[0]
        self.assertEqual(content, [{"type": "text", "name": "lr", "value": "0.1"}])

    def test_second_call_reuses_the_hyperparameter_window(self):
        self.logger.log_hyperparams({"lr": 0.1})
        handle = self.logger._hparam_win
        self.logger.log_hyperparams({"lr": 0.2})
        self.assertEqual(self.viz.properties.call_args.kwargs["win"], handle)

    def test_failure_warns_instead_of_raising(self):
        self.viz.properties.side_effect = RuntimeError("boom")
        with self.assertWarns(UserWarning):
            self.logger.log_hyperparams({"lr": 0.1})


class TestRefusedSends(unittest.TestCase):
    def setUp(self):
        self.logger = _logger()
        self.viz = self.logger.viz

    def test_metric_window_is_created_again_after_a_refusal(self):
        accept = self.viz.line.side_effect
        self.viz.line.side_effect = _refuse(self.viz)
        self.logger.log_metrics({"loss": 0.9}, step=0)
        self.assertEqual(self.logger._wins, {})
        self.viz.line.side_effect = accept
        self.logger.log_metrics({"loss": 0.8}, step=1)
        self.assertNotIn("win", self.viz.line.call_args.kwargs)
        self.assertIn("loss", self.logger._wins)

    def test_hyperparameter_window_is_created_again_after_a_refusal(self):
        accept = self.viz.properties.side_effect
        self.viz.properties.side_effect = _refuse(self.viz)
        self.logger.log_hyperparams({"lr": 0.1})
        self.assertIsNone(self.logger._hparam_win)
        self.viz.properties.side_effect = accept
        self.logger.log_hyperparams({"lr": 0.1})
        self.assertNotIn("win", self.viz.properties.call_args.kwargs)
        self.assertIsNotNone(self.logger._hparam_win)

    def test_an_empty_window_id_is_not_kept(self):
        self.viz.line.side_effect = lambda *a, **kw: ""
        self.viz.properties.side_effect = lambda *a, **kw: ""
        self.logger.log_metrics({"loss": 0.9}, step=0)
        self.logger.log_hyperparams({"lr": 0.1})
        self.assertEqual(self.logger._wins, {})
        self.assertFalse(self.logger._hparam_win)


class TestFinalize(unittest.TestCase):
    def setUp(self):
        self.logger = _logger(env="run_x")
        self.viz = self.logger.viz

    def test_finalize_saves_the_env(self):
        self.logger.finalize("success")
        self.viz.finish_experiment.assert_not_called()
        self.viz.save.assert_called_once_with(["run_x"])

    def test_finalize_failure_warns_instead_of_raising(self):
        self.viz.save.side_effect = RuntimeError("boom")
        with self.assertWarns(UserWarning):
            self.logger.finalize("failed")


class _DummyEnum(Enum):
    ADAM = "adam"


class TestExperimentTracking(unittest.TestCase):
    def setUp(self):
        self.logger = _logger(env="exp_run")
        self.viz = self.logger.viz

    def test_hyperparams_and_metrics_record_experiment_and_finalize_finishes(self):
        self.logger.log_hyperparams(
            {
                "lr": 1e-3,
                "opt": _DummyEnum.ADAM,
                "dir": Path("/tmp/ckpt"),
                "layers": [64, 32],
                "unused": None,
            }
        )
        self.viz.experiment.assert_called_once_with(
            params={
                "lr": 1e-3,
                "opt": "adam",
                "dir": str(Path("/tmp/ckpt")),
                "layers": "[64, 32]",
                "unused": None,
            },
            env="exp_run",
        )
        self.logger.log_metrics({"epoch": 0, "loss": 0.5, "acc": 0.8}, step=3)
        self.viz.log_metrics.assert_called_once_with(
            {"loss": 0.5, "acc": 0.8},
            step=3,
            env="exp_run",
        )
        self.logger.finalize("success")
        self.viz.finish_experiment.assert_called_once_with(
            status="finished", env="exp_run"
        )
        self.viz.save.assert_called_once_with(["exp_run"])

    def test_finalize_maps_non_success_status_to_failed(self):
        self.logger.log_metrics({"loss": 0.5}, step=1)
        self.logger.finalize("failed")
        self.viz.finish_experiment.assert_called_once_with(
            status="failed", env="exp_run"
        )

    def test_track_experiment_false_skips_experiments_api(self):
        logger = _logger(env="no_exp", track_experiment=False)
        logger.log_hyperparams({"lr": 0.1})
        logger.log_metrics({"loss": 0.5}, step=1)
        logger.finalize("success")
        logger.viz.experiment.assert_not_called()
        logger.viz.log_metrics.assert_not_called()
        logger.viz.finish_experiment.assert_not_called()
        logger.viz.properties.assert_called_once()
        logger.viz.line.assert_called_once()
        logger.viz.save.assert_called_once_with(["no_exp"])

    def test_offline_true_reply_keeps_tracking_active(self):
        self.viz.experiment.side_effect = None
        self.viz.experiment.return_value = True
        self.viz.log_metrics.side_effect = None
        self.viz.log_metrics.return_value = True
        self.viz.finish_experiment.side_effect = None
        self.viz.finish_experiment.return_value = True
        self.logger.log_hyperparams({"lr": 0.1})
        self.logger.log_metrics({"loss": 0.4}, step=2)
        self.logger.finalize("success")
        self.viz.finish_experiment.assert_called_once()

    def test_server_rejection_warns_and_disables_further_tracking(self):
        self.viz.experiment.side_effect = None
        self.viz.experiment.return_value = "readonly"
        with self.assertWarns(UserWarning):
            self.logger.log_hyperparams({"lr": 0.1})
        self.assertFalse(self.logger._tracking)
        self.logger.log_metrics({"loss": 0.4}, step=1)
        self.logger.finalize("success")
        self.viz.log_metrics.assert_not_called()
        self.viz.finish_experiment.assert_not_called()

    def test_experiment_exceptions_warn_without_raising(self):
        self.viz.experiment.side_effect = RuntimeError("exp fail")
        with self.assertWarns(UserWarning):
            self.logger.log_hyperparams({"lr": 0.1})
        self.assertFalse(self.logger._tracking)

        logger2 = _logger(env="exp_run_2")
        logger2.viz.log_metrics.side_effect = RuntimeError("metrics fail")
        with self.assertWarns(UserWarning):
            logger2.log_metrics({"loss": 0.5}, step=1)
        self.assertFalse(logger2._tracking)

        logger3 = _logger(env="exp_run_3")
        logger3.log_metrics({"loss": 0.5}, step=1)
        logger3.viz.finish_experiment.side_effect = RuntimeError("finish fail")
        with self.assertWarns(UserWarning):
            logger3.finalize("success")
        logger3.viz.save.assert_called_once_with(["exp_run_3"])

    def test_non_finite_metric_is_not_sent_to_experiment_log_metrics(self):
        self.logger.log_metrics({"loss": float("nan")}, step=1)
        self.viz.log_metrics.assert_not_called()
        self.logger.finalize("success")
        self.viz.finish_experiment.assert_not_called()

    def test_finalize_still_finishes_after_later_log_metrics_rejection(self):
        self.logger.log_hyperparams({"lr": 0.1})
        self.assertTrue(self.logger._experiment_started)

        self.viz.log_metrics.side_effect = None
        self.viz.log_metrics.return_value = "rejected"
        with self.assertWarns(UserWarning):
            self.logger.log_metrics({"loss": 0.5}, step=1)
        self.assertFalse(self.logger._tracking)
        self.assertTrue(self.logger._experiment_started)

        self.viz.log_metrics.reset_mock()
        self.logger.log_metrics({"loss": 0.4}, step=2)
        self.viz.log_metrics.assert_not_called()

        self.logger.finalize("success")
        self.viz.finish_experiment.assert_called_once_with(
            status="finished", env="exp_run"
        )
        self.assertFalse(self.logger._experiment_started)

    def test_finalize_still_finishes_after_later_log_metrics_exception(self):
        self.logger.log_hyperparams({"lr": 0.1})
        self.viz.log_metrics.side_effect = RuntimeError("metrics fail")
        with self.assertWarns(UserWarning):
            self.logger.log_metrics({"loss": 0.5}, step=1)
        self.assertFalse(self.logger._tracking)
        self.assertTrue(self.logger._experiment_started)

        self.logger.finalize("failed")
        self.viz.finish_experiment.assert_called_once_with(
            status="failed", env="exp_run"
        )
        self.assertFalse(self.logger._experiment_started)

    def test_circular_hyperparameter_falls_back_to_str(self):
        cyclic = []
        cyclic.append(cyclic)
        self.logger.log_hyperparams({"cyclic": cyclic})
        self.viz.experiment.assert_called_once_with(
            params={"cyclic": str(cyclic)}, env="exp_run"
        )

    def test_finalize_finishes_after_first_log_metrics_exception(self):
        self.viz.log_metrics.side_effect = RuntimeError("metrics fail")
        with self.assertWarns(UserWarning):
            self.logger.log_metrics({"loss": 0.5}, step=1)
        self.assertFalse(self.logger._tracking)
        self.assertFalse(self.logger._experiment_started)
        self.assertTrue(self.logger._experiment_start_attempted)

        self.logger.log_metrics({"loss": 0.4}, step=2)
        self.assertEqual(self.viz.log_metrics.call_count, 1)

        self.logger.finalize("success")
        self.viz.finish_experiment.assert_called_once_with(
            status="finished", env="exp_run"
        )
        self.assertFalse(self.logger._experiment_start_attempted)
        self.viz.save.assert_called_once_with(["exp_run"])

        self.logger.finalize("success")
        self.assertEqual(self.viz.finish_experiment.call_count, 1)

    def test_finalize_finishes_after_first_log_metrics_lost_reply(self):
        self.viz.log_metrics.side_effect = None
        self.viz.log_metrics.return_value = False
        with self.assertWarns(UserWarning):
            self.logger.log_metrics({"loss": 0.5}, step=1)
        self.assertFalse(self.logger._tracking)
        self.assertFalse(self.logger._experiment_started)
        self.assertTrue(self.logger._experiment_start_attempted)

        self.logger.log_metrics({"loss": 0.4}, step=2)
        self.assertEqual(self.viz.log_metrics.call_count, 1)

        self.logger.finalize("failed")
        self.viz.finish_experiment.assert_called_once_with(
            status="failed", env="exp_run"
        )
        self.assertFalse(self.logger._experiment_start_attempted)

    def test_finalize_finishes_after_first_log_hyperparams_exception(self):
        self.viz.experiment.side_effect = RuntimeError("exp fail")
        with self.assertWarns(UserWarning):
            self.logger.log_hyperparams({"lr": 0.1})
        self.assertFalse(self.logger._tracking)
        self.assertFalse(self.logger._experiment_started)
        self.assertTrue(self.logger._experiment_start_attempted)

        self.logger.finalize("success")
        self.viz.finish_experiment.assert_called_once_with(
            status="finished", env="exp_run"
        )
        self.assertFalse(self.logger._experiment_start_attempted)

    def test_finalize_finishes_after_first_log_hyperparams_lost_reply(self):
        self.viz.experiment.side_effect = None
        self.viz.experiment.return_value = False
        with self.assertWarns(UserWarning):
            self.logger.log_hyperparams({"lr": 0.1})
        self.assertFalse(self.logger._tracking)
        self.assertFalse(self.logger._experiment_started)
        self.assertTrue(self.logger._experiment_start_attempted)

        self.logger.finalize("success")
        self.viz.finish_experiment.assert_called_once_with(
            status="finished", env="exp_run"
        )
        self.assertFalse(self.logger._experiment_start_attempted)

    def test_finalize_warns_when_best_effort_finish_is_rejected(self):
        self.viz.log_metrics.side_effect = RuntimeError("metrics fail")
        with self.assertWarns(UserWarning):
            self.logger.log_metrics({"loss": 0.5}, step=1)

        self.viz.finish_experiment.side_effect = None
        self.viz.finish_experiment.return_value = "no experiment logged"
        with self.assertWarns(UserWarning):
            self.logger.finalize("success")
        self.viz.finish_experiment.assert_called_once_with(
            status="finished", env="exp_run"
        )
        self.assertTrue(self.logger._experiment_start_attempted)
        self.viz.save.assert_called_once_with(["exp_run"])

        self.viz.finish_experiment.return_value = {
            "env_id": "exp_run",
            "status": "finished",
        }
        self.logger.finalize("success")
        self.assertEqual(self.viz.finish_experiment.call_count, 2)
        self.assertFalse(self.logger._experiment_start_attempted)

        self.logger.finalize("success")
        self.assertEqual(self.viz.finish_experiment.call_count, 2)

    def test_finalize_retains_start_state_when_finish_raises_and_retries(self):
        self.logger.log_hyperparams({"lr": 0.1})
        self.assertTrue(self.logger._experiment_started)
        self.assertTrue(self.logger._experiment_start_attempted)

        self.viz.finish_experiment.side_effect = RuntimeError("finish fail")
        with self.assertWarns(UserWarning):
            self.logger.finalize("success")
        self.assertFalse(self.logger._tracking)
        self.assertTrue(self.logger._experiment_started)
        self.assertTrue(self.logger._experiment_start_attempted)

        self.viz.finish_experiment.side_effect = None
        self.viz.finish_experiment.return_value = {
            "env_id": "exp_run",
            "status": "failed",
        }
        self.logger.finalize("failed")
        self.assertEqual(self.viz.finish_experiment.call_count, 2)
        self.assertEqual(
            self.viz.finish_experiment.call_args.kwargs,
            {"status": "failed", "env": "exp_run"},
        )
        self.assertFalse(self.logger._experiment_started)
        self.assertFalse(self.logger._experiment_start_attempted)

    def test_first_log_metrics_rejection_disables_tracking_without_finishing(self):
        self.viz.log_metrics.side_effect = None
        self.viz.log_metrics.return_value = "readonly"
        with self.assertWarns(UserWarning):
            self.logger.log_metrics({"loss": 0.5}, step=1)
        self.assertFalse(self.logger._tracking)
        self.assertFalse(self.logger._experiment_started)
        self.assertFalse(self.logger._experiment_start_attempted)

        self.logger.finalize("success")
        self.viz.finish_experiment.assert_not_called()

    def test_confirmed_json_refusal_disables_tracking_without_finishing(self):
        refusals = (
            {
                "success": False,
                "error": "Experiment logging is disabled while the server is in "
                "readonly mode",
            },
            {"error": "Your role is read-only in this workspace."},
        )
        for idx, refusal in enumerate(refusals):
            with self.subTest(refusal=refusal):
                logger = _logger(env="refused_{}".format(idx))
                logger.viz.log_metrics.side_effect = None
                logger.viz.log_metrics.return_value = refusal
                with self.assertWarns(UserWarning):
                    logger.log_metrics({"loss": 0.5}, step=1)
                self.assertFalse(logger._tracking)
                self.assertFalse(logger._experiment_started)
                self.assertFalse(logger._experiment_start_attempted)
                logger.finalize("success")
                logger.viz.finish_experiment.assert_not_called()

    def test_finalize_finishes_after_unrecognized_error_response(self):
        for idx, reply in enumerate(("<h1>500 - Internal Server Error</h1>", "", None)):
            with self.subTest(reply=reply):
                logger = _logger(env="uncertain_{}".format(idx))
                logger.viz.log_metrics.side_effect = None
                logger.viz.log_metrics.return_value = reply
                with self.assertWarns(UserWarning):
                    logger.log_metrics({"loss": 0.5}, step=1)
                self.assertFalse(logger._tracking)
                self.assertFalse(logger._experiment_started)
                self.assertTrue(logger._experiment_start_attempted)

                logger.finalize("success")
                logger.viz.finish_experiment.assert_called_once_with(
                    status="finished", env="uncertain_{}".format(idx)
                )
                self.assertFalse(logger._experiment_start_attempted)
                logger.viz.save.assert_called_once_with(["uncertain_{}".format(idx)])

    def test_set_hyperparameters_are_serialized_deterministically(self):
        top = VisdomLightningLogger._sanitize_param_value({"b", "a", "c"})
        self.assertEqual(top, '["a", "b", "c"]')
        self.assertEqual(
            VisdomLightningLogger._sanitize_param_value(frozenset({"c", "a", "b"})),
            top,
        )
        self.assertEqual(
            VisdomLightningLogger._sanitize_param_value({1, "a", 2}),
            '[1, 2, "a"]',
        )
        nested = {"tags": {"b", "a"}, "frozen": frozenset({2, 1})}
        self.assertEqual(
            VisdomLightningLogger._sanitize_param_value(nested),
            '{"frozen": [1, 2], "tags": ["a", "b"]}',
        )

        logger = _logger(env="set_hparams")
        logger.log_hyperparams({"tags": {"b", "a"}})
        logger.viz.experiment.assert_called_once_with(
            params={"tags": '["a", "b"]'}, env="set_hparams"
        )

    def test_finalize_clears_flags_when_experiment_is_already_terminal(self):
        terminal_replies = (
            "<title>Visdom - Error 409</title>",
            "<h1>409 - Conflict</h1>",
            "experiment is already finished",
            {"error": "already failed"},
        )
        for idx, terminal_reply in enumerate(terminal_replies):
            env = "terminal_{}".format(idx)
            with self.subTest(terminal_reply=terminal_reply):
                logger = _logger(env=env)
                logger.log_metrics({"loss": 0.5}, step=1)
                logger.viz.finish_experiment.side_effect = None
                logger.viz.finish_experiment.return_value = False
                with self.assertWarns(UserWarning):
                    logger.finalize("success")
                self.assertTrue(logger._experiment_started)
                self.assertTrue(logger._experiment_start_attempted)

                logger.viz.finish_experiment.return_value = terminal_reply
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    logger.finalize("success")
                self.assertEqual(caught, [])
                self.assertFalse(logger._tracking)
                self.assertFalse(logger._experiment_started)
                self.assertFalse(logger._experiment_start_attempted)

                logger.finalize("success")
                self.assertEqual(logger.viz.finish_experiment.call_count, 2)


if __name__ == "__main__":
    unittest.main()
