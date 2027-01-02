#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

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

    def train(evals, rounds=2, eval_metric="rmse", **kwargs):
        result = {}
        model = xgb.train(
            {
                "objective": "reg:squarederror",
                "nthread": 1,
                "max_depth": 1,
                "eval_metric": eval_metric,
            },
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


def test_fresh_run_clears_a_metric_absent_from_the_new_run(plotter):
    plotter.train(["train"], eval_metric=["rmse", "mae"])
    old_win = plotter.logger._wins["rmse"]
    assert plotter.panes[old_win]["content"]["data"]

    plotter.train(["train"], eval_metric="mae")

    assert not plotter.panes[old_win]["content"]["data"]
    assert plotter.logger._traces == {("mae", "train")}


@pytest.mark.parametrize("failure", [False, None, "raise"])
def test_failed_window_creation_does_not_register_a_trace(
    plotter, monkeypatch, failure
):
    def fail_creation(msg, endpoint="events", **kwargs):
        assert endpoint == "events"
        if failure == "raise":
            raise RuntimeError("window creation failed")
        return failure

    monkeypatch.setattr(plotter.client, "_send", fail_creation)
    if failure == "raise":
        with pytest.warns(UserWarning, match="failed to log round"):
            plotter.train(["train"], rounds=1)
    else:
        plotter.train(["train"], rounds=1)

    assert not plotter.panes
    assert not plotter.logger._traces


@pytest.fixture
def fail_one_removal(plotter, monkeypatch):
    def install(failure=False):
        send = plotter.client._send
        attempts = []

        def fail_once(msg, endpoint="events", **kwargs):
            if (
                endpoint == "update"
                and msg.get("delete")
                and msg.get("name") == "valid"
            ):
                attempts.append((msg["win"], msg["name"]))
                if len(attempts) == 1:
                    if failure == "raise":
                        raise RuntimeError("removal failed")
                    return failure
            return send(msg, endpoint, **kwargs)

        monkeypatch.setattr(plotter.client, "_send", fail_once)
        return attempts

    return install


@pytest.mark.parametrize("failure", [False, None, "other_window", "raise"])
def test_failed_removal_is_retried_on_the_next_round(
    plotter, fail_one_removal, failure
):
    plotter.train(["train", "valid"])
    attempts = fail_one_removal(failure)

    if failure == "raise":
        with pytest.warns(UserWarning, match="failed to remove trace"):
            plotter.train(["train"], rounds=3)
    else:
        plotter.train(["train"], rounds=3)

    assert set(plotter.traces()) == {"train"}
    assert len(attempts) == 2
    assert plotter.traces()["train"]["x"] == [0, 1, 2]
    assert not plotter.logger._pending_removals


def test_reactivated_trace_stays_tracked_when_another_send_fails(
    plotter, fail_one_removal, monkeypatch
):
    plotter.train(["train", "valid"])
    attempts = fail_one_removal()
    plotter.train(["train"], rounds=1)
    send = plotter.client._send

    def fail_train(msg, endpoint="events", **kwargs):
        if (
            endpoint == "update"
            and msg.get("name") == "train"
            and not msg.get("delete")
        ):
            raise RuntimeError("train update failed")
        return send(msg, endpoint, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(plotter.client, "_send", fail_train)
        with pytest.warns(UserWarning, match="failed to log round"):
            plotter.train(["train", "valid"], rounds=1)

    assert len(attempts) == 1
    assert "valid" in plotter.traces()
    plotter.train(["train"], rounds=1)
    assert set(plotter.traces()) == {"train"}
    assert len(attempts) == 2


def test_failed_removal_survives_another_fresh_run(plotter, fail_one_removal):
    plotter.train(["train", "valid"])
    attempts = fail_one_removal()
    plotter.train(["train"], rounds=1)
    assert "valid" in plotter.traces()

    plotter.train(["train"], rounds=1)

    assert set(plotter.traces()) == {"train"}
    assert len(attempts) == 2


def test_reactivated_trace_cancels_pending_removal(plotter, fail_one_removal):
    plotter.train(["train", "valid"], rounds=3)
    attempts = fail_one_removal()
    plotter.train(["train"], rounds=1)
    assert "valid" in plotter.traces()

    _, metrics = plotter.train(["train", "valid"])

    assert len(attempts) == 1
    assert not plotter.logger._pending_removals
    assert plotter.traces()["valid"]["x"] == [0, 1]
    assert plotter.traces()["valid"]["y"] == pytest.approx(metrics["valid"]["rmse"])


def test_new_windows_discard_old_pending_removals(plotter, fail_one_removal):
    plotter.train(["train", "valid"])
    attempts = fail_one_removal()
    plotter.train(["train"], rounds=1)
    old_win = plotter.logger._wins["rmse"]
    old_pane = json.loads(json.dumps(plotter.panes[old_win]))
    plotter.logger._new_windows = True

    plotter.train(["train"])

    assert plotter.logger._wins["rmse"] != old_win
    assert plotter.panes[old_win] == old_pane
    assert len(attempts) == 1
    assert not plotter.logger._pending_removals


def test_evaluation_free_run_does_not_retry_pending_removals(plotter, fail_one_removal):
    plotter.train(["train", "valid"])
    attempts = fail_one_removal()
    plotter.train(["train"], rounds=1)
    before = json.loads(json.dumps(plotter.panes))

    plotter.train([])

    assert plotter.panes == before
    assert len(attempts) == 1
    plotter.train(["train"], rounds=1)
    assert set(plotter.traces()) == {"train"}
    assert len(attempts) == 2
