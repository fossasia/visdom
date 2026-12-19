#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import copy
import datetime
import functools
import html
import inspect
import threading
import time
import warnings
import weakref

import numpy as np

_TD_KEY = (
    "style='padding:2px 10px 2px 0;" "color:#555;white-space:nowrap;vertical-align:top'"
)
_TD_VAL = "style='padding:2px 0;vertical-align:top'"
_WRAP = "style='font-family:monospace;font-size:12px;" "padding:6px;line-height:1.5'"
_TITLE = (
    "style='font-size:14px;font-weight:bold;"
    "border-bottom:1px solid #ddd;padding-bottom:4px;margin-bottom:6px'"
)
_SECTION = (
    "style='font-size:10px;font-weight:bold;text-transform:uppercase;"
    "color:#888;margin:8px 0 4px'"
)


class VisdomSklearnLogger:
    """Auto-logs sklearn estimator fit() calls to Visdom.

    Call autolog() once at the start of your script. Every subsequent
    fit() call on any sklearn estimator is logged automatically.

    GridSearchCV and RandomizedSearchCV produce a bar chart of
    mean_test_score per parameter combination and a text pane with
    best_params_ and best_score_. All other estimators produce a text
    pane with dataset shape, train score, fit time, and hyperparameters.
    Estimators that expose a per-iteration training history
    (MLPClassifier/MLPRegressor via loss_curve_,
    GradientBoostingClassifier/GradientBoostingRegressor via
    train_score_) additionally produce a line chart of that history.
    Estimators fit with early_stopping=True also produce a line chart of
    their held-out validation history, which MLPClassifier/MLPRegressor
    expose as validation_scores_ and the HistGradientBoosting estimators
    as validation_score_.
    Regressors additionally get train_rmse/train_mae rows in the text
    pane (R2 alone can be misleading) and a predicted-vs-residual
    scatter plot. Like train_score, these are computed on the data
    passed to fit(), so they are in-sample and not held-out estimates.
    A multioutput fit pools its targets into one residual plot.

    Every pane is keyed on the estimator instance, so refitting the same
    estimator replaces its panes instead of opening new ones. Distinct
    estimator objects always get their own panes.

    Fold fits dispatched by sklearn's cross-validation helpers are not
    logged individually, including when joblib uses its threading backend.

    Usage::

        from visdom.loggers import VisdomSklearnLogger

        VisdomSklearnLogger.autolog()

        clf.fit(X_train, y_train)   # logged automatically
        gs.fit(X_train, y_train)    # logged automatically
    """

    active = None
    _cv_local = threading.local()

    def __init__(self, viz=None, env=None):
        if viz is None:
            import visdom as _visdom

            viz = _visdom.Visdom()
        self.viz = viz
        self.env = env
        self._local = threading.local()
        self._wins = weakref.WeakKeyDictionary()
        self._seq = 0

    @property
    def _depth(self):
        return getattr(self._local, "depth", 0)

    @_depth.setter
    def _depth(self, value):
        self._local.depth = value

    @classmethod
    def autolog(cls, viz=None, env=None):
        """Patch all sklearn estimators to log fit() calls to Visdom."""
        try:
            from sklearn.model_selection import (
                GridSearchCV,
                RandomizedSearchCV,
            )
            from sklearn.utils import all_estimators
        except ImportError:
            raise ImportError(
                "scikit-learn is required for VisdomSklearnLogger. "
                "Install with: pip install scikit-learn"
            )
        instance = cls(viz, env)
        _viz_env = getattr(instance.viz, "env", None)
        instance.env = (
            env
            or (_viz_env if _viz_env and _viz_env != "main" else None)
            or "sklearn_{}".format(datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
        )
        cls.active = instance
        for cv_cls in (GridSearchCV, RandomizedSearchCV):
            instance._patch(cv_cls, is_cv=True)
        instance._patch_cv_helpers()
        for _name, est_cls in all_estimators():
            instance._patch(est_cls, is_cv=False)

    def _patch_cv_helpers(self):
        """Suppress per-fold logging inside sklearn's shared CV worker."""

        def wrap(original):
            visdom_cls = self.__class__

            @functools.wraps(original)
            def patched(*args, **kwargs):
                depth = getattr(visdom_cls._cv_local, "depth", 0)
                visdom_cls._cv_local.depth = depth + 1
                try:
                    return original(*args, **kwargs)
                finally:
                    visdom_cls._cv_local.depth = depth

            return patched

        try:
            from sklearn.model_selection import _search, _validation
        except ImportError:
            return
        workers = [
            (_validation, "_fit_and_score"),
            (_validation, "_fit_and_predict"),
            (_validation, "_permutation_test_score"),
            (_validation, "_incremental_fit_estimator"),
            (_search, "_fit_and_score"),
        ]
        for module, name in workers:
            original = getattr(module, name, None)
            if original is None:
                continue
            patched = getattr(original, "_visdom_patched_wrapper", None)
            if patched is None:
                patched = wrap(original)
                original._visdom_patched_wrapper = patched
                patched._visdom_patched_wrapper = patched
            setattr(module, name, patched)
        self._patch_parallel_tasks()

    def _patch_parallel_tasks(self):
        """Carry CV suppression with tasks created by sklearn's delayed helper."""
        try:
            from sklearn.utils.parallel import Parallel, _FuncWrapper
        except ImportError:
            return
        if getattr(_FuncWrapper.__call__, "_visdom_cv_patched", False):
            return
        original_init = _FuncWrapper.__init__
        original_call = _FuncWrapper.__call__
        original_parallel_call = Parallel.__call__
        visdom_cls = self.__class__

        @functools.wraps(original_init)
        def init(task, *args, **kwargs):
            original_init(task, *args, **kwargs)
            task._visdom_cv_depth = getattr(visdom_cls._cv_local, "depth", 0)

        @functools.wraps(original_call)
        def call(task, *args, **kwargs):
            previous = getattr(visdom_cls._cv_local, "depth", 0)
            visdom_cls._cv_local.depth = max(
                previous, getattr(task, "_visdom_cv_depth", 0)
            )
            try:
                return original_call(task, *args, **kwargs)
            finally:
                visdom_cls._cv_local.depth = previous

        @functools.wraps(original_parallel_call)
        def parallel_call(parallel, iterable):
            depth = getattr(visdom_cls._cv_local, "depth", 0)

            def tasks():
                # Joblib may consume later batches on a callback thread.
                for task, args, kwargs in iterable:
                    if isinstance(task, _FuncWrapper):
                        task = copy.copy(task)
                        task._visdom_cv_depth = max(
                            depth, getattr(task, "_visdom_cv_depth", 0)
                        )
                    yield task, args, kwargs

            return original_parallel_call(parallel, tasks())

        call._visdom_cv_patched = True
        _FuncWrapper.__init__ = init
        _FuncWrapper.__call__ = call
        Parallel.__call__ = parallel_call

    @staticmethod
    def _fit_signature(original):
        """Return ``(signature, data_param_names)`` for ``original``, if inspectable."""
        try:
            sig = inspect.signature(original)
        except (ValueError, TypeError):
            return None, ()
        params = list(sig.parameters.values())
        positional_kinds = (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
        if not params or params[0].kind not in positional_kinds:
            return None, ()
        data_params = tuple(p.name for p in params[1:] if p.kind in positional_kinds)
        return sig, data_params

    @staticmethod
    def _extract_fit_xy(args, kwargs, sig=None, data_params=(), self_est=None):
        """Return ``(X, y)`` from positional or keyword ``fit()`` arguments."""
        if sig is not None and data_params:
            try:
                bound = sig.bind_partial(self_est, *args, **kwargs)
            except TypeError:
                pass
            else:
                if len(data_params) == 1 and data_params[0] == "y":
                    return bound.arguments.get("y"), None
                X = bound.arguments.get(data_params[0])
                y = (
                    bound.arguments.get(data_params[1])
                    if len(data_params) > 1
                    else kwargs.get("y")
                )
                return X, y
        X = args[0] if args else kwargs.get("X")
        y = args[1] if len(args) > 1 else kwargs.get("y")
        return X, y

    def _patch(self, cls, is_cv):
        if not hasattr(cls, "fit"):
            return
        if getattr(cls.fit, "_visdom_patched", False):
            return

        original = cls.fit
        sig, data_params = self._fit_signature(original)
        visdom_cls = self.__class__

        @functools.wraps(original)
        def patched_fit(self_est, *args, **kwargs):
            logger = visdom_cls.active
            if logger is None or getattr(visdom_cls._cv_local, "depth", 0):
                return original(self_est, *args, **kwargs)
            logger._depth += 1
            t0 = time.time()
            try:
                result = original(self_est, *args, **kwargs)
            finally:
                logger._depth -= 1
            duration = time.time() - t0
            if logger._depth == 0:
                try:
                    if is_cv:
                        logger._log_cv(self_est, duration)
                    else:
                        X, y = visdom_cls._extract_fit_xy(
                            args, kwargs, sig, data_params, self_est
                        )
                        logger._log_plain(self_est, X, y, duration)
                except Exception as e:
                    warnings.warn(
                        "VisdomSklearnLogger failed to log {}: {}".format(
                            type(self_est).__name__, e
                        )
                    )
            return result

        patched_fit._visdom_patched = True
        cls.fit = patched_fit

    def _win(self, est, name):
        """Window id for one of est's panes, stable across refits.

        Keyed on the estimator instance so refitting replaces the panes
        that estimator already owns, while a different estimator object
        of the same class still gets its own. The mapping holds weak
        references, so it never keeps a fitted model alive.
        """
        tag = self._wins.get(est)
        if tag is None:
            self._seq += 1
            tag = "{}_{}".format(type(est).__name__, self._seq)
            self._wins[est] = tag
        return "{}_{}".format(tag, name)

    @staticmethod
    def _row(key, val):
        return "<tr><td {k}>{key}</td><td {v}>{val}</td></tr>".format(
            k=_TD_KEY,
            v=_TD_VAL,
            key=html.escape(str(key)),
            val=html.escape(str(val)),
        )

    def _log_cv(self, est, duration):
        refit = getattr(est, "refit", None)
        score_key = "mean_test_{}".format(refit) if isinstance(refit, str) else None
        if score_key not in est.cv_results_:
            score_key = next(
                (k for k in est.cv_results_ if k.startswith("mean_test_")),
                "mean_test_score",
            )
        scores = est.cv_results_[score_key]
        n = len(scores)
        self.viz.bar(
            X=scores,
            win=self._win(est, "cv_scores"),
            env=self.env,
            opts={
                "title": "{} CV scores".format(type(est).__name__),
                "xlabel": "param combo",
                "ylabel": score_key,
                "rownames": ["combo_{}".format(i) for i in range(n)],
            },
        )
        if hasattr(est, "best_score_"):
            summary_rows = "".join(
                [
                    self._row("best_score", "{:.4f}".format(est.best_score_)),
                    self._row("fit_time", "{:.2f}s".format(duration)),
                ]
            )
            param_rows = "".join(
                self._row(k, v) for k, v in sorted(est.best_params_.items())
            )
        else:
            summary_rows = "".join(
                [
                    self._row("fit_time", "{:.2f}s".format(duration)),
                    self._row(
                        "note",
                        "refit=False: best_score_/best_params_ " "unavailable",
                    ),
                ]
            )
            param_rows = ""
        body = (
            "<div {wrap}>"
            "<div {title}>{name}</div>"
            "<table>{summary}</table>"
            "<div {section}>Best Params</div>"
            "<table>{params}</table>"
            "</div>"
        ).format(
            wrap=_WRAP,
            title=_TITLE,
            name=html.escape(type(est).__name__),
            summary=summary_rows,
            section=_SECTION,
            params=param_rows,
        )
        self.viz.text(body, win=self._win(est, "summary"), env=self.env)
        # best_estimator_ outlives a later refit=False fit, so check refit too.
        best = getattr(est, "best_estimator_", None)
        if getattr(est, "refit", False) and best is not None:
            self._log_history(self._history_source(best), owner=est)

    def _plot_history(self, est, curve, attr, xlabel, ylabel, x_start=1, owner=None):
        """Plot ``est``'s ``curve``; ``owner`` (default ``est``) keys the pane."""
        self.viz.line(
            X=list(range(x_start, x_start + len(curve))),
            Y=curve,
            win=self._win(est if owner is None else owner, attr),
            env=self.env,
            opts={
                "title": "{} {}".format(type(est).__name__, attr),
                "xlabel": xlabel,
                "ylabel": ylabel,
            },
        )

    @staticmethod
    def _counts_a_baseline(est):
        """Whether this estimator's history starts before the first iteration.

        The HistGradientBoosting estimators prepend the score of the ensemble
        before any boosting happened, so their histories are ``n_iter_ + 1``
        long and belong on a zero-based axis. Everything else reports one
        entry per iteration or epoch and starts at 1.

        Decided from the attribute that identifies that family rather than
        from the length of the curve: a warm-started MLP accumulates epochs
        across fits while ``n_iter_`` reports only the latest one, so a
        length comparison can match by coincidence and shift a 1-based curve.
        """
        return hasattr(est, "validation_score_")

    @classmethod
    def _history_x_start(cls, est):
        return 0 if cls._counts_a_baseline(est) else 1

    def _log_history(self, est, owner=None):
        """Plot ``est``'s training history in panes keyed on ``owner``.

        ``owner`` is the estimator the user fitted, a Pipeline or a search,
        when ``est`` is the model inside it.
        """
        # loss_curve_ is reported per epoch over the training set; the
        # score histories are reported per boosting iteration.
        step = "epoch" if hasattr(est, "loss_curve_") else "iteration"
        x_start = self._history_x_start(est)

        loss_curve = getattr(est, "loss_curve_", None)
        if loss_curve is not None and len(loss_curve) > 0:
            self._plot_history(
                est, loss_curve, "loss_curve_", "epoch", "loss", owner=owner
            )

        # MLP* spell this plural, the boosting estimators singular. Kept out
        # of the loss_curve_ branch above: the boosting estimators report a
        # validation history without reporting a loss curve.
        for attr in ("validation_scores_", "validation_score_"):
            val_scores = getattr(est, attr, None)
            if val_scores is not None and len(val_scores) > 0:
                self._plot_history(
                    est,
                    val_scores,
                    attr,
                    step,
                    "val_score",
                    x_start=x_start,
                    owner=owner,
                )
                break

        train_score = getattr(est, "train_score_", None)
        if train_score is not None and len(train_score) > 0:
            self._plot_history(
                est,
                train_score,
                "train_score_",
                "iteration",
                "train_score",
                x_start=x_start,
                owner=owner,
            )

    def _log_regression_diagnostics(self, est, X, y, summary_rows):
        """Add train_rmse/train_mae rows for est, return residual points.

        X and y are the arrays fit() was called with, so every value here
        is in-sample and optimistically biased; the train_ prefix and the
        plot title say so rather than implying a held-out estimate.

        Both arrays are flattened first. sklearn ravels a single-column
        target, so an (n, 1) y would otherwise broadcast against an (n,)
        prediction into an n x n matrix, and a multioutput y would widen
        the points past the two columns scatter() accepts.
        """
        if y is None:
            return None
        from sklearn.base import is_regressor

        if not is_regressor(est):
            return None
        try:
            y_pred = est.predict(X)
        except Exception:
            return None

        y_true = np.asarray(y, dtype=float).ravel()
        y_pred = np.asarray(y_pred, dtype=float).ravel()
        if y_true.shape != y_pred.shape:
            return None
        residuals = y_true - y_pred
        rmse = np.sqrt(np.mean(residuals**2))
        mae = np.mean(np.abs(residuals))
        summary_rows.append(self._row("train_rmse", "{:.4f}".format(rmse)))
        summary_rows.append(self._row("train_mae", "{:.4f}".format(mae)))
        return np.column_stack([y_pred, residuals])

    def _plot_residuals(self, est, points):
        self.viz.scatter(
            X=points,
            win=self._win(est, "residuals"),
            env=self.env,
            opts={
                "title": "{} training residuals".format(type(est).__name__),
                "xlabel": "predicted",
                "ylabel": "residual",
                "markersize": 5,
            },
        )

    @staticmethod
    def _history_source(est):
        """The estimator to read training history from for ``est``.

        A Pipeline has no history of its own, so this is its final step, which
        may not have any either (a ``"passthrough"`` step, a linear model).
        Only the outer fit is logged, so without unwrapping, a model inside a
        Pipeline never had its curve plotted.
        """
        from sklearn.pipeline import Pipeline

        while isinstance(est, Pipeline):
            est = est[-1]
        return est

    def _log_plain(self, est, X, y, duration):
        summary_rows = [self._row("fit_time", "{:.2f}s".format(duration))]

        shape = getattr(X, "shape", None)
        if shape:
            ncols = shape[1] if len(shape) > 1 else 1
            summary_rows.insert(
                0, self._row("dataset", "{} x {}".format(shape[0], ncols))
            )

        try:
            score = est.score(X, y) if y is not None else est.score(X)
            summary_rows.append(self._row("train_score", "{:.4f}".format(score)))
        except Exception:
            pass

        residuals = self._log_regression_diagnostics(est, X, y, summary_rows)

        param_rows = "".join(
            self._row(k, v) for k, v in sorted(est.get_params().items())
        )
        body = (
            "<div {wrap}>"
            "<div {title}>{name}</div>"
            "<table>{summary}</table>"
            "<div {section}>Params</div>"
            "<table>{params}</table>"
            "</div>"
        ).format(
            wrap=_WRAP,
            title=_TITLE,
            name=html.escape(type(est).__name__),
            summary="".join(summary_rows),
            section=_SECTION,
            params=param_rows,
        )
        self.viz.text(body, win=self._win(est, "summary"), env=self.env)
        if residuals is not None:
            self._plot_residuals(est, residuals)
        self._log_history(self._history_source(est), owner=est)
