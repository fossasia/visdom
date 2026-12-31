#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Moving environments in and out of the server over HTTP.

Five routes carry an environment across the wire rather than building one pane
at a time: ``/upload_env`` takes an exported dashboard back in, ``/fork_env``
copies one, ``/save`` writes it out, ``/env_state`` reads it back, and
``/win_data`` is the raw get/set escape hatch beneath all of them. Their happy
paths are exercised elsewhere; what is pinned here is the input handling, since
every one of them accepts a body a browser did not build.

``/upload_env``'s 100 MB ceiling is deliberately not exercised: the limit is a
local inside ``post()``, so proving it would mean pushing an actual 100 MB body
through the in-process server for one assertion.
"""

import json
import os
import uuid
from unittest import mock

import pytest
import tornado.escape

from testutils.fakes import FakeSocket
from testutils.http import VisdomHTTPTestCase
from testutils.payloads import env_payload

pytestmark = pytest.mark.integration

BOUNDARY = "----VisdomTestBoundary"


def _multipart(filename, body, field="file"):
    """Encode one file part exactly as the dashboard's upload form does."""
    if isinstance(body, str):
        body = body.encode()
    head = (
        '--{0}\r\nContent-Disposition: form-data; name="{1}"; filename="{2}"\r\n'
        "Content-Type: application/json\r\n\r\n".format(BOUNDARY, field, filename)
    )
    tail = "\r\n--{0}--\r\n".format(BOUNDARY)
    return head.encode() + body + tail.encode()


class UploadTestCase(VisdomHTTPTestCase):
    """Shared upload plumbing: post a file part and decode the JSON reply."""

    def upload(self, filename, body, field="file"):
        return self.fetch(
            "/upload_env",
            method="POST",
            body=_multipart(filename, body, field=field),
            headers={
                "Content-Type": "multipart/form-data; boundary={0}".format(BOUNDARY)
            },
        )

    def upload_json(self, filename, payload, field="file"):
        body = payload if isinstance(payload, (str, bytes)) else json.dumps(payload)
        resp = self.upload(filename, body, field=field)
        return resp, json.loads(resp.body)

    def exported_env(self, content="uploaded pane"):
        return env_payload(
            jsons={"w1": {"id": "w1", "type": "text", "content": content}}
        )


class TestUploadEnvSuccess(UploadTestCase):
    def test_a_valid_export_is_accepted(self):
        resp, body = self.upload_json("run.json", self.exported_env())
        self.assertEqual(resp.code, 200)
        self.assertTrue(body["success"])
        self.assertIn(body["eid"], body["message"])

    def test_the_uploaded_panes_land_in_the_environment(self):
        _, body = self.upload_json("run.json", self.exported_env("hello"))
        self.assertEqual(self.get_win_data("w1", eid=body["eid"])["content"], "hello")

    def test_the_uploaded_env_is_listed(self):
        _, body = self.upload_json("run.json", self.exported_env())
        self.assertIn(body["eid"], self.get_envs())

    def test_the_uploaded_env_is_persisted(self):
        _, body = self.upload_json("run.json", self.exported_env())
        saved = os.path.join(self.env_path, "{0}.json".format(body["eid"]))
        self.assertTrue(os.path.isfile(saved))

    def test_the_reload_settings_come_across_too(self):
        payload = env_payload(jsons={}, reload={"width": 300})
        _, body = self.upload_json("run.json", payload)
        self.assertEqual(self._app.state[body["eid"]]["reload"], {"width": 300})


