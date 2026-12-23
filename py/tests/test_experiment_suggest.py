#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Tests for the dependency-free experiment suggestion baseline."""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import pytest
import tornado.testing

from visdom import Visdom
from visdom.data_model.json_store import JSONStore
from visdom.experiments import Experiment, ExperimentStore, SearchSpaceError, suggest
from visdom.server.app import Application

pytestmark = pytest.mark.integration


class TestSuggestEndpoint(tornado.testing.AsyncHTTPTestCase):
    """POST /experiments/suggest returns a deterministic suggestion."""

    def setUp(self):
        self._tmp_dir = tempfile.mkdtemp(prefix="visdom_exp_suggest_api_")
        super().setUp()

    def get_app(self):
        return Application(port=self.get_http_port(), env_path=self._tmp_dir)

    def suggest(self, body):
        return self.post_raw(json.dumps(body))

    def post_raw(self, body):
        """POST a body verbatim, so malformed JSON reaches the handler."""
        return self.fetch(
            "/experiments/suggest",
            method="POST",
            body=body,
            headers={"Content-Type": "application/json"},
        )

    def test_empty_history_has_stable_defaults(self):
        resp = self.suggest(
            {
                "params": {
                    "lr": [0.0, 1.0],
                    "optimizer": ["adam", "sgd"],
                    "amp": [False, True],
                }
            }
        )
        self.assertEqual(resp.code, 200)
        self.assertEqual(
            json.loads(resp.body),
            {
                "status": "empty",
                "suggestion": {"lr": 0.5, "optimizer": "adam", "amp": False},
                "observations": 0,
                "considered": 0,
                "best_experiment": None,
            },
        )

    def test_missing_params_is_an_empty_search_space(self):
        reply = json.loads(self.post_raw("").body)
        self.assertEqual(reply["status"], "empty")
        self.assertEqual(reply["suggestion"], {})

    def test_history_uses_best_latest_metric_and_ignores_incomplete_runs(self):
        store = ExperimentStore(JSONStore(self._tmp_dir))
        store.log_experiment(
            "target", params={"lr": 0.2, "optimizer": "sgd", "amp": False}
        )
        store.log_metric("target", "accuracy", 0.8)
        store.log_experiment(
            "other", params={"lr": 0.8, "optimizer": "adam", "amp": True}
        )
        store.log_experiment("incomplete", params={"lr": 0.1})
        store.log_metric("incomplete", "accuracy", 1.0)

        body = {
            "params": {
                "lr": [0.0, 1.0],
                "optimizer": ["adam", "sgd"],
                "amp": [False, True],
            },
            "eid": "target",
        }
        reply = json.loads(self.suggest(body).body)
        self.assertEqual(reply["status"], "ok")
        self.assertEqual(
            reply["suggestion"], {"lr": 0.2, "optimizer": "sgd", "amp": False}
        )
        self.assertEqual(reply["observations"], 1)
        self.assertEqual(reply["considered"], 1)
        self.assertEqual(reply["best_experiment"], "target")

    def test_live_metadata_is_used_before_it_is_saved(self):
        experiment = Experiment("live")
        experiment.set_param("lr", 0.25)
        experiment.add_metric("accuracy", 0.99)
        self._app.state["live"] = {
            "jsons": {},
            "reload": {},
            "experiment": experiment.to_dict(),
        }
        reply = json.loads(
            self.suggest({"eid": "live", "params": {"lr": [0.0, 1.0]}}).body
        )
        self.assertEqual(reply["status"], "ok")
        self.assertEqual(reply["best_experiment"], "live")
        self.assertEqual(reply["suggestion"], {"lr": 0.25})

    def test_missing_params_does_not_make_request_fail(self):
        store = ExperimentStore(JSONStore(self._tmp_dir))
        store.log_experiment("incomplete", params={"lr": 0.1})
        reply = json.loads(
            self.suggest(
                {
                    "eid": "incomplete",
                    "params": {
                        "lr": [0.0, 1.0],
                        "batch": {"type": "categorical", "choices": [16, 32]},
                    },
                }
            ).body
        )
        self.assertEqual(reply["status"], "empty")
        self.assertEqual(reply["suggestion"], {"lr": 0.5, "batch": 16})
        self.assertEqual(reply["observations"], 1)

    def test_malformed_json_is_400(self):
        """A body that is not JSON is the caller's error, not a 500."""
        resp = self.post_raw("{not json")
        self.assertEqual(resp.code, 400)

    def test_invalid_search_space_is_400(self):
        self.assertEqual(self.suggest({"params": {"lr": [1, 0]}}).code, 400)
        self.assertEqual(self.suggest({"params": {"lr": []}}).code, 400)
        self.assertEqual(self.suggest({"params": {"lr": [0, 10**309]}}).code, 400)

    def test_non_object_body_is_400(self):
        """A JSON list or scalar carries no search space to read, so reject it."""
        self.assertEqual(self.post_raw("[1, 2]").code, 400)
        self.assertEqual(self.post_raw('"lr"').code, 400)
        self.assertEqual(self.post_raw("null").code, 400)


