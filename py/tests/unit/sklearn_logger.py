#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for VisdomSklearnLogger.

These exercise the logger's pane-building logic directly (``_log_plain``,
``_log_cv``, ``_log_history``, ``_log_regression_diagnostics``, ``_win``)
against a mocked viz. ``autolog()`` is deliberately never called here: it
monkeypatches every real sklearn estimator class for the life of the
process, which would leak across the rest of the suite. The nested-fit
depth bookkeeping that ``autolog()`` relies on is instead exercised through
``_patch`` against small local classes defined per test.
"""

import unittest
from unittest.mock import Mock, patch

import numpy as np
import pytest
from joblib import parallel_backend
from sklearn.ensemble import (
    GradientBoostingRegressor,
    HistGradientBoostingClassifier,
)
from sklearn.linear_model import LinearRegression, LogisticRegression
from sklearn.model_selection import (
    GridSearchCV,
    cross_val_score,
    cross_val_predict,
    learning_curve,
    validation_curve,
    permutation_test_score,
)
from sklearn.neural_network import MLPClassifier

from visdom.loggers.sklearn import VisdomSklearnLogger

pytestmark = pytest.mark.unit


def _logger():
    return VisdomSklearnLogger(viz=Mock(), env="test_env")


class TestWin(unittest.TestCase):
    def test_same_estimator_reuses_tag(self):
        """Two panes for one estimator share the same base tag."""
        logger = _logger()
        est = LinearRegression()
        summary = logger._win(est, "summary")
        residuals = logger._win(est, "residuals")
        self.assertEqual(summary.rsplit("_", 1)[0], residuals.rsplit("_", 1)[0])

    def test_distinct_estimators_get_distinct_tags(self):
        """Two separate instances of the same class get separate tags."""
        logger = _logger()
        a, b = LinearRegression(), LinearRegression()
        self.assertNotEqual(logger._win(a, "summary"), logger._win(b, "summary"))

    def test_win_name_includes_class_and_pane(self):
        """The window id embeds the estimator class name and pane name."""
        logger = _logger()
        win = logger._win(LinearRegression(), "summary")
        self.assertTrue(win.startswith("LinearRegression_"))
        self.assertTrue(win.endswith("_summary"))


class TestRow(unittest.TestCase):
    def test_escapes_html(self):
        """Key and value are HTML-escaped before landing in the table row."""
        row = VisdomSklearnLogger._row("<b>k</b>", "<i>v</i>")
        self.assertIn("&lt;b&gt;k&lt;/b&gt;", row)
        self.assertIn("&lt;i&gt;v&lt;/i&gt;", row)


class TestLogPlainClassifier(unittest.TestCase):
    def setUp(self):
        self.logger = _logger()
        self.X = np.array([[0.0], [1.0], [2.0], [3.0]])
        self.y = np.array([0, 0, 1, 1])
        self.est = LogisticRegression().fit(self.X, self.y)

    def test_text_pane_written_once(self):
        self.logger._log_plain(self.est, self.X, self.y, 0.5)
        self.logger.viz.text.assert_called_once()

    def test_no_residual_scatter_for_classifier(self):
        """Classifiers skip the regression-only residual scatter."""
        self.logger._log_plain(self.est, self.X, self.y, 0.5)
        self.logger.viz.scatter.assert_not_called()

    def test_summary_includes_dataset_shape(self):
        self.logger._log_plain(self.est, self.X, self.y, 0.5)
        body = self.logger.viz.text.call_args[0][0]
        self.assertIn("4 x 1", body)

    def test_summary_includes_train_score(self):
        self.logger._log_plain(self.est, self.X, self.y, 0.5)
        body = self.logger.viz.text.call_args[0][0]
        self.assertIn("train_score", body)

    def test_refit_reuses_same_win(self):
        """Refitting the same estimator replaces its pane, not a new one."""
        self.logger._log_plain(self.est, self.X, self.y, 0.5)
        win1 = self.logger.viz.text.call_args.kwargs["win"]
        self.logger._log_plain(self.est, self.X, self.y, 0.7)
        win2 = self.logger.viz.text.call_args.kwargs["win"]
        self.assertEqual(win1, win2)


class TestLogPlainRegressor(unittest.TestCase):
    def setUp(self):
        self.logger = _logger()
        self.X = np.array([[0.0], [1.0], [2.0], [3.0]])
        self.y = np.array([0.0, 1.0, 2.0, 3.0])
        self.est = LinearRegression().fit(self.X, self.y)

    def test_residual_scatter_written(self):
        self.logger._log_plain(self.est, self.X, self.y, 0.1)
        self.logger.viz.scatter.assert_called_once()

    def test_summary_includes_rmse_and_mae(self):
        self.logger._log_plain(self.est, self.X, self.y, 0.1)
        body = self.logger.viz.text.call_args[0][0]
        self.assertIn("train_rmse", body)
        self.assertIn("train_mae", body)

    def test_residual_points_shape(self):
        """Residual scatter is Nx2: predicted value, residual."""
        self.logger._log_plain(self.est, self.X, self.y, 0.1)
        points = self.logger.viz.scatter.call_args.kwargs["X"]
        self.assertEqual(points.shape, (4, 2))


class TestRegressionDiagnostics(unittest.TestCase):
    def setUp(self):
        self.logger = _logger()
        self.X = np.array([[0.0], [1.0], [2.0]])
        self.y = np.array([1.0, 2.0, 3.0])
        self.est = LinearRegression().fit(self.X, self.y)

    def test_rmse_and_mae_values(self):
        """rmse/mae are computed from actual residuals, not train_score."""
        self.est.predict = Mock(return_value=np.array([1.0, 2.0, 4.0]))
        rows = []
        points = self.logger._log_regression_diagnostics(self.est, self.X, self.y, rows)
        # residuals = y - pred = [0, 0, -1]
        self.assertAlmostEqual(points[2, 1], -1.0)
        joined = "".join(rows)
        self.assertIn("0.5774", joined)  # rmse = sqrt(1/3)
        self.assertIn("0.3333", joined)  # mae = 1/3

    def test_column_y_is_raveled(self):
        """An (n, 1) y is flattened before diffing against predictions."""
        self.est.predict = Mock(return_value=np.array([1.0, 2.0, 3.0]))
        y_col = self.y.reshape(-1, 1)
        rows = []
        points = self.logger._log_regression_diagnostics(self.est, self.X, y_col, rows)
        self.assertEqual(points.shape, (3, 2))

    def test_classifier_returns_none(self):
        """Classifiers are skipped entirely; no rows are appended."""
        clf = LogisticRegression().fit(self.X, np.array([0, 0, 1]))
        rows = []
        result = self.logger._log_regression_diagnostics(clf, self.X, self.y, rows)
        self.assertIsNone(result)
        self.assertEqual(rows, [])

    def test_y_none_returns_none(self):
        rows = []
        result = self.logger._log_regression_diagnostics(self.est, self.X, None, rows)
        self.assertIsNone(result)

    def test_predict_exception_returns_none(self):
        self.est.predict = Mock(side_effect=ValueError("boom"))
        rows = []
        result = self.logger._log_regression_diagnostics(self.est, self.X, self.y, rows)
        self.assertIsNone(result)
        self.assertEqual(rows, [])

    def test_shape_mismatch_returns_none(self):
        """A wider multioutput prediction than y is dropped, not scattered."""
        self.est.predict = Mock(return_value=np.array([[1.0, 1.0], [2.0, 2.0]]))
        rows = []
        result = self.logger._log_regression_diagnostics(self.est, self.X, self.y, rows)
        self.assertIsNone(result)


class TestLogHistory(unittest.TestCase):
    def test_gradient_boosting_logs_train_score_line(self):
        logger = _logger()
        X = np.arange(20).reshape(-1, 1).astype(float)
        y = X.ravel() * 2
        est = GradientBoostingRegressor(n_estimators=3, random_state=0).fit(X, y)
        logger._log_history(est)
        logger.viz.line.assert_called_once()
        self.assertEqual(len(logger.viz.line.call_args.kwargs["Y"]), 3)

    def test_mlp_without_early_stopping_logs_loss_only(self):
        logger = _logger()
        X = np.array([[0.0, 0.0], [1.0, 1.0], [0.0, 1.0], [1.0, 0.0]])
        y = np.array([0, 1, 1, 0])
        est = MLPClassifier(hidden_layer_sizes=(2,), max_iter=5, random_state=0).fit(
            X, y
        )
        logger._log_history(est)
        self.assertEqual(logger.viz.line.call_count, 1)

    def test_mlp_with_early_stopping_logs_loss_and_validation(self):
        logger = _logger()
        rng = np.random.RandomState(0)
        X = rng.rand(20, 2)
        y = np.array([0, 1] * 10)
        est = MLPClassifier(
            hidden_layer_sizes=(2,),
            max_iter=20,
            early_stopping=True,
            n_iter_no_change=2,
            random_state=0,
        ).fit(X, y)
        logger._log_history(est)
        self.assertEqual(logger.viz.line.call_count, 2)

    def test_estimator_without_history_logs_nothing(self):
        logger = _logger()
        est = LinearRegression().fit(np.array([[0.0], [1.0]]), np.array([0.0, 1.0]))
        logger._log_history(est)
        logger.viz.line.assert_not_called()

    def _hist_gb(self, max_iter=15):
        rng = np.random.RandomState(0)
        X = rng.rand(300, 4)
        y = (X[:, 0] > 0.5).astype(int)
        return HistGradientBoostingClassifier(
            early_stopping=True, max_iter=max_iter, random_state=0
        ).fit(X, y)

    def _plot(self, logger, attr):
        """The call that plotted ``attr``, matched on the whole curve name.

        Titles are "<EstimatorName> <attr>", so a substring test would let
        validation_score_ and validation_scores_ match each other's pane as
        soon as either name changes.
        """
        for call in logger.viz.line.call_args_list:
            if call.kwargs["opts"]["title"].split()[-1] == attr:
                return call.kwargs
        return None

    def test_hist_gradient_boosting_train_score_starts_at_zero(self):
        # train_score_ is (n_iter_ + 1) long: its first entry is the score
        # before the first iteration, so the curve starts at 0, not 1.
        logger = _logger()
        est = self._hist_gb()
        logger._log_history(est)
        plot = self._plot(logger, "train_score_")
        self.assertIsNotNone(plot)
        self.assertEqual(len(est.train_score_), est.n_iter_ + 1)
        self.assertEqual(plot["X"][0], 0)
        self.assertEqual(plot["X"][-1], est.n_iter_)

    def test_hist_gradient_boosting_validation_curve_starts_at_zero(self):
        # The boosting validation history carries the same pre-training
        # entry as train_score_, so it belongs on a zero-based axis too.
        logger = _logger()
        est = self._hist_gb()
        logger._log_history(est)
        plot = self._plot(logger, "validation_score_")
        self.assertIsNotNone(plot)
        self.assertEqual(len(est.validation_score_), est.n_iter_ + 1)
        self.assertEqual(plot["X"][0], 0)
        self.assertEqual(plot["X"][-1], est.n_iter_)

    def test_a_warm_started_mlp_keeps_a_one_based_axis(self):
        # warm_start accumulates epochs across fits while n_iter_ reports
        # only the latest one, so len(curve) can equal n_iter_ + 1 by
        # coincidence. That must not shift MLP's 1-based epochs to 0.
        logger = _logger()
        rng = np.random.RandomState(0)
        X, y = rng.rand(60, 3), (rng.rand(60) > 0.5).astype(int)
        est = MLPClassifier(
            hidden_layer_sizes=(4,),
            max_iter=10,
            early_stopping=True,
            n_iter_no_change=10,
            warm_start=True,
            random_state=0,
        ).fit(X, y)
        est.fit(X, y)
        est.n_iter_ = len(est.validation_scores_) - 1
        logger._log_history(est)
        for attr in ("loss_curve_", "validation_scores_"):
            plot = self._plot(logger, attr)
            self.assertEqual(plot["X"][0], 1, attr)

    def test_validation_curve_starts_at_one_without_a_baseline_entry(self):
        # MLP* normally report one score per epoch and no pre-training entry,
        # so that curve must keep starting at 1.
        logger = _logger()
        est = MLPClassifier(
            hidden_layer_sizes=(2,),
            max_iter=20,
            early_stopping=True,
            n_iter_no_change=2,
            random_state=0,
        ).fit(np.random.RandomState(0).rand(40, 2), np.array([0, 1] * 20))
        self.assertEqual(len(est.validation_scores_), est.n_iter_)
        logger._log_history(est)
        plot = self._plot(logger, "validation_scores_")
        self.assertEqual(plot["X"][0], 1)
        self.assertEqual(plot["X"][-1], len(est.validation_scores_))

    def test_axis_labels_name_the_right_step(self):
        # loss_curve_ counts epochs; the score histories count boosting
        # iterations. The label follows the curve, not the estimator.
        logger = _logger()
        logger._log_history(self._hist_gb())
        for attr in ("train_score_", "validation_score_"):
            self.assertEqual(
                self._plot(logger, attr)["opts"]["xlabel"], "iteration", attr
            )

        mlp_logger = _logger()
        rng = np.random.RandomState(0)
        mlp_logger._log_history(
            MLPClassifier(
                hidden_layer_sizes=(2,),
                max_iter=20,
                early_stopping=True,
                n_iter_no_change=2,
                random_state=0,
            ).fit(rng.rand(40, 2), np.array([0, 1] * 20))
        )
        for attr in ("loss_curve_", "validation_scores_"):
            self.assertEqual(
                self._plot(mlp_logger, attr)["opts"]["xlabel"], "epoch", attr
            )

    def test_gradient_boosting_train_score_still_starts_at_one(self):
        # The older family records only the iterations themselves, so its
        # curve must keep starting at 1.
        logger = _logger()
        X = np.arange(20).reshape(-1, 1).astype(float)
        est = GradientBoostingRegressor(n_estimators=3, random_state=0).fit(
            X, X.ravel() * 2
        )
        logger._log_history(est)
        plot = self._plot(logger, "train_score_")
        self.assertEqual(plot["X"], [1, 2, 3])


class TestValidationCurveDiscovery(unittest.TestCase):
    """The boosting estimators report a validation history under a different
    name than MLP*, and without reporting a loss curve at all."""

    def _hist_gb(self):
        rng = np.random.RandomState(0)
        X = rng.rand(300, 4)
        y = (X[:, 0] > 0.5).astype(int)
        return HistGradientBoostingClassifier(
            early_stopping=True, max_iter=15, random_state=0
        ).fit(X, y)

    def _curves(self, logger):
        """The curve name each pane plotted, taken from the end of its title."""
        return [
            c.kwargs["opts"]["title"].split()[-1]
            for c in logger.viz.line.call_args_list
        ]

    def test_singular_attribute_is_found(self):
        logger = _logger()
        est = self._hist_gb()
        self.assertFalse(hasattr(est, "validation_scores_"))
        self.assertTrue(hasattr(est, "validation_score_"))
        logger._log_history(est)
        self.assertIn("validation_score_", self._curves(logger))

    def test_found_without_a_loss_curve(self):
        # The lookup used to sit inside the loss_curve_ branch, which these
        # estimators never enter.
        logger = _logger()
        est = self._hist_gb()
        self.assertFalse(hasattr(est, "loss_curve_"))
        logger._log_history(est)
        self.assertEqual(logger.viz.line.call_count, 2)

    def test_plural_attribute_still_wins_for_mlp(self):
        logger = _logger()
        rng = np.random.RandomState(0)
        est = MLPClassifier(
            hidden_layer_sizes=(2,),
            max_iter=20,
            early_stopping=True,
            n_iter_no_change=2,
            random_state=0,
        ).fit(rng.rand(40, 2), np.array([0, 1] * 20))
        logger._log_history(est)
        self.assertIn("validation_scores_", self._curves(logger))
        self.assertEqual(logger.viz.line.call_count, 2)

    def test_only_one_validation_curve_when_both_names_exist(self):
        # A future sklearn exposing both aliases must not produce two panes
        # for the same history.
        logger = _logger()
        est = self._hist_gb()
        est.validation_scores_ = list(est.validation_score_)
        logger._log_history(est)
        curves = self._curves(logger)
        self.assertEqual(
            sum(1 for c in curves if c.startswith("validation")), 1, curves
        )


class TestLogCv(unittest.TestCase):
    def setUp(self):
        self.logger = _logger()
        self.X = np.array([[0.0], [1.0], [2.0], [3.0]])
        self.y = np.array([0, 1, 0, 1])

    def test_bar_and_text_written(self):
        gs = GridSearchCV(LogisticRegression(), {"C": [0.1, 1.0]}, cv=2).fit(
            self.X, self.y
        )
        self.logger._log_cv(gs, 1.2)
        self.logger.viz.bar.assert_called_once()
        self.logger.viz.text.assert_called_once()

    def test_summary_includes_best_score_and_params(self):
        gs = GridSearchCV(LogisticRegression(), {"C": [0.1, 1.0]}, cv=2).fit(
            self.X, self.y
        )
        self.logger._log_cv(gs, 1.2)
        body = self.logger.viz.text.call_args[0][0]
        self.assertIn("best_score", body)
        self.assertIn("C", body)

    def test_refit_false_skips_best_score_without_crashing(self):
        """Multi-metric scoring with refit=False leaves best_score_ and
        best_params_ undefined on the estimator, unlike single-metric
        scoring where they remain available even with refit=False."""
        gs = GridSearchCV(
            LogisticRegression(),
            {"C": [0.1, 1.0]},
            cv=2,
            scoring=["accuracy", "f1_macro"],
            refit=False,
        ).fit(self.X, self.y)
        self.logger._log_cv(gs, 1.2)
        body = self.logger.viz.text.call_args[0][0]
        self.assertIn("refit=False", body)
        self.assertNotIn(">best_score<", body)

    def test_multi_metric_uses_refit_metric_score_key(self):
        gs = GridSearchCV(
            LogisticRegression(),
            {"C": [0.1, 1.0]},
            cv=2,
            scoring=["accuracy", "f1_macro"],
            refit="accuracy",
        ).fit(self.X, self.y)
        self.logger._log_cv(gs, 1.2)
        opts = self.logger.viz.bar.call_args.kwargs["opts"]
        self.assertEqual(opts["ylabel"], "mean_test_accuracy")


class TestPatchDepth(unittest.TestCase):
    """Covers the nested-fit dedup logic ``_patch`` builds for autolog()."""

    def setUp(self):
        self.logger = _logger()
        VisdomSklearnLogger.active = self.logger

    def tearDown(self):
        VisdomSklearnLogger.active = None

    def test_single_fit_logs_once(self):
        class Est:
            def fit(self, X, y=None):
                return self

        self.logger._patch(Est, is_cv=False)
        with patch.object(self.logger, "_log_plain") as mock_log:
            Est().fit(np.zeros((2, 1)), np.zeros(2))
        mock_log.assert_called_once()

    def test_double_patch_is_noop(self):
        class Est:
            def fit(self, X, y=None):
                return self

        self.logger._patch(Est, is_cv=False)
        patched_once = Est.fit
        self.logger._patch(Est, is_cv=False)
        self.assertIs(Est.fit, patched_once)

    def test_nested_fit_logs_only_outer(self):
        """A CV-style outer fit that calls an inner fit logs once, for the
        outer estimator, not the inner one it drives per fold."""

        class Inner:
            def fit(self, X, y=None):
                return self

        class Outer:
            def __init__(self):
                self.inner = Inner()

            def fit(self, X, y=None):
                self.inner.fit(X, y)
                return self

        self.logger._patch(Inner, is_cv=False)
        self.logger._patch(Outer, is_cv=False)
        with patch.object(self.logger, "_log_plain") as mock_log:
            outer = Outer().fit(np.zeros((2, 1)), np.zeros(2))
        mock_log.assert_called_once()
        self.assertIs(mock_log.call_args[0][0], outer)

    def test_cross_validation_does_not_log_each_fold(self):
        """The shared sklearn worker suppresses estimator-level fold logs."""
        self.logger._patch_cv_helpers()
        self.logger._patch(LogisticRegression, is_cv=False)
        X = np.arange(24, dtype=float).reshape(12, 2)
        y = np.array([0, 1] * 6)

        with patch.object(self.logger, "_log_plain") as mock_log:
            with parallel_backend("threading"):
                cross_val_score(LogisticRegression(), X, y, cv=3, n_jobs=2)

        mock_log.assert_not_called()

    def test_threaded_grid_search_logs_only_the_search(self):
        """Fold fits in joblib threads do not become separate model panes."""
        self.logger._patch_cv_helpers()
        self.logger._patch(LogisticRegression, is_cv=False)
        self.logger._patch(GridSearchCV, is_cv=True)
        X = np.arange(24, dtype=float).reshape(12, 2)
        y = np.array([0, 1] * 6)
        search = GridSearchCV(LogisticRegression(), {"C": [0.1, 1.0]}, cv=3, n_jobs=2)

        with patch.object(self.logger, "_log_plain") as mock_plain:
            with patch.object(self.logger, "_log_cv") as mock_cv:
                with parallel_backend("threading"):
                    search.fit(X, y)

        mock_plain.assert_not_called()
        mock_cv.assert_called_once()
        self.assertIs(mock_cv.call_args.args[0], search)

    def test_logging_exception_is_swallowed_and_warned(self):
        """A failure while building panes must not break the user's fit()."""

        class Est:
            def fit(self, X, y=None):
                return self

        self.logger._patch(Est, is_cv=False)
        with patch.object(self.logger, "_log_plain", side_effect=RuntimeError("boom")):
            with self.assertWarns(UserWarning):
                result = Est().fit(np.zeros((2, 1)), np.zeros(2))
        self.assertIsInstance(result, Est)

    def _assert_linear_diagnostics_logged(self, fit_call):
        """Run a regression fit call and verify target-dependent metrics."""

        class Reg(LinearRegression):
            pass

        self.logger._patch(Reg, is_cv=False)
        X = np.array([[0.0], [1.0], [2.0], [3.0]])
        y = np.array([1.0, 3.0, 3.0, 5.0])
        fit_call(Reg(), X, y)

        body = self.logger.viz.text.call_args[0][0]
        self.assertIn("4 x 1", body)
        self.assertIn("train_score", body)
        self.assertIn("0.9000", body)
        self.assertIn("train_rmse", body)
        self.assertIn("0.4472", body)
        self.assertIn("train_mae", body)
        self.assertIn("0.4000", body)

        self.logger.viz.scatter.assert_called_once()
        scatter_pts = self.logger.viz.scatter.call_args.kwargs["X"]
        expected_pts = np.array([[1.2, -0.2], [2.4, 0.6], [3.6, -0.6], [4.8, 0.2]])
        np.testing.assert_allclose(scatter_pts, expected_pts)

    def test_keyword_xy_forwarded_to_plain_logging(self):
        """Calling fit(X=..., y=...) logs dataset shape, score, and residuals."""
        self._assert_linear_diagnostics_logged(lambda reg, X, y: reg.fit(X=X, y=y))

    def test_positional_x_keyword_y_forwarded_to_plain_logging(self):
        """Calling fit(X, y=...) still preserves y for score and residuals."""
        self._assert_linear_diagnostics_logged(lambda reg, X, y: reg.fit(X, y=y))

    def test_keyword_y_only_estimator_logs_dataset_shape(self):
        """Estimators whose sole fit argument is y still log dataset shape."""
        from sklearn.preprocessing import LabelEncoder

        class Encoder(LabelEncoder):
            pass

        self.logger._patch(Encoder, is_cv=False)
        Encoder().fit(y=np.array(["a", "b", "c", "a"]))

        body = self.logger.viz.text.call_args[0][0]
        self.assertIn("4 x 1", body)

    def test_keyword_x_without_y_logs_dataset_shape(self):
        """Unsupervised estimators called as fit(X=...) keep dataset shape."""
        from sklearn.base import BaseEstimator

        class Unsupervised(BaseEstimator):
            def fit(self, X):
                return self

        self.logger._patch(Unsupervised, is_cv=False)
        Unsupervised().fit(X=np.zeros((5, 3)))

        body = self.logger.viz.text.call_args[0][0]
        self.assertIn("5 x 3", body)

    def test_inactive_logger_does_not_crash_patched_fit(self):
        """Clearing VisdomSklearnLogger.active lets patched fit() run normally."""

        class Est:
            def fit(self, X, y=None):
                return "fitted"

        class SearchEst:
            def fit(self, X, y=None):
                return "cv-fitted"

        self.logger._patch(Est, is_cv=False)
        self.logger._patch(SearchEst, is_cv=True)
        VisdomSklearnLogger.active = None

        self.assertEqual(Est().fit(np.zeros((2, 1)), np.zeros(2)), "fitted")
        self.assertEqual(SearchEst().fit(np.zeros((2, 1)), np.zeros(2)), "cv-fitted")
        self.logger.viz.text.assert_not_called()
        self.logger.viz.bar.assert_not_called()

    def test_zero_dimensional_x_does_not_raise_in_log_plain(self):
        """A 0-D array passed as X skips the dataset row instead of crashing."""
        est = LogisticRegression().fit(
            np.array([[0.0], [1.0], [2.0], [3.0]]), np.array([0, 0, 1, 1])
        )
        self.logger._log_plain(est, np.array(1.0), None, 0.1)
        body = self.logger.viz.text.call_args[0][0]
        self.assertNotIn("dataset", body)


