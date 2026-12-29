#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Exercise keyed socket shutdown against a real, silent WebSocket peer."""

import socket
import threading
from unittest.mock import Mock

import pytest
import websocket

from visdom import Visdom

pytestmark = pytest.mark.integration


def test_idle_keyed_socket_stops_while_peer_stays_open(monkeypatch):
    client = Visdom.__new__(Visdom)
    client.use_socket = True
    reading = threading.Event()
    on_error, on_close = Mock(), Mock()

    local, peer = socket.socketpair()
    with local, peer:
        ws = websocket.WebSocket()
        ws.sock = local
        ws.connected = True
        monkeypatch.setattr(ws, "getstatus", lambda: 101)
        monkeypatch.setattr(websocket, "create_connection", Mock(return_value=ws))
        recv = ws.recv

        def read():
            reading.set()
            return recv()

        monkeypatch.setattr(ws, "recv", read)
        worker = threading.Thread(
            target=client._run_keyed_websocket,
            args=("ws://localhost", {}, {}, Mock(), on_error, on_close),
            daemon=True,
        )
        worker.start()
        try:
            assert reading.wait(5)
            client.use_socket = False
            worker.join(2)
            assert not worker.is_alive()
            on_error.assert_not_called()
            on_close.assert_called_once_with(ws)
        finally:
            client.use_socket = False
            peer.close()
            worker.join(3)
