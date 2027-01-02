#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Every kind of response tells the browser not to guess its type."""

from unittest import mock

import pytest
import tornado.testing
from tornado.websocket import websocket_connect

from testutils import VisdomHTTPTestCase

pytestmark = pytest.mark.integration


class TestNosniffHeader(VisdomHTTPTestCase):
    def assert_nosniff(self, resp, code):
        self.assertEqual(resp.code, code)
        self.assertEqual(resp.headers.get_list("X-Content-Type-Options"), ["nosniff"])

    def test_pages(self):
        self.assert_nosniff(self.fetch("/"), 200)
        self.assert_nosniff(self.fetch("/env/main"), 200)

    def test_json_and_text_answers(self):
        self.assert_nosniff(self.post_json("/env_state", {}), 200)
        win = self.create_text_window()
        content = [{"type": "text", "content": "new"}]
        self.assert_nosniff(self.update(win, content), 200)

    def test_errors(self):
        self.assert_nosniff(self.fetch("/error/404"), 404)
        self.assert_nosniff(self.fetch("/error/500"), 500)
        self.assert_nosniff(self.fetch("/static/missing.js"), 404)

    def test_static_files(self):
        self.assert_nosniff(self.fetch("/static/css/style.css"), 200)

    def test_plain_request_to_a_socket(self):
        self.assert_nosniff(self.fetch("/socket"), 400)

    @tornado.testing.gen_test
    async def test_socket_handshake(self):
        url = "ws://127.0.0.1:%d/socket" % self.get_http_port()
        connection = await websocket_connect(url)
        try:
            self.assertEqual(connection.headers["X-Content-Type-Options"], "nosniff")
        finally:
            connection.close()

    def test_scripts_and_styles_keep_their_type_on_any_system(self):
        with mock.patch("mimetypes.guess_type", return_value=("text/plain", None)):
            script = self.fetch("/static/js/main.js")
            style = self.fetch("/static/css/style.css")
        self.assertEqual(script.headers["Content-Type"], "text/javascript")
        self.assertEqual(style.headers["Content-Type"], "text/css")

    def test_notebooks_can_still_embed_the_page(self):
        headers = self.fetch("/env/main").headers
        self.assertNotIn("X-Frame-Options", headers)
        self.assertNotIn("Content-Security-Policy", headers)
