#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for VisdomCallback.

Most tests call the TrainerCallback hooks directly against a mocked viz. The
last one runs a real Trainer, so a change in what transformers passes to a
callback is caught.
"""

import importlib
import sys
import warnings
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest

if not all(find_spec(name) for name in ("torch", "transformers", "accelerate")):
    pytest.skip("torch, transformers or accelerate missing", allow_module_level=True)

import torch
from transformers import (
    BertConfig,
    Trainer,
    TrainerControl,
    TrainerState,
    TrainingArguments,
)

import visdom
from visdom.loggers import VisdomCallback

pytestmark = pytest.mark.unit


def _mock_viz():
    viz = Mock()
    viz.env = "main"
    viz.offline = False
    viz.search_experiments.return_value = {"total": 0}
    viz.get_env_list.return_value = ["main"]
    viz.line.side_effect = lambda **kw: kw.get("win") or "window_" + kw["opts"]["title"]
    viz.experiment.return_value = {"env_id": "run"}
    viz.log_metrics.return_value = {"env_id": "run"}
    viz.finish_experiment.return_value = {"env_id": "run"}
    viz.save.return_value = '["run"]'
    return viz


@pytest.fixture
def args(tmp_path):
    return TrainingArguments(
        output_dir=str(tmp_path),
        report_to="none",
        use_cpu=True,
        hub_token="hf_secret",
    )


def _state(step=0, rank_zero=True):
    return TrainerState(global_step=step, is_world_process_zero=rank_zero)


def _begin(callback, args, **kwargs):
    callback.on_train_begin(args, _state(**kwargs), TrainerControl())


def _log(callback, args, logs, **kwargs):
    callback.on_log(args, _state(**kwargs), TrainerControl(), logs=logs)


def _end(callback, args, **kwargs):
    callback.on_train_end(args, _state(**kwargs), TrainerControl())


def test_missing_transformers_names_the_package(monkeypatch):
    monkeypatch.delitem(sys.modules, "visdom.loggers.transformers")
    monkeypatch.setitem(sys.modules, "transformers", None)
    with pytest.raises(ImportError, match="pip install transformers"):
        importlib.import_module("visdom.loggers.transformers")


def test_creates_a_client_when_none_is_given():
    with patch.object(visdom, "Visdom", return_value=_mock_viz()) as client:
        assert VisdomCallback().viz is client.return_value


def test_records_scalar_model_config(args):
    viz = _mock_viz()
    model = SimpleNamespace(config=BertConfig(hidden_size=64))
    VisdomCallback(viz, env="run", params={}).on_train_begin(
        args, _state(), TrainerControl(), model=model
    )

    params = viz.experiment.call_args.kwargs["params"]
    assert params["model.hidden_size"] == 64
    assert params["model.model_type"] == "bert"
    assert "model.id2label" not in params


def test_env_resolution():
    assert VisdomCallback(_mock_viz(), env="mine").env == "mine"
    assert VisdomCallback(SimpleNamespace(env="from_viz")).env == "from_viz"
    assert VisdomCallback(_mock_viz()).env.startswith("transformers_")


def test_same_second_callbacks_keep_separate_histories(args):
    viz = _mock_viz()
    with patch("visdom.loggers.transformers.datetime") as clock:
        clock.datetime.now.return_value.strftime.return_value = (
            "transformers_20260601_120000"
        )
        first = VisdomCallback(viz, params={})
        second = VisdomCallback(viz, params={})
    assert first.env != second.env

    for callback, loss in [(first, 2.0), (second, 1.0)]:
        _begin(callback, args)
        _log(callback, args, {"loss": loss}, step=1)
        _end(callback, args)

    assert viz.log_metrics.call_args_list == [
        call({"loss": 2.0}, step=1, env=first.env),
        call({"loss": 1.0}, step=1, env=second.env),
    ]
    assert viz.finish_experiment.call_args_list == [
        call(env=first.env),
        call(env=second.env),
    ]


def test_default_plots_without_collecting_config():
    viz = _mock_viz()
    callback = VisdomCallback(viz, env="run")
    args, model = Mock(), Mock()
    callback.on_train_begin(args, _state(), TrainerControl(), model=model)
    _log(callback, args, {"loss": 1.0}, step=1)
    _end(callback, args)

    args.to_sanitized_dict.assert_not_called()
    model.config.to_dict.assert_not_called()
    viz.search_experiments.assert_not_called()
    viz.get_env_list.assert_not_called()
    viz.experiment.assert_not_called()
    viz.log_metrics.assert_not_called()
    viz.finish_experiment.assert_not_called()
    viz.line.assert_called_once()
    viz.save.assert_called_once_with(["run"])


@pytest.mark.parametrize("client_env", [False, True])
def test_occupied_env_only_plots_and_next_trial_can_track(args, client_env):
    viz = _mock_viz()
    env = 'sweep/"λ"'
    if client_env:
        viz.env = env
    callback = VisdomCallback(viz, env=None if client_env else env, params={})
    viz.search_experiments.return_value = {"total": 1}
    with pytest.warns(UserWarning, match="already has an experiment"):
        _begin(callback, args)
    viz.search_experiments.assert_called_once_with(
        query=r'env_id = "sweep_\"λ\""', limit=0
    )
    _log(callback, args, {"loss": 1.0})
    _end(callback, args)
    assert callback.env == env
    assert viz.line.call_args.kwargs["env"] == env
    viz.experiment.assert_not_called()
    viz.log_metrics.assert_not_called()
    viz.finish_experiment.assert_not_called()

    viz.search_experiments.return_value = {"total": 0}
    _begin(callback, args)
    assert callback.env != env
    assert viz.experiment.call_args.kwargs["env"] == callback.env


@pytest.mark.parametrize(
    "lookup, reply",
    [
        ("search_experiments", None),
        ("search_experiments", "<html>error</html>"),
        ("search_experiments", {"total": False}),
        ("get_env_list", None),
        ("get_env_list", "<html>error</html>"),
        ("get_env_list", [None]),
    ],
)
def test_failed_lookup_skips_tracking(args, lookup, reply):
    viz = _mock_viz()
    getattr(viz, lookup).return_value = reply
    callback = VisdomCallback(viz, env="run", params={})
    with pytest.warns(UserWarning, match="failed to check"):
        _begin(callback, args)
    _log(callback, args, {"loss": 1.0})
    _end(callback, args)
    viz.experiment.assert_not_called()
    viz.finish_experiment.assert_not_called()
    viz.log_metrics.assert_not_called()
    viz.line.assert_called_once()


def test_offline_tracking_does_not_query_server(args):
    viz = _mock_viz()
    viz.offline = True
    _begin(VisdomCallback(viz, env="offline", params={}), args)
    viz.search_experiments.assert_not_called()
    viz.get_env_list.assert_not_called()
    viz.experiment.assert_called_once()


def test_params_must_be_a_dict():
    with pytest.raises(TypeError):
        VisdomCallback(_mock_viz(), params=[("a", 1)])


def test_records_training_arguments_with_tokens_masked(args):
    viz = _mock_viz()
    _begin(VisdomCallback(viz, env="run", params={"dataset": "imdb"}), args)

    params = viz.experiment.call_args.kwargs["params"]
    assert params["learning_rate"] == args.learning_rate
    assert params["dataset"] == "imdb"
    assert params["hub_token"] == "<HUB_TOKEN>"
    assert "None" not in params.values()


def test_eval_metric_shares_the_train_window(args):
    viz = _mock_viz()
    callback = VisdomCallback(viz, env="run")
    _log(callback, args, {"loss": 1.0, "epoch": 0.5, "note": "x"}, step=10)
    _log(callback, args, {"eval_loss": 2.0}, step=10)

    created, appended = viz.line.call_args_list
    assert created.kwargs["opts"]["title"] == "loss"
    assert created.kwargs["name"] == "train"
    assert created.kwargs["X"] == [10]
    assert appended.kwargs["win"] == "window_loss"
    assert appended.kwargs["name"] == "eval"
    assert appended.kwargs["update"] == "append"


@pytest.mark.parametrize("value", [torch.tensor([0.5, 0.4]), torch.tensor([])])
def test_non_scalar_tensor_metric_is_skipped(args, value):
    viz = _mock_viz()
    callback = VisdomCallback(viz, env="run")

    _log(callback, args, {"loss": value})

    viz.line.assert_not_called()


def test_single_element_tensor_metric_is_plotted(args):
    viz = _mock_viz()
    callback = VisdomCallback(viz, env="run")

    _log(callback, args, {"loss": torch.tensor([0.5])})

    viz.line.assert_called_once()
    assert viz.line.call_args.kwargs["Y"] == [0.5]


def test_non_scalar_tensor_does_not_skip_valid_metric(args):
    viz = _mock_viz()
    callback = VisdomCallback(viz, env="run")

    _log(callback, args, {"vector": torch.tensor([0.5, 0.4]), "loss": 0.5})

    viz.line.assert_called_once()
    assert viz.line.call_args.kwargs["opts"]["title"] == "loss"
    assert viz.line.call_args.kwargs["Y"] == [0.5]


def test_non_scalar_tensor_is_skipped_without_matching_error_text(args):
    class FakeTensor:
        def numel(self):
            return 2

        def __float__(self):
            raise RuntimeError("some other wording")

    viz = _mock_viz()
    callback = VisdomCallback(viz, env="run")

    _log(callback, args, {"loss": FakeTensor()})

    viz.line.assert_not_called()


def test_unrelated_float_runtime_error_propagates(args):
    class BrokenFloat:
        def __float__(self):
            raise RuntimeError("boom")

    callback = VisdomCallback(_mock_viz(), env="run")

    with pytest.raises(RuntimeError, match="boom"):
        _log(callback, args, {"loss": BrokenFloat()})


@pytest.mark.parametrize("value", [torch.tensor(1.0 + 2.0j), torch.tensor([1.0 + 2.0j])])
def test_complex_tensor_metric_does_not_skip_valid_metric(args, value):
    viz = _mock_viz()
    callback = VisdomCallback(viz, env="run")

    _log(callback, args, {"complex_loss": value, "loss": 0.5})

    viz.line.assert_called_once()
    assert viz.line.call_args.kwargs["opts"]["title"] == "loss"
    assert viz.line.call_args.kwargs["Y"] == [0.5]


def test_large_number_metric_does_not_skip_valid_metric(args):
    viz = _mock_viz()
    callback = VisdomCallback(viz, env="run")

    _log(callback, args, {"huge_loss": 10**400, "loss": 0.5})

    viz.line.assert_called_once()
    assert viz.line.call_args.kwargs["opts"]["title"] == "loss"
    assert viz.line.call_args.kwargs["Y"] == [0.5]


def test_broken_numel_does_not_skip_valid_metric(args):
    class BrokenNumel:
        def numel(self, required):
            return required

    viz = _mock_viz()
    callback = VisdomCallback(viz, env="run")

    _log(
        callback,
        args,
        {"bad_loss": BrokenNumel(), "tensor": torch.Tensor, "loss": 0.5},
    )

    viz.line.assert_called_once()
    assert viz.line.call_args.kwargs["opts"]["title"] == "loss"
    assert viz.line.call_args.kwargs["Y"] == [0.5]


def test_end_of_training_summary_is_recorded_but_not_plotted(args):
    viz = _mock_viz()
    callback = VisdomCallback(viz, env="run", params={})
    _begin(callback, args)
    _log(callback, args, {"train_loss": 0.4, "total_flos": 0.0}, step=20)
    _end(callback, args)

    viz.line.assert_not_called()
    assert viz.log_metrics.call_args.args[0] == {"train_loss": 0.4, "total_flos": 0.0}
    viz.finish_experiment.assert_called_once_with(env="run")
    viz.save.assert_called_once_with(["run"])


def test_logs_after_training_are_plotted_but_not_recorded(args):
    viz = _mock_viz()
    callback = VisdomCallback(viz, env="run", params={})
    _begin(callback, args)
    _end(callback, args)
    _log(callback, args, {"eval_loss": 0.3}, step=20)

    viz.line.assert_called_once()
    viz.log_metrics.assert_not_called()


def test_second_train_opens_new_windows(args):
    viz = _mock_viz()
    callback = VisdomCallback(viz, env="run")
    # evaluate() before the first train() keeps its window
    _log(callback, args, {"eval_loss": 3.0})
    _begin(callback, args)
    _log(callback, args, {"loss": 2.0}, step=1)
    assert viz.line.call_args.kwargs["win"] == "window_loss"

    _end(callback, args)
    _begin(callback, args)
    _log(callback, args, {"loss": 1.0}, step=1)
    assert "win" not in viz.line.call_args.kwargs
    assert viz.line.call_args.kwargs["env"] == "run"


def test_every_search_trial_records_its_own_config_and_metrics(args):
    viz = _mock_viz()
    callback = VisdomCallback(viz, env="sweep", params={"dataset": "imdb"})
    envs = []
    for lr in [0.1, 0.01, 0.001]:
        args.learning_rate = lr
        _begin(callback, args)
        envs.append(callback.env)
        _log(callback, args, {"loss": 1.0}, step=1)
        _end(callback, args)

        params = viz.experiment.call_args.kwargs["params"]
        assert params["learning_rate"] == lr
        assert params["dataset"] == "imdb"
        assert "win" not in viz.line.call_args.kwargs

    assert envs[0] == "sweep"
    assert len(set(envs)) == 3
    for method in (viz.experiment, viz.line, viz.log_metrics, viz.finish_experiment):
        assert [c.kwargs["env"] for c in method.call_args_list] == envs
    assert viz.save.call_args_list == [call([env]) for env in envs]


def test_other_ranks_do_nothing(args):
    viz = _mock_viz()
    callback = VisdomCallback(viz, env="run", params={})
    _begin(callback, args, rank_zero=False)
    _log(callback, args, {"loss": 1.0}, rank_zero=False)
    _end(callback, args, rank_zero=False)

    assert viz.method_calls == []


def test_rejected_experiment_warns_and_keeps_plotting(args):
    viz = _mock_viz()
    viz.experiment.return_value = "<html>409: Conflict</html>"
    callback = VisdomCallback(viz, env="run", params={})
    with pytest.warns(UserWarning, match="rejected it") as caught:
        _begin(callback, args)
    assert "<html>" not in str(caught[0].message)

    _log(callback, args, {"loss": 1.0})
    _end(callback, args)
    viz.line.assert_called_once()
    viz.log_metrics.assert_not_called()
    viz.finish_experiment.assert_not_called()


def test_visdom_errors_never_reach_the_trainer(args):
    viz = _mock_viz()
    for method in (viz.experiment, viz.line, viz.save):
        method.side_effect = ConnectionError("down")
    callback = VisdomCallback(viz, env="run", params={})
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _begin(callback, args)
        _log(callback, args, {"loss": 1.0})
        _end(callback, args)

    assert sum("VisdomCallback failed" in str(w.message) for w in caught) == 3


def test_error_reply_warns_and_is_not_kept_as_a_window(args):
    viz = _mock_viz()
    viz.line.side_effect = None
    viz.line.return_value = "<html>500: Internal Server Error</html>"
    callback = VisdomCallback(viz, env="run")
    with pytest.warns(UserWarning, match="failed to plot loss"):
        _log(callback, args, {"loss": 2.0}, step=1)
        _log(callback, args, {"loss": 1.0}, step=2)

    assert "win" not in viz.line.call_args.kwargs


def test_failed_append_warns_and_keeps_the_window(args):
    viz = _mock_viz()
    callback = VisdomCallback(viz, env="run")
    _log(callback, args, {"loss": 2.0}, step=1)
    viz.line.side_effect = None
    viz.line.return_value = False
    with pytest.warns(UserWarning, match="failed to plot loss"):
        _log(callback, args, {"loss": 1.0}, step=2)
        _log(callback, args, {"loss": 0.5}, step=3)

    assert viz.line.call_args.kwargs["win"] == "window_loss"


@pytest.mark.parametrize("reply", ["<html>500</html>", "[]", False])
def test_failed_save_warns(args, reply):
    viz = _mock_viz()
    viz.save.return_value = reply
    with pytest.warns(UserWarning, match="failed to save env"):
        _end(VisdomCallback(viz, env="run"), args)


class _Model(torch.nn.Module):
    def __init__(self):
        super().__init__()
        self.linear = torch.nn.Linear(2, 1)

    def forward(self, x, labels):
        return {"loss": ((self.linear(x).squeeze(-1) - labels) ** 2).mean()}


def test_real_trainer_run(tmp_path):
    data = [{"x": torch.ones(2), "labels": torch.tensor(1.0)} for _ in range(8)]
    viz = _mock_viz()
    trainer = Trainer(
        model=_Model(),
        args=TrainingArguments(
            output_dir=str(tmp_path),
            max_steps=2,
            per_device_train_batch_size=4,
            logging_steps=1,
            eval_strategy="steps",
            eval_steps=2,
            save_strategy="no",
            report_to="none",
            use_cpu=True,
            disable_tqdm=True,
        ),
        train_dataset=data,
        eval_dataset=data,
        callbacks=[VisdomCallback(viz, env="run", params={})],
    )
    trainer.train()
    trainer.evaluate(metric_key_prefix="test")

    plotted = {}
    for call in viz.line.call_args_list:
        win = call.kwargs.get("win") or "window_" + call.kwargs["opts"]["title"]
        plotted.setdefault((win, call.kwargs["name"]), []).extend(call.kwargs["X"])
    assert plotted[("window_loss", "train")] == [1, 2]
    assert plotted[("window_loss", "eval")] == [2]
    assert plotted[("window_loss", "test")] == [2]
    assert plotted[("window_learning_rate", "train")] == [1, 2]
    assert ("window_train_loss", "train") not in plotted
    viz.finish_experiment.assert_called_once_with(env="run")
