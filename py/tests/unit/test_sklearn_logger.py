#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import threading
import numpy as np
import pytest

sklearn = pytest.importorskip("sklearn")
joblib = pytest.importorskip("joblib")

from joblib import Parallel, delayed, parallel_backend
from sklearn.datasets import make_classification
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import (
    GridSearchCV,
    RandomizedSearchCV,
    cross_val_predict,
    cross_val_score,
    cross_validate,
    learning_curve,
    permutation_test_score,
    validation_curve,
)

from visdom.loggers import VisdomSklearnLogger

pytestmark = pytest.mark.unit


class DummyVisdom:
    """Thread-safe mock Visdom client that records all pane calls."""

    def __init__(self, env="main"):
        self.env = env
        self.lock = threading.Lock()
        self.calls = []

    def _record(self, kind, **kwargs):
        with self.lock:
            self.calls.append((kind, kwargs))

    def text(self, text, win=None, env=None, opts=None):
        self._record("text", text=text, win=win, env=env, opts=opts)

    def bar(self, X, win=None, env=None, opts=None):
        self._record("bar", X=X, win=win, env=env, opts=opts)

    def line(self, X, Y=None, win=None, env=None, opts=None):
        self._record("line", X=X, Y=Y, win=win, env=env, opts=opts)

    def scatter(self, X, win=None, env=None, opts=None):
        self._record("scatter", X=X, win=win, env=env, opts=opts)

    @property
    def windows(self):
        with self.lock:
            return [c[1]["win"] for c in self.calls]


@pytest.fixture
def dummy_viz():
    viz = DummyVisdom()
    logger = VisdomSklearnLogger.autolog(viz=viz, env="test_sklearn_cv")
    yield viz
    logger.close()


@pytest.fixture(scope="module")
def sample_data():
    return make_classification(
        n_samples=60,
        n_features=6,
        n_informative=4,
        random_state=42,
    )


def test_standalone_fit_logs_once(dummy_viz, sample_data):
    X, y = sample_data
    clf = LogisticRegression(max_iter=200)
    clf.fit(X, y)

    assert len(dummy_viz.calls) == 1
    assert dummy_viz.calls[0][0] == "text"
    assert dummy_viz.windows == ["LogisticRegression_1_summary"]


def test_close_restores_global_patches(sample_data):
    viz = DummyVisdom()
    original_fit = LogisticRegression.fit
    original_cv_score = sklearn.model_selection.cross_val_score

    logger = VisdomSklearnLogger.autolog(viz=viz, env="test_sklearn_cv")
    assert LogisticRegression.fit is not original_fit
    assert sklearn.model_selection.cross_val_score is not original_cv_score

    replacement = VisdomSklearnLogger.autolog(viz=viz, env="test_sklearn_cv")
    logger.close()
    assert VisdomSklearnLogger.active is replacement
    assert LogisticRegression.fit is not original_fit

    replacement.close()
    assert LogisticRegression.fit is original_fit
    assert sklearn.model_selection.cross_val_score is original_cv_score
    X, y = sample_data
    LogisticRegression(max_iter=200).fit(X, y)
    assert viz.calls == []


def test_cross_val_score_suppresses_fold_logging(dummy_viz, sample_data):
    X, y = sample_data
    scores = cross_val_score(LogisticRegression(max_iter=200), X, y, cv=5)

    assert len(scores) == 5
    assert dummy_viz.calls == []


def test_cross_validate_suppresses_fold_logging(dummy_viz, sample_data):
    X, y = sample_data
    res = cross_validate(
        LogisticRegression(max_iter=200),
        X,
        y,
        cv=4,
        return_estimator=True,
    )

    assert len(res["test_score"]) == 4
    assert dummy_viz.calls == []


def test_cross_val_predict_suppresses_fold_logging(dummy_viz, sample_data):
    X, y = sample_data
    preds = cross_val_predict(LogisticRegression(max_iter=200), X, y, cv=4)

    assert preds.shape == y.shape
    assert dummy_viz.calls == []


def test_learning_curve_suppresses_fold_logging(dummy_viz, sample_data):
    X, y = sample_data
    train_sizes, train_scores, test_scores = learning_curve(
        LogisticRegression(max_iter=200),
        X,
        y,
        cv=5,
        train_sizes=np.linspace(0.3, 1.0, 4),
    )

    assert train_scores.shape == (4, 5)
    assert test_scores.shape == (4, 5)
    assert dummy_viz.calls == []


