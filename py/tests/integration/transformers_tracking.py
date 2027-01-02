# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""A Transformers run must leave resident-only experiments untouched."""

from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from testutils.http import VisdomHTTPTestCase
from visdom import Visdom
from visdom.server.app import Application
from visdom.utils.server_utils import escape_eid

pytestmark = pytest.mark.integration


class TestInMemoryTracking(VisdomHTTPTestCase):
    def get_app(self):
        return Application(port=self.get_http_port(), env_path=None)

    def post(self, url, data):
        response = self.fetch(urlsplit(url).path, method="POST", body=data)
        self.assertEqual(response.code, 200, response.body)
        return response.body.decode()

    def test_existing_run_is_preserved_and_next_trial_can_track(self):
        pytest.importorskip("transformers")
        from visdom.loggers import VisdomCallback

        with (
            patch.object(Visdom, "_start_session_reaper"),
            patch.object(Visdom, "_handle_post", side_effect=self.post),
        ):
            viz = Visdom(use_incoming_socket=False)
            env = 'sweep/"λ"'
            original = viz.experiment(env=env, params={"lr": 1})
            assert viz.search_experiments()["total"] == 0

            callback = VisdomCallback(viz, env=env, params={"lr": 2})
            args = SimpleNamespace(to_sanitized_dict=lambda: {})
            state = SimpleNamespace(is_world_process_zero=True, global_step=1)
            with pytest.warns(UserWarning, match="Skipping tracking"):
                callback.on_train_begin(args, state, None)
            callback.on_log(args, state, None, logs={"loss": 0.5})
            with pytest.warns(UserWarning, match="failed to save env"):
                callback.on_train_end(args, state, None)

            resident = self._app.state['sweep_"λ"']
            assert resident["experiment"] == original
            assert len(resident["jsons"]) == 1

            callback.on_train_begin(args, state, None)
            assert callback.env != env
            trial = self._app.state[escape_eid(callback.env)]["experiment"]
            assert trial["params"][0]["key"] == "lr"
            assert trial["params"][0]["value"] == 2
