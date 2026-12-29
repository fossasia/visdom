#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for the optional Optuna experiment integration."""

import json
import os
import sys
import tempfile
import threading
import types
import unittest
import warnings
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest

from visdom.integrations import OptunaCallback

pytestmark = pytest.mark.unit


def make_trial(
    number=0,
    state="COMPLETE",
    values=(0.25,),
    params=None,
    intermediate_values=None,
):
    return SimpleNamespace(
        number=number,
        state=SimpleNamespace(name=state),
        values=values,
        params=params or {"x": 2.0},
        intermediate_values=intermediate_values or {},
    )


def make_study(trials):
    return SimpleNamespace(
        study_name="quadratic",
        directions=[SimpleNamespace(name="MINIMIZE")],
        metric_names=None,
        best_value=0.25,
        best_params={"x": 2.0},
        best_trials=[],
        get_trials=Mock(return_value=trials),
    )


def recording_viz():
    """A client whose experiment writes come back recorded, as from a server.

    ``_last_response_status`` is set to ``None`` rather than left for ``Mock``
    to auto-create, since a real client always has it (``None`` until a
    request is made, then the status of the last one) and the integration
    reads it to tell a 409 conflict apart from another rejection.
    """
    viz = Mock()
    viz._last_response_status = None
    stored = {"env_id": "stored"}
    viz.experiment.return_value = stored
    viz.log_metrics.return_value = stored
    viz.finish_experiment.return_value = stored
    return viz


def reject_with_status(viz, method, status, body="<html>error</html>"):
    """Make ``viz.<method>`` answer like a real client call that got ``status``.

    Sets the return value to the rejected body and ``_last_response_status``
    to ``status``, mirroring what ``Visdom._experiment_request`` leaves behind
    after a real request: the two always change together.
    """
    getattr(viz, method).return_value = body

    def record_status(*args, **kwargs):
        viz._last_response_status = status
        return body

    getattr(viz, method).side_effect = record_status


def fake_visualization_module(
    intermediate_error=None, contour_error=None, history_error=None
):
    visualization = types.ModuleType("optuna.visualization")
    figures = {
        "history": Mock(name="history"),
        "importance": Mock(name="importance"),
        "intermediate": Mock(name="intermediate"),
        "contour": Mock(name="contour"),
        "pareto": Mock(name="pareto"),
        "timeline": Mock(name="timeline", data=()),
    }
    visualization.plot_optimization_history = Mock(
        return_value=figures["history"], side_effect=history_error
    )
    visualization.plot_param_importances = Mock(return_value=figures["importance"])
    visualization.plot_intermediate_values = Mock(
        return_value=figures["intermediate"], side_effect=intermediate_error
    )
    visualization.plot_contour = Mock(
        return_value=figures["contour"], side_effect=contour_error
    )
    visualization.plot_pareto_front = Mock(return_value=figures["pareto"])
    visualization.plot_timeline = Mock(return_value=figures["timeline"])

    optuna = types.ModuleType("optuna")
    optuna.__path__ = []
    optuna.visualization = visualization
    return optuna, visualization, figures


class TestOptunaEnvironmentIds(unittest.TestCase):
    def test_study_name_slashes_are_sanitized_before_trial_ids_are_used(self):
        trial = make_trial(number=3)
        study = make_study([trial])
        study.study_name = "team/study"
        viz = recording_viz()
        callback = OptunaCallback(viz)

        callback(study, trial)

        self.assertEqual(callback.study_env(study), "optuna_team_study")
        self.assertEqual(
            callback.trial_env(trial, study),
            "optuna_team_study_trial_000003",
        )
        self.assertEqual(callback._trial_envs, ["optuna_team_study_trial_000003"])
        self.assertEqual(
            viz.experiment.call_args.kwargs["env"],
            "optuna_team_study_trial_000003",
        )


