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
import time
from unittest import mock

import pytest

from visdom.data_model import JSONStore
from visdom.experiments import ExperimentStore, build_alert, tags_to_mapping
from visdom.server.app import Application
from visdom.server.handlers import web_handlers

from testutils.fakes import FakeSocket
from testutils.http import VisdomHTTPTestCase

pytestmark = pytest.mark.integration


class TestExperimentLogEndpoint(VisdomHTTPTestCase):
    _app: Application

    def read_experiment(self, eid):
        """Read the persisted experiment straight from disk via a fresh store."""
        return ExperimentStore(JSONStore(self.env_path)).get_experiment(eid)

    def post_raw(self, body):
        """POST a body verbatim, so malformed JSON reaches the handler."""
        return self.fetch(
            "/experiments/log",
            method="POST",
            body=body,
            headers={"Content-Type": "application/json"},
        )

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

    def test_log_tags_broadcasts_the_complete_merged_mapping(self):
        seeded = self.post_json(
            "/experiments/log",
            {"eid": "main", "tags": {"dataset": "mnist", "stage": "training"}},
        )
        self.assertEqual(seeded.code, 200)
        subscribers = [FakeSocket("first"), FakeSocket("second")]
        self._app.subs.update({socket.sid: socket for socket in subscribers})

        response = self.post_json(
            "/experiments/log", {"eid": "main", "tags": {"stage": "evaluation"}}
        )

        self.assertEqual(response.code, 200)
        stored = tags_to_mapping(self.read_experiment("main").tags)
        self.assertEqual(stored, {"dataset": "mnist", "stage": "evaluation"})
        expected = {"command": "tags_update", "data": {"eid": "main", "tags": stored}}
        for socket in subscribers:
            self.assertEqual(
                [
                    message
                    for message in socket.sent
                    if message.get("command") == "tags_update"
                ],
                [expected],
            )

    def test_log_broadcasts_tags_when_creating_an_environment(self):
        socket = FakeSocket("browser")
        self._app.subs[socket.sid] = socket

        response = self.post_json(
            "/experiments/log", {"eid": "run-a", "tags": {"dataset": "mnist"}}
        )

        self.assertEqual(response.code, 200)
        self.assertEqual(
            socket.last("tags_update"),
            {
                "command": "tags_update",
                "data": {"eid": "run-a", "tags": {"dataset": "mnist"}},
            },
        )

    def test_fork_tag_broadcast_tolerates_invalid_stored_metadata(self):
        socket = FakeSocket("browser")
        self._app.subs[socket.sid] = socket
        cases = [
            (
                {"params": None, "tags": [{"key": "stage", "value": "fresh"}]},
                {"stage": "fresh"},
            ),
            ({"tags": None}, {}),
            ({"tags": [{"key": "stage", "value": 1}]}, {"stage": 1}),
            (
                {"tags": [{"key": "stage", "value": {"toString": 0}}]},
                {},
            ),
        ]
        for metadata, expected in cases:
            with self.subTest(metadata=metadata):
                self._app.state["main"]["experiment"] = {"env_id": "main", **metadata}
                response = self.post_json(
                    "/fork_env", {"prev_eid": "main", "eid": "copy"}
                )
                self.assertEqual(response.code, 200)
                self.assertEqual(
                    socket.last("tags_update"),
                    {
                        "command": "tags_update",
                        "data": {"eid": "copy", "tags": expected},
                    },
                )

    def test_fork_broadcast_uses_its_own_saved_tags(self):
        self.post_json("/experiments/log", {"eid": "main", "tags": {"stage": "saved"}})
        socket = FakeSocket("browser")
        self._app.subs[socket.sid] = socket
        save = web_handlers.save_env_off_loop

        async def save_then_edit(handler, eid):
            await save(handler, eid)
            handler.state[eid]["experiment"]["tags"] = [
                {"key": "stage", "value": "pending"}
            ]

        with mock.patch.object(web_handlers, "save_env_off_loop", save_then_edit):
            response = self.post_json("/fork_env", {"prev_eid": "main", "eid": "copy"})
        self.assertEqual(response.code, 200)
        self.assertEqual(socket.last("tags_update")["data"]["tags"], {"stage": "saved"})

    def test_replaced_env_does_not_receive_old_log_tags(self):
        self.post_json("/experiments/log", {"eid": "main", "tags": {"stage": "old"}})
        socket = FakeSocket("browser")
        self._app.subs[socket.sid] = socket
        save = web_handlers.save_env_off_loop

        async def save_then_replace(handler, eid, **kwargs):
            await save(handler, eid, **kwargs)
            handler.state[eid] = {"jsons": {}, "reload": {}}

        with mock.patch.object(web_handlers, "save_env_off_loop", save_then_replace):
            response = self.post_json(
                "/experiments/log", {"eid": "main", "tags": {"stage": "stale"}}
            )
        self.assertEqual(response.code, 200)
        self.assertIsNone(socket.last("tags_update"))

    def test_log_empty_tags_broadcasts_the_existing_mapping(self):
        self.post_json(
            "/experiments/log", {"eid": "main", "tags": {"dataset": "mnist"}}
        )
        socket = FakeSocket("browser")
        self._app.subs[socket.sid] = socket

        response = self.post_json("/experiments/log", {"eid": "main", "tags": {}})

        self.assertEqual(response.code, 200)
        self.assertEqual(
            socket.last("tags_update"),
            {
                "command": "tags_update",
                "data": {"eid": "main", "tags": {"dataset": "mnist"}},
            },
        )

    def test_writes_without_tag_updates_do_not_broadcast_tags(self):
        self.post_json(
            "/experiments/log", {"eid": "main", "tags": {"dataset": "mnist"}}
        )
        socket = FakeSocket("browser")
        self._app.subs[socket.sid] = socket
        requests = [
            {"eid": "main", "params": {"lr": 0.01}},
            {"eid": "main", "tags": None},
            {"eid": "main", "action": "metrics", "metrics": {"loss": 0.1}},
            {"eid": "main", "action": "finish"},
        ]

        for payload in requests:
            with self.subTest(payload=payload):
                socket.messages.clear()
                response = self.post_json("/experiments/log", payload)
                self.assertEqual(response.code, 200)
                self.assertNotIn("tags_update", socket.commands())

    def test_rejected_tag_update_does_not_broadcast(self):
        self.post_json(
            "/experiments/log", {"eid": "main", "tags": {"stage": "training"}}
        )
        self.post_json("/experiments/log", {"eid": "main", "action": "finish"})
        socket = FakeSocket("browser")
        self._app.subs[socket.sid] = socket

        response = self.post_json(
            "/experiments/log", {"eid": "main", "tags": {"stage": "evaluation"}}
        )

        self.assertEqual(response.code, 409)
        self.assertNotIn("tags_update", socket.commands())
        self.assertEqual(
            tags_to_mapping(self.read_experiment("main").tags), {"stage": "training"}
        )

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
        msg = {"eid": "main", "action": "metrics", "metrics": {"a": 1}}
        nan, inf = float("nan"), float("inf")
        for bad in (True, "100", -1, inf, nan, 10**400, [1], {"t": 1}):
            body = json.dumps(dict(msg, timestamp=bad))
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

    def test_empty_body_logs_the_default_experiment(self):
        """An empty body is ``{}``: the default log on eid ``main``."""
        resp = self.post_raw("")
        self.assertEqual(resp.code, 200)
        self.assertIsNotNone(self.read_experiment("main"))

    def test_malformed_json_is_400(self):
        """A body that is not JSON is the caller's error, not a 500."""
        resp = self.post_raw("{not json")
        self.assertEqual(resp.code, 400)
        self.assertIn("JSON", resp.reason)
        self.assertIsNone(self.read_experiment("main"))

    def test_non_object_body_is_400(self):
        """A JSON list, null, number, or string carries no arguments."""
        for body in ("[]", "null", "1", '"main"'):
            resp = self.post_raw(body)
            self.assertEqual(resp.code, 400, body)
            self.assertIn("object", resp.reason)
            self.assertIsNone(self.read_experiment("main"))

    def test_non_string_eid_is_400(self):
        """A numeric or list eid is refused before an experiment is written."""
        for body in ('{"eid": 5}', '{"eid": []}'):
            resp = self.post_raw(body)
            self.assertEqual(resp.code, 400, body)
            self.assertIn("eid", resp.reason)
            self.assertIsNone(self.read_experiment("main"))

    def test_json_whitespace_around_an_object_is_logged(self):
        """Space, tab, and newlines are the whitespace JSON allows."""
        resp = self.post_raw(' \n\t{"eid": "main", "name": "padded"}\r\n')
        self.assertEqual(resp.code, 200)
        self.assertEqual(self.read_experiment("main").name, "padded")

    def test_non_json_whitespace_is_400(self):
        """A non-breaking space is not empty and must not create an experiment.

        ``str.strip()`` would drop it and read the body as ``{}``. JSON does
        not treat it as whitespace, so the decoder rejects it instead.
        """
        samples = (
            "\u00a0",
            "\u00a0\u00a0",
            " \u00a0 ",
            '\u00a0{"eid": "main"}',
            '{"eid": "main"}\u00a0',
            "\u2003",
        )
        for body in samples:
            resp = self.post_raw(body)
            self.assertEqual(resp.code, 400, repr(body))
            self.assertIn("JSON", resp.reason)
            self.assertIsNone(self.read_experiment("main"))

    def test_deeply_nested_json_is_400(self):
        """A decoder RecursionError is a 400, not an uncaught 500.

        Python 3.14 decodes a deeply nested array, so the limit is simulated.
        The body would otherwise log ``main``; the refusal must store nothing.
        """
        with mock.patch(
            "tornado.escape.json_decode",
            side_effect=RecursionError("maximum recursion depth exceeded"),
        ):
            resp = self.post_raw('{"eid": "main"}')
        self.assertEqual(resp.code, 400)
        self.assertIn("JSON", resp.reason)
        self.assertIsNone(self.read_experiment("main"))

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
