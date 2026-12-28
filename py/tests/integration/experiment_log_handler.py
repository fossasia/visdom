#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""End-to-end tests for the ``/experiments/log`` endpoint.

Drives a real :class:`~visdom.server.app.Application` over a temp env dir with
``VisdomHTTPTestCase``, so the full route -> handler -> ``ExperimentStore`` ->
``JSONStore`` path is exercised.

The client-side ``Visdom.experiment``/``log_metrics``/``finish_experiment``
message shapes were asserted here too, against a client built per test. That
client still opened an incoming socket and waited out the
connect timeout, costing 6.3s a test. They now live in ``unit/client_content.py``
on the ``offline_client`` fixture, which is where a test that drives no
Application belongs.
"""

import json
import time
from unittest import mock

import pytest

from visdom.data_model import JSONStore
from visdom.experiments import ExperimentStore

from testutils.http import VisdomHTTPTestCase

pytestmark = pytest.mark.integration


class TestExperimentLogEndpoint(VisdomHTTPTestCase):
    def read_experiment(self, eid):
        """Read the persisted experiment straight from disk via a fresh store."""
        return ExperimentStore(JSONStore(self.env_path)).get_experiment(eid)

    def test_log_creates_and_persists_experiment(self):
        resp = self.post_json(
            "/experiments/log",
            {
                "eid": "main",
                "action": "log",
                "name": "run-1",
                "params": {"lr": 0.01, "epochs": 10},
                "tags": {"dataset": "mnist"},
                "description": "first run",
            },
        )
        self.assertEqual(resp.code, 200)
        body = json.loads(resp.body)
        self.assertEqual(body["name"], "run-1")
        self.assertEqual(body["params"][0]["key"], "lr")

        exp = self.read_experiment("main")
        self.assertIsNotNone(exp)
        self.assertEqual(exp.get_param("epochs").value, 10)
        self.assertEqual(exp.get_param("epochs").dtype, "int")
        self.assertEqual(exp.tags[0].value, "mnist")

    def test_action_defaults_to_log(self):
        resp = self.post_json(
            "/experiments/log", {"eid": "main", "params": {"lr": 0.5}}
        )
        self.assertEqual(resp.code, 200)
        self.assertEqual(self.read_experiment("main").get_param("lr").value, 0.5)

    def test_metrics_append_and_autocreate(self):
        resp = self.post_json(
            "/experiments/log",
            {
                "eid": "main",
                "action": "metrics",
                "metrics": {"acc": 0.9, "loss": 0.1},
                "step": 3,
            },
        )
        self.assertEqual(resp.code, 200)
        exp = self.read_experiment("main")
        self.assertEqual(len(exp.metrics), 2)
        self.assertEqual(exp.latest_metric("acc").value, 0.9)
        self.assertEqual(exp.latest_metric("acc").step, 3)

    def test_a_metric_batch_is_one_read_of_the_experiment(self):
        """Observations sent together share one read-append-write.

        Each used to be its own, and each of those re-read and re-persisted
        the series the others were appending to.
        """
        reads = []
        original = ExperimentStore._read

        def counting(store, env_id):
            reads.append(env_id)
            return original(store, env_id)

        with mock.patch.object(ExperimentStore, "_read", counting):
            resp = self.post_json(
                "/experiments/log",
                {
                    "eid": "main",
                    "action": "metrics",
                    "metrics": {"acc": 0.9, "loss": 0.1, "f1": 0.5},
                    "step": 2,
                },
            )

        self.assertEqual(resp.code, 200)
        self.assertEqual(reads, ["main"])
        self.assertEqual(len(json.loads(resp.body)["metrics"]), 3)
        self.assertEqual(len(self.read_experiment("main").metrics), 3)

    def test_metrics_batch_to_finished_records_none_of_them(self):
        """A batch refused for the whole experiment leaves nothing behind."""
        self.post_json(
            "/experiments/log",
            {"eid": "main", "action": "metrics", "metrics": {"acc": 0.9}},
        )
        self.post_json("/experiments/log", {"eid": "main", "action": "finish"})

        resp = self.post_json(
            "/experiments/log",
            {
                "eid": "main",
                "action": "metrics",
                "metrics": {"acc": 0.95, "loss": 0.2},
            },
        )

        self.assertEqual(resp.code, 409)
        self.assertEqual(len(self.read_experiment("main").metrics), 1)

    def test_finish_sets_terminal_status(self):
        self.post_json("/experiments/log", {"eid": "main", "params": {"lr": 0.01}})
        resp = self.post_json(
            "/experiments/log",
            {"eid": "main", "action": "finish", "status": "failed"},
        )
        self.assertEqual(resp.code, 200)
        self.assertEqual(self.read_experiment("main").status, "failed")

    def test_finish_without_experiment_is_404(self):
        resp = self.post_json("/experiments/log", {"eid": "ghost", "action": "finish"})
        self.assertEqual(resp.code, 404)

    def test_finish_with_running_status_is_400(self):
        self.post_json("/experiments/log", {"eid": "main", "params": {"lr": 0.01}})
        resp = self.post_json(
            "/experiments/log",
            {"eid": "main", "action": "finish", "status": "running"},
        )
        self.assertEqual(resp.code, 400)

    def test_finish_on_finished_is_409(self):
        self.post_json("/experiments/log", {"eid": "main", "params": {"lr": 0.01}})
        self.post_json("/experiments/log", {"eid": "main", "action": "finish"})
        finished_at = self.read_experiment("main").finished_at
        resp = self.post_json(
            "/experiments/log",
            {"eid": "main", "action": "finish", "status": "failed"},
        )
        self.assertEqual(resp.code, 409)
        stored = self.read_experiment("main")
        self.assertEqual(stored.status, "finished")
        self.assertEqual(stored.finished_at, finished_at)

    def test_log_to_finished_is_409(self):
        self.post_json("/experiments/log", {"eid": "main", "params": {"lr": 0.01}})
        self.post_json("/experiments/log", {"eid": "main", "action": "finish"})
        resp = self.post_json(
            "/experiments/log", {"eid": "main", "params": {"lr": 0.02}}
        )
        self.assertEqual(resp.code, 409)
        self.assertEqual(self.read_experiment("main").get_param("lr").value, 0.01)

    def test_metrics_to_finished_is_409(self):
        self.post_json(
            "/experiments/log",
            {"eid": "main", "action": "metrics", "metrics": {"acc": 0.9}},
        )
        self.post_json("/experiments/log", {"eid": "main", "action": "finish"})
        resp = self.post_json(
            "/experiments/log",
            {"eid": "main", "action": "metrics", "metrics": {"acc": 0.95}},
        )
        self.assertEqual(resp.code, 409)
        self.assertEqual(len(self.read_experiment("main").metrics), 1)

    def test_a_replayed_write_is_stamped_with_its_time(self):
        log = {"eid": "main", "action": "log", "name": "r", "timestamp": 100.0}
        self.assertEqual(self.post_json("/experiments/log", log).code, 200)
        metrics = {"eid": "main", "action": "metrics", "metrics": {"acc": 0.5}}
        metrics.update(step=1, timestamp=200)
        self.assertEqual(self.post_json("/experiments/log", metrics).code, 200)
        finish = {"eid": "main", "action": "finish", "timestamp": 300.5}
        self.assertEqual(self.post_json("/experiments/log", finish).code, 200)
        exp = self.read_experiment("main")
        self.assertEqual(exp.created_at, 100.0)
        self.assertEqual([m.timestamp for m in exp.metrics], [200.0])
        self.assertEqual(exp.finished_at, 300.5)

    def test_metrics_create_a_run_at_their_time(self):
        metrics = {"eid": "main", "action": "metrics", "metrics": {"acc": 0.5}}
        metrics["timestamp"] = 50
        self.assertEqual(self.post_json("/experiments/log", metrics).code, 200)
        self.assertEqual(self.read_experiment("main").created_at, 50.0)

    def test_a_write_without_a_timestamp_is_stamped_now(self):
        before = time.time()
        self.post_json("/experiments/log", {"eid": "main", "action": "log"})
        self.post_json("/experiments/log", {"eid": "main", "action": "finish"})
        exp = self.read_experiment("main")
        self.assertTrue(before <= exp.created_at <= exp.finished_at <= time.time())

    def test_a_bad_timestamp_is_400_and_writes_nothing(self):
        for bad in (True, "100", -1, float("inf"), [1], {"t": 1}):
            body = json.dumps(
                {"eid": "main", "action": "metrics", "metrics": {"a": 1}}
            )[:-1]
            body += ', "timestamp": {}}}'.format(
                "Infinity" if bad == float("inf") else json.dumps(bad)
            )
            resp = self.fetch("/experiments/log", method="POST", body=body)
            self.assertEqual(resp.code, 400, bad)
        self.assertIsNone(self.read_experiment("main"))

    def test_unknown_action_is_400(self):
        resp = self.post_json("/experiments/log", {"eid": "main", "action": "bogus"})
        self.assertEqual(resp.code, 400)

    def test_empty_metrics_is_400(self):
        resp = self.post_json(
            "/experiments/log", {"eid": "main", "action": "metrics", "metrics": {}}
        )
        self.assertEqual(resp.code, 400)

    def test_non_mapping_params_is_400(self):
        resp = self.post_json("/experiments/log", {"eid": "main", "params": [1, 2, 3]})
        self.assertEqual(resp.code, 400)

    def test_experiment_survives_full_env_save(self):
        """A window save must not clobber a previously logged experiment.

        This guards the in-memory/on-disk sync: logging writes the blob to disk
        and mirrors it into server state, so persisting that env (which writes
        the in-memory state) keeps the experiment instead of dropping it.
        """
        self.post_json("/experiments/log", {"eid": "main", "params": {"lr": 0.01}})
        win_resp = self.post_json(
            "/events", {"eid": "main", "data": [{"type": "text", "content": "hi"}]}
        )
        self.assertEqual(win_resp.code, 200)
        save_resp = self.post_json("/save", {"data": ["main"]})
        self.assertEqual(save_resp.code, 200)

        exp = self.read_experiment("main")
        self.assertIsNotNone(exp, "experiment was clobbered by the env save")
        self.assertEqual(exp.get_param("lr").value, 0.01)


class TestExperimentLogReadonly(VisdomHTTPTestCase):
    """A readonly server must reject every write action with 403."""

    app_kwargs = {"readonly": True}

    def log(self, body):
        return self.post_json("/experiments/log", body)

    def test_log_is_403(self):
        resp = self.log({"eid": "main", "params": {"lr": 0.01}})
        self.assertEqual(resp.code, 403)
        self.assertFalse(json.loads(resp.body)["success"])
        store = ExperimentStore(JSONStore(self.env_path))
        self.assertIsNone(store.get_experiment("main"))

    def test_metrics_is_403(self):
        resp = self.log({"eid": "main", "action": "metrics", "metrics": {"acc": 0.9}})
        self.assertEqual(resp.code, 403)

    def test_finish_is_403(self):
        resp = self.log({"eid": "main", "action": "finish"})
        self.assertEqual(resp.code, 403)


class TestExperimentLogWritesTheLiveEnv(VisdomHTTPTestCase):
    """Logging must write the env the server holds, not a copy off disk.

    An environment file is only ever as new as the last save: windows created
    since then live in server state alone. Writing an experiment is a write of
    the whole environment, so an experiment applied to what the file happens to
    hold takes the file back to that point -- silently, and for every window
    that arrived in between.
    """

    def stored_env(self, eid="main"):
        return JSONStore(self.env_path).load_env(eid)

    def stale_file(self, eid="main"):
        """Leave ``eid``'s file as it was before its windows existed."""
        JSONStore(self.env_path).save_env(eid, {"jsons": {}, "reload": {}})

    def test_log_keeps_windows_the_file_has_not_seen(self):
        win = self.create_text_window(eid="main", content="unsaved")
        self.stale_file()

        resp = self.post_json(
            "/experiments/log", {"eid": "main", "action": "log", "name": "run-1"}
        )
        self.assertEqual(resp.code, 200)

        stored = self.stored_env()
        self.assertIn(win, stored["jsons"], "logging dropped an unsaved window")
        self.assertEqual(stored["experiment"]["name"], "run-1")

    def test_metrics_keep_windows_the_file_has_not_seen(self):
        win = self.create_text_window(eid="main", content="unsaved")
        self.stale_file()

        resp = self.post_json(
            "/experiments/log",
            {"eid": "main", "action": "metrics", "metrics": {"acc": 0.9}},
        )
        self.assertEqual(resp.code, 200)

        stored = self.stored_env()
        self.assertIn(win, stored["jsons"], "logging a metric dropped a window")

    def test_log_does_not_revive_a_window_the_server_closed(self):
        """The reverse loss: a close that the file has not caught up with."""
        win = self.create_text_window(eid="main", content="doomed")
        self.save(["main"])
        self.close_window(win)

        resp = self.post_json(
            "/experiments/log", {"eid": "main", "action": "log", "name": "run-1"}
        )
        self.assertEqual(resp.code, 200)

        stored = self.stored_env()
        self.assertNotIn(win, stored["jsons"], "logging revived a closed window")

    def test_log_keeps_the_windows_of_an_env_it_has_never_read(self):
        """An env the server knows only by its file keeps everything in it."""
        JSONStore(self.env_path).save_env(
            "offline", {"jsons": {"window_1": {"id": "window_1"}}, "reload": {}}
        )

        resp = self.post_json(
            "/experiments/log", {"eid": "offline", "action": "log", "name": "run-1"}
        )
        self.assertEqual(resp.code, 200)

        stored = self.stored_env("offline")
        self.assertIn("window_1", stored["jsons"])
        self.assertEqual(stored["experiment"]["name"], "run-1")