class TestOptunaDashboardErrorHandling(unittest.TestCase):
    def test_figure_generation_failure_uses_dashboard_error_policy(self):
        trial = make_trial()
        study = make_study([trial])
        study.best_trial = trial
        optuna, visualization, _ = fake_visualization_module(
            history_error=RuntimeError("figure exploded")
        )
        modules = {
            "optuna": optuna,
            "optuna.visualization": visualization,
        }

        warning_viz = recording_viz()
        warning_callback = OptunaCallback(warning_viz)
        warning_callback._trial_envs = [warning_callback.trial_env(trial, study)]
        with patch.dict(sys.modules, modules):
            with self.assertWarnsRegex(
                RuntimeWarning,
                "failed to update the dashboard: figure exploded",
            ):
                self.assertFalse(warning_callback.update_dashboard(study))
        warning_viz.text.assert_not_called()

        raising_callback = OptunaCallback(Mock(), raise_on_error=True)
        raising_callback._trial_envs = [raising_callback.trial_env(trial, study)]
        with patch.dict(sys.modules, modules):
            with self.assertRaisesRegex(RuntimeError, "figure exploded"):
                raising_callback.update_dashboard(study)


class TestOptunaIntermediateValues(unittest.TestCase):
    def test_logs_intermediate_values_in_step_order_before_final_metric(self):
        viz = recording_viz()
        trial = make_trial(
            values=(0.2,),
            intermediate_values={2: 0.3, 0: 0.9, 1: 0.5},
        )
        callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")

        callback(make_study([trial]), trial)

        self.assertEqual(
            viz.log_metrics.call_args_list,
            [
                call(
                    {"intermediate_value": 0.9},
                    step=0,
                    env="optuna_quadratic_trial_000000",
                ),
                call(
                    {"intermediate_value": 0.5},
                    step=1,
                    env="optuna_quadratic_trial_000000",
                ),
                call(
                    {"intermediate_value": 0.3},
                    step=2,
                    env="optuna_quadratic_trial_000000",
                ),
                call(
                    {"objective": 0.2},
                    env="optuna_quadratic_trial_000000",
                ),
            ],
        )
        self.assertEqual(
            [method[0] for method in viz.method_calls],
            [
                "experiment",
                "log_metrics",
                "log_metrics",
                "log_metrics",
                "log_metrics",
                "finish_experiment",
            ],
        )

    def test_trial_without_intermediate_values_only_logs_final_metric(self):
        viz = recording_viz()
        trial = make_trial(values=(0.2,))
        callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")

        callback(make_study([trial]), trial)

        viz.log_metrics.assert_called_once_with(
            {"objective": 0.2}, env="optuna_quadratic_trial_000000"
        )

    def test_pruned_trial_preserves_intermediate_values_and_failed_status(self):
        viz = recording_viz()
        trial = make_trial(
            state="PRUNED",
            values=None,
            intermediate_values={4: 0.6},
        )
        callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")

        callback(make_study([trial]), trial)

        viz.log_metrics.assert_called_once_with(
            {"intermediate_value": 0.6},
            step=4,
            env="optuna_quadratic_trial_000000",
        )
        self.assertEqual(
            viz.experiment.call_args.kwargs["tags"]["optuna_state"], "PRUNED"
        )
        viz.finish_experiment.assert_called_once_with(
            status="failed", env="optuna_quadratic_trial_000000"
        )

    def test_intermediate_logging_failure_uses_existing_error_policy(self):
        trial = make_trial(intermediate_values={0: 0.9})
        study = make_study([trial])

        warning_viz = recording_viz()
        warning_viz.log_metrics.side_effect = RuntimeError("offline")
        warning_callback = OptunaCallback(warning_viz, dashboard_env="optuna_quadratic")
        with self.assertWarnsRegex(RuntimeWarning, "failed to log trial 0: offline"):
            warning_callback(study, trial)
        warning_viz.finish_experiment.assert_not_called()
        self.assertEqual(warning_callback._trial_envs, [])

        raising_viz = recording_viz()
        raising_viz.log_metrics.side_effect = RuntimeError("offline")
        raising_callback = OptunaCallback(
            raising_viz,
            dashboard_env="optuna_quadratic",
            raise_on_error=True,
        )
        with self.assertRaisesRegex(RuntimeError, "offline"):
            raising_callback(study, trial)