class TestPipelineHistory(unittest.TestCase):
    """Only the outer fit is logged, and a Pipeline has no history of its
    own, so the curve comes from its final step."""

    def setUp(self):
        rng = np.random.RandomState(0)
        self.X = rng.rand(60, 3)
        self.y = (self.X[:, 0] > 0.5).astype(int)

    @staticmethod
    def pipeline(*steps):
        from sklearn.pipeline import make_pipeline
        from sklearn.preprocessing import StandardScaler

        return make_pipeline(StandardScaler(), *steps)

    def titles(self, logger):
        return [c.kwargs["opts"]["title"] for c in logger.viz.line.call_args_list]

    _SAME_Y = object()

    def log(self, est, y=_SAME_Y):
        logger = _logger()
        logger._log_plain(est, self.X, self.y if y is self._SAME_Y else y, 0.1)
        return logger

    def test_the_final_steps_loss_curve_is_plotted(self):
        mlp = MLPClassifier(hidden_layer_sizes=(2,), max_iter=5, random_state=0)
        est = self.pipeline(mlp).fit(self.X, self.y)
        self.assertEqual(self.titles(self.log(est)), ["MLPClassifier loss_curve_"])

    def test_the_final_steps_train_score_is_plotted(self):
        gb = GradientBoostingRegressor(n_estimators=3, random_state=0)
        est = self.pipeline(gb).fit(self.X, self.X[:, 0])
        logger = self.log(est, y=self.X[:, 0])
        self.assertIn("GradientBoostingRegressor train_score_", self.titles(logger))

    def test_a_hist_gradient_boosting_step_keeps_its_zero_based_curves(self):
        """The model's own axis and validation curve, in the Pipeline's panes."""
        hgb = HistGradientBoostingClassifier(
            early_stopping=True, max_iter=10, random_state=0
        )
        est = self.pipeline(hgb).fit(self.X, self.y)
        logger = self.log(est)
        plots = {
            c.kwargs["opts"]["title"]: c.kwargs for c in logger.viz.line.call_args_list
        }
        for attr in ("train_score_", "validation_score_"):
            plot = plots["HistGradientBoostingClassifier " + attr]
            self.assertEqual(plot["X"], list(range(len(getattr(est[-1], attr)))))
            self.assertEqual(plot["win"], logger._win(est, attr))

    def test_a_nested_pipeline_is_unwrapped_to_the_model(self):
        mlp = MLPClassifier(hidden_layer_sizes=(2,), max_iter=5, random_state=0)
        est = self.pipeline(self.pipeline(mlp)).fit(self.X, self.y)
        self.assertEqual(self.titles(self.log(est)), ["MLPClassifier loss_curve_"])

    def test_a_passthrough_final_step_plots_nothing(self):
        from sklearn.pipeline import Pipeline
        from sklearn.preprocessing import StandardScaler

        est = Pipeline([("scale", StandardScaler()), ("last", "passthrough")])
        est.fit(self.X)
        self.log(est, y=None).viz.line.assert_not_called()

    def test_refitting_the_pipeline_reuses_the_curves_window(self):
        mlp = MLPClassifier(hidden_layer_sizes=(2,), max_iter=5, random_state=0)
        est = self.pipeline(mlp)
        logger = _logger()
        wins = []
        for _ in range(2):
            est.fit(self.X, self.y)
            logger._log_plain(est, self.X, self.y, 0.1)
            wins.append(logger.viz.line.call_args.kwargs["win"])
        self.assertEqual(wins[0], wins[1])

    def test_the_summary_still_describes_the_pipeline(self):
        mlp = MLPClassifier(hidden_layer_sizes=(2,), max_iter=5, random_state=0)
        est = self.pipeline(mlp).fit(self.X, self.y)
        body = self.log(est).viz.text.call_args[0][0]
        self.assertIn("Pipeline", body)

    def test_pipelines_sharing_a_model_keep_their_own_windows(self):
        """The pane belongs to the Pipeline that was fitted, not to the model
        object, which two pipelines can share."""
        from sklearn.preprocessing import MinMaxScaler

        mlp = MLPClassifier(hidden_layer_sizes=(2,), max_iter=5, random_state=0)
        logger = _logger()
        wins = []
        for first in (MinMaxScaler(), MinMaxScaler()):
            est = self.pipeline(first, mlp).fit(self.X, self.y)
            logger._log_plain(est, self.X, self.y, 0.1)
            wins.append(logger.viz.line.call_args.kwargs["win"])
        self.assertNotEqual(wins[0], wins[1])

    def test_an_unhashable_final_model_still_gets_its_curve(self):
        class Unhashable(MLPClassifier):
            def __eq__(self, other):
                return self is other

            __hash__ = None

        model = Unhashable(hidden_layer_sizes=(2,), max_iter=5, random_state=0)
        est = self.pipeline(model).fit(self.X, self.y)
        self.assertEqual(self.titles(self.log(est)), ["Unhashable loss_curve_"])

    def test_a_search_plots_its_refitted_models_curve(self):
        mlp = MLPClassifier(hidden_layer_sizes=(2,), max_iter=5, random_state=0)
        search = GridSearchCV(
            self.pipeline(mlp), {"mlpclassifier__alpha": [1e-4, 1e-2]}, cv=2
        ).fit(self.X, self.y)
        logger = _logger()
        logger._log_cv(search, 0.1)
        self.assertEqual(self.titles(logger), ["MLPClassifier loss_curve_"])

    def test_a_search_without_refit_plots_no_curve(self):
        mlp = MLPClassifier(hidden_layer_sizes=(2,), max_iter=5, random_state=0)
        search = GridSearchCV(
            self.pipeline(mlp),
            {"mlpclassifier__alpha": [1e-4, 1e-2]},
            cv=2,
            refit=False,
        ).fit(self.X, self.y)
        logger = _logger()
        logger._log_cv(search, 0.1)
        logger.viz.line.assert_not_called()

    def test_a_stale_best_estimator_is_not_plotted_after_refit_false(self):
        """sklearn keeps best_estimator_ from an earlier refit=True fit."""
        mlp = MLPClassifier(hidden_layer_sizes=(2,), max_iter=5, random_state=0)
        search = GridSearchCV(
            self.pipeline(mlp), {"mlpclassifier__alpha": [1e-4, 1e-2]}, cv=2
        ).fit(self.X, self.y)
        search.set_params(refit=False).fit(self.X, self.y)
        self.assertTrue(hasattr(search, "best_estimator_"))
        logger = _logger()
        logger._log_cv(search, 0.1)
        logger.viz.line.assert_not_called()


