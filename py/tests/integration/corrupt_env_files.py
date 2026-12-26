#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""An env whose file no longer parses can be written to again."""

import json
import os

import pytest

from testutils.http import VisdomHTTPTestCase

pytestmark = pytest.mark.integration

ENV = {"jsons": {"loss": {"id": "loss", "content": "old run"}}, "reload": {}}


class DamagedEnvFile:
    def get_app(self):
        # The file has to be damaged before the server starts and lists it.
        payload = json.dumps(ENV).encode("utf-8")
        self.damaged = payload[:-10]
        self.path = os.path.join(self.env_path, "run.json")
        with open(self.path, "wb") as fn:
            fn.write(self.damaged)
        return super().get_app()

    def assert_left_alone(self):
        self.assertEqual(
            [n for n in os.listdir(self.env_path) if n.startswith("run.json")],
            ["run.json"],
        )
        with open(self.path, "rb") as fn:
            self.assertEqual(fn.read(), self.damaged)


class TestCorruptEnvFiles(DamagedEnvFile, VisdomHTTPTestCase):
    def test_writing_to_an_env_with_a_corrupt_file_works(self):
        resp = self.post_json(
            "/events",
            {
                "eid": "run",
                "win": "notes",
                "data": [{"type": "text", "content": "new run"}],
                "layout": {},
            },
        )
        self.assertEqual(resp.code, 200)
        self.assertEqual(list(self.panes("run")), ["notes"])

        self.assertEqual(self.save(["run"]).code, 200)
        (moved,) = [
            n for n in os.listdir(self.env_path) if n.startswith("run.json.corrupt-")
        ]
        with open(os.path.join(self.env_path, moved), "rb") as fn:
            self.assertEqual(fn.read(), self.damaged)
        with open(self.path) as fn:
            self.assertEqual(list(json.load(fn)["jsons"]), ["notes"])


class TestCorruptEnvFilesReadonly(DamagedEnvFile, VisdomHTTPTestCase):
    app_kwargs = {"readonly": True}

    def test_reading_an_env_with_a_corrupt_file_leaves_it_alone(self):
        self.assertIs(self._app.storage.readonly, True)
        self.assertEqual(self._app.storage.load_env("run"), {})
        self.assert_left_alone()


class TestCorruptEnvFilesReadonlyEager(DamagedEnvFile, VisdomHTTPTestCase):
    app_kwargs = {"readonly": True, "eager_data_loading": True}

    def test_loading_at_startup_leaves_a_corrupt_file_alone(self):
        self.assert_left_alone()

    def test_saving_at_shutdown_writes_nothing(self):
        """The env was loaded empty, so a save would replace the file."""
        self.assertIn("run", self._app.state)
        self._app.shutdown_storage()
        self.assert_left_alone()
        self.assertEqual(os.listdir(self.env_path), ["run.json"])