class TestOptunaRejectedWrites(unittest.TestCase):
    """A write the server refuses must not pass for a recorded trial."""

    # What visdom hands back for a generic rejection with no status recorded.
    REJECTED = "<html><title>Visdom - Error</title></html>"

    def test_rerun_into_a_finished_trial_env_warns(self):
        viz = recording_viz()
        reject_with_status(viz, "experiment", 409)
        trial = make_trial()
        callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")

        with self.assertWarnsRegex(
            RuntimeWarning,
            "failed to log trial 0: visdom did not record it in env "
            "'optuna_quadratic_trial_000000'.*already finished there"
            ".*same dashboard_env, use a new one or delete",
        ):
            callback(make_study([trial]), trial)
        viz.log_metrics.assert_not_called()
        viz.finish_experiment.assert_not_called()
        self.assertEqual(callback._trial_envs, [])

    def test_advice_names_study_name_when_envs_come_from_it(self):
        viz = recording_viz()
        reject_with_status(viz, "experiment", 409)
        trial = make_trial()
        callback = OptunaCallback(viz)
        with self.assertWarnsRegex(
            RuntimeWarning,
            "'optuna_quadratic_trial_000000'.*already finished there"
            ".*same study_name, use a new one or delete",
        ):
            callback(make_study([trial]), trial)

    def test_rejection_raises_with_raise_on_error(self):
        viz = recording_viz()
        reject_with_status(viz, "experiment", 409)
        trial = make_trial()
        callback = OptunaCallback(
            viz, dashboard_env="optuna_quadratic", raise_on_error=True
        )
        with self.assertRaisesRegex(RuntimeError, "did not record it"):
            callback(make_study([trial]), trial)

    def test_every_write_is_checked(self):
        trial = make_trial(intermediate_values={0: 0.9})
        for method in ("log_metrics", "finish_experiment"):
            viz = recording_viz()
            reject_with_status(viz, method, 409)
            callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")
            with self.assertWarnsRegex(RuntimeWarning, "did not record it"):
                callback(make_study([trial]), trial)
            self.assertEqual(callback._trial_envs, [])

    def test_unreachable_server_warns(self):
        viz = recording_viz()
        viz.experiment.return_value = False
        trial = make_trial()
        callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")
        with self.assertWarnsRegex(RuntimeWarning, "did not record it"):
            callback(make_study([trial]), trial)

    def test_a_rejected_metric_closes_the_created_trial_as_failed(self):
        viz = recording_viz()
        reject_with_status(viz, "log_metrics", 409)
        trial = make_trial()
        callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")
        with self.assertWarnsRegex(RuntimeWarning, "did not record it"):
            callback(make_study([trial]), trial)
        viz.finish_experiment.assert_called_once_with(
            status="failed", env="optuna_quadratic_trial_000000"
        )

    @staticmethod
    def _unreachable_metric_write(viz):
        viz.log_metrics.return_value = False

    @staticmethod
    def _metric_write_raises(viz):
        viz.log_metrics.side_effect = ConnectionError("network down")

    @staticmethod
    def _metric_write_server_error(viz):
        reject_with_status(viz, "log_metrics", 503)

    @staticmethod
    def _metric_write_rate_limited(viz):
        reject_with_status(viz, "log_metrics", 429)

    def test_a_transient_metric_failure_leaves_the_trial_open(self):
        """A network or server error isn't final, so the trial stays open."""
        for break_it in (
            self._unreachable_metric_write,
            self._metric_write_raises,
            self._metric_write_server_error,
            self._metric_write_rate_limited,
        ):
            viz = recording_viz()
            break_it(viz)
            trial = make_trial()
            callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")
            with self.assertWarns(RuntimeWarning):
                callback(make_study([trial]), trial)
            viz.finish_experiment.assert_not_called()
            self.assertEqual(callback._trial_envs, [])

    def test_one_lost_intermediate_value_does_not_lose_the_rest(self):
        env = "optuna_quadratic_trial_000000"
        for status in (503, 429):
            with self.subTest(status=status):
                viz = recording_viz()
                stored = viz.log_metrics.return_value

                def reply(*args, **kwargs):
                    # only the first intermediate value is lost
                    if kwargs.get("step") == 0:
                        viz._last_response_status = status
                        return "<html>error</html>"
                    return stored

                viz.log_metrics.side_effect = reply
                trial = make_trial(intermediate_values={0: 0.9, 1: 0.5})
                callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")
                with self.assertWarnsRegex(RuntimeWarning, "status {}".format(status)):
                    callback(make_study([trial]), trial)
                self.assertEqual(
                    viz.log_metrics.call_args_list,
                    [
                        call({"intermediate_value": 0.9}, step=0, env=env),
                        call({"intermediate_value": 0.5}, step=1, env=env),
                        call({"objective": 0.25}, env=env),
                    ],
                )
                viz.finish_experiment.assert_called_once_with(
                    status="finished", env=env
                )
                self.assertEqual(callback._trial_envs, [])

    def test_a_rejected_finish_is_not_sent_again(self):
        viz = recording_viz()
        reject_with_status(viz, "finish_experiment", 409)
        trial = make_trial()
        callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")
        with self.assertWarnsRegex(RuntimeWarning, "did not record it"):
            callback(make_study([trial]), trial)
        viz.finish_experiment.assert_called_once_with(
            status="finished", env="optuna_quadratic_trial_000000"
        )

    def test_a_reply_without_env_id_is_not_taken_as_recorded(self):
        viz = recording_viz()
        viz.experiment.return_value = {"error": "something else"}
        trial = make_trial()
        callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")
        with self.assertWarnsRegex(RuntimeWarning, "did not record it"):
            callback(make_study([trial]), trial)

    def test_a_401_or_403_names_the_key_or_readonly_mode_not_an_old_run(self):
        """An expired key or a readonly server is not a conflict with a past run."""
        for status in (401, 403):
            viz = recording_viz()
            reject_with_status(viz, "log_metrics", status)
            trial = make_trial()
            callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")
            with self.assertWarnsRegex(
                RuntimeWarning,
                r"status {}.*API key.*readonly".format(status),
            ) as caught:
                callback(make_study([trial]), trial)
            self.assertNotIn("study_name", str(caught.warning))
            self.assertNotIn("dashboard_env", str(caught.warning))
            # Still a final rejection: the half-written trial is closed.
            viz.finish_experiment.assert_called_once_with(
                status="failed", env="optuna_quadratic_trial_000000"
            )

    def test_a_400_names_the_status_not_an_old_run(self):
        """A malformed request is a bug in this integration, not a stale run."""
        viz = recording_viz()
        reject_with_status(viz, "experiment", 400)
        trial = make_trial()
        callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")
        with self.assertWarnsRegex(RuntimeWarning, "status 400") as caught:
            callback(make_study([trial]), trial)
        self.assertNotIn("study_name", str(caught.warning))
        self.assertNotIn("already finished there", str(caught.warning))

    def test_a_404_mid_trial_still_closes_it_as_failed(self):
        """A rejection the server never gave a status 409 still ends the trial.

        This is the gap that used to leave a trial open forever: a rejection
        that was not the one case the old code recognised as final was never
        closed, so it never finished and stayed out of the dashboard.
        """
        viz = recording_viz()
        reject_with_status(viz, "log_metrics", 404)
        trial = make_trial(intermediate_values={0: 0.9})
        callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")
        with self.assertWarnsRegex(RuntimeWarning, "status 404"):
            callback(make_study([trial]), trial)
        viz.finish_experiment.assert_called_once_with(
            status="failed", env="optuna_quadratic_trial_000000"
        )

    def test_a_refused_cleanup_is_reported_with_the_original_error(self):
        viz = recording_viz()
        reject_with_status(viz, "log_metrics", 409)
        reject_with_status(viz, "finish_experiment", 403)
        trial = make_trial()
        callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            callback(make_study([trial]), trial)
        messages = [str(w.message) for w in caught]
        self.assertTrue(
            any(
                "could not mark trial 0 as failed" in m and "403" in m for m in messages
            )
        )
        self.assertTrue(
            any(
                "failed to log trial 0" in m and "already finished" in m
                for m in messages
            )
        )

    def test_a_refused_cleanup_does_not_hide_the_original_error(self):
        viz = recording_viz()
        reject_with_status(viz, "log_metrics", 409)
        reject_with_status(viz, "finish_experiment", 403)
        trial = make_trial()
        callback = OptunaCallback(
            viz, dashboard_env="optuna_quadratic", raise_on_error=True
        )
        with self.assertWarnsRegex(RuntimeWarning, "could not mark trial 0"):
            with self.assertRaisesRegex(RuntimeError, "already finished"):
                callback(make_study([trial]), trial)

    def test_a_rejection_with_no_status_still_closes_the_trial(self):
        """Covers a client that leaves no status (an older or custom one),
        so the old behaviour -- warn and still close a half-written trial --
        is kept rather than silently leaving it open."""
        viz = recording_viz()
        viz.experiment.return_value = self.REJECTED
        trial = make_trial()
        callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")
        with self.assertWarnsRegex(RuntimeWarning, "did not record it"):
            callback(make_study([trial]), trial)
        viz.log_metrics.assert_not_called()
        viz.finish_experiment.assert_not_called()

    def test_offline_client_is_not_a_rejection(self):
        """True is the client's offline sentinel; nothing could be confirmed."""
        viz = Mock()
        viz.experiment.return_value = True
        viz.log_metrics.return_value = True
        viz.finish_experiment.return_value = True
        trial = make_trial()
        callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            callback(make_study([trial]), trial)

    def test_recorded_writes_do_not_warn(self):
        stored = {"env_id": "optuna_quadratic_trial_000000"}
        viz = recording_viz()
        viz.experiment.return_value = stored
        viz.log_metrics.return_value = stored
        viz.finish_experiment.return_value = stored
        trial = make_trial()
        callback = OptunaCallback(viz, dashboard_env="optuna_quadratic")
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            callback(make_study([trial]), trial)
        self.assertEqual(callback._trial_envs, ["optuna_quadratic_trial_000000"])

    def test_the_dashboard_refreshes_after_a_trial_that_failed_to_log(self):
        """The dashboard is built from the study, so it still has the trial."""
        for reply in (self.REJECTED, False):
            with self.subTest(reply=reply):
                viz = recording_viz()
                viz.experiment.return_value = reply
                trial = make_trial()
                callback = OptunaCallback(
                    viz, dashboard_env="optuna_quadratic", create_dashboard=True
                )
                with patch.object(callback, "update_dashboard") as update_dashboard:
                    with self.assertWarns(RuntimeWarning):
                        callback(make_study([trial]), trial)
                update_dashboard.assert_called_once()
                self.assertEqual(callback._trial_envs, [])