@pytest.mark.parametrize(
    "helper,kwargs",
    [
        (cross_val_predict, {}),
        (permutation_test_score, {"n_permutations": 2, "random_state": 0}),
        (learning_curve, {"train_sizes": [0.5, 1.0]}),
        (validation_curve, {"param_name": "max_iter", "param_range": [100, 200]}),
    ],
)
@pytest.mark.parametrize("n_jobs", [1, 2])
def test_cv_helpers_suppress_folds(helper, kwargs, n_jobs, monkeypatch):
    logger = _logger()
    monkeypatch.setattr(VisdomSklearnLogger, "active", logger)
    logger._patch_cv_helpers()

    class Est(LogisticRegression):
        pass

    logger._patch(Est, is_cv=False)
    X = np.arange(48, dtype=float).reshape(24, 2)
    y = np.array([0, 1] * 12)
    with patch.object(logger, "_log_plain") as log:
        with parallel_backend("threading"):
            helper(Est(), X, y, cv=3, n_jobs=n_jobs, **kwargs)
        log.assert_not_called()
        Est().fit(X, y)
        log.assert_called_once()


@pytest.mark.parametrize("n_jobs", [1, 2])
def test_incremental_learning_curve_suppresses_folds(n_jobs, monkeypatch):
    from sklearn.neural_network import _multilayer_perceptron
    from sklearn.preprocessing import LabelBinarizer

    logger = _logger()
    monkeypatch.setattr(VisdomSklearnLogger, "active", logger)
    logger._patch_cv_helpers()

    class Labels(LabelBinarizer):
        pass

    logger._patch(Labels, is_cv=False)
    monkeypatch.setattr(_multilayer_perceptron, "LabelBinarizer", Labels)
    X = np.arange(48, dtype=float).reshape(24, 2)
    y = np.array([0, 1] * 12)
    with patch.object(logger, "_log_plain") as log:
        with parallel_backend("threading"):
            sizes, train_scores, test_scores = learning_curve(
                MLPClassifier(hidden_layer_sizes=(2,), random_state=0),
                X,
                y,
                cv=3,
                train_sizes=[0.5, 1.0],
                exploit_incremental_learning=True,
                n_jobs=n_jobs,
            )
        np.testing.assert_array_equal(sizes, [8, 16])
        assert train_scores.shape == test_scores.shape == (2, 3)
        log.assert_not_called()
        Labels().fit(y)
        log.assert_called_once()


