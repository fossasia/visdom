#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import tornado.web

from visdom.server.handlers.web_handlers import EnvHandler, escape_eid


pytestmark = pytest.mark.unit


class TestEnvHandlerGet(unittest.TestCase):
    def _make_handler(self, state):
        handler = EnvHandler.__new__(EnvHandler)
        handler.render = Mock()
        handler.get_current_user = Mock(return_value="user")
        handler.server_state = SimpleNamespace(
            login_enabled=False, state=state, wrap_socket=False
        )
        return handler

    def test_get_normalizes_eid_with_escape_eid(self):
        raw_eid = "my/env"
        escaped = escape_eid(raw_eid)
        handler = self._make_handler({escaped: {}})
        EnvHandler.get(handler, raw_eid)
        handler.render.assert_called_once_with("index.html", wrap_socket=False)

    def test_get_missing_eid_raises_404(self):
        handler = self._make_handler({})
        with self.assertRaises(tornado.web.HTTPError) as ctx:
            EnvHandler.get(handler, "missing env")
        self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