class TestResponseStatusPerThread(unittest.TestCase):
    """Callbacks run on Optuna's worker threads and share one client."""

    def test_each_thread_reads_its_own_status(self):
        import visdom

        with tempfile.TemporaryDirectory() as tmp:
            viz = visdom.Visdom(
                offline=True, log_to_filename=os.path.join(tmp, "visdom.log")
            )
        viz._last_response_status = 409
        seen = []

        def other_worker():
            seen.append(viz._last_response_status)
            viz._last_response_status = 403

        worker = threading.Thread(target=other_worker)
        worker.start()
        worker.join()
        self.assertEqual(seen, [None])
        self.assertEqual(viz._last_response_status, 409)


class TestOptunaIntermediateDashboard(unittest.TestCase):
    def dashboard_figures(self, trial, intermediate_error=None):
        optuna, visualization, figures = fake_visualization_module(
            intermediate_error=intermediate_error
        )
        modules = {
            "optuna": optuna,
            "optuna.visualization": visualization,
        }
        callback = OptunaCallback(Mock(), dashboard_env="optuna_quadratic")
        with patch.dict(sys.modules, modules):
            result = callback._dashboard_figures(make_study([trial]))
        return result, visualization, figures

    def test_adds_intermediate_figure_when_values_exist(self):
        trial = make_trial(intermediate_values={0: 0.9})

        result, visualization, figures = self.dashboard_figures(trial)

        self.assertEqual(
            [win for win, _ in result],
            ["optuna-history", "optuna-intermediate-values", "optuna-timeline"],
        )
        visualization.plot_intermediate_values.assert_called_once()
        figures["intermediate"].update_layout.assert_called_once_with(
            title="Optuna Intermediate Values"
        )

    def test_skips_intermediate_figure_when_values_are_absent(self):
        result, visualization, _ = self.dashboard_figures(make_trial())

        self.assertEqual(
            [win for win, _ in result],
            ["optuna-history", "optuna-timeline"],
        )
        visualization.plot_intermediate_values.assert_not_called()

    def test_skips_intermediate_figure_when_optuna_cannot_build_it(self):
        trial = make_trial(intermediate_values={0: 0.9})

        result, visualization, _ = self.dashboard_figures(
            trial, intermediate_error=ValueError("not enough data")
        )

        self.assertEqual(
            [win for win, _ in result],
            ["optuna-history", "optuna-timeline"],
        )
        visualization.plot_intermediate_values.assert_called_once()