def test_cv_suppression_survives_logger_replacement_and_exception(monkeypatch):
    from sklearn.model_selection import _validation

    logger = _logger()
    replacement = _logger()
    monkeypatch.setattr(VisdomSklearnLogger, "active", logger)

    class Est:
        def fit(self):
            return self

    logger._patch(Est, is_cv=False)

    def worker():
        VisdomSklearnLogger.active = replacement
        Est().fit()
        raise RuntimeError("worker failed")

    monkeypatch.setattr(_validation, "_fit_and_predict", worker)
    logger._patch_cv_helpers()
    wrapped = _validation._fit_and_predict
    logger._patch_cv_helpers()
    assert _validation._fit_and_predict is wrapped
    with patch.object(replacement, "_log_plain") as log:
        with pytest.raises(RuntimeError, match="worker failed"):
            wrapped()
        log.assert_not_called()
        Est().fit()
        log.assert_called_once()
    assert getattr(VisdomSklearnLogger._cv_local, "depth", 0) == 0


@pytest.mark.parametrize("n_estimators", [2, 12])
def test_nested_parallel_cv_fits_are_suppressed(n_estimators, monkeypatch):
    from sklearn.ensemble import VotingClassifier

    logger = _logger()
    monkeypatch.setattr(VisdomSklearnLogger, "active", logger)
    logger._patch_cv_helpers()

    class Est(LogisticRegression):
        pass

    logger._patch(Est, is_cv=False)
    X = np.arange(48, dtype=float).reshape(24, 2)
    y = np.array([0, 1] * 12)
    voting = VotingClassifier([(str(i), Est()) for i in range(n_estimators)], n_jobs=2)
    with patch.object(logger, "_log_plain") as log:
        with parallel_backend("threading"):
            scores = cross_val_score(voting, X, y, cv=3, n_jobs=1)
        assert scores.shape == (3,)
        log.assert_not_called()
        Est().fit(X, y)
        log.assert_called_once()