class TestSuggestClientMessage(unittest.TestCase):
    """Visdom.suggest_experiment builds the message the endpoint expects.

    Only the transport under ``_send`` is mocked, so the message asserted on is
    the one that would have gone over the wire, ``eid`` defaulting included.
    """

    def setUp(self):
        with (
            patch.object(Visdom, "_handle_post", return_value=True),
            patch.object(Visdom, "_start_session_reaper"),
        ):
            self.vis = Visdom(raise_exceptions=True, use_incoming_socket=False)

    def suggest(self, **kwargs):
        """Return the (msg, endpoint) suggest_experiment would have posted."""
        posted = {}
        prefix = "{0}:{1}{2}/".format(self.vis.server, self.vis.port, self.vis.base_url)

        def capture(url, data=None):
            posted["msg"] = json.loads(data)
            posted["endpoint"] = url[len(prefix) :]
            return True

        with patch.object(self.vis, "_handle_post", side_effect=capture):
            self.vis.suggest_experiment(**kwargs)
        return posted["msg"], posted["endpoint"]

    def test_suggest_message_shape(self):
        """The message posts to the suggest endpoint and carries params.

        ``_send`` stamps an ``eid`` on every message.
        """
        msg, endpoint = self.suggest()
        self.assertEqual(endpoint, "experiments/suggest")
        self.assertIsNone(msg["params"])
        self.assertIn("eid", msg)

    def test_params_are_passed_through(self):
        """The search space rides along untouched for the eventual strategy."""
        msg, _ = self.suggest(params={"lr": [0.1, 0.01]})
        self.assertEqual(msg["params"], {"lr": [0.1, 0.01]})

    def test_env_overrides_the_target_eid(self):
        """An explicit env names the study to suggest against."""
        msg, _ = self.suggest(env="run-x")
        self.assertEqual(msg["eid"], "run-x")

    def test_client_rejects_bad_params(self):
        """The client type-checks before any request is made."""
        with self.assertRaises(TypeError):
            self.vis.suggest_experiment(params="lr")


class TestExperimentQueriesOffline(unittest.TestCase):
    """The query endpoints say there is no answer offline, rather than True.

    An offline client never reaches a server, so search/compare/suggest have
    nothing to report. Left to the generic ``_send`` short circuit they would
    return ``True``, which a caller expecting a reply dict cannot use and cannot
    tell apart from a real one.
    """

    def setUp(self):
        self._log = tempfile.NamedTemporaryFile(suffix=".log", delete=False)
        self._log.close()
        self.vis = Visdom(
            offline=True,
            log_to_filename=self._log.name,
            use_incoming_socket=False,
        )

    def tearDown(self):
        os.unlink(self._log.name)

    def test_search_returns_none(self):
        self.assertIsNone(self.vis.search_experiments("lr < 0.01"))

    def test_compare_returns_none(self):
        self.assertIsNone(self.vis.compare_experiments(["run-a", "run-b"]))

    def test_suggest_returns_none(self):
        self.assertIsNone(self.vis.suggest_experiment({"lr": [0.1, 0.01]}))

    def test_the_argument_checks_still_run_offline(self):
        """Being offline is no reason to accept a call that is malformed."""
        with self.assertRaises(TypeError):
            self.vis.search_experiments(query=42)
        with self.assertRaises(TypeError):
            self.vis.compare_experiments("run-a")
        with self.assertRaises(TypeError):
            self.vis.suggest_experiment(params="lr")

    def test_a_query_never_reaches_the_transport(self):
        """No request is attempted, so nothing can be waiting on a timeout."""
        with patch.object(Visdom, "_handle_post") as post:
            self.assertIsNone(self.vis.search_experiments())
            self.assertIsNone(self.vis.compare_experiments(["run-a"]))
            self.assertIsNone(self.vis.suggest_experiment())
        post.assert_not_called()