class TestOptunaContourDashboard(unittest.TestCase):
    def test_skips_contour_when_optuna_rejects_params(self):
        trials = [make_trial(number=0), make_trial(number=1)]
        study = make_study(trials)
        optuna, visualization, figures = fake_visualization_module(
            contour_error=ValueError("parameter has not been sampled")
        )
        callback = OptunaCallback(
            Mock(),
            dashboard_env="optuna_quadratic",
            contour_params=["x", "missing"],
        )

        with patch.dict(
            sys.modules,
            {"optuna": optuna, "optuna.visualization": visualization},
        ):
            result = callback._dashboard_figures(study)

        self.assertEqual(
            [win for win, _ in result],
            ["optuna-history", "optuna-importance", "optuna-timeline"],
        )
        visualization.plot_contour.assert_called_once_with(
            study,
            params=["x", "missing"],
            target_name="objective",
        )
        figures["contour"].update_layout.assert_not_called()


class TestOptunaMultiObjective(unittest.TestCase):
    def test_logs_two_objectives_and_adds_pareto_front(self):
        trial = make_trial(values=(0.92, 18.4))
        study = SimpleNamespace(
            study_name="accuracy-latency",
            directions=[
                SimpleNamespace(name="MAXIMIZE"),
                SimpleNamespace(name="MINIMIZE"),
            ],
            metric_names=None,
            best_trials=[trial],
            get_trials=Mock(return_value=[trial]),
        )
        viz = recording_viz()
        callback = OptunaCallback(
            viz,
            dashboard_env="optuna_accuracy_latency",
            objective_names=["accuracy", "latency_ms"],
        )

        callback(study, trial)

        viz.log_metrics.assert_called_once_with(
            {"accuracy": 0.92, "latency_ms": 18.4},
            env="optuna_accuracy_latency_trial_000000",
        )
        self.assertEqual(
            viz.experiment.call_args.kwargs["tags"]["optuna_direction"],
            "maximize,minimize",
        )

        optuna, visualization, figures = fake_visualization_module()
        with patch.dict(
            sys.modules,
            {"optuna": optuna, "optuna.visualization": visualization},
        ):
            result = callback._dashboard_figures(study)

        self.assertEqual(
            [win for win, _ in result],
            [
                "optuna-history-0",
                "optuna-history-1",
                "optuna-pareto-front",
                "optuna-timeline",
            ],
        )
        visualization.plot_pareto_front.assert_called_once_with(
            study,
            target_names=["accuracy", "latency_ms"],
        )
        figures["pareto"].update_layout.assert_called_once_with(
            title="Optuna Pareto Front"
        )

    def test_logs_three_objectives_and_adds_pareto_front(self):
        trial = make_trial(values=(0.92, 18.4, 512.0))
        study = SimpleNamespace(
            study_name="accuracy-latency-memory",
            directions=[
                SimpleNamespace(name="MAXIMIZE"),
                SimpleNamespace(name="MINIMIZE"),
                SimpleNamespace(name="MINIMIZE"),
            ],
            metric_names=None,
            best_trials=[trial],
            get_trials=Mock(return_value=[trial]),
        )
        viz = recording_viz()
        callback = OptunaCallback(
            viz,
            dashboard_env="optuna_accuracy_latency_memory",
            objective_names=["accuracy", "latency_ms", "memory_mb"],
        )

        callback(study, trial)

        viz.log_metrics.assert_called_once_with(
            {"accuracy": 0.92, "latency_ms": 18.4, "memory_mb": 512.0},
            env="optuna_accuracy_latency_memory_trial_000000",
        )

        optuna, visualization, figures = fake_visualization_module()
        with patch.dict(
            sys.modules,
            {"optuna": optuna, "optuna.visualization": visualization},
        ):
            result = callback._dashboard_figures(study)

        self.assertEqual(
            [win for win, _ in result],
            [
                "optuna-history-0",
                "optuna-history-1",
                "optuna-history-2",
                "optuna-pareto-front",
                "optuna-timeline",
            ],
        )
        visualization.plot_pareto_front.assert_called_once_with(
            study,
            target_names=["accuracy", "latency_ms", "memory_mb"],
        )
        figures["pareto"].update_layout.assert_called_once_with(
            title="Optuna Pareto Front"
        )


