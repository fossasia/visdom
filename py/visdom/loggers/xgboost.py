#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import datetime
import functools
import hashlib
import json
import warnings

try:
    from xgboost.callback import TrainingCallback
except ImportError:
    raise ImportError(
        "xgboost is required for VisdomXGBLogger. Install with: pip install xgboost"
    )


class VisdomXGBLogger(TrainingCallback):
    """Plots XGBoost train/eval metrics to Visdom as boosting progresses.

    Implements xgboost's TrainingCallback protocol. after_iteration()
    receives evals_log directly from xgboost after every boosting round,
    so there is no separate evals_result dict to pass or read.

    Call autolog() once at the start of your script to patch xgb.train,
    xgb.cv, every XGBModel subclass's fit(), and (if scikit-learn is
    installed) GridSearchCV/RandomizedSearchCV.fit() and
    cross_val_score/cross_validate, to log automatically. When an
    XGBModel is fit inside one of these, the per-fold and refit calls
    share a single window per metric instead of each opening its own —
    only the most recent run's curve is shown, rather than one window
    per inner fit. Or pass an instance directly via callbacks= for
    manual control.

    cross_validate is patched both on sklearn.model_selection and on the
    module that defines it, so cross_val_score is depth-tracked no matter
    when it was imported. Importing cross_validate itself before autolog()
    runs still binds the original, unpatched function.

    One logger is active at a time. Calling autolog() again replaces it, and
    every patched entry point then targets the new env; the previous env
    keeps the windows it already has but receives nothing further. Switching
    env this way is supported and warns, so the change is not silent.
    autolog() returns the active logger.

    Usage::

        from visdom.loggers import VisdomXGBLogger

        VisdomXGBLogger.autolog()

        booster = xgb.train(params, dtrain, evals=[...])   # logged automatically
        clf.fit(X_train, y_train)                          # logged automatically

    Or manually::

        callback = VisdomXGBLogger(viz)
        booster = xgb.train(
            params, dtrain,
            evals=[(dtrain, "train"), (dval, "eval")],
            callbacks=[callback],
        )

    Points are plotted at the model's own boosting round, so training on
    from xgb_model= doesn't start again at round 0. Which window a run uses
    depends on the model it starts from:

    - the model the curve ended with, or a saved copy of it: the curve is
      continued in its window
    - any other xgb_model=, even one with as many rounds: new windows, and
      the earlier run's are left alone
    - no xgb_model=: a manually reused callback replaces its curve, and
      autolog() opens new windows
    - inside a search or cross-validation, the fits share one window and the
      latest replaces the one before, as above

    A run that logs no evals plots nothing and changes no window. Continuing
    the model it trained still continues the curve.

    Not thread-safe: active/_depth/_wins have no locking, so concurrent
    fits in the same process can race.
    """

    active = None

    def __init__(self, viz, env=None):
        super().__init__()
        self.viz = viz
        self.env = env or "xgboost_{}".format(
            datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        )
        self._wins = {}
        self._traces = {}
        self._pending_replace = {}
        self._depth = 0
        self._next_round = 0  # round after the last one plotted
        self._fresh = None  # whether this run starts a new curve
        self._new_windows = False  # set by autolog for a new top-level run
        self._run_start = None  # rounds the model had when this run began
        self._run_pending = False  # a run began but hasn't logged a round yet
        self._silent_end = None  # rounds after an unevaluated continuation
        self._start_id = None  # which model a run began from
        self._curve_id = None  # ... the curve ends with
        self._silent_id = None  # ... an unevaluated continuation ended with

    @classmethod
    def autolog(cls, viz=None, env=None):
        """Patch xgb.train, xgb.cv, every XGBModel subclass's fit(), and
        (if scikit-learn is installed) GridSearchCV/RandomizedSearchCV.fit()
        and cross_val_score/cross_validate to log boosting rounds to
        Visdom. Replaces any previously active logger and returns the new
        one."""
        if viz is None:
            import visdom as _visdom

            viz = _visdom.Visdom()
        try:
            import xgboost as xgb
        except ImportError:
            raise ImportError(
                "xgboost is required for VisdomXGBLogger. "
                "Install with: pip install xgboost"
            )

        _viz_env = getattr(viz, "env", None)
        env = (
            env
            or (_viz_env if _viz_env and _viz_env != "main" else None)
            or "xgboost_{}".format(datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
        )
        previous = cls.active
        if previous is not None and previous.env != env:
            warnings.warn(
                "VisdomXGBLogger.autolog() was already active for env "
                "'{}'; logging moves to '{}' and '{}' receives nothing "
                "further.".format(previous.env, env, previous.env)
            )
        instance = cls(viz, env)
        cls.active = instance
        instance._patch_function(xgb, "train")
        instance._patch_function(xgb, "cv")
        for est_cls in cls._all_estimators(xgb.XGBModel):
            instance._patch_fit(est_cls)
        try:
            import sklearn.model_selection as sklearn_ms
        except ImportError:
            pass
        else:
            for cv_cls in (sklearn_ms.GridSearchCV, sklearn_ms.RandomizedSearchCV):
                instance._patch_depth(cv_cls)
            for fn_name in ("cross_val_score", "cross_validate"):
                instance._patch_depth_function(sklearn_ms, fn_name)
            # cross_val_score() calls cross_validate() as a global of
            # _validation, so patching it here also covers callers that
            # imported cross_val_score before autolog() ran.
            try:
                from sklearn.model_selection import _validation
            except ImportError:
                pass
            else:
                if hasattr(_validation, "cross_validate"):
                    instance._patch_depth_function(_validation, "cross_validate")
        return instance

    @staticmethod
    def _all_estimators(base_cls):
        """Recursively collect base_cls and every (sub)subclass of it.
        __subclasses__() is a call-time snapshot, so subclasses imported
        later (e.g. xgboost.dask) are missed."""
        estimators = {base_cls}
        frontier = [base_cls]
        while frontier:
            cls = frontier.pop()
            for sub in cls.__subclasses__():
                if sub not in estimators:
                    estimators.add(sub)
                    frontier.append(sub)
        return estimators

    def _patch_function(self, xgb, name):
        """Patch a top-level xgboost function (train or cv) that accepts
        a keyword-only callbacks= argument."""
        original = getattr(xgb, name)
        if getattr(original, "_visdom_patched", False):
            return

        visdom_cls = self.__class__

        @functools.wraps(original)
        def patched(*args, **kwargs):
            logger = visdom_cls.active
            if logger is None:
                return original(*args, **kwargs)
            if logger._depth == 0:
                logger._new_windows = True
            callbacks = list(kwargs.get("callbacks") or [])
            if logger not in callbacks:
                callbacks.append(logger)
            kwargs["callbacks"] = callbacks
            logger._depth += 1
            try:
                return original(*args, **kwargs)
            finally:
                logger._depth -= 1

        patched._visdom_patched = True
        setattr(xgb, name, patched)

    def _patch_fit(self, cls):
        if not hasattr(cls, "fit"):
            return
        if getattr(cls.fit, "_visdom_patched", False):
            return

        original = cls.fit
        visdom_cls = self.__class__

        @functools.wraps(original)
        def patched_fit(self_est, *args, **kwargs):
            logger = visdom_cls.active
            if logger is None:
                return original(self_est, *args, **kwargs)
            if logger._depth == 0:
                logger._new_windows = True
            original_callbacks = self_est.callbacks
            callbacks = list(original_callbacks or [])
            if logger not in callbacks:
                callbacks.append(logger)
            self_est.callbacks = callbacks
            logger._depth += 1
            try:
                return original(self_est, *args, **kwargs)
            finally:
                logger._depth -= 1
                self_est.callbacks = original_callbacks

        patched_fit._visdom_patched = True
        cls.fit = patched_fit

    def _patch_depth(self, cls):
        """Track depth around a meta-estimator's fit() (e.g. GridSearchCV)
        that has no callbacks= of its own but calls into a patched
        XGBModel.fit() internally."""
        if not hasattr(cls, "fit"):
            return
        if getattr(cls.fit, "_visdom_patched", False):
            return

        original = cls.fit
        visdom_cls = self.__class__

        @functools.wraps(original)
        def patched_fit(self_est, *args, **kwargs):
            logger = visdom_cls.active
            if logger is None:
                return original(self_est, *args, **kwargs)
            if logger._depth == 0:
                logger._new_windows = True
            logger._depth += 1
            try:
                return original(self_est, *args, **kwargs)
            finally:
                logger._depth -= 1

        patched_fit._visdom_patched = True
        cls.fit = patched_fit

    def _patch_depth_function(self, module, name):
        """Track depth around a plain function (e.g. cross_val_score)
        that has no callbacks= of its own but calls into a patched
        estimator's fit() internally."""
        original = getattr(module, name)
        if getattr(original, "_visdom_patched", False):
            return

        visdom_cls = self.__class__

        @functools.wraps(original)
        def patched(*args, **kwargs):
            logger = visdom_cls.active
            if logger is None:
                return original(*args, **kwargs)
            if logger._depth == 0:
                logger._new_windows = True
            logger._depth += 1
            try:
                return original(*args, **kwargs)
            finally:
                logger._depth -= 1

        patched._visdom_patched = True
        setattr(module, name, patched)

    @staticmethod
    def _rounds(model):
        """Rounds already in ``model``, or None if it can't say."""
        try:
            return model.num_boosted_rounds()
        except Exception:  # xgboost < 1.4, or a model it can't configure
            return None

    @staticmethod
    def _model_id(model):
        """A digest of what ``model`` predicts with, or None if it can't be read.

        The same for a model and its reload, whatever params it is trained on
        with. All its trees count, and base_score: models that are unrelated
        can share their last trees, or every tree.
        """
        try:
            learner = json.loads(bytes(model.save_raw(raw_format="json")))["learner"]
            params = learner["learner_model_param"]
            parts = [learner["gradient_booster"], params["base_score"]]
            return hashlib.sha256(json.dumps(parts).encode()).hexdigest()
        except Exception:
            return None

    def before_training(self, model):
        # Decided on the first logged round, so a run without evals changes nothing.
        self._run_start = start = self._rounds(model)
        self._start_id = None
        # Only a model ending where the curve does can continue it.
        if start and start in (self._next_round, self._silent_end):
            self._start_id = self._model_id(model)
        self._run_pending = True
        return model

    def _continues(self, start):
        # An unrelated model can have as many rounds, so it has to be the same one.
        if not start or self._start_id is None:
            return False
        return (start, self._start_id) in (
            (self._next_round, self._curve_id),
            (self._silent_end, self._silent_id),
        )

    def _start_run(self):
        start, self._run_pending = self._run_start, False
        continues = self._continues(start)
        # The curve is this run's now; after_training names its model.
        self._curve_id = None
        self._silent_end = self._silent_id = None
        self._fresh = not continues
        # Another model's run, or one that can't say, must not overwrite the curve.
        resumes = start != 0 and self._depth == 0
        if not continues and (self._new_windows or resumes):
            self._wins = {}
            self._traces = {}
            self._pending_replace = {}
        elif self._fresh:
            self._pending_replace = {
                win_name: set(traces) for win_name, traces in self._traces.items()
            }
        else:
            self._pending_replace = {}
        self._new_windows = False

    def after_iteration(self, model, epoch, evals_log):
        if not evals_log:
            return False
        if self._run_pending:
            self._start_run()
        # xgboost restarts epoch at 0 on xgb_model=, so read the round from the model.
        rounds = self._rounds(model)
        step = (self._run_start or 0) + epoch if rounds is None else rounds - 1
        fresh = self._fresh if self._fresh is not None else step == 0
        try:
            traces_by_win = {}
            for data_name, metrics in evals_log.items():
                for metric_name, log in metrics.items():
                    value = log[-1]
                    if isinstance(value, tuple):
                        value = value[0]
                    traces_by_win.setdefault(metric_name, []).append(
                        (data_name, value)
                    )

            for win_name, entries in traces_by_win.items():
                current_traces = {trace_name for trace_name, _ in entries}
                if win_name not in self._wins:
                    for trace_name, value in entries:
                        if win_name not in self._wins:
                            win_id = self.viz.line(
                                X=[step],
                                Y=[value],
                                env=self.env,
                                name=trace_name,
                                opts={
                                    "title": win_name,
                                    "xlabel": "round",
                                    "ylabel": win_name,
                                    "showlegend": True,
                                },
                            )
                            if win_id is False:
                                raise RuntimeError(
                                    f"Failed to create window for '{win_name}'"
                                )
                            self._wins[win_name] = win_id
                            self._traces[win_name] = {trace_name}
                        else:
                            self.viz.line(
                                X=[step],
                                Y=[value],
                                win=self._wins[win_name],
                                env=self.env,
                                name=trace_name,
                                update="append",
                            )
                            self._traces[win_name].add(trace_name)
                elif fresh:
                    # New run reusing an old window (nested fit, or a
                    # manually reused callback) — remove stale traces, then
                    # replace traces not yet updated in this fresh run.
                    pending = self._pending_replace.setdefault(
                        win_name, set(self._traces.get(win_name, set()))
                    )
                    stale_traces = sorted(
                        self._traces.get(win_name, set()) - current_traces
                    )
                    for stale_trace in stale_traces:
                        res = self.viz.line(
                            X=None,
                            Y=None,
                            win=self._wins[win_name],
                            env=self.env,
                            name=stale_trace,
                            update="remove",
                        )
                        if res is False:
                            raise RuntimeError(
                                f"Failed to remove stale trace '{stale_trace}'"
                            )
                        self._traces.get(win_name, set()).discard(stale_trace)
                        pending.discard(stale_trace)
                    for trace_name, value in entries:
                        update_mode = "replace" if trace_name in pending else "append"
                        res = self.viz.line(
                            X=[step],
                            Y=[value],
                            win=self._wins[win_name],
                            env=self.env,
                            name=trace_name,
                            update=update_mode,
                        )
                        if res is False:
                            raise RuntimeError(
                                f"Failed to update trace '{trace_name}'"
                            )
                        pending.discard(trace_name)
                        self._traces.setdefault(win_name, set()).add(trace_name)
                else:
                    for trace_name, value in entries:
                        self.viz.line(
                            X=[step],
                            Y=[value],
                            win=self._wins[win_name],
                            env=self.env,
                            name=trace_name,
                            update="append",
                        )
                        self._traces.setdefault(win_name, set()).add(trace_name)
        except Exception as e:
            warnings.warn("VisdomXGBLogger failed to log round {}: {}".format(step, e))
        else:
            if self._fresh is not None:
                self._fresh = False
        self._next_round = step + 1
        return False

    def after_training(self, model):
        rounds = self._rounds(model)
        if self._run_pending:
            # Nothing was plotted; remember where a continuation left the model.
            self._run_pending = False
            if self._continues(self._run_start):
                self._silent_end = rounds
                self._silent_id = self._model_id(model)
        else:
            self._curve_id = self._model_id(model)
        self._run_start = None
        try:
            best_iteration = model.best_iteration
            best_score = model.best_score
        except (AttributeError, TypeError):
            best_iteration = None
            best_score = None
        if best_iteration is not None and best_score is not None:
            text = "best_iteration: {}<br>best_score: {}".format(
                best_iteration, best_score
            )
            try:
                summary_win = self._wins.get("__summary__")
                if summary_win is None:
                    self._wins["__summary__"] = self.viz.text(text, env=self.env)
                else:
                    self.viz.text(text, win=summary_win, env=self.env)
            except Exception as e:
                warnings.warn(
                    "VisdomXGBLogger failed to log training summary: {}".format(e)
                )
        return model
