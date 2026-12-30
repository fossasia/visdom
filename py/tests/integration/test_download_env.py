# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""HTTP coverage for downloading and restoring a dashboard."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlencode

import pytest
from tornado.testing import AsyncHTTPTestCase

from visdom.server.app import Application
from visdom.server.handlers import web_handlers
from visdom.server.handlers.base_handlers import BaseHandler

pytestmark = pytest.mark.integration


class TestDownloadEnv(AsyncHTTPTestCase):
    def get_app(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.env_path = Path(directory.name)
        self.dashboard = {
            "jsons": {"note": {"id": "note", "type": "text", "content": "saved pane"}},
            "reload": {"note": {"i": "note", "x": 1, "y": 2, "w": 4, "h": 3}},
        }
        (self.env_path / "run_1.json").write_text(
            json.dumps(self.dashboard), encoding="utf-8"
        )
        return Application(env_path=directory.name, base_url="/vis")

    def download(self, eid):
        return self.fetch("/vis/download_env?" + urlencode({"eid": eid}))

    def test_saved_dashboard_round_trip(self):
        response = self.download("run_1")
        assert response.code == 200
        assert response.headers["Content-Type"].split(";")[0] == "application/json"
        assert response.headers["Content-Disposition"] == (
            'attachment; filename="visdom-run_1.json"'
        )
        assert json.loads(response.body) == self.dashboard

        body = (
            b"--dashboard\r\n"
            b'Content-Disposition: form-data; name="file"; '
            b'filename="visdom-run_1.json"\r\n'
            b"Content-Type: application/json\r\n\r\n"
            + response.body
            + b"\r\n--dashboard--\r\n"
        )
        upload = self.fetch(
            "/vis/upload_env",
            method="POST",
            headers={"Content-Type": "multipart/form-data; boundary=dashboard"},
            body=body,
        )
        assert upload.code == 200
        restored = json.loads(upload.body)["eid"]
        assert restored.startswith("uploaded_visdom-run_1_")
        assert json.loads(self.download(restored).body) == self.dashboard

    def test_no_fallback_or_path_aliases(self):
        for eid in ("", "absent", "../run_1", "run/1", "run\\1", " run_1 "):
            response = self.download(eid)
            assert response.code == 404
            assert "Content-Disposition" not in response.headers
            assert b"saved pane" not in response.body
        assert self.fetch("/vis/download_env").code == 404

    def test_filename_cannot_inject_disposition_parameters(self):
        self._app.state['run";test'] = self.dashboard
        response = self.download('run";test')
        assert response.code == 200
        assert response.headers["Content-Disposition"] == (
            'attachment; filename="visdom-run__test.json"'
        )

    def test_auth_checked_before_lookup(self):
        def deny(handler):
            handler.send_error(403)
            return False

        with patch.object(BaseHandler, "is_authorized", deny):
            for eid in ("run_1", "absent"):
                response = self.download(eid)
                assert response.code == 403
                assert "Content-Disposition" not in response.headers
                assert b"saved pane" not in response.body

    def test_readonly_download(self):
        self._app.server_state.readonly = True
        response = self.download("run_1")
        assert response.code == 200
        assert json.loads(response.body) == self.dashboard

    def test_shared_size_limit_boundary(self):
        serialized = json.dumps(self.dashboard, separators=(",", ":")).encode("utf-8")
        exact_limit = len(serialized)

        def upload_bytes(payload_bytes):
            body = (
                b"--dashboard\r\n"
                b'Content-Disposition: form-data; name="file"; '
                b'filename="visdom-run_1.json"\r\n'
                b"Content-Type: application/json\r\n\r\n"
                + payload_bytes
                + b"\r\n--dashboard--\r\n"
            )
            return self.fetch(
                "/vis/upload_env",
                method="POST",
                headers={"Content-Type": "multipart/form-data; boundary=dashboard"},
                body=body,
            )

        with patch.object(web_handlers, "MAX_ENV_JSON_BYTES", exact_limit):
            ok_download = self.download("run_1")
            assert ok_download.code == 200
            assert "Content-Disposition" in ok_download.headers
            ok_upload = upload_bytes(ok_download.body)
            assert ok_upload.code == 200

        with patch.object(web_handlers, "MAX_ENV_JSON_BYTES", exact_limit - 1):
            oversized_download = self.download("run_1")
            assert oversized_download.code == 413
            assert "Content-Disposition" not in oversized_download.headers
            err_body = json.loads(oversized_download.body)
            assert err_body["success"] is False
            assert "too large" in err_body["error"].lower()

            oversized_upload = upload_bytes(serialized)
            assert oversized_upload.code == 413

    def test_experiment_metadata_round_trip(self):
        experiment = {
            "env_id": "exp_run",
            "name": "ResNet50",
            "description": "baseline run",
            "status": "finished",
            "created_at": 1700000000.0,
            "finished_at": 1700000100.0,
            "params": [{"key": "lr", "value": 0.001, "dtype": "float"}],
            "metrics": [
                {"key": "loss", "value": 0.25, "step": 1, "timestamp": 1700000050.0}
            ],
            "tags": [{"key": "model", "value": "resnet"}],
            "alerts": [
                {
                    "key": "loss",
                    "condition": ">",
                    "threshold": 1.0,
                    "for_steps": 1,
                    "patience": None,
                    "goal": None,
                    "action": "toast",
                    "message": "",
                    "created_at": 1700000010.0,
                    "streak": 0,
                    "fire_count": 0,
                    "last_fired_at": None,
                    "last_fired_step": None,
                    "best": None,
                    "since_best": 0,
                }
            ],
        }
        payload = {**self.dashboard, "experiment": experiment}
        (self.env_path / "exp_run.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )
        self._app.state["exp_run"] = payload

        response = self.download("exp_run")
        assert response.code == 200
        exported = json.loads(response.body)
        assert exported["experiment"] == experiment

        body = (
            b"--dashboard\r\n"
            b'Content-Disposition: form-data; name="file"; '
            b'filename="visdom-exp_run.json"\r\n'
            b"Content-Type: application/json\r\n\r\n"
            + response.body
            + b"\r\n--dashboard--\r\n"
        )
        upload = self.fetch(
            "/vis/upload_env",
            method="POST",
            headers={"Content-Type": "multipart/form-data; boundary=dashboard"},
            body=body,
        )
        assert upload.code == 200
        restored = json.loads(upload.body)["eid"]

        re_downloaded = json.loads(self.download(restored).body)
        expected_experiment = {**experiment, "env_id": restored}
        assert re_downloaded["experiment"] == expected_experiment