class TestUploadEnvNaming(UploadTestCase):
    """The new id is derived from the filename, but is never allowed to collide."""

    def _uid(self, eid, prefix):
        self.assertTrue(eid.startswith(prefix))
        return eid[len(prefix) :]

    def test_the_filename_becomes_part_of_the_id(self):
        _, body = self.upload_json("resnet.json", self.exported_env())
        uid = self._uid(body["eid"], "uploaded_resnet_")
        self.assertEqual(len(uid), 8)
        uuid.UUID(hex=uid + "0" * 24)

    def test_a_non_json_filename_contributes_no_name(self):
        _, body = self.upload_json("resnet.txt", self.exported_env())
        self.assertEqual(len(self._uid(body["eid"], "uploaded_")), 8)

    def test_a_colon_in_the_filename_becomes_an_underscore(self):
        _, body = self.upload_json("a:b.json", self.exported_env())
        self.assertTrue(body["eid"].startswith("uploaded_a_b_"))
        self.assertNotIn(":", body["eid"])

    def test_an_export_named_main_does_not_become_main(self):
        """``main`` is the server's own env; an upload must never land on it."""
        _, body = self.upload_json("main.json", self.exported_env())
        self.assertEqual(len(self._uid(body["eid"], "uploaded_")), 8)
        self.assertNotIn("main", self.get_win_data(eid="main"))

    def test_a_path_in_the_filename_is_reduced_to_its_basename(self):
        _, body = self.upload_json("/etc/passwd/run.json", self.exported_env())
        self.assertTrue(body["eid"].startswith("uploaded_run_"))

    def test_separators_in_the_name_are_escaped(self):
        _, body = self.upload_json("a\\b.json", self.exported_env())
        self.assertTrue(body["eid"].startswith("uploaded_a_b_"))
        self.assertNotIn("\\", body["eid"])

    def test_a_windows_path_keeps_every_segment(self):
        _, body = self.upload_json("C:\\foo\\bar.json", self.exported_env())
        self.assertTrue(body["eid"].startswith("uploaded_C__foo_bar_"))
        self.assertNotIn(":", body["eid"])
        self.assertNotIn("\\", body["eid"])

    def test_two_uploads_of_one_file_do_not_overwrite_each_other(self):
        _, first = self.upload_json("run.json", self.exported_env("first"))
        _, second = self.upload_json("run.json", self.exported_env("second"))
        self.assertNotEqual(first["eid"], second["eid"])
        self.assertEqual(self.get_win_data("w1", eid=first["eid"])["content"], "first")


class TestUploadEnvRejections(UploadTestCase):
    def test_a_request_with_no_file_part_is_rejected(self):
        resp = self.post_json("/upload_env", {})
        self.assertEqual(resp.code, 400)
        self.assertIn("No file", json.loads(resp.body)["error"])

    def test_a_file_under_another_field_name_is_not_read(self):
        resp, body = self.upload_json(
            "run.json", self.exported_env(), field="dashboard"
        )
        self.assertEqual(resp.code, 400)
        self.assertFalse(body["success"])

    def test_a_file_that_is_not_json_is_rejected(self):
        resp, body = self.upload_json("run.json", "{not json")
        self.assertEqual(resp.code, 400)
        self.assertIn("Invalid JSON", body["error"])

    def test_json_that_is_not_an_object_is_rejected(self):
        resp, body = self.upload_json("run.json", "[1, 2, 3]")
        self.assertEqual(resp.code, 400)
        self.assertIn("Visdom JSON", body["error"])

    def test_an_object_without_jsons_is_rejected(self):
        resp, body = self.upload_json("run.json", {"reload": {}})
        self.assertEqual(resp.code, 400)
        self.assertIn("Visdom JSON", body["error"])

    def test_an_object_without_reload_is_rejected(self):
        resp, body = self.upload_json("run.json", {"jsons": {}})
        self.assertEqual(resp.code, 400)
        self.assertIn("Visdom JSON", body["error"])

    def test_a_rejected_upload_creates_no_environment(self):
        before = set(self.get_envs())
        self.upload_json("run.json", "{not json")
        self.assertEqual(set(self.get_envs()), before)

    def test_an_env_of_the_wrong_shape_is_rejected(self):
        for payload in (
            {"jsons": [], "reload": {}},
            {"jsons": None, "reload": {}},
            {"jsons": {"w1": "not a pane"}, "reload": {}},
            {"jsons": {}, "reload": "wide"},
            {"jsons": {}, "reload": None},
        ):
            with self.subTest(payload=payload):
                before = set(self.get_envs())
                resp, body = self.upload_json("run.json", payload)
                self.assertEqual(resp.code, 400)
                self.assertIn("Visdom JSON", body["error"])
                self.assertEqual(set(self.get_envs()), before)

    def test_malformed_experiment_metadata_is_rejected_without_creating_env(self):
        bad_experiments = (
            None,
            "not an object",
            [],
            {},
            {"env_id": 123},
            {"env_id": "run", "status": "bogus"},
            {"env_id": "run", "name": 42},
            {"env_id": "run", "created_at": "yesterday"},
            {"env_id": "run", "created_at": 10**400},
            {"env_id": "run", "params": "not-a-list"},
            {"env_id": "run", "params": [{"value": 1}]},
            {
                "env_id": "run",
                "params": [{"key": "lr", "value": 0.1}, {"key": "lr", "value": 0.2}],
            },
            {"env_id": "run", "metrics": ["not-a-dict"]},
            {"env_id": "run", "metrics": [{"key": "loss"}]},
            {"env_id": "run", "metrics": [{"key": "loss", "value": "bad"}]},
            {"env_id": "run", "metrics": [{"key": "loss", "value": 1.0, "step": True}]},
            {"env_id": "run", "tags": [{"key": "k", "value": ["nested"]}]},
            {"env_id": "run", "tags": [{"key": "k", "value": 123}]},
            {
                "env_id": "run",
                "tags": [{"key": "k", "value": "a"}, {"key": "k", "value": "b"}],
            },
            {
                "env_id": "run",
                "tags": [{"key": f"k{i}", "value": "v"} for i in range(21)],
            },
            {"env_id": "run", "alerts": [{"key": "loss", "condition": "invalid"}]},
            {
                "env_id": "run",
                "alerts": [
                    {"key": "loss", "condition": ">", "threshold": 1.0},
                    {"key": "loss", "condition": ">", "threshold": 2.0},
                ],
            },
        )
        for bad in bad_experiments:
            with self.subTest(experiment=bad):
                before = set(self.get_envs())
                payload = {**self.exported_env(), "experiment": bad}
                resp, body = self.upload_json("run.json", payload)
                self.assertEqual(resp.code, 400)
                self.assertFalse(body["success"])
                self.assertIn("experiment", body["error"].lower())
                self.assertEqual(set(self.get_envs()), before)


