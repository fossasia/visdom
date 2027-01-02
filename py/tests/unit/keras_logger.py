#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for VisdomKerasLogger.

VisdomKerasLogger is used manually (passed via callbacks=[...] to fit()),
with no autolog()/monkeypatching involved, so every test below drives its
Callback hooks directly against a mocked viz -- no real model or training
loop needed.
"""

import datetime
import unittest
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

if not any(find_spec(name) for name in ("tensorflow", "keras")):
    pytest.skip("tensorflow or keras is not installed", allow_module_level=True)

from visdom.loggers.keras import VisdomKerasLogger

pytestmark = pytest.mark.unit


def _logger(**kwargs):
    viz = Mock()
    viz.line.side_effect = lambda *a, **kw: Mock()
    return VisdomKerasLogger(viz, env="test_env", **kwargs)


def _refuse(viz):
    """A send the server refuses: its error body comes back as a string."""

    def send(*args, **kwargs):
        viz._last_response_status = 503
        return "Service Unavailable"

    return send


def _removed_traces(logger):
    calls = [call.kwargs for call in logger.viz.line.call_args_list]
    return [kw["name"] for kw in calls if kw.get("update") == "remove"]


class TestInit(unittest.TestCase):
    def test_tracked_loggers_created_in_the_same_second_get_distinct_envs(self):
        viz = Mock(env="main")
        with patch("visdom.loggers.keras.datetime") as clock:
            clock.datetime.now.return_value = datetime.datetime(2026, 1, 2, 3, 4, 5)
            for params in ({}, {"lr": 0.01}):
                with self.subTest(params=params):
                    first = VisdomKerasLogger(viz, params=params)
                    second = VisdomKerasLogger(viz, params=params)
                    self.assertNotEqual(first.env, second.env)

    def test_tracking_respects_configured_envs(self):
        viz = Mock(env="project")
        self.assertEqual(VisdomKerasLogger(viz, params={}).env, "project")
        self.assertEqual(VisdomKerasLogger(viz, env="main", params={}).env, "main")

    def test_plot_only_logger_keeps_timestamp_name(self):
        with patch("visdom.loggers.keras.datetime") as clock:
            clock.datetime.now.return_value = datetime.datetime(2026, 1, 2, 3, 4, 5)
            logger = VisdomKerasLogger(Mock(env="main"))
        self.assertEqual(logger.env, "keras_20260102_030405")

    def test_log_every_none_is_allowed(self):
        self.assertIsNone(_logger().log_every)

    def test_log_every_coerced_to_int(self):
        self.assertEqual(_logger(log_every="5").log_every, 5)

    def test_log_every_below_one_raises(self):
        with self.assertRaises(ValueError):
            _logger(log_every=0)


class TestEpochDuration(unittest.TestCase):
    def test_duration_option_requires_bool(self):
        with self.assertRaisesRegex(TypeError, "log_epoch_duration"):
            _logger(log_epoch_duration="yes")

    def test_duration_is_opt_in_and_works_without_metrics(self):
        logger = _logger()
        logger.on_epoch_begin(0)
        logger.on_epoch_end(0)
        logger.viz.line.assert_not_called()

        logger = _logger(log_epoch_duration=True)
        with patch("visdom.loggers.keras.time.perf_counter", side_effect=[1.0, 3.5]):
            logger.on_train_begin()
            logger.on_epoch_begin(0)
            logger.on_epoch_end(0)
        call = logger.viz.line.call_args.kwargs
        self.assertEqual(call["Y"], [2.5])
        self.assertEqual(call["X"], [0])
        self.assertEqual(call["opts"]["ylabel"], "seconds")

    def test_new_fit_replaces_existing_window_even_with_nonzero_start_epoch(self):
        logger = _logger(log_epoch_duration=True)
        with patch(
            "visdom.loggers.keras.time.perf_counter", side_effect=[1, 2, 3, 5, 6, 9]
        ):
            logger.on_train_begin()
            logger.on_epoch_begin(0)
            logger.on_epoch_end(0)
            logger.on_epoch_begin(1)
            logger.on_epoch_end(1)
            logger.on_train_begin()
            logger.on_epoch_begin(4)
            logger.on_epoch_end(4)
        calls = logger.viz.line.call_args_list
        self.assertEqual(calls[1].kwargs["update"], "append")
        self.assertEqual(calls[2].kwargs["update"], "replace")
        self.assertEqual(calls[2].kwargs["X"], [4])

    def test_mismatched_or_missing_begin_does_not_log(self):
        logger = _logger(log_epoch_duration=True)
        with patch("visdom.loggers.keras.time.perf_counter", return_value=1):
            logger.on_epoch_end(0)
            logger.on_epoch_begin(1)
            logger.on_epoch_end(2)
        logger.viz.line.assert_not_called()

    def test_failed_replace_is_retried_before_append(self):
        logger = _logger(log_epoch_duration=True)
        logger.viz.line.side_effect = ["duration-win", False, "duration-win"]
        with patch(
            "visdom.loggers.keras.time.perf_counter", side_effect=[1, 2, 3, 4, 5, 6]
        ):
            logger.on_train_begin()
            logger.on_epoch_begin(0)
            logger.on_epoch_end(0)
            logger.on_train_begin()
            logger.on_epoch_begin(0)
            logger.on_epoch_end(0)
            logger.on_epoch_begin(1)
            logger.on_epoch_end(1)
        calls = logger.viz.line.call_args_list
        self.assertEqual(calls[1].kwargs["update"], "replace")
        self.assertEqual(calls[2].kwargs["update"], "replace")

    def test_failed_initial_plot_is_retried(self):
        logger = _logger(log_epoch_duration=True)
        logger.viz.line.side_effect = [False, "duration-win"]
        with patch("visdom.loggers.keras.time.perf_counter", side_effect=[1, 2, 3, 4]):
            logger.on_train_begin()
            logger.on_epoch_begin(0)
            logger.on_epoch_end(0)
            logger.on_epoch_begin(1)
            logger.on_epoch_end(1)
        self.assertEqual(logger._duration_win, "duration-win")
        self.assertNotIn("update", logger.viz.line.call_args_list[1].kwargs)

    def test_duration_is_not_added_to_experiment_metrics(self):
        logger = _logger(log_epoch_duration=True, params={"lr": 0.1})
        logger.viz.log_metrics.return_value = {"env_id": "test_env"}
        with patch("visdom.loggers.keras.time.perf_counter", side_effect=[1, 3]):
            logger.on_epoch_begin(0)
            logger.on_epoch_end(0, {"loss": 0.5})
        logger.viz.log_metrics.assert_called_once_with(
            {"loss": 0.5}, step=0, env="test_env"
        )


class TestOnEpochEnd(unittest.TestCase):
    def setUp(self):
        self.logger = _logger()

    def test_no_logs_is_noop(self):
        self.logger.on_epoch_end(0, logs=None)
        self.logger.on_epoch_end(0, logs={})
        self.logger.viz.line.assert_not_called()

    def test_first_call_creates_window(self):
        self.logger.on_epoch_end(0, logs={"loss": 0.9})
        self.logger.viz.line.assert_called_once()
        kwargs = self.logger.viz.line.call_args.kwargs
        self.assertNotIn("win", kwargs)
        self.assertEqual(kwargs["name"], "train")
        self.assertIn("loss", self.logger._wins)

    def test_val_prefixed_key_shares_window_with_train(self):
        """val_loss and loss land in one 'loss' window as separate
        traces, matching how Keras pairs train/val metrics."""
        self.logger.on_epoch_end(0, logs={"loss": 0.9, "val_loss": 1.1})
        self.assertEqual(list(self.logger._wins), ["loss"])
        names = [c.kwargs["name"] for c in self.logger.viz.line.call_args_list]
        self.assertEqual(names, ["train", "val"])

    def test_later_epoch_appends(self):
        self.logger.on_epoch_end(0, logs={"loss": 0.9})
        win = self.logger._wins["loss"]
        self.logger.on_epoch_end(1, logs={"loss": 0.8})
        kwargs = self.logger.viz.line.call_args.kwargs
        self.assertEqual(kwargs["win"], win)
        self.assertEqual(kwargs["update"], "append")

    def test_epoch_zero_on_existing_window_replaces(self):
        """A logger instance reused for a second fit() call starts back
        at epoch 0 while the previous run's window is still tracked."""
        self.logger.on_epoch_end(0, logs={"loss": 0.9})
        win = self.logger._wins["loss"]
        self.logger.on_epoch_end(0, logs={"loss": 0.9})
        kwargs = self.logger.viz.line.call_args.kwargs
        self.assertEqual(kwargs["win"], win)
        self.assertEqual(kwargs["update"], "replace")

    def test_logging_exception_is_swallowed_and_warned(self):
        self.logger.viz.line.side_effect = RuntimeError("boom")
        with self.assertWarns(UserWarning):
            self.logger.on_epoch_end(0, logs={"loss": 0.9})

    def test_failed_window_creation_is_not_tracked(self):
        """A send that fails returns False instead of raising."""
        self.logger.viz.line.side_effect = lambda *a, **kw: False
        self.logger.on_epoch_end(0, logs={"loss": 0.9})
        self.assertNotIn("loss", self.logger._wins)

    def test_window_is_created_again_once_the_server_recovers(self):
        self.logger.viz.line.side_effect = lambda *a, **kw: False
        self.logger.on_epoch_end(0, logs={"loss": 0.9})
        self.logger.viz.line.side_effect = lambda *a, **kw: Mock()
        self.logger.on_epoch_end(1, logs={"loss": 0.8})
        kwargs = self.logger.viz.line.call_args.kwargs
        self.assertNotIn("win", kwargs)
        self.assertIn("loss", self.logger._wins)


