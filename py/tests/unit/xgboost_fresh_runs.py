#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Fresh XGBoost runs must not display the preceding run's evaluation data."""

import json
from types import SimpleNamespace

import numpy as np
import pytest

xgb = pytest.importorskip("xgboost")

from visdom.loggers.xgboost import VisdomXGBLogger
from visdom.server.handlers.web_handlers import UpdateHandler
from visdom.utils.server_utils import window

pytestmark = pytest.mark.unit


@pytest.fixture
def plotter(offline_client, monkeypatch):
    """Use real client payloads and pane updates without an HTTP transport."""
    panes = {}

    def send(msg, endpoint="events", **kwargs):
        # Match the JSON boundary; the handler must not share client objects.
        msg = json.loads(json.dumps(msg))
        win = msg.get("win") or "window_{}".format(len(panes))
        msg["win"] = win
        if endpoint == "events":
            panes[win] = window(msg)
        else:
            assert endpoint == "update"
            UpdateHandler.update(panes[win], msg, 100, 100, 100, 100)
        return win

    monkeypatch.setattr(offline_client, "_send", send)
    monkeypatch.setattr(
        offline_client, "win_exists", lambda win, env=None: win in panes
    )
    logger = VisdomXGBLogger(offline_client, env="fresh_runs")
    data = xgb.DMatrix(np.arange(12).reshape(6, 2), label=np.arange(6))

    def train(evals, rounds=2, **kwargs):
        result = {}
        model = xgb.train(
            {"objective": "reg:squarederror", "nthread": 1, "max_depth": 1},
            data,
            rounds,
            evals=[(data, name) for name in evals],
            callbacks=[logger],
            evals_result=result,
            verbose_eval=False,
            **kwargs,
        )
        return model, result

    def traces():
        return {
            trace["name"]: trace
            for trace in panes[logger._wins["rmse"]]["content"]["data"]
        }

    return SimpleNamespace(
        client=offline_client, logger=logger, panes=panes, train=train, traces=traces
    )


def test_fresh_run_removes_validation_from_the_reused_metric_window(plotter):
    plotter.train(["train", "valid"])
    old_win = plotter.logger._wins["rmse"]
    assert set(plotter.traces()) == {"train", "valid"}

    _, metrics = plotter.train(["train"])

    assert plotter.logger._wins["rmse"] == old_win
    assert set(plotter.traces()) == {"train"}
    assert plotter.traces()["train"]["x"] == [0, 1]
    assert plotter.traces()["train"]["y"] == pytest.approx(metrics["train"]["rmse"])


def test_fresh_run_can_change_all_dataset_names(plotter):
    plotter.train(["old_train", "old_valid"])
    _, metrics = plotter.train(["new_train", "new_valid"])
    assert set(plotter.traces()) == {"new_train", "new_valid"}
    for name, trace in plotter.traces().items():
        assert trace["x"] == [0, 1]
        assert trace["y"] == pytest.approx(metrics[name]["rmse"])


def test_continuation_keeps_existing_validation_history(plotter):
    first, _ = plotter.train(["train", "valid"])
    valid = json.loads(json.dumps(plotter.traces()["valid"]))
    _, metrics = plotter.train(["train"], xgb_model=first)
    assert set(plotter.traces()) == {"train", "valid"}
    assert plotter.traces()["valid"] == valid
    assert plotter.traces()["train"]["x"] == [0, 1, 2, 3]
    assert plotter.traces()["train"]["y"][-2:] == pytest.approx(
        metrics["train"]["rmse"]
    )


def test_evaluation_free_run_does_not_clear_plots(plotter):
    first, _ = plotter.train(["train", "valid"])
    before = json.loads(json.dumps(plotter.panes))
    plotter.train([])
    assert plotter.panes == before
    plotter.train(["train"], xgb_model=first)
    assert set(plotter.traces()) == {"train", "valid"}
    assert plotter.traces()["train"]["x"] == [0, 1, 2, 3]


@pytest.mark.parametrize("reply", [False, True, "wrong_window", "lost_reply"])
def test_failed_missing_trace_removal_is_retried(plotter, monkeypatch, reply):
    plotter.train(["train", "valid"])
    line = plotter.client.line
    attempts = []

    def flaky_line(**kwargs):
        if kwargs.get("update") == "remove" and kwargs["name"] == "valid":
            attempts.append(kwargs)
            if len(attempts) == 1:
                if reply == "lost_reply":
                    line(**kwargs)
                    return False
                return reply
        return line(**kwargs)

    monkeypatch.setattr(plotter.client, "line", flaky_line)
    plotter.train(["train"])
    assert len(attempts) == 2
    assert set(plotter.traces()) == {"train"}
    assert plotter.traces()["train"]["x"] == [0, 1]


def test_raising_removal_is_retried_without_stopping_training(plotter, monkeypatch):
    plotter.train(["train", "valid"])
    line = plotter.client.line
    attempts = []

    def flaky_line(**kwargs):
        if kwargs.get("update") == "remove":
            attempts.append(kwargs)
            if len(attempts) == 1:
                raise RuntimeError("temporary failure")
        return line(**kwargs)

    monkeypatch.setattr(plotter.client, "line", flaky_line)
    with pytest.warns(UserWarning, match="temporary failure"):
        plotter.train(["train"])
    assert len(attempts) == 2
    assert set(plotter.traces()) == {"train"}


def test_failed_reset_never_appends_new_points_to_an_old_trace(plotter, monkeypatch):
    plotter.train(["train", "valid"])
    line = plotter.client.line
    attempts = []

    def flaky_line(**kwargs):
        operation = kwargs.get("update")
        if kwargs["name"] == "train" and operation in ("replace", "remove"):
            attempts.append(operation)
            if len(attempts) <= 2:
                return False
        return line(**kwargs)

    monkeypatch.setattr(plotter.client, "line", flaky_line)
    _, metrics = plotter.train(["train"], rounds=4)
    assert attempts == ["replace", "remove", "remove"]
    assert set(plotter.traces()) == {"train"}
    assert plotter.traces()["train"]["x"] == [2, 3]
    assert plotter.traces()["train"]["y"] == pytest.approx(metrics["train"]["rmse"][2:])