def test_validation_curve_suppresses_fold_logging(dummy_viz, sample_data):
    X, y = sample_data
    train_scores, test_scores = validation_curve(
        LogisticRegression(max_iter=200),
        X,
        y,
        param_name="C",
        param_range=[0.1, 1.0, 10.0],
        cv=3,
    )

    assert train_scores.shape == (3, 3)
    assert test_scores.shape == (3, 3)
    assert dummy_viz.calls == []


def test_permutation_test_score_suppresses_fold_logging(dummy_viz, sample_data):
    X, y = sample_data
    score, perm_scores, pvalue = permutation_test_score(
        LogisticRegression(max_iter=200),
        X,
        y,
        cv=3,
        n_permutations=5,
        random_state=42,
    )

    assert len(perm_scores) == 5
    assert dummy_viz.calls == []


def test_unrelated_threaded_fit_logs_during_cv_task(dummy_viz, sample_data):
    """A user-created thread must remain outside the sklearn CV fit-depth context."""
    X, y = sample_data
    thread_errors = []
    thread_started = False

    def fit_unrelated_estimator():
        try:
            LogisticRegression(max_iter=200).fit(X, y)
        except Exception as error:
            thread_errors.append(error)

    def scoring(estimator, X_fold, y_fold):
        nonlocal thread_started
        if not thread_started:
            thread_started = True
            thread = threading.Thread(target=fit_unrelated_estimator)
            thread.start()
            thread.join()
        return estimator.score(X_fold, y_fold)

    scores = sklearn.model_selection.cross_val_score(
        LogisticRegression(max_iter=200),
        X,
        y,
        cv=3,
        n_jobs=1,
        scoring=scoring,
    )

    assert len(scores) == 3
    assert thread_errors == []
    assert dummy_viz.windows == ["LogisticRegression_1_summary"]


def test_threaded_grid_search_logs_only_outer_search(dummy_viz, sample_data):
    X, y = sample_data
    gs = GridSearchCV(
        LogisticRegression(max_iter=200),
        param_grid={"C": [0.1, 1.0, 10.0]},
        cv=3,
        n_jobs=2,
    )

    with parallel_backend("threading", n_jobs=2):
        gs.fit(X, y)

    assert len(dummy_viz.calls) == 2
    kinds = [c[0] for c in dummy_viz.calls]
    assert kinds == ["bar", "text"]
    assert dummy_viz.windows == [
        "GridSearchCV_1_cv_scores",
        "GridSearchCV_1_summary",
    ]


def test_repeated_threaded_search_with_pool_reuse(dummy_viz, sample_data):
    """Ensure reused joblib worker threads do not retain stale fit depth."""
    X, y = sample_data

    with parallel_backend("threading", n_jobs=2):
        with Parallel(n_jobs=2, batch_size=1) as parallel:
            barrier = threading.Barrier(2)
            parallel(delayed(barrier.wait)(timeout=10) for _ in range(2))

            gs1 = GridSearchCV(
                LogisticRegression(max_iter=200),
                param_grid={"C": [0.1, 1.0]},
                cv=3,
                n_jobs=2,
            )
            gs1.fit(X, y)

            rs2 = RandomizedSearchCV(
                LogisticRegression(max_iter=200),
                param_distributions={"C": [0.1, 1.0, 10.0]},
                n_iter=2,
                cv=3,
                n_jobs=2,
                random_state=42,
            )
            rs2.fit(X, y)

            standalone = LogisticRegression(max_iter=200)
            parallel(delayed(standalone.fit)(X, y) for _ in range(1))

    assert len(dummy_viz.calls) == 5
    assert dummy_viz.windows == [
        "GridSearchCV_1_cv_scores",
        "GridSearchCV_1_summary",
        "RandomizedSearchCV_2_cv_scores",
        "RandomizedSearchCV_2_summary",
        "LogisticRegression_3_summary",
    ]


def test_depth_recovers_after_exception(dummy_viz, sample_data):
    """Ensure fit depth resets cleanly if a CV helper raises an error."""
    X, y = sample_data

    with pytest.raises(ValueError):
        sklearn.model_selection.cross_val_score(LogisticRegression(), X, y, cv=9999)

    clf = LogisticRegression(max_iter=200)
    clf.fit(X, y)
    assert len(dummy_viz.calls) == 1
