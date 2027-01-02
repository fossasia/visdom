#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Unit tests for ``Visdom.upload_env``."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import pytest
import requests

import visdom

pytestmark = pytest.mark.unit


def _make_client(raise_exceptions=True, offline=False):
    with (
        patch.object(visdom.Visdom, "_handle_post", return_value=True),
        patch.object(visdom.Visdom, "_start_session_reaper"),
    ):
        client = visdom.Visdom(
            use_incoming_socket=False,
            raise_exceptions=raise_exceptions,
            offline=offline,
        )
    return client


def _mock_response(status_code=200, payload=None, text=None):
    resp = Mock()
    resp.status_code = status_code
    if payload is not None:
        resp.json.return_value = payload
        resp.text = json.dumps(payload)
    else:
        resp.json.side_effect = ValueError("No JSON")
        resp.text = text or ""
    return resp


class TestUploadEnv(unittest.TestCase):
    def setUp(self):
        self.payload = {
            "jsons": {"w1": {"id": "w1", "type": "text", "content": "hi"}},
            "reload": {"w1": {"i": "w1", "x": 0, "y": 0, "w": 4, "h": 4}},
        }

    def test_upload_env_from_file_path_and_pathlike(self):
        client = _make_client()
        reply = {
            "success": True,
            "eid": "uploaded_backup_1234abcd",
            "message": "ok",
        }
        client._post_multipart_file = Mock(return_value=_mock_response(200, reply))

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "backup.json"
            path.write_text(json.dumps(self.payload), encoding="utf-8")

            res_str = client.upload_env(str(path))
            res_path = client.upload_env(path)

        self.assertEqual(res_str, reply)
        self.assertEqual(res_path, reply)
        self.assertIn("uploaded_backup_1234abcd", client.env_list)
        args = client._post_multipart_file.call_args[0]
        self.assertTrue(args[0].endswith("/upload_env"))
        self.assertEqual(args[1], "backup.json")
        self.assertEqual(json.loads(args[2].decode("utf-8")), self.payload)

    def test_upload_env_from_dict_payload(self):
        client = _make_client()
        reply = {"success": True, "eid": "uploaded_custom_abcd1234", "message": "ok"}
        client._post_multipart_file = Mock(return_value=_mock_response(200, reply))

        res = client.upload_env(self.payload, filename="custom.json")

        self.assertEqual(res, reply)
        args = client._post_multipart_file.call_args[0]
        self.assertEqual(args[1], "custom.json")
        self.assertEqual(json.loads(args[2].decode("utf-8")), self.payload)

    def test_invalid_inputs_respect_raise_exceptions(self):
        strict = _make_client(raise_exceptions=True)
        lenient = _make_client(raise_exceptions=False)

        with self.assertRaises(TypeError):
            strict.upload_env(123)
        self.assertIsNone(lenient.upload_env(123))

        with self.assertRaises(ValueError):
            strict.upload_env({"jsons": {}})
        self.assertIsNone(lenient.upload_env({"jsons": {}}))

        with self.assertRaises(FileNotFoundError):
            strict.upload_env("/nonexistent/path/env.json")
        self.assertIsNone(lenient.upload_env("/nonexistent/path/env.json"))

        with tempfile.TemporaryDirectory() as tmpdir:
            bad_json = Path(tmpdir) / "bad.json"
            bad_json.write_text("{not json", encoding="utf-8")
            with self.assertRaises(ValueError):
                strict.upload_env(bad_json)
            self.assertIsNone(lenient.upload_env(bad_json))

    def test_oversized_payload_respects_raise_exceptions(self):
        strict = _make_client(raise_exceptions=True)
        lenient = _make_client(raise_exceptions=False)

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "huge.json"
            path.write_text(json.dumps(self.payload), encoding="utf-8")
            with patch("os.path.getsize", return_value=100 * 1024 * 1024 + 1):
                with self.assertRaises(ValueError) as ctx:
                    strict.upload_env(path)
                self.assertIn("too large", str(ctx.exception))
                self.assertIsNone(lenient.upload_env(path))

    def test_server_error_and_connection_error_respect_raise_exceptions(self):
        strict = _make_client(raise_exceptions=True)
        lenient = _make_client(raise_exceptions=False)

        err_reply = {"success": False, "error": "File is too large. Max 100MB"}
        strict._post_multipart_file = Mock(return_value=_mock_response(413, err_reply))
        lenient._post_multipart_file = Mock(return_value=_mock_response(413, err_reply))

        with self.assertRaises(RuntimeError) as ctx:
            strict.upload_env(self.payload)
        self.assertIn("too large", str(ctx.exception))
        self.assertEqual(lenient.upload_env(self.payload), err_reply)

        strict._post_multipart_file = Mock(
            side_effect=requests.ConnectionError("refused")
        )
        lenient._post_multipart_file = Mock(
            side_effect=requests.ConnectionError("refused")
        )
        with self.assertRaises(ConnectionError):
            strict.upload_env(self.payload)
        self.assertIsNone(lenient.upload_env(self.payload))

    def test_offline_client_respects_raise_exceptions(self):
        strict = _make_client(raise_exceptions=True)
        lenient = _make_client(raise_exceptions=False)
        strict.offline = True
        lenient.offline = True
        with self.assertRaises(RuntimeError):
            strict.upload_env(self.payload)
        self.assertIsNone(lenient.upload_env(self.payload))