class TestReusedAcrossRuns(unittest.TestCase):
    """A second fit() on the same logger must not keep the first run's
    traces that its own epoch 0 does not redraw (issue #2188)."""

    def setUp(self):
        self.logger = _logger()

    def _removes(self):
        return [
            c.kwargs
            for c in self.logger.viz.line.call_args_list
            if c.kwargs.get("update") == "remove"
        ]

    def _first_run(self):
        # validation_freq=2: val_loss first appears at epoch 1
        self.logger.on_train_begin()
        self.logger.on_epoch_end(0, logs={"loss": 0.9})
        self.logger.on_epoch_end(1, logs={"loss": 0.8, "val_loss": 1.0})
        self.logger.on_train_end()
        self.logger.viz.line.reset_mock()

    def test_val_trace_missing_at_epoch_zero_is_removed(self):
        self._first_run()
        win = self.logger._wins["loss"]
        self.logger.on_train_begin()
        self.logger.on_epoch_end(0, logs={"loss": 0.7})
        removes = self._removes()
        self.assertEqual(len(removes), 1)
        self.assertEqual(removes[0]["win"], win)
        self.assertEqual(removes[0]["name"], "val")
        self.assertEqual(removes[0]["env"], "test_env")

    def test_later_val_points_start_a_fresh_trace(self):
        self._first_run()
        self.logger.on_train_begin()
        self.logger.on_epoch_end(0, logs={"loss": 0.7})
        self.logger.viz.line.reset_mock()
        self.logger.on_epoch_end(1, logs={"loss": 0.6, "val_loss": 0.9})
        self.assertEqual(self._calls(), [("train", "append"), ("val", "append")])
        val = self.logger.viz.line.call_args_list[1].kwargs
        self.assertEqual(val["win"], self.logger._wins["loss"])
        self.assertEqual(val["Y"], [0.9])
        self.assertIn("val", self.logger._traces["loss"])

    def test_run_without_validation_removes_old_val_trace_once(self):
        self._first_run()
        self.logger.on_train_begin()
        self.logger.on_epoch_end(0, logs={"loss": 0.7})
        self.logger.on_epoch_end(1, logs={"loss": 0.6})
        self.assertEqual([r["name"] for r in self._removes()], ["val"])

    def test_val_logged_at_epoch_zero_is_replaced_not_removed(self):
        self._first_run()
        self.logger.on_train_begin()
        self.logger.on_epoch_end(0, logs={"loss": 0.7, "val_loss": 0.9})
        self.assertEqual(self._calls(), [("train", "replace"), ("val", "replace")])
        self.assertEqual(self.logger._pending_removals, set())

    def test_resumed_run_without_epoch_zero_removes_nothing(self):
        """fit(initial_epoch=...) continues the curves rather than
        starting new ones, so nothing is removed."""
        self._first_run()
        self.logger.on_train_begin()
        self.logger.on_epoch_end(2, logs={"loss": 0.7})
        self.assertEqual(self._removes(), [])

    def _fail_removes(self, how):
        """Make remove sends fail: how is False (returned) or an exception."""

        def line(*a, **kw):
            if kw.get("update") == "remove":
                if isinstance(how, Exception):
                    raise how
                return how
            return Mock()

        self.logger.viz.line.side_effect = line

    def _calls(self):
        return [
            (c.kwargs.get("name"), c.kwargs.get("update"))
            for c in self.logger.viz.line.call_args_list
        ]

    def test_failed_removal_is_retried_before_the_next_append(self):
        self._first_run()
        self._fail_removes(False)
        self.logger.on_train_begin()
        self.logger.on_epoch_end(0, logs={"loss": 0.7})
        self.assertIn(("loss", "val"), self.logger._pending_removals)
        self.logger.viz.line.side_effect = lambda *a, **kw: Mock()
        self.logger.viz.line.reset_mock()
        self.logger.on_epoch_end(1, logs={"loss": 0.6, "val_loss": 0.9})
        self.assertEqual(
            self._calls(), [("train", "append"), ("val", "remove"), ("val", "append")]
        )
        self.assertEqual(self.logger._pending_removals, set())

    def test_point_is_skipped_while_the_removal_keeps_failing(self):
        """Appending before the old trace is gone would extend it."""
        self._first_run()
        self._fail_removes(False)
        self.logger.on_train_begin()
        self.logger.on_epoch_end(0, logs={"loss": 0.7})
        self.logger.viz.line.reset_mock()
        self.logger.on_epoch_end(1, logs={"loss": 0.6, "val_loss": 0.9})
        self.assertEqual(self._calls(), [("train", "append"), ("val", "remove")])
        self.assertIn(("loss", "val"), self.logger._pending_removals)

    def test_raising_removal_is_warned_and_kept_pending(self):
        self._first_run()
        self._fail_removes(RuntimeError("boom"))
        self.logger.on_train_begin()
        with self.assertWarns(UserWarning):
            self.logger.on_epoch_end(0, logs={"loss": 0.7})
        self.assertIn(("loss", "val"), self.logger._pending_removals)

    def test_pending_removal_is_dropped_when_epoch_zero_replaces_the_trace(self):
        self._first_run()
        self._fail_removes(False)
        self.logger.on_train_begin()
        self.logger.on_epoch_end(0, logs={"loss": 0.7})
        self.logger.viz.line.side_effect = lambda *a, **kw: Mock()
        self.logger.viz.line.reset_mock()
        self.logger.on_train_begin()
        self.logger.on_epoch_end(0, logs={"loss": 0.5, "val_loss": 0.8})
        self.assertEqual(self._calls(), [("train", "replace"), ("val", "replace")])
        self.assertEqual(self.logger._pending_removals, set())

    def test_failed_removal_is_retried_when_the_trace_is_never_logged_again(self):
        """A run with no validation never logs val, so the retry cannot
        wait for a val point."""
        self._first_run()
        self._fail_removes(False)
        self.logger.on_train_begin()
        self.logger.on_epoch_end(0, logs={"loss": 0.7})
        self.logger.viz.line.side_effect = lambda *a, **kw: Mock()
        self.logger.viz.line.reset_mock()
        self.logger.on_epoch_end(1, logs={"loss": 0.6})
        self.assertEqual(self._calls(), [("train", "append"), ("val", "remove")])
        self.assertEqual(self.logger._pending_removals, set())

    def test_removal_stays_pending_when_the_epoch_zero_replace_fails(self):
        self._first_run()
        self._fail_removes(False)
        self.logger.on_train_begin()
        self.logger.on_epoch_end(0, logs={"loss": 0.7})  # val removal fails

        def line(*a, **kw):  # third run: val's replace fails
            if kw.get("update") == "replace" and kw.get("name") == "val":
                return False
            return Mock()

        self.logger.viz.line.side_effect = line
        self.logger.on_train_begin()
        self.logger.on_epoch_end(0, logs={"loss": 0.5, "val_loss": 0.8})
        self.assertIn(("loss", "val"), self.logger._pending_removals)
        self.logger.viz.line.side_effect = lambda *a, **kw: Mock()
        self.logger.viz.line.reset_mock()
        self.logger.on_epoch_end(1, logs={"loss": 0.4, "val_loss": 0.7})
        self.assertEqual(
            self._calls(), [("train", "append"), ("val", "remove"), ("val", "append")]
        )

    def test_cleanup_survives_an_epoch_zero_send_that_raises(self):
        self._first_run()

        def line(*a, **kw):
            if kw.get("update") == "replace":
                raise RuntimeError("boom")
            return Mock()

        self.logger.viz.line.side_effect = line
        self.logger.on_train_begin()
        with self.assertWarns(UserWarning):
            self.logger.on_epoch_end(0, logs={"loss": 0.7})
        self.assertIn(("loss", "val"), self.logger._pending_removals)
        self.logger.viz.line.side_effect = lambda *a, **kw: Mock()
        self.logger.viz.line.reset_mock()
        self.logger.on_epoch_end(1, logs={"loss": 0.6, "val_loss": 0.9})
        self.assertEqual(
            self._calls(),
            [
                ("train", "remove"),
                ("train", "append"),
                ("val", "remove"),
                ("val", "append"),
            ],
        )
        self.assertEqual(self.logger._pending_removals, set())

    def test_no_remove_sent_for_a_window_that_was_never_created(self):
        self.logger.viz.line.side_effect = lambda *a, **kw: False
        self.logger.on_epoch_end(0, logs={"loss": 0.9})
        self.logger.on_epoch_end(1, logs={"loss": 0.8, "val_loss": 1.0})
        self.logger.viz.line.reset_mock()
        self.logger.on_epoch_end(0, logs={"loss": 0.7})
        self.assertEqual(self._removes(), [])


