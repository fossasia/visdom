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

import asyncio
import json
import threading
from unittest import mock

import pytest

from visdom.data_model import JSONStore
from visdom.experiments import ExperimentStore, build_alert
from visdom.server.handlers import web_handlers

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


class TestAFailedSaveRollsTheMetricBack(VisdomHTTPTestCase):
    """The observation and the streak it built go together, so a retry counts once."""

    def setUp(self):
        super().setUp()
        self.log_metric(1.0, 0)
        self.store = ExperimentStore(
            self._app.storage, env_provider=self._app.state.get
        )

    def log_metric(self, value, step):
        return self.post_json(
            "/experiments/log",
            {"action": "metrics", "metrics": {"loss": value}, "step": step},
        )

    def failing_save(self):
        error = OSError("no space left on device")
        return mock.patch.object(self._app.storage, "save_env", side_effect=error)

    def test_a_retry_records_the_metric_once_and_fires_once(self):
        self.store.set_alert("main", build_alert("loss", "> 2"))

        with self.failing_save():
            self.assertEqual(self.log_metric(2.5, 1).code, 500)
        live = self.store.get_experiment("main")
        self.assertEqual([m.value for m in live.metrics], [1.0])
        self.assertEqual((live.alerts[0].streak, live.alerts[0].fire_count), (0, 0))

        self.assertEqual(self.log_metric(2.5, 1).code, 200)
        saved = ExperimentStore(JSONStore(self.env_path)).get_experiment("main")
        self.assertEqual([m.value for m in saved.metrics], [1.0, 2.5])
        self.assertEqual((saved.alerts[0].streak, saved.alerts[0].fire_count), (1, 1))

    def test_a_metric_logged_during_a_failing_save_survives_it(self):
        real_save = self._app.storage.save_env
        started, release = threading.Event(), threading.Event()
        calls = []

        def save_env(eid, env):
            calls.append(eid)
            if len(calls) == 1:
                started.set()
                release.wait(5)
                raise OSError("no space left on device")
            return real_save(eid, env)

        async def race():
            def post(value, step):
                return self.http_client.fetch(
                    self.get_url("/experiments/log"),
                    method="POST",
                    body=json.dumps(
                        {"action": "metrics", "metrics": {"loss": value}, "step": step}
                    ),
                    raise_error=False,
                )

            first = post(2.5, 1)
            while not started.is_set():
                await asyncio.sleep(0.01)
            waiting = asyncio.Event()
            real_lock = web_handlers.metadata_write_lock

            def announced_lock(handler, eid):
                waiting.set()
                return real_lock(handler, eid)

            with mock.patch.object(web_handlers, "metadata_write_lock", announced_lock):
                second = post(3.5, 2)
                await asyncio.wait_for(waiting.wait(), 5)
            release.set()
            return [(await first).code, (await second).code]

        with mock.patch.object(self._app.storage, "save_env", save_env):
            codes = self.io_loop.run_sync(race, timeout=20)

        self.assertEqual(codes, [500, 200])
        saved = ExperimentStore(JSONStore(self.env_path)).get_experiment("main")
        self.assertEqual([m.value for m in saved.metrics], [1.0, 3.5])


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