@pytest.mark.parametrize("n_jobs", [1, 2])
def test_reused_parallel_task_logs_after_cv(n_jobs, monkeypatch):
    from sklearn.utils.parallel import Parallel, delayed

    logger = _logger()
    monkeypatch.setattr(VisdomSklearnLogger, "active", logger)
    logger._patch_cv_helpers()

    class Est(LogisticRegression):
        pass

    logger._patch(Est, is_cv=False)
    X = np.arange(48, dtype=float).reshape(24, 2)
    y = np.array([0, 1] * 12)
    task = delayed(Est().fit)(X, y)

    def scorer(estimator, X_test, y_test):
        Parallel(n_jobs=n_jobs)([task])
        return estimator.score(X_test, y_test)

    with patch.object(logger, "_log_plain") as log:
        with parallel_backend("threading"):
            cross_val_score(Est(), X, y, cv=3, scoring=scorer, n_jobs=1)
            log.assert_not_called()
            Parallel(n_jobs=n_jobs)([task])
        log.assert_called_once()


def test_parallel_task_suppression_is_scoped_and_restored(monkeypatch):
    from sklearn.utils.parallel import Parallel, delayed

    logger = _logger()
    monkeypatch.setattr(VisdomSklearnLogger, "active", logger)
    logger._patch_cv_helpers()
    local = VisdomSklearnLogger._cv_local

    def depth():
        return getattr(local, "depth", 0)

    monkeypatch.setattr(local, "depth", 1, raising=False)
    suppressed = delayed(depth)()
    local.depth = 0
    ordinary = delayed(depth)()
    with parallel_backend("threading"):
        assert Parallel(n_jobs=2)([suppressed, ordinary]) == [1, 0]
    assert depth() == 0


if __name__ == "__main__":
    unittest.main()