STORED = '{"env_id": "stored"}'


def _log_trial(client, raise_exceptions, statuses, trial, **kwargs):
    """Log ``trial`` through a real client whose requests get ``statuses``.

    A 200 answers with the stored experiment, any other status with an error
    page; the last status repeats. Returns the actions that were posted and the
    warnings that were raised.
    """
    client.raise_exceptions = raise_exceptions
    answers = list(statuses)
    posted = []

    def post(url, data=None, **_):
        msg = json.loads(data)
        posted.append(
            (msg["action"], msg.get("status"), sorted(msg.get("metrics", {})))
        )
        status = answers.pop(0) if len(answers) > 1 else answers[0]
        return Mock(
            status_code=status,
            reason="",
            text=STORED if status == 200 else "<html>error</html>",
        )

    client._session = Mock(post=Mock(side_effect=post))
    client._pid = os.getpid()
    client.__dict__.pop("_handle_post", None)
    callback = OptunaCallback(client, create_dashboard=False, **kwargs)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        callback(make_study([trial]), trial)
    return posted, [str(w.message) for w in caught], callback._trial_envs


WITH_STEPS = {"intermediate_values": {0: 0.5, 1: 0.4}}


@pytest.mark.parametrize(
    "statuses, trial",
    [
        ([200, 413, 200], WITH_STEPS),
        ([413], WITH_STEPS),
        ([409], {}),
        ([200, 200, 200, 409, 200], WITH_STEPS),
        ([200, 500, 200], WITH_STEPS),
        ([200, 429, 200], WITH_STEPS),
        ([200, 200, 404, 409], {}),
        ([200, 413, 409], WITH_STEPS),
        ([200, 413, 503], WITH_STEPS),
        ([200, 403, 200], WITH_STEPS),
    ],
    ids=[
        "413_on_a_step",
        "413_on_the_params",
        "409_on_the_params",
        "409_on_the_objective",
        "500_on_a_step",
        "429_on_a_step",
        "404_on_finish",
        "409_when_closing_as_failed",
        "503_when_closing_as_failed",
        "403_on_a_step",
    ],
)
def test_raise_exceptions_ends_a_trial_as_without_it(offline_client, statuses, trial):
    """A ServerError is the server's reply, so the trial ends the same way."""
    without = _log_trial(offline_client, False, statuses, make_trial(**trial))
    with_raise = _log_trial(offline_client, True, statuses, make_trial(**trial))
    assert with_raise == without


def test_a_413_on_a_step_marks_the_trial_failed(offline_client):
    posted, caught, envs = _log_trial(
        offline_client, True, [200, 413, 200], make_trial(**WITH_STEPS)
    )
    assert posted[-1] == ("finish", "failed", [])
    assert ("metrics", None, ["objective"]) not in posted
    assert any("rejected the request (status 413)" in w for w in caught)
    assert envs == []


def test_a_409_keeps_the_new_study_name_advice(offline_client):
    posted, caught, _ = _log_trial(offline_client, True, [409], make_trial())
    assert posted == [("log", None, [])]
    assert any("already finished there" in w and "study_name" in w for w in caught)


def test_a_413_raises_as_a_rejected_write_with_raise_on_error(offline_client):
    with pytest.raises(RuntimeError, match=r"rejected the request \(status 413\)"):
        _log_trial(
            offline_client,
            True,
            [200, 413, 200],
            make_trial(**WITH_STEPS),
            raise_on_error=True,
        )


if __name__ == "__main__":
    unittest.main()