class TestOnTrainBegin(unittest.TestCase):
    def test_resets_step_counter(self):
        logger = _logger(log_every=1)
        logger._step = 5
        logger.on_train_begin()
        self.assertEqual(logger._step, 0)


class TestReadLr(unittest.TestCase):
    def setUp(self):
        self.logger = _logger(log_every=1)

    def test_no_model_returns_none(self):
        """model defaults to None until Keras calls set_model()."""
        self.assertIsNone(self.logger._read_lr())

    def test_optimizer_missing_returns_none(self):
        self.logger.set_model(SimpleNamespace())
        self.assertIsNone(self.logger._read_lr())

    def test_learning_rate_missing_returns_none(self):
        self.logger.set_model(SimpleNamespace(optimizer=SimpleNamespace()))
        self.assertIsNone(self.logger._read_lr())

    def test_plain_float_lr(self):
        optimizer = SimpleNamespace(learning_rate=0.01)
        self.logger.set_model(SimpleNamespace(optimizer=optimizer))
        self.assertEqual(self.logger._read_lr(), 0.01)

    def test_callable_schedule_evaluated_at_optimizer_iterations(self):
        """A LearningRateSchedule is called, not read as a value, using
        the optimizer's own step counter."""
        schedule = Mock(return_value=0.02)
        optimizer = SimpleNamespace(learning_rate=schedule, iterations=42)
        self.logger.set_model(SimpleNamespace(optimizer=optimizer))
        result = self.logger._read_lr()
        schedule.assert_called_once_with(42)
        self.assertEqual(result, 0.02)

    def test_tensor_valued_lr_converted_via_numpy(self):
        lr = SimpleNamespace(numpy=lambda: 0.03)
        optimizer = SimpleNamespace(learning_rate=lr)
        self.logger.set_model(SimpleNamespace(optimizer=optimizer))
        result = self.logger._read_lr()
        self.assertEqual(result, 0.03)
        self.assertIsInstance(result, float)


