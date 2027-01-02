#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""The polling transport, and its parity with the WebSocket one.

``AGENTS.md`` requires every socket feature to work over both transports.
Polling replaces the socket with two routes: ``/socket_wrap`` for subscribers
and ``/vis_socket_wrap`` for sources. A client asks for a sid, then POSTs
``message_type: "send"`` to push a command and ``message_type: "query"`` to
drain whatever the server has queued for it. A ``message_type: "heartbeat"``
renews its lease without draining that queue. Server-side each sid owns a
``SocketWrapper`` whose ``write_message`` appends to a deque instead of writing
to a connection, so the same ``on_message`` dispatch runs either way.

The HTTP round trip is what is under test here, so these are
``VisdomHTTPTestCase`` subclasses. The reaper and the queue are reachable
without a request and stay plain functions.
"""

import json
import time
import unittest
from unittest import mock

import pytest

from visdom.server.defaults import MAX_SOCKET_WAIT
from visdom.server.handlers.socket_handlers import SocketWrapper, VisSocketWrapper
from visdom.utils.server_utils import broadcast_tags, notify

from testutils import open_sub, socket_double
from testutils.http import VisdomHTTPTestCase

pytestmark = pytest.mark.integration


class PollingTestCase(VisdomHTTPTestCase):
    """Server configured the way ``visdom -use_frontend_client_polling`` runs.

    ``sub_sid`` / ``source_sid`` mint an id the way the two client kinds do:
    the browser GETs ``/socket_wrap``, the python client POSTs to
    ``/vis_socket_wrap`` without one.
    """

    app_kwargs = {"use_frontend_client_polling": True}

    def sub_sid(self):
        return json.loads(self.fetch("/socket_wrap").body)["sid"]

    def source_sid(self):
        return json.loads(self.poll("/vis_socket_wrap", None, "query").body)["sid"]

    def poll(self, route, sid, message_type, message=None):
        body = {"sid": sid, "message_type": message_type}
        if message is not None:
            body["message"] = message
        return self.post_json(route, body)

    def query(self, sid, route="/socket_wrap"):
        """Drain the queued messages for ``sid``, decoded."""
        resp = json.loads(self.poll(route, sid, "query").body)
        self.assertTrue(resp["success"], resp)
        return [json.loads(m) for m in resp["messages"]]

    def send(self, sid, command, route="/socket_wrap"):
        return self.poll(route, sid, "send", json.dumps(command))


# -- Minting a connection ----------------------------------------------------


class TestSubscriberHandshake(PollingTestCase):
    def test_retry_replays_only_the_unacknowledged_batch(self):
        sid = self.sub_sid()
        connection = self._app.subs[sid]
        self.query(sid)

        def read(batch):
            body = {"sid": sid, "message_type": "query", "batch": batch}
            return json.loads(self.post_json("/socket_wrap", body).body)

        connection.write_message("first")
        self.assertEqual(read(1)["messages"], ["first"])
        connection.write_message("second")
        self.assertEqual(read(1)["messages"], ["first"])
        self.assertFalse(read(3)["success"])
        self.assertEqual(read(2)["messages"], ["second"])
        connection.write_message("third")
        self.assertFalse(read(1)["success"])
        self.assertEqual(read(2)["messages"], ["second"])
        self.assertEqual(read(3)["messages"], ["third"])
        self.assertEqual(read(4)["messages"], [])

    def test_get_mints_a_sid(self):
        resp = json.loads(self.fetch("/socket_wrap").body)

        self.assertTrue(resp["success"])
        self.assertTrue(resp["sid"])

    def test_each_client_gets_its_own_sid(self):
        self.assertNotEqual(self.sub_sid(), self.sub_sid())

    def test_the_sid_is_registered_as_a_subscriber(self):
        sid = self.sub_sid()

        self.assertIn(sid, self._app.subs)
        self.assertEqual(self._app.sources, {})

    def test_the_first_query_returns_the_register_handshake(self):
        """register, layouts, envs — then a fourth, redundant layout push.

        ``SocketHandlerOrWrapper.initialize`` broadcasts layouts to every
        subscriber, and on this path the socket has already registered itself
        by then, because ``AnySocketWrapper.initialize`` opens it first. So it
        receives its own broadcast. A WebSocket subscriber opens *after*
        ``initialize`` and sees three messages. Idempotent either way, but it
        is the one place the transports differ, so it is pinned here rather
        than left to surprise the next reader.
        """
        sid = self.sub_sid()

        messages = self.query(sid)

        self.assertEqual(
            [m["command"] for m in messages],
            ["register", "layout_update", "env_update", "layout_update"],
        )
        self.assertEqual(messages[0]["data"], sid)

    def test_a_new_client_re_pushes_layouts_to_the_existing_ones(self):
        """Same cause as above, seen from the other side of the registry."""
        first = self.sub_sid()
        self.query(first)

        self.sub_sid()

        self.assertEqual([m["command"] for m in self.query(first)], ["layout_update"])

    def test_the_handshake_is_delivered_only_once(self):
        sid = self.sub_sid()
        self.query(sid)

        self.assertEqual(self.query(sid), [])


class TestSourceHandshake(PollingTestCase):
    def test_a_post_without_a_sid_mints_one(self):
        resp = json.loads(self.poll("/vis_socket_wrap", None, "query").body)

        self.assertTrue(resp["success"])
        self.assertTrue(resp["sid"])

    def test_the_sid_is_registered_as_a_source(self):
        sid = self.source_sid()

        self.assertIn(sid, self._app.sources)
        self.assertEqual(self._app.subs, {})

    def test_the_source_handshake_is_an_alive_ping(self):
        sid = self.source_sid()

        self.assertEqual(
            self.query(sid, route="/vis_socket_wrap"),
            [{"command": "alive", "data": "vis_alive"}],
        )

    def test_minting_twice_yields_two_sources(self):
        self.source_sid()
        self.source_sid()

        self.assertEqual(len(self._app.sources), 2)


# -- Lease renewal without draining a batch ----------------------------------


class TestPollingHeartbeat(PollingTestCase):
    def _check_lease(self, route, sid, registry):
        connection = registry[sid]
        self.query(sid, route)
        connection.write_message(json.dumps({"content": "still queued"}))
        queued = list(connection.messages)
        start = time.time()
        connection.last_read_time = start
        # The message batch stays queued for longer than the idle limit.
        for elapsed in range(5, 31, 5):
            with mock.patch(
                "visdom.server.handlers.socket_handlers.time.time",
                return_value=start + elapsed,
            ):
                response = self.poll(route, sid, "heartbeat")
                self.assertEqual(json.loads(response.body), {"success": True})
                self._app.server_state.reap_stale_connections()
                self.assertIn(sid, registry)
                self.assertEqual(connection.last_read_time, start + elapsed)
                self.assertEqual(list(connection.messages), queued)
        self.assertEqual(self.query(sid, route), [{"content": "still queued"}])
        # The heartbeat does not disable expiry once the browser goes away.
        connection.last_read_time = time.time() - MAX_SOCKET_WAIT - 1
        self._app.server_state.reap_stale_connections()
        self.assertNotIn(sid, registry)

    def test_subscriber_heartbeat_renews_without_draining(self):
        self._check_lease("/socket_wrap", self.sub_sid(), self._app.subs)

    def test_source_heartbeat_renews_without_draining(self):
        self._check_lease("/vis_socket_wrap", self.source_sid(), self._app.sources)

    def test_heartbeat_does_not_revive_a_closed_session(self):
        sid = self.sub_sid()
        self._app.subs[sid].close()
        response = self.poll("/socket_wrap", sid, "heartbeat")
        self.assertFalse(json.loads(response.body)["success"])
        self.assertNotIn(sid, self._app.subs)

    def test_heartbeat_cannot_use_a_sid_from_the_other_route(self):
        sid = self.sub_sid()
        connection = self._app.subs[sid]
        previous = connection.last_read_time
        response = self.poll("/vis_socket_wrap", sid, "heartbeat")
        self.assertFalse(json.loads(response.body)["success"])
        self.assertEqual(connection.last_read_time, previous)


class TestReadonlyPollingHeartbeat(TestPollingHeartbeat):
    app_kwargs = {"use_frontend_client_polling": True, "readonly": True}


# -- Protocol errors ---------------------------------------------------------


class TestPollingProtocolErrors(PollingTestCase):
    def _assert_failure(self, resp, reason):
        body = json.loads(resp.body)
        self.assertEqual(resp.code, 200)
        self.assertFalse(body["success"])
        self.assertEqual(body["reason"], reason)
        self.assertTrue(body["detail"])
        return body

    def test_an_unknown_sid_is_reported_as_closed(self):
        body = self._assert_failure(
            self.poll("/socket_wrap", "never_minted", "query"), "closed"
        )

        self.assertIn("never_minted", body["message"])

    def test_a_subscriber_sid_is_not_a_source_sid(self):
        """The two registries are separate; a sid is only valid on its route."""
        sid = self.sub_sid()

        self._assert_failure(self.poll("/vis_socket_wrap", sid, "query"), "closed")

    def test_send_without_a_message_is_rejected(self):
        sid = self.sub_sid()

        self._assert_failure(self.poll("/socket_wrap", sid, "send"), "no msg")

    def test_an_unknown_message_type_is_rejected(self):
        sid = self.sub_sid()

        body = self._assert_failure(
            self.poll("/socket_wrap", sid, "subscribe"), "invalid"
        )

        self.assertIn("subscribe", body["message"])

    def test_a_missing_message_type_is_rejected(self):
        sid = self.sub_sid()

        self._assert_failure(self.post_json("/socket_wrap", {"sid": sid}), "invalid")

    def test_a_closed_socket_stops_answering(self):
        sid = self.sub_sid()
        self._app.subs[sid].close()

        self._assert_failure(self.poll("/socket_wrap", sid, "query"), "closed")


class TestPollingRequestValidation(PollingTestCase):
    """Malformed or badly typed polling payloads answer 400, not 500."""

    ROUTES = ("/socket_wrap", "/vis_socket_wrap")

    def _post_raw(self, route, body):
        return self.fetch(
            route,
            method="POST",
            body=body,
            headers={"Content-Type": "application/json"},
        )

    def test_malformed_json_body_returns_400(self):
        for route in self.ROUTES:
            for raw in (
                b"",
                b"   ",
                b"\xc2\xa0",
                "\u200b",
                b"\x0b{}",
                b"{bad json",
                b"\xff\xfe",
                "[" * 100000,
            ):
                with self.subTest(route=route, raw=raw[:20]):
                    resp = self._post_raw(route, raw)
                    self.assertEqual(resp.code, 400)
                    self.assertIn("request body must be valid JSON", resp.reason)
        self.assertEqual(self._app.sources, {})

    def test_non_object_json_body_returns_400(self):
        for route in self.ROUTES:
            for raw in (b"[1, 2]", b'"hello"', b"123", b"null", b"true"):
                with self.subTest(route=route, raw=raw):
                    resp = self._post_raw(route, raw)
                    self.assertEqual(resp.code, 400)
                    self.assertIn("request body must be an object", resp.reason)
        self.assertEqual(self._app.sources, {})

    def test_non_string_sid_returns_400(self):
        for route in self.ROUTES:
            for bad_sid in (["bad"], {"nested": 1}, 123, True):
                with self.subTest(route=route, sid=bad_sid):
                    resp = self.post_json(
                        route, {"sid": bad_sid, "message_type": "query"}
                    )
                    self.assertEqual(resp.code, 400)
                    self.assertIn("invalid field: 'sid'", resp.reason)
        self.assertEqual(self._app.sources, {})

    def test_non_string_send_message_returns_400(self):
        sids = {
            "/socket_wrap": self.sub_sid(),
            "/vis_socket_wrap": self.source_sid(),
        }
        for route, sid in sids.items():
            for bad_msg in (None, 123, ["x"], {"cmd": "echo"}, True):
                with self.subTest(route=route, message=bad_msg):
                    resp = self.post_json(
                        route,
                        {"sid": sid, "message_type": "send", "message": bad_msg},
                    )
                    self.assertEqual(resp.code, 400)
                    self.assertIn(
                        "'message' must be a JSON-encoded string", resp.reason
                    )

    def test_send_without_sid_does_not_mint_source_and_validates_message(self):
        for bad_msg in (None, 123, "{bad json", "[1, 2]"):
            with self.subTest(message=bad_msg):
                resp = self.post_json(
                    "/vis_socket_wrap",
                    {"sid": None, "message_type": "send", "message": bad_msg},
                )
                self.assertEqual(resp.code, 400)

        missing_msg = self.post_json(
            "/vis_socket_wrap", {"sid": None, "message_type": "send"}
        )
        self.assertEqual(missing_msg.code, 200)
        self.assertEqual(json.loads(missing_msg.body)["reason"], "closed")
        self.assertEqual(self._app.sources, {})

    def test_malformed_or_non_object_send_message_returns_400(self):
        sids = {
            "/socket_wrap": self.sub_sid(),
            "/vis_socket_wrap": self.source_sid(),
        }
        self.query(sids["/vis_socket_wrap"], route="/vis_socket_wrap")
        bad_payloads = (
            ("", "'message' must be valid JSON"),
            ("   ", "'message' must be valid JSON"),
            ("\x0b{}", "'message' must be valid JSON"),
            ("{bad json", "'message' must be valid JSON"),
            ("[1, 2]", "'message' must be an object"),
            ('"hello"', "'message' must be an object"),
            ("123", "'message' must be an object"),
            ("null", "'message' must be an object"),
            ("true", "'message' must be an object"),
        )
        for route, sid in sids.items():
            for bad_msg, expected_reason in bad_payloads:
                with self.subTest(route=route, message=bad_msg):
                    resp = self.post_json(
                        route,
                        {"sid": sid, "message_type": "send", "message": bad_msg},
                    )
                    self.assertEqual(resp.code, 400)
                    self.assertIn(expected_reason, resp.reason)

        # Rejected sends must leave the polling connection usable afterwards.
        ok = self.send(
            sids["/vis_socket_wrap"],
            {"cmd": "echo", "data": "still-alive"},
            "/vis_socket_wrap",
        )
        self.assertTrue(json.loads(ok.body)["success"])
        self.assertEqual(
            self.query(sids["/vis_socket_wrap"], route="/vis_socket_wrap"),
            [{"cmd": "echo", "data": "still-alive"}],
        )

    def test_non_string_message_type_returns_invalid_not_500(self):
        sids = {
            "/socket_wrap": self.sub_sid(),
            "/vis_socket_wrap": self.source_sid(),
        }
        for route, sid in sids.items():
            for bad_type in (123, ["query"], {"type": "query"}):
                with self.subTest(route=route, message_type=bad_type):
                    resp = self.post_json(route, {"sid": sid, "message_type": bad_type})
                    self.assertEqual(resp.code, 200)
                    body = json.loads(resp.body)
                    self.assertFalse(body["success"])
                    self.assertEqual(body["reason"], "invalid")


# -- Commands over the polling transport -------------------------------------


class TestPollingCommandParity(PollingTestCase):
    """Each command has the same effect as it does over a WebSocket."""

    def test_close_removes_the_pane(self):
        win = self.create_text_window(content="polled")
        sid = self.sub_sid()

        resp = self.send(sid, {"cmd": "close", "eid": "main", "data": win})

        self.assertTrue(json.loads(resp.body)["success"])
        self.assertNotIn(win, self.panes())

    def test_close_reaches_the_sources(self):
        win = self.create_text_window(content="polled")
        source_sid = self.source_sid()
        self.query(source_sid, route="/vis_socket_wrap")
        sid = self.sub_sid()

        self.send(sid, {"cmd": "close", "eid": "main", "data": win})

        forwarded = self.query(source_sid, route="/vis_socket_wrap")
        self.assertEqual(forwarded[0]["event_type"], "close")
        self.assertEqual(forwarded[0]["target"], win)
        self.assertIsNotNone(forwarded[0]["pane_data"])

    def test_undo_restores_the_pane(self):
        win = self.create_text_window(content="polled")
        sid = self.sub_sid()
        self.send(sid, {"cmd": "close", "eid": "main", "data": win})

        self.send(sid, {"cmd": "undo", "eid": "main"})

        self.assertIn(win, self.panes())

    def test_save_has_persisted_before_the_response_returns(self):
        """The bridge awaits dispatch, so a command's disk work is done by then.

        Dispatch hands the write to the storage worker; answering the POST
        without waiting for it would tell the client the env was saved while
        the file was still queued behind whatever else that worker had.
        """
        self.create_text_window(eid="expt", content="polled")
        sid = self.sub_sid()

        resp = self.send(
            sid, {"cmd": "save", "eid": "copy", "prev_eid": "expt", "data": {}}
        )

        self.assertTrue(json.loads(resp.body)["success"])
        self.assertTrue(self._app.storage.env_exists("copy"))

    def test_save_with_a_layout_that_is_not_an_object_is_refused(self):
        self.create_text_window(eid="expt", content="polled")
        sid = self.sub_sid()
        self.query(sid)  # drain the handshake

        self.send(
            sid, {"cmd": "save", "eid": "copy", "prev_eid": "expt", "data": "wide"}
        )

        self.assertNotIn("copy", self._app.state)
        notes = [m for m in self.query(sid) if m.get("command") == "notification"]
        self.assertEqual([n["data"]["type"] for n in notes], ["error"])

    def test_delete_env_removes_the_environment(self):
        self.create_text_window(eid="expt", content="polled")
        sid = self.sub_sid()

        self.send(sid, {"cmd": "delete_env", "eid": "expt"})

        self.assertNotIn("expt", self._app.state)

    def test_save_layouts_updates_the_application(self):
        sid = self.sub_sid()
        layouts = '[["view A", {"win_0": [0, 0, 3, 3]}]]'

        self.send(sid, {"cmd": "save_layouts", "data": layouts})

        self.assertEqual(self._app.layouts, layouts)

    def test_save_layouts_is_broadcast_back_to_the_poller(self):
        sid = self.sub_sid()
        self.query(sid)
        layouts = '[["view B", {}]]'

        self.send(sid, {"cmd": "save_layouts", "data": layouts})

        self.assertEqual(
            self.query(sid), [{"command": "layout_update", "data": layouts}]
        )

    def test_a_source_can_save_layouts_too(self):
        """The command is handled on the shared base, not the subscriber."""
        sid = self.source_sid()
        layouts = '[["view C", {}]]'

        resp = self.send(
            sid, {"cmd": "save_layouts", "data": layouts}, "/vis_socket_wrap"
        )

        self.assertTrue(json.loads(resp.body)["success"])
        self.assertEqual(self._app.layouts, layouts)

    def test_save_layouts_rejects_non_string_data_without_500(self):
        sid = self.sub_sid()
        self.query(sid)
        before = '[["view keep", {}]]'
        self._app.layouts = before

        resp = self.send(sid, {"cmd": "save_layouts", "data": None})

        self.assertEqual(resp.code, 200)
        self.assertEqual(self._app.layouts, before)
        messages = self.query(sid)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["command"], "notification")
        self.assertEqual(messages[0]["data"]["type"], "error")
        self.assertIn("string", messages[0]["data"]["message"])

    def test_update_comment_lands_on_the_pane(self):
        win = self.create_text_window(content="polled")
        sid = self.sub_sid()

        self.send(
            sid, {"cmd": "update_comment", "eid": "main", "win": win, "data": "note"}
        )

        self.assertEqual(self.panes()[win]["comment"], "note")

    def test_layout_item_update_is_recorded(self):
        win = self.create_text_window(content="polled")
        sid = self.sub_sid()

        self.send(
            sid,
            {"cmd": "layout_item_update", "eid": "main", "win": win, "data": [0, 0]},
        )

        self.assertEqual(self._app.state["main"]["reload"][win], [0, 0])

    def test_echo_comes_back_on_the_source_route(self):
        sid = self.source_sid()
        self.query(sid, route="/vis_socket_wrap")

        self.send(sid, {"cmd": "echo", "data": "ping"}, "/vis_socket_wrap")

        self.assertEqual(
            self.query(sid, route="/vis_socket_wrap"),
            [{"cmd": "echo", "data": "ping"}],
        )

    def test_a_broadcast_reaches_every_polling_subscriber(self):
        first, second = self.sub_sid(), self.sub_sid()
        self.query(first)
        self.query(second)

        self.create_text_window(content="broadcast")

        self.assertEqual(len(self.query(first)), 1)
        self.assertEqual(len(self.query(second)), 1)

    def test_viewer_closing_during_write_does_not_abort_the_post(self):
        first, second, other = self.sub_sid(), self.sub_sid(), self.sub_sid()
        slow = self._app.subs[first]
        self._app.subs[second].eid = ["main", "other"]
        self._app.subs[other].eid = "main-copy"
        self.query(second)
        self.query(other)

        # Model a queue limit closing the socket synchronously on enqueue.
        with mock.patch.object(
            slow, "write_message", side_effect=lambda msg: slow.close()
        ):
            win = self.create_text_window(win="loss", content="latest")

        self.assertEqual(win, "loss")
        self.assertNotIn(first, self._app.subs)
        self.assertEqual([m["content"] for m in self.query(second)], ["latest"])
        self.assertEqual(self.query(other), [])

    def test_source_closing_during_write_does_not_interrupt_forwarding(self):
        win = self.create_text_window()
        first, second = self.source_sid(), self.source_sid()
        sid = self.sub_sid()
        self.query(second, route="/vis_socket_wrap")
        slow = self._app.sources[first]

        with mock.patch.object(
            slow, "write_message", side_effect=lambda msg: slow.close()
        ):
            resp = self.send(sid, {"cmd": "close", "eid": "main", "data": win})

        self.assertTrue(json.loads(resp.body)["success"])
        self.assertNotIn(first, self._app.sources)
        events = self.query(second, route="/vis_socket_wrap")
        self.assertEqual(
            [(e["event_type"], e["target"]) for e in events], [("close", win)]
        )

    def test_an_env_update_reaches_every_polling_subscriber_identically(self):
        """``broadcast_envs`` encodes once and hands the same string to each.

        The polling transport is where that sharing has to hold: its
        ``write_message`` appends the string to a per-client deque, so one
        object now sits in several queues at once until each is drained.
        """
        self.create_text_window(eid="expt", content="polled")
        first, second = self.sub_sid(), self.sub_sid()
        self.query(first)
        self.query(second)

        self.send(first, {"cmd": "delete_env", "eid": "expt"})

        expected = [{"command": "env_update", "data": ["main"]}]
        self.assertEqual(self.query(first), expected)
        self.assertEqual(self.query(second), expected)

    def test_saved_layouts_reach_every_polling_subscriber_identically(self):
        """Same sharing, on the layouts broadcast."""
        first, second = self.sub_sid(), self.sub_sid()
        self.query(first)
        self.query(second)
        layouts = '[["view D", {"win_0": [1, 1, 2, 2]}]]'

        self.send(first, {"cmd": "save_layouts", "data": layouts})

        expected = [{"command": "layout_update", "data": layouts}]
        self.assertEqual(self.query(first), expected)
        self.assertEqual(self.query(second), expected)


class TestPollingQueueLimit(PollingTestCase):
    app_kwargs = {"max_poll_queue_bytes": 2048}

    def test_slow_viewer_closes_while_active_viewer_keeps_receiving(self):
        slow, active = self.sub_sid(), self.sub_sid()
        self.query(slow)
        self.query(active)
        stalled = self._app.subs[slow]
        for step in range(8):
            content = str(step) + "x" * 600
            self.assertEqual(
                self.create_text_window(win="live", content=content), "live"
            )
            self.assertEqual([m["content"] for m in self.query(active)], [content])
            self.assertLessEqual(stalled.queued_bytes, 2048)

        self.assertNotIn(slow, self._app.subs)
        self.assertFalse(stalled.messages)
        self.assertEqual(stalled.queued_bytes, 0)
        result = json.loads(self.poll("/socket_wrap", slow, "query").body)
        self.assertFalse(result["success"])
        self.assertEqual(result["reason"], "closed")
        fresh = self.sub_sid()
        self.post_json("/env/main", {"sid": fresh})
        panes = [m for m in self.query(fresh) if m["command"] == "window"]
        self.assertEqual([m["content"] for m in panes], [content])

    def test_source_queue_closes_on_one_oversized_echo(self):
        sid = self.source_sid()
        self.query(sid, "/vis_socket_wrap")
        self.send(sid, {"cmd": "echo", "data": "x" * 2049}, "/vis_socket_wrap")
        self.assertNotIn(sid, self._app.sources)
        result = json.loads(self.poll("/vis_socket_wrap", sid, "query").body)
        self.assertEqual(result["reason"], "closed")

    def test_overflow_during_environment_load_does_not_resurrect_the_queue(self):
        for path, loader in [
            ("/env/main", "warm_env"),
            ("/compare/main+main", "ensure_env_present"),
        ]:
            with self.subTest(path=path):
                sid = self.sub_sid()
                viewer = self._app.subs[sid]

                async def overflow(*args):
                    viewer.write_message("x" * 2049)
                    return 0

                with mock.patch(
                    "visdom.server.handlers.web_handlers." + loader, overflow
                ):
                    response = self.post_json(path, {"sid": sid})

                self.assertEqual(response.code, 200)
                self.assertNotIn(sid, self._app.subs)
                self.assertFalse(viewer.messages)

    def test_workspace_inherits_queue_limit(self):
        space = self._app.workspace_env_manager.space("example")
        self.assertEqual(space.max_poll_queue_bytes, 2048)


class TestPollingHandshakeOverflow(PollingTestCase):
    app_kwargs = {"max_poll_queue_messages": 1}

    def test_handshake_overflow_does_not_return_a_dead_session(self):
        result = json.loads(self.fetch("/socket_wrap").body)
        self.assertFalse(result["success"])
        self.assertEqual(result["reason"], "closed")
        self.assertNotIn("sid", result)
        self.assertFalse(self._app.subs)


class TestPollingUnderReadonly(PollingTestCase):
    app_kwargs = {"use_frontend_client_polling": True, "readonly": True}

    def test_the_handshake_reports_the_mode(self):
        sid = self.sub_sid()

        self.assertTrue(self.query(sid)[0]["readonly"])

    def test_a_command_is_accepted_but_dropped(self):
        self._app.state["expt"] = {"jsons": {}, "reload": {}}
        sid = self.sub_sid()

        resp = self.send(sid, {"cmd": "delete_env", "eid": "expt"})

        self.assertTrue(json.loads(resp.body)["success"])
        self.assertIn("expt", self._app.state)


@pytest.mark.parametrize("command", ["tags_update", "notification"])
@pytest.mark.parametrize("explicit", [False, True])
def test_closing_during_a_write_preserves_other_recipients(app, command, explicit):
    slow, active, other = open_sub(app), open_sub(app), open_sub(app)
    active.get_messages()
    other.get_messages()
    targets = (s for s in app.subs.values() if s is not other) if explicit else None
    with mock.patch.object(slow, "write_message", side_effect=lambda msg: slow.close()):
        if command == "tags_update":
            broadcast_tags(app, "main", {"run": "1"}, target_subs=targets)
        else:
            notify(app, "saved", target_subs=targets)

    assert slow.sid not in app.subs
    assert [json.loads(m)["command"] for m in active.get_messages()] == [command]
    assert [json.loads(m)["command"] for m in other.get_messages()] == (
        [] if explicit else [command]
    )


# -- The idle reaper ---------------------------------------------------------
#
# ``socket_wrap_monitor_thread`` runs on a 15s PeriodicCallback and closes
# polling clients that have stopped reading. Calling it directly needs no loop.


def _reaper(app, sockets):
    """Register ``sockets`` and return the wrapper the monitor runs on."""
    for sock in sockets:
        sock.open()
    return sockets[0] if sockets else socket_double(SocketWrapper, app)


def test_the_reaper_closes_an_idle_subscriber(app):
    sub = _reaper(app, [socket_double(SocketWrapper, app)])
    sub.last_read_time = time.time() - MAX_SOCKET_WAIT - 1

    sub.socket_wrap_monitor_thread()

    assert app.subs == {}


def test_the_reaper_keeps_a_subscriber_that_still_polls(app):
    sub = _reaper(app, [socket_double(SocketWrapper, app)])
    sub.last_read_time = time.time()

    sub.socket_wrap_monitor_thread()

    assert list(app.subs) == [sub.sid]


def test_the_reaper_closes_an_idle_source(app):
    source = _reaper(app, [socket_double(VisSocketWrapper, app)])
    source.last_read_time = time.time() - MAX_SOCKET_WAIT - 1

    source.socket_wrap_monitor_thread()

    assert app.sources == {}


def test_the_reaper_leaves_the_other_clients_alone(app):
    idle = socket_double(SocketWrapper, app)
    active = socket_double(SocketWrapper, app)
    _reaper(app, [idle, active])
    idle.last_read_time = time.time() - MAX_SOCKET_WAIT - 1
    active.last_read_time = time.time()

    idle.socket_wrap_monitor_thread()

    assert list(app.subs) == [active.sid]


def test_the_reaper_stops_itself_once_everyone_has_gone(app):
    sub = _reaper(app, [socket_double(SocketWrapper, app)])
    sub.on_close()

    with mock.patch.object(app.server_state, "stop_socket_monitor") as stop:
        sub.socket_wrap_monitor_thread()

    stop.assert_called_once_with()


def test_a_query_postpones_the_reaper(app):
    sub = _reaper(app, [socket_double(SocketWrapper, app)])
    sub.last_read_time = time.time() - MAX_SOCKET_WAIT - 1

    sub.get_messages()
    sub.socket_wrap_monitor_thread()

    assert list(app.subs) == [sub.sid]


# -- The pending-message queue -----------------------------------------------


def test_the_queue_holds_everything_written_between_polls(app):
    """With both queue limits off, the reaper is the only bound."""
    sub = socket_double(SocketWrapper, app)
    for n in range(200):
        sub.write_message(json.dumps({"n": n}))

    drained = sub.get_messages()

    assert len(drained) == 200
    assert [json.loads(m)["n"] for m in drained] == list(range(200))


def test_the_queue_is_drained_in_arrival_order(app):
    sub = socket_double(SocketWrapper, app)
    sub.write_message("first")
    sub.write_message("second")

    assert sub.get_messages() == ["first", "second"]
    assert sub.get_messages() == []


if __name__ == "__main__":
    unittest.main()