class TestSuggestBaseline(unittest.TestCase):
    """Exercise numeric edge cases and metric ranking independently of HTTP."""

    @staticmethod
    def _experiment(env_id, params, metrics):
        experiment = Experiment(env_id)
        for key, value in params.items():
            experiment.set_param(key, value)
        for key, value in metrics:
            experiment.add_metric(key, value)
        return experiment

    def test_metric_mean_ranks_runs_not_metric_sum(self):
        lower_mean = self._experiment(
            "lower", {"lr": 0.1}, [("m1", 100.0), ("m2", 100.0)]
        )
        higher_mean = self._experiment("higher", {"lr": 0.2}, [("m1", 150.0)])
        reply = suggest([lower_mean, higher_mean], {"lr": [0.0, 1.0]})
        self.assertEqual(reply["best_experiment"], "higher")
        self.assertEqual(reply["metric_score"], 150.0)

    def test_metric_mean_does_not_overflow(self):
        lower_mean = self._experiment(
            "lower", {"lr": 0.1}, [("m1", 1e308), ("m2", 1e308)]
        )
        higher_mean = self._experiment("higher", {"lr": 0.2}, [("m1", 1.5e308)])
        reply = suggest([lower_mean, higher_mean], {"lr": [0.0, 1.0]})
        self.assertEqual(reply["best_experiment"], "higher")
        max_float = sys.float_info.max
        exact_max = self._experiment(
            "exact",
            {"lr": 0.3},
            [("m1", max_float), ("m2", max_float), ("m3", max_float)],
        )
        reply = suggest([exact_max], {"lr": [0.0, 1.0]})
        self.assertEqual(reply["metric_score"], max_float)

    def test_midpoint_is_finite_and_not_truncated(self):
        self.assertEqual(suggest([], {"x": [0, 3]})["suggestion"], {"x": 1.5})
        self.assertEqual(suggest([], {"x": [-1e308, 1e308]})["suggestion"], {"x": 0.0})
        self.assertEqual(
            suggest([], {"x": [5e-324, 5e-324]})["suggestion"], {"x": 5e-324}
        )
        singleton = 9007199254740993
        self.assertEqual(
            suggest([], {"x": [singleton, singleton]})["suggestion"], {"x": singleton}
        )

    def test_numeric_categorical_choices_are_explicit(self):
        reply = suggest([], {"batch": {"type": "categorical", "choices": [16, 32]}})
        self.assertEqual(reply["suggestion"], {"batch": 16})
        run = self._experiment("run", {"batch": 32}, [("metric", 1.0)])
        reply = suggest(
            [run], {"batch": {"type": "categorical", "choices": [16.0, 32.0]}}
        )
        self.assertEqual(reply["suggestion"], {"batch": 32})

    def test_nonfinite_numeric_bounds_are_rejected(self):
        with self.assertRaises(SearchSpaceError):
            suggest([], {"x": [float("-inf"), 0.0]})
        with self.assertRaises(SearchSpaceError):
            suggest([], {"x": [0, 10**309]})
        with self.assertRaises(SearchSpaceError):
            suggest([], {"x": {"type": "categorical", "choices": [float("inf")]}})

    def test_boolean_history_requires_a_boolean(self):
        run = self._experiment("run", {"amp": 1}, [("metric", 1.0)])
        reply = suggest([run], {"amp": {"type": "boolean"}})
        self.assertEqual(reply["status"], "empty")

    def test_unscored_history_uses_defaults(self):
        run = self._experiment("run", {"lr": 0.25}, [])
        reply = suggest([run], {"lr": [0.0, 1.0]})
        self.assertEqual(reply["status"], "empty")
        self.assertEqual(reply["suggestion"], {"lr": 0.5})


if __name__ == "__main__":
    unittest.main()