class TestOnTrainBatchEnd(unittest.TestCase):
    def test_log_every_none_is_noop(self):
        logger = _logger()
        logger.on_train_batch_end(0, logs={"loss": 0.9})
        logger.viz.line.assert_not_called()

    def test_no_logs_is_noop(self):
        logger = _logger(log_every=1)
        logger.on_train_batch_end(0, logs=None)
        logger.viz.line.assert_not_called()

    def test_first_batch_always_logs_regardless_of_log_every(self):
        logger = _logger(log_every=100)
        logger.on_train_batch_end(0, logs={"loss": 0.9})
        logger.viz.line.assert_called_once()

    def test_batch_between_intervals_is_skipped_but_step_still_advances(self):
        logger = _logger(log_every=5)
        logger.on_train_batch_end(0, logs={"loss": 0.9})  # step 0: new run, logs
        logger.viz.line.reset_mock()
        logger._step = 3
        logger.on_train_batch_end(0, logs={"loss": 0.8})  # 3 % 5 != 0: skip
        logger.viz.line.assert_not_called()
        self.assertEqual(logger._step, 4)

    def test_new_run_replaces_existing_step_window(self):
        """Reusing a logger for a second fit() call resets _step to 0,
        which must replace the earlier run's curve, not append to it."""
        logger = _logger(log_every=1)
        logger.on_train_batch_end(0, logs={"loss": 0.9})
        win = logger._step_wins["loss"]
        logger._step = 0
        logger.on_train_batch_end(0, logs={"loss": 0.9})
        kwargs = logger.viz.line.call_args.kwargs
        self.assertEqual(kwargs["win"], win)
        self.assertEqual(kwargs["update"], "replace")

    def test_mid_run_appends(self):
        logger = _logger(log_every=1)
        logger.on_train_batch_end(0, logs={"loss": 0.9})
        win = logger._step_wins["loss"]
        logger.on_train_batch_end(0, logs={"loss": 0.8})
        kwargs = logger.viz.line.call_args.kwargs
        self.assertEqual(kwargs["win"], win)
        self.assertEqual(kwargs["update"], "append")

    def test_lr_plotted_alongside_metrics_when_available(self):
        logger = _logger(log_every=1)
        logger.set_model(SimpleNamespace(optimizer=SimpleNamespace(learning_rate=0.01)))
        logger.on_train_batch_end(0, logs={"loss": 0.9})
        titles = [c.kwargs["opts"]["title"] for c in logger.viz.line.call_args_list]
        self.assertIn("lr (step)", titles)

    def test_no_lr_window_when_optimizer_missing(self):
        """model defaults to None until Keras calls set_model()."""
        logger = _logger(log_every=1)
        logger.on_train_batch_end(0, logs={"loss": 0.9})
        titles = [c.kwargs["opts"]["title"] for c in logger.viz.line.call_args_list]
        self.assertNotIn("lr (step)", titles)

    def test_logging_exception_is_swallowed_and_warned(self):
        logger = _logger(log_every=1)
        logger.viz.line.side_effect = RuntimeError("boom")
        with self.assertWarns(UserWarning):
            logger.on_train_batch_end(0, logs={"loss": 0.9})
        self.assertEqual(logger._step, 1)

    def test_failed_step_window_creation_is_not_tracked(self):
        logger = _logger(log_every=1)
        logger.viz.line.side_effect = lambda *a, **kw: False
        logger.on_train_batch_end(0, logs={"loss": 0.9})
        self.assertNotIn("loss", logger._step_wins)

    def test_step_window_is_created_again_once_the_server_recovers(self):
        logger = _logger(log_every=1)
        logger.viz.line.side_effect = lambda *a, **kw: False
        logger.on_train_batch_end(0, logs={"loss": 0.9})
        logger.viz.line.side_effect = lambda *a, **kw: Mock()
        logger.on_train_batch_end(1, logs={"loss": 0.8})
        kwargs = logger.viz.line.call_args.kwargs
        self.assertNotIn("win", kwargs)
        self.assertIn("loss", logger._step_wins)


