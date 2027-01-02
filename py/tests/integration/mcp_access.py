# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors

import asyncio

import pytest
from tornado.testing import gen_test

from integration import auth
from integration.workspace_routing import Gateway, with_gateway
from testutils.http import VisdomHTTPTestCase
from visdom.mcp.reader import Reader, ReaderError

pytestmark = pytest.mark.integration


class TestStandaloneReader(auth.LoginTestCase):
    @gen_test
    async def test_reader_cannot_access_a_password_protected_server(self):
        reader = Reader(self.get_url("/"))
        try:
            with pytest.raises(ReaderError, match="401.*password login"):
                await asyncio.to_thread(reader.read, "env_state", {})
        finally:
            reader.close()


class TestWorkspaceReader(VisdomHTTPTestCase):
    def get_app(self):
        return with_gateway(super().get_app(), Gateway())

    @gen_test
    async def test_reader_uses_a_workspace_key(self):
        reader = Reader(self.get_url("/"), api_key="key-v", workspace="alpha")
        try:
            reply = await asyncio.to_thread(reader.read, "env_state", {})
            assert reply["environments"] == []
        finally:
            reader.close()