class TestUploadEnvExperimentMetadata(UploadTestCase):
    """Experiment metadata survives upload, is retargeted, and broadcasts tags."""

    def _experiment_blob(self, env_id="original_run"):
        return {
            "env_id": env_id,
            "name": "ResNet50",
            "description": "exported run",
            "status": "finished",
            "created_at": 1700000000.0,
            "finished_at": 1700000100.0,
            "params": [{"key": "lr", "value": 0.001, "dtype": "float"}],
            "metrics": [
                {"key": "loss", "value": 0.25, "step": 1, "timestamp": 1700000050.0}
            ],
            "tags": [{"key": "model", "value": "resnet"}],
            "alerts": [],
        }

    def test_uploaded_experiment_is_preserved_retargeted_and_searchable(self):
        payload = {**self.exported_env(), "experiment": self._experiment_blob("src")}
        resp, body = self.upload_json("src.json", payload)
        self.assertEqual(resp.code, 200)
        new_eid = body["eid"]

        stored = self._app.state[new_eid]["experiment"]
        self.assertEqual(stored["env_id"], new_eid)
        self.assertEqual(stored["name"], "ResNet50")
        self.assertEqual(
            stored["params"], [{"key": "lr", "value": 0.001, "dtype": "float"}]
        )

        search_resp = self.post_json(
            "/experiments/search", {"query": 'tag.model = "resnet"'}
        )
        self.assertEqual(search_resp.code, 200)
        found_ids = [
            item["env_id"] for item in json.loads(search_resp.body)["experiments"]
        ]
        self.assertIn(new_eid, found_ids)
        self.assertNotIn("src", found_ids)

    def test_uploaded_tags_are_broadcast_to_connected_subscribers(self):
        socket = FakeSocket(sid="sub_tags", eid="main")
        self._app.subs["sub_tags"] = socket

        payload = {**self.exported_env(), "experiment": self._experiment_blob("src")}
        resp, body = self.upload_json("src.json", payload)
        self.assertEqual(resp.code, 200)
        new_eid = body["eid"]

        tag_messages = [
            msg for msg in socket.sent if msg.get("command") == "tags_update"
        ]
        self.assertTrue(tag_messages)
        self.assertEqual(
            tag_messages[-1]["data"], {"eid": new_eid, "tags": {"model": "resnet"}}
        )


