#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Environment page redirects through the real Tornado routes."""

import pytest

from testutils.http import VisdomHTTPTestCase

pytestmark = pytest.mark.integration


class TestEnvironmentRedirect(VisdomHTTPTestCase):
    app_kwargs = {"base_url": "/visdom"}

    def setUp(self):
        super().setUp()
        self._app.state["exp_run 1+é"] = self._app.state["main"]

    def test_original_name_redirects_to_normalized_id_and_preserves_query(self):
        response = self.fetch(
            "/visdom/env/exp%2Frun%201%2B%C3%A9?view=one%20two",
            follow_redirects=False,
        )
        self.assertEqual(response.code, 302)
        self.assertEqual(
            response.headers["Location"],
            "/visdom/env/exp_run%201%2B%C3%A9?view=one%20two",
        )
        self.assertEqual(self.fetch(response.headers["Location"]).code, 200)

    def test_canonical_encoded_name_renders_without_redirect(self):
        response = self.fetch(
            "/visdom/env/exp_run%201%2B%C3%A9", follow_redirects=False
        )
        self.assertEqual(response.code, 200)

    def test_missing_environment_returns_404(self):
        self.assertEqual(self.fetch("/visdom/env/missing").code, 404)

    def test_dot_ids_do_not_redirect_to_a_different_page(self):
        for eid, path in ((".", "%2E"), ("..", "%2E%2E")):
            with self.subTest(eid=eid):
                self._app.state[eid] = self._app.state["main"]
                response = self.fetch(f"/visdom/env/{path}", follow_redirects=False)
                self.assertEqual(response.code, 200)
                self.assertNotIn("Location", response.headers)

    def test_padded_dot_id_preserves_the_existing_not_found_behavior(self):
        self._app.state[".."] = self._app.state["main"]
        self.assertEqual(self.fetch("/visdom/env/..%20").code, 404)


class TestTrailingSlashPrefix(VisdomHTTPTestCase):
    app_kwargs = {"base_url": "/visdom/"}

    def test_redirect_uses_the_registered_prefix(self):
        self._app.state["exp_run"] = self._app.state["main"]
        response = self.fetch("/visdom//env/exp%2Frun", follow_redirects=False)
        self.assertEqual(response.code, 302)
        self.assertEqual(response.headers["Location"], "/visdom//env/exp_run")
        self.assertEqual(self.fetch(response.headers["Location"]).code, 200)


class TestDoubleSlashPrefix(VisdomHTTPTestCase):
    app_kwargs = {"base_url": "//other.example"}

    def test_redirect_is_local_and_preserves_the_registered_path(self):
        self._app.state["exp_run"] = self._app.state["main"]
        response = self.fetch("//other.example/env/exp%2Frun", follow_redirects=False)
        self.assertEqual(response.code, 302)
        self.assertEqual(response.headers["Location"], "/.//other.example/env/exp_run")
        self.assertEqual(self.fetch("//other.example/env/exp_run").code, 200)
