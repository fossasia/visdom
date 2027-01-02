# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import json
from unittest import mock

import pytest

from visdom.data_model import JSONStore
from visdom.experiments import ExperimentStore, tags_to_mapping

from testutils.http import VisdomHTTPTestCase

pytestmark = pytest.mark.integration

RUN = {
    "eid": "run-a",
    "source": "csv",
    "params": {"lr": 0.01},
    "tags": {"team": "vision"},
    "metrics": {"loss": [[0, 0.9, 100.0], [1, None, None], [2, 0.5, 120.0]]},
    "created_at": 90.0,
    "finished_at": 130.0,
}


class TestExperimentImport(VisdomHTTPTestCase):
    def send(self, **changes):
        return self.post_json("/experiments/import", {**RUN, **changes})

    def stored(self):
        return ExperimentStore(JSONStore(self.env_path)).get_experiment("run-a")

    def test_keeps_history_and_dates(self):
        reply = json.loads(self.send().body)
        self.assertEqual(reply, {"eid": "run-a", "observations": 3})
        run = self.stored()
        self.assertEqual((run.source, run.status), ("csv", "finished"))
        self.assertEqual((run.created_at, run.finished_at), (90.0, 130.0))
        self.assertEqual(
            [(m.step, m.value, m.timestamp) for m in run.metrics],
            [(0, 0.9, 100.0), (1, None, 90.0), (2, 0.5, 120.0)],
        )
        found = self.post_json("/experiments/search", {"query": "loss = 0.5"})
        self.assertEqual(json.loads(found.body)["total"], 1)

    def test_repeat_needs_overwrite_and_keeps_added_tags(self):
        self.send()
        self.assertEqual(self.send(name="again").code, 409)
        self.assertEqual(self.stored().name, "run-a")
        self.post_json(
            "/experiments/tags",
            {"eid": "run-a", "tags": {"best": "yes"}, "append": True},
        )
        self.assertEqual(self.send(name="again", overwrite=True).code, 200)
        run = self.stored()
        self.assertEqual((run.name, len(run.metrics)), ("again", 3))
        self.assertEqual(tags_to_mapping(run.tags), {"team": "vision", "best": "yes"})

    def test_never_replaces_a_logged_run(self):
        self.post_json("/experiments/log", {"eid": "run-a", "params": {"lr": 1}})
        self.assertEqual(self.send(overwrite=True).code, 409)
        self.assertEqual(self.stored().get_param("lr").value, 1)

    def test_keeps_existing_windows(self):
        win = self.create_window([{"type": "text", "content": "hi"}], eid="run-a")
        self.assertEqual(self.send().code, 200)
        self.assertIn(win, JSONStore(self.env_path).load_env("run-a")["jsons"])

    def test_failed_save_leaves_no_run(self):
        with mock.patch.object(JSONStore, "save_env", side_effect=OSError("full")):
            self.assertEqual(self.send().code, 500)
        self.assertNotIn("run-a", self._app.state)
        self.assertEqual(self.send().code, 200)

    def test_refuses_bad_input(self):
        for bad in (
            {"eid": None},
            {"source": " "},
            {"status": "running"},
            {"created_at": "today"},
            {"created_at": 10**400},
            {"created_at": 1700000000000},
            {"tags": {"a": 1}},
            {"params": []},
            {"overwrite": "yes"},
            {"metrics": {"loss": [[0, 1]]}},
            {"metrics": {"loss": [[0.5, 1, None]]}},
            {"metrics": {"损失": [[0, "x", None]]}},
        ):
            with self.subTest(bad=bad):
                self.assertEqual(self.send(**bad).code, 400)
                self.assertIsNone(self.stored())


class TestReadonlyImport(VisdomHTTPTestCase):
    app_kwargs = {"readonly": True}

    def test_is_refused(self):
        self.assertEqual(self.post_json("/experiments/import", RUN).code, 403)