class TestForkEnvTransfer(VisdomHTTPTestCase):
    def test_the_new_id_is_returned(self):
        self.create_text_window(eid="src")
        resp = self.post_json("/fork_env", {"prev_eid": "src", "eid": "dst"})
        self.assertEqual(resp.body.decode(), "dst")

    def test_the_fork_is_written_to_disk_immediately(self):
        """Unlike a normal window write, forking persists without a ``/save``."""
        self.create_text_window(eid="src")
        self.post_json("/fork_env", {"prev_eid": "src", "eid": "dst"})
        self.assertTrue(os.path.isfile(os.path.join(self.env_path, "dst.json")))

    def test_the_target_id_is_escaped(self):
        self.create_text_window(eid="src")
        resp = self.post_json("/fork_env", {"prev_eid": "src", "eid": "a/b"})
        self.assertEqual(resp.body.decode(), "a_b")
        self.assertIn("a_b", self.get_envs())

    def test_the_source_id_is_escaped_before_it_is_looked_up(self):
        self.create_text_window(eid="a_b")
        resp = self.post_json("/fork_env", {"prev_eid": "a/b", "eid": "dst"})
        self.assertEqual(resp.code, 200)

    def test_forking_onto_an_existing_env_replaces_it(self):
        self.create_text_window(eid="src", content="source")
        self.create_text_window(eid="dst", content="target")
        self.post_json("/fork_env", {"prev_eid": "src", "eid": "dst"})
        panes = self.get_win_data(eid="dst")
        self.assertEqual([p["content"] for p in panes.values()], ["source"])


class TestSaveEnvTransfer(VisdomHTTPTestCase):
    def test_the_written_ids_are_reported_back(self):
        self.create_text_window(eid="keep")
        self.assertEqual(json.loads(self.save(["keep"]).body), ["keep"])

    def test_ids_are_escaped_before_they_become_filenames(self):
        self.create_text_window(eid="a_b")
        self.save(["a/b"])
        self.assertTrue(os.path.isfile(os.path.join(self.env_path, "a_b.json")))

    def test_an_unknown_env_is_skipped_rather_than_created(self):
        self.assertEqual(json.loads(self.save(["ghost"]).body), [])
        self.assertFalse(os.path.isfile(os.path.join(self.env_path, "ghost.json")))

    def test_a_body_without_data_is_a_bad_request(self):
        """A payload missing the required 'data' field returns HTTP 400 Bad Request."""
        resp = self.post_json("/save", {})
        self.assertEqual(resp.code, 400)
        self.assertIn("missing required field: 'data'", resp.reason)


class TestEnvStateTransfer(VisdomHTTPTestCase):
    def test_an_unknown_env_is_a_not_found(self):
        resp = self.post_json("/env_state", {"eid": "ghost"})
        self.assertEqual(resp.code, 404)
        self.assertIn("ghost", json.loads(resp.body)["error"])

    def test_a_known_env_returns_its_panes(self):
        win = self.create_text_window(eid="one", content="hi")
        panes = json.loads(self.post_json("/env_state", {"eid": "one"}).body)
        self.assertEqual(panes[win]["content"], "hi")

    def test_the_id_is_escaped_before_it_is_looked_up(self):
        self.create_text_window(eid="a_b")
        self.assertEqual(self.post_json("/env_state", {"eid": "a/b"}).code, 200)

    def test_a_non_string_id_is_coerced_before_lookup(self):
        self.assertEqual(self.post_json("/env_state", {"eid": 7}).code, 404)

    def test_no_id_lists_every_environment(self):
        self.create_text_window(eid="one")
        self.assertEqual(sorted(self.get_envs()), ["main", "one"])