class TestRefusedSends(unittest.TestCase):
    def test_epoch_window_is_created_again_after_a_refusal(self):
        logger = _logger()
        accept = logger.viz.line.side_effect
        logger.viz.line.side_effect = _refuse(logger.viz)
        logger.on_epoch_end(0, logs={"loss": 0.9})
        self.assertEqual(logger._wins, {})
        logger.viz.line.side_effect = accept
        logger.on_epoch_end(1, logs={"loss": 0.8})
        self.assertNotIn("win", logger.viz.line.call_args.kwargs)
        self.assertIn("loss", logger._wins)

    def test_step_window_is_created_again_after_a_refusal(self):
        logger = _logger(log_every=1)
        accept = logger.viz.line.side_effect
        logger.viz.line.side_effect = _refuse(logger.viz)
        logger.on_train_batch_end(0, logs={"loss": 0.9})
        self.assertEqual(logger._step_wins, {})
        logger.viz.line.side_effect = accept
        logger.on_train_batch_end(1, logs={"loss": 0.8})
        self.assertNotIn("win", logger.viz.line.call_args.kwargs)
        self.assertIn("loss", logger._step_wins)

    def test_refused_removal_of_an_old_trace_stays_pending(self):
        logger = _logger()
        logger.on_epoch_end(0, logs={"loss": 0.9, "val_loss": 1.0})
        accept = logger.viz.line.side_effect
        logger.viz.line.side_effect = _refuse(logger.viz)
        logger.viz.line.reset_mock()
        logger.on_epoch_end(0, logs={"loss": 0.7})
        self.assertIn("val", _removed_traces(logger))
        self.assertIn(("loss", "val"), logger._pending_removals)
        logger.viz.line.side_effect = accept
        logger.viz.line.reset_mock()
        logger.on_epoch_end(1, logs={"loss": 0.6})
        self.assertIn("val", _removed_traces(logger))
        self.assertEqual(logger._pending_removals, set())


if __name__ == "__main__":
    unittest.main()