class TestEnvPostValidation(VisdomHTTPTestCase):
    """``POST /env/<id>`` loads an environment for a ``sid`` and creates one from
    an ``eid``. A body it cannot use is the client's error: a 400, not a 500."""

    def post_raw(self, body):
        return self.fetch("/env/main", method="POST", body=body)

    def subscribe(self, sid="sub_0"):
        socket = FakeSocket(sid=sid, eid="main")
        self._app.subs[sid] = socket
        return socket

    def test_malformed_json_is_a_bad_request(self):
        for body in ["not json", "{", '{"eid": }']:
            with self.subTest(body=body):
                resp = self.post_raw(body)
                self.assertEqual(resp.code, 400)
                self.assertIn("valid JSON", resp.reason)

    def test_a_body_that_is_not_an_object_is_a_bad_request(self):
        for body in [[1, 2], "my_eid", 5, None]:
            with self.subTest(body=body):
                resp = self.post_json("/env/main", body)
                self.assertEqual(resp.code, 400)
                self.assertIn("must be an object", resp.reason)

    def test_an_eid_that_is_not_a_non_empty_string_is_a_bad_request(self):
        for eid in [5, None, ["x"], {"a": 1}, True, "", "   "]:
            with self.subTest(eid=eid):
                resp = self.post_json("/env/main", {"eid": eid})
                self.assertEqual(resp.code, 400)
                self.assertIn("eid must be a non-empty string", resp.reason)
        self.assertEqual(sorted(self._app.state), ["main"])

    def test_a_sid_that_is_not_a_string_is_a_bad_request(self):
        for sid in [5, None, ["sub_0"], {"a": 1}]:
            with self.subTest(sid=sid):
                resp = self.post_json("/env/main", {"sid": sid})
                self.assertEqual(resp.code, 400)
                self.assertIn("sid must be a string", resp.reason)

    def test_a_null_sid_is_rejected_before_an_eid_is_created(self):
        resp = self.post_json("/env/main", {"sid": None, "eid": "fresh"})
        self.assertEqual(resp.code, 400)
        self.assertNotIn("fresh", self._app.state)

    def test_a_bad_eid_is_rejected_before_a_valid_sid_is_served(self):
        socket = self.subscribe()
        resp = self.post_json("/env/main", {"sid": "sub_0", "eid": 5})
        self.assertEqual(resp.code, 400)
        self.assertNotIn("layout", socket.commands())

    def test_a_decoder_recursion_error_is_a_bad_request_with_no_side_effects(self):
        # How deep JSON must nest before the decoder gives up depends on the
        # Python version, so raise the RecursionError directly instead.
        socket = self.subscribe()
        with mock.patch.object(
            tornado.escape, "json_decode", side_effect=RecursionError
        ) as decode:
            resp = self.post_raw('{"sid": "sub_0", "eid": "fresh"}')
        self.assertTrue(decode.called)
        self.assertEqual(resp.code, 400)
        self.assertIn("valid JSON", resp.reason)
        self.assertEqual(sorted(self._app.state), ["main"])
        self.assertNotIn("layout", socket.commands())
        self.assertEqual(socket.messages, [])

    def test_an_empty_body_changes_nothing(self):
        self.assertEqual(self.post_raw("").code, 200)
        self.assertEqual(sorted(self._app.state), ["main"])

    def test_a_valid_eid_creates_and_announces_the_environment(self):
        socket = self.subscribe()
        resp = self.post_json("/env/main", {"eid": "fresh"})
        self.assertEqual(resp.code, 200)
        self.assertIn("fresh", self._app.state)
        self.assertIn("env_update", socket.commands())

    def test_a_valid_sid_still_loads_the_environment(self):
        socket = self.subscribe()
        resp = self.post_json("/env/main", {"sid": "sub_0"})
        self.assertEqual(resp.code, 200)
        self.assertIn("layout", socket.commands())


class TestWinDataTransfer(VisdomHTTPTestCase):
    """``/win_data`` reads panes with a body, and writes them with ``data``."""

    def _set(self, payload, eid="main", win=None):
        body = {"eid": eid, "win": win, "data": json.dumps(payload)}
        return self.post_json("/win_data", body)

    def test_a_whole_environment_can_be_written_at_once(self):
        self._set({"w1": {"id": "w1", "type": "text", "content": "set"}})
        self.assertEqual(self.get_win_data("w1")["content"], "set")

    def test_a_single_pane_can_be_written(self):
        self.create_text_window(win="w1", content="first")
        self._set({"id": "w2", "type": "text", "content": "second"}, win="w2")
        self.assertEqual(self.get_win_data("w1")["content"], "first")
        self.assertEqual(self.get_win_data("w2")["content"], "second")

    def test_writing_creates_the_environment_if_it_is_new(self):
        self._set({"w1": {"id": "w1", "type": "text", "content": "x"}}, eid="fresh")
        self.assertIn("fresh", self.get_envs())

    def test_a_write_replaces_the_panes_it_does_not_mention(self):
        self.create_text_window(win="old")
        self._set({"w1": {"id": "w1", "type": "text", "content": "x"}})
        self.assertEqual(list(self.get_win_data().keys()), ["w1"])

    def test_reading_an_unknown_pane_is_a_bad_request(self):
        resp = self.post_json("/win_data", {"eid": "main", "win": "ghost"})
        self.assertEqual(resp.code, 400)

    def test_reading_a_whole_environment_returns_every_pane(self):
        first = self.create_text_window()
        second = self.create_text_window()
        self.assertEqual(sorted(self.get_win_data()), sorted([first, second]))
