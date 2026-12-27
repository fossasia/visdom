#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Who may talk to the server, and what they may ask it to do.

Two independent gates, both off by default:

* ``-enable_login`` makes the server issue a signed ``user_password`` cookie
  from ``IndexHandler.post`` and refuse every ``@check_auth`` route without
  one. The browser sends ``sha256(password)``, never the password itself, and
  the server stores ``hash_password`` of that.
* ``-readonly`` leaves reads alone and refuses writes, over sockets and now
  over HTTP too.

A login-enabled ``Application`` reads its cookie secret from
``DEFAULT_ENV_PATH``, which is the developer's real ``~/.visdom``. Every
fixture here points that at a temporary directory first, so nothing touches a
real installation.
"""

import asyncio
import hashlib
import hmac
import json
import os
import unittest
from unittest.mock import patch

import pytest
from tornado.httputil import HTTPServerRequest
from tornado.ioloop import IOLoop
from tornado.testing import gen_test

from visdom.server import app as app_module
from visdom.server.app import Application
from visdom.server.handlers import web_handlers
from visdom.server.handlers.socket_handlers import SocketWrapper, VisSocketWrapper
from visdom.utils.server_utils import LoginThrottle, hash_password

from testutils import socket_double
from testutils.fakes import SpyStore
from testutils.http import VisdomHTTPTestCase
from testutils.payloads import env_payload

pytestmark = pytest.mark.integration

USERNAME = "visdom_user"
PASSWORD = "correct horse battery staple"
# What the login page actually posts: sjcl.hash.sha256 of the typed password.
CLIENT_HASH = hashlib.sha256(PASSWORD.encode("utf-8")).hexdigest()
# The same shape of wrong: a sha256 of a password that is not the password.
WRONG_HASH = hashlib.sha256(b"nope").hexdigest()
COOKIE_SECRET = "test_cookie_secret"

CREDENTIAL = {"username": USERNAME, "password": hash_password(CLIENT_HASH)}


class LoginTestCase(VisdomHTTPTestCase):
    """Server started the way ``visdom -enable_login`` starts it."""

    app_kwargs = {"user_credential": CREDENTIAL}

    def get_app(self):
        with open(os.path.join(self.env_path, "COOKIE_SECRET"), "w") as secret_file:
            secret_file.write(COOKIE_SECRET)
        # Application reads DEFAULT_ENV_PATH + "COOKIE_SECRET" at construction
        # and never again, so the patch only has to span the build.
        with patch.object(app_module, "DEFAULT_ENV_PATH", self.env_path + os.sep):
            return super().get_app()

    def login(self, username=USERNAME, password=CLIENT_HASH):
        return self.fetch(
            "/",
            method="POST",
            body=json.dumps({"username": username, "password": password}),
            headers={"Content-Type": "application/json"},
        )

    def session_headers(self):
        """Headers carrying the cookie a successful login just issued."""
        resp = self.login()
        self.assertEqual(resp.code, 200)
        cookies = resp.headers.get_list("Set-Cookie")
        self.assertTrue(cookies, "login issued no cookie")
        return {
            "Cookie": "; ".join(c.split(";")[0] for c in cookies),
            "Content-Type": "application/json",
        }

    def post_as_user(self, path, body):
        return self.fetch(
            path, method="POST", body=json.dumps(body), headers=self.session_headers()
        )


# -- The login page and its form ---------------------------------------------


class TestLoginPage(LoginTestCase):
    def test_the_root_serves_the_login_page_to_a_stranger(self):
        resp = self.fetch("/")

        self.assertEqual(resp.code, 200)
        self.assertIn("Visdom Login", resp.body.decode())

    def test_the_form_explains_a_lockout_instead_of_calling_it_a_bad_password(self):
        """A 429 is not a wrong password: the form shows the advertised wait.

        The server never checks the credentials once a client is locked
        out, so telling a user with the right password that it is wrong
        would send them hunting for a typo that is not there. The page
        has to branch on the 429 and say what ``Retry-After`` says.
        """
        page = self.fetch("/").body.decode()

        self.assertIn("response.status === 429", page)
        self.assertIn("Retry-After", page)

    def test_the_dashboard_is_not_served_to_a_stranger(self):
        self.assertNotIn("visdom-container", self.fetch("/").body.decode())

    def test_the_dashboard_is_served_once_logged_in(self):
        resp = self.fetch("/", headers=self.session_headers())

        self.assertEqual(resp.code, 200)
        self.assertNotIn("Visdom Login", resp.body.decode())


class TestLoginPageReadsNothing(LoginTestCase):
    """Serving the login form touches no environment file.

    It used to list every environment -- ``list_envs`` is a directory read --
    and pass the result to ``login.html`` as ``items``. That template has never
    rendered them: the listing was built and thrown away, on the IOLoop, for
    every unauthenticated request that reached the server.
    """

    def get_app(self):
        # ``ServerState`` keeps its own reference to the store, so the spy has
        # to be what the application builds for itself.
        with patch("visdom.server.app.JSONStore", SpyStore):
            app = super().get_app()
        self.spy = app.storage
        return app

    def setUp(self):
        super().setUp()
        # Written after the app booted, so only a fresh listing could find it.
        self.spy.save_env("seeded", env_payload())
        self.spy.threads.clear()

    def test_the_page_is_served_without_reaching_the_store(self):
        resp = self.fetch("/")

        self.assertEqual(resp.code, 200)
        self.assertEqual(self.spy.threads, [])

    def test_the_page_does_not_show_the_environments(self):
        """The premise of dropping the listing: the form never displayed one.

        If the login page is ever given an environment list to show, this is
        what fails, and whoever adds it has to read it off the loop.
        """
        self.assertNotIn("seeded", self.fetch("/").body.decode())

    def test_the_dashboard_is_served_without_reaching_the_store_either(self):
        headers = self.session_headers()
        self.spy.threads.clear()

        self.assertEqual(self.fetch("/", headers=headers).code, 200)
        self.assertEqual(self.spy.threads, [])


class TestLoginCredentials(LoginTestCase):
    def test_the_right_credentials_are_accepted(self):
        self.assertEqual(self.login().code, 200)

    def test_the_right_credentials_issue_a_cookie(self):
        cookies = self.login().headers.get_list("Set-Cookie")

        self.assertTrue(any("user_password" in c for c in cookies))

    def _assert_rejected(self, resp):
        self.assertEqual(resp.code, 400)
        self.assertEqual(resp.headers.get_list("Set-Cookie"), [])

    def test_a_wrong_password_is_rejected(self):
        self._assert_rejected(self.login(password=hashlib.sha256(b"nope").hexdigest()))

    def test_a_wrong_username_is_rejected(self):
        self._assert_rejected(self.login(username="somebody_else"))

    def test_the_raw_password_is_not_the_password(self):
        """The server only ever sees the client-side sha256."""
        self._assert_rejected(self.login(password=PASSWORD))

    def test_an_empty_password_is_rejected(self):
        self._assert_rejected(self.login(password=""))

    def test_both_halves_are_always_compared(self):
        """A wrong username must still cost a password comparison.

        The regression: ``==`` short-circuited, so a bad username skipped the
        second check entirely and the response came back measurably sooner.
        """
        with patch.object(
            web_handlers.hmac, "compare_digest", wraps=hmac.compare_digest
        ) as compare:
            self.login(username="somebody_else")

        self.assertEqual(compare.call_count, 2)

    def test_the_stored_credential_is_not_the_client_hash(self):
        """What is kept in memory is salted and derived, not the wire value."""
        stored = CREDENTIAL["password"]

        self.assertNotIn(CLIENT_HASH, stored)
        self.assertEqual(len(stored.split("$")), 2)


# -- Brute-force lockout on the login form ------------------------------------


class _SteppableClock:
    """A monotonic clock a test moves by assignment, not by sleeping."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class TestLoginLockouts(LoginTestCase):
    """Five wrong passwords buy the client a 429, not a sixth derivation."""

    def setUp(self):
        super().setUp()
        # The production throttle counts ten failures for a sixty-second
        # wait; five for thirty keeps the test quick, and the clock turns
        # waiting out a lockout into a single assignment, so the suite
        # stays fast and deterministic.
        self.clock = _SteppableClock()
        self._app.server_state.login_throttle = LoginThrottle(
            max_failures=5, lockout_seconds=30.0, clock=self.clock
        )

    def fail_five_times(self):
        for _ in range(5):
            self.assertEqual(self.login(password=WRONG_HASH).code, 400)

    def test_attempts_below_the_threshold_are_answered_normally(self):
        for _ in range(4):
            self.assertEqual(self.login(password=WRONG_HASH).code, 400)

    def test_the_fifth_failure_locks_the_client_out(self):
        self.fail_five_times()

        resp = self.login(password=WRONG_HASH)

        self.assertEqual(resp.code, 429)
        # The lockout armed at the base delay on a clock frozen at zero,
        # so the whole 30 seconds is still owed, advertised with the
        # documented integer rounding.
        self.assertEqual(resp.headers["Retry-After"], "30")
        self.assertEqual(resp.headers.get_list("Set-Cookie"), [])

    def test_even_the_right_password_is_refused_while_locked(self):
        self.fail_five_times()

        # Correct credentials, but the client is locked out, so the server
        # does not even spend the derivation that would check them: the
        # refusal lands at admission, before _attempt_login is entered.
        with patch.object(
            web_handlers,
            "hash_password_off_loop",
            wraps=web_handlers.hash_password_off_loop,
        ) as derive:
            self.assertEqual(self.login().code, 429)

        self.assertEqual(derive.call_count, 0)

    def test_the_lockout_expires_and_lets_the_client_back_in(self):
        self.fail_five_times()
        self.assertEqual(self.login().code, 429)

        self.clock.now += 30.1

        resp = self.login()
        self.assertEqual(resp.code, 200)
        self.assertTrue(
            any("user_password" in c for c in resp.headers.get_list("Set-Cookie"))
        )

    def test_a_reoffender_is_told_the_same_fixed_wait(self):
        """The header advertises the lockout that is actually coming.

        The wait is fixed, so a client that walks straight out of one
        lockout and fails its way back into another is told the same
        thirty seconds it was told the first time -- never more.
        """
        self.fail_five_times()
        self.clock.now += 30.1
        self.fail_five_times()

        resp = self.login(password=WRONG_HASH)

        self.assertEqual(resp.code, 429)
        self.assertEqual(resp.headers["Retry-After"], "30")

    def test_a_request_cancelled_mid_attempt_counts_as_no_failure(self):
        """An abandoned attempt never reaches the count.

        Only a login that was actually tried and actually failed reaches
        ``record_failure``: a request abandoned mid-derivation delivers the
        cancellation as a ``BaseException`` the failure clause never
        catches, so nothing is confirmed and nothing is counted. The first
        design had to hand reservations back by hand -- this one has no
        reservation to hand back.
        """

        class DetachedConnection:
            """Just enough connection for a handler built off a socket.

            Tornado wires a close callback in the constructor; there is no
            socket to wire here, and none is ever fired.
            """

            def set_close_callback(self, callback):
                pass

        request = HTTPServerRequest(method="POST", uri="/", headers={})
        request.remote_ip = "203.0.113.7"
        request.connection = DetachedConnection()
        handler = web_handlers.IndexHandler(
            self._app, request, server_state=self._app.server_state
        )

        async def abandoned(self, client):
            raise asyncio.CancelledError

        with patch.object(web_handlers.IndexHandler, "_attempt_login", abandoned):
            for _ in range(5):
                with self.assertRaises(asyncio.CancelledError):
                    asyncio.run(handler.post(""))

        # Nothing was confirmed, so no lockout is armed and the address
        # still has its whole failure budget.
        self.assertIsNone(
            self._app.server_state.login_throttle.refused_for("203.0.113.7")
        )

    def test_a_successful_login_forgets_the_failures(self):
        for _ in range(4):
            self.login(password=WRONG_HASH)

        # Getting in clears the count, so the next slip starts from zero.
        self.assertEqual(self.login().code, 200)

        for _ in range(4):
            self.assertEqual(self.login(password=WRONG_HASH).code, 400)

        self.assertEqual(self.login().code, 200)

    def test_a_spoofed_forwarded_address_does_not_dodge_the_lockout(self):
        """Without the flag, a forwarded header is never read.

        The default server keys by the transport peer, so a locked-out
        client cannot buy itself a fresh budget by sending an ``X-Real-IP``
        the server was never told to trust.
        """

        def attempt(forwarded_ip):
            return self.fetch(
                "/",
                method="POST",
                body=json.dumps({"username": USERNAME, "password": WRONG_HASH}),
                headers={"Content-Type": "application/json", "X-Real-IP": forwarded_ip},
            )

        for _ in range(5):
            self.assertEqual(attempt("203.0.113.1").code, 400)

        # The fifth failure locked the transport peer. A different claimed
        # address is the same peer, so the lockout follows.
        self.assertEqual(attempt("203.0.113.2").code, 429)

    @gen_test
    async def test_correct_logins_starting_together_all_succeed(self):
        """The case #2411 opened with: only failures reach the counter.

        A training job that starts twelve processes against one server
        authenticates all of them at once -- twelve PBKDF2 derivations
        in flight together, every one with the right password, and none
        of them counted, let alone refused. The first design spent from
        the failure budget at admission, before the password had been
        checked, and eight of these twelve came back 429.
        """
        responses = await asyncio.gather(
            *[
                self.http_client.fetch(
                    self.get_url("/"),
                    method="POST",
                    body=json.dumps({"username": USERNAME, "password": CLIENT_HASH}),
                    headers={"Content-Type": "application/json"},
                    raise_error=False,
                )
                for _ in range(12)
            ]
        )

        self.assertEqual([resp.code for resp in responses], [200] * 12)


class TestLoginLockoutBehindAProxy(LoginTestCase):
    """``-use_forwarded_client_ip``: a lockout counts one visitor, not the proxy.

    The harness serves the application with ``xheaders`` on, which is exactly
    what the flag turns on in production. Every request then arrives with the
    proxy's address as its transport peer, and the forwarded header is what
    says who actually asked -- so without the flag every visitor would pool
    into the proxy's single lockout budget, and five failures from one of
    them would lock the rest out too.
    """

    def setUp(self):
        super().setUp()
        self.clock = _SteppableClock()
        self._app.server_state.login_throttle = LoginThrottle(
            max_failures=5, lockout_seconds=30.0, clock=self.clock
        )

    def get_httpserver_options(self):
        return {"xheaders": True}

    def login_as(self, forwarded_ip, password=WRONG_HASH):
        return self.fetch(
            "/",
            method="POST",
            body=json.dumps({"username": USERNAME, "password": password}),
            headers={"Content-Type": "application/json", "X-Real-IP": forwarded_ip},
        )

    def test_one_visitors_lockout_spares_the_others(self):
        for _ in range(5):
            self.assertEqual(self.login_as("203.0.113.1").code, 400)

        self.assertEqual(self.login_as("203.0.113.1").code, 429)

        # Same proxy, different visitor: a different bucket entirely, so the
        # correct password still gets in while the proxy's other user is
        # locked out.
        self.assertEqual(self.login_as("203.0.113.2", password=CLIENT_HASH).code, 200)


# -- Authorization on the routes ---------------------------------------------


class TestUnauthenticatedRequests(LoginTestCase):
    """``@check_auth`` answers 401 and does nothing else."""

    def _assert_401(self, path, body):
        resp = self.post_json(path, body)
        self.assertEqual(resp.code, 401, path)
        return resp

    def test_creating_a_window_is_unauthorized(self):
        self._assert_401(
            "/events", {"eid": "main", "data": [{"type": "text", "content": "hi"}]}
        )
        self.assertEqual(self.panes(), {})

    def test_updating_a_window_is_unauthorized(self):
        self._assert_401(
            "/update", {"eid": "main", "win": "w", "data": [{"content": "hi"}]}
        )

    def test_closing_a_window_is_unauthorized(self):
        self._assert_401("/close", {"eid": "main", "win": "w"})

    def test_deleting_an_environment_is_unauthorized(self):
        self._app.state["expt"] = {"jsons": {}, "reload": {}}

        self._assert_401("/delete_env", {"eid": "expt"})

        self.assertIn("expt", self._app.state)

    def test_saving_is_unauthorized(self):
        self._assert_401("/save", {"data": ["main"]})

    def test_forking_is_unauthorized(self):
        self._assert_401("/fork_env", {"prev_eid": "main", "eid": "copy"})
        self.assertNotIn("copy", self._app.state)

    def test_reading_window_data_is_unauthorized(self):
        self._assert_401("/win_data", {"eid": "main", "win": None})

    def test_asking_whether_a_window_exists_is_unauthorized(self):
        self._assert_401("/win_exists", {"eid": "main", "win": "w"})

    def test_reading_the_environment_list_is_unauthorized(self):
        self._assert_401("/env_state", {})

    def test_logging_an_experiment_is_unauthorized(self):
        self._assert_401("/experiments/log", {"eid": "main", "params": {"lr": 0.1}})

    def test_restoring_a_run_is_unauthorized(self):
        self._assert_401("/restore_run", {"path": "whatever.json"})

    def test_an_unauthorized_response_carries_no_body(self):
        self.assertEqual(self._assert_401("/env_state", {}).body, b"")


class TestAuthenticatedRequests(LoginTestCase):
    """The same routes, with the cookie the login just issued."""

    def test_a_window_can_be_created(self):
        resp = self.post_as_user(
            "/events", {"eid": "main", "data": [{"type": "text", "content": "hi"}]}
        )

        self.assertEqual(resp.code, 200)
        self.assertIn(resp.body.decode(), self.panes())

    def test_the_environment_list_can_be_read(self):
        resp = self.post_as_user("/env_state", {})

        self.assertEqual(resp.code, 200)
        self.assertEqual(json.loads(resp.body), ["main"])

    def test_a_forged_cookie_is_not_a_session(self):
        resp = self.fetch(
            "/env_state",
            method="POST",
            body="{}",
            headers={"Cookie": "user_password=made_up"},
        )

        self.assertEqual(resp.code, 401)


class TestHealthIsPublic(LoginTestCase):
    def test_health_answers_without_a_session(self):
        """Deliberately unauthenticated: it is what a load balancer polls."""
        resp = self.fetch("/health")

        self.assertEqual(resp.code, 200)
        self.assertEqual(json.loads(resp.body), {"status": "ok"})


class TestBadCookieSecretConfig(LoginTestCase):
    """Ensure misconfigured cookie_secret raises exception instead of hiding it."""

    def get_app(self):
        app = super().get_app()
        # Deliberately misconfigure the cookie secret to be an integer (wrong type)
        # to ensure that get_current_user does not swallow TypeError silently.
        app.settings["cookie_secret"] = 12345
        return app

    def test_get_current_user_does_not_swallow_typeerror(self):
        # Provide a syntactically valid secure cookie so get_secure_cookie
        # reaches the signature verification logic, which crashes on the int secret.
        forged = "2|1:0|10:1790439103|13:user_password|8:dGVzdA==|7135b0700b5c87506de8f06c3981cf779671f6f76b8a1e6b688b408b3ca6349c"
        resp = self.fetch("/env/main", headers={"Cookie": f"user_password={forged}"})
        # The server should error out (500) rather than swallowing the TypeError
        # and returning 401 Unauthorized.
        self.assertEqual(resp.code, 500)


class TestAuthDisabledByDefault(VisdomHTTPTestCase):
    def test_no_login_means_no_cookie_is_needed(self):
        self.assertEqual(self.post_json("/env_state", {}).code, 200)

    def test_the_root_serves_the_dashboard(self):
        self.assertNotIn("Visdom Login", self.fetch("/").body.decode())


# -- Sockets under login -----------------------------------------------------


class TestAuthenticatedPolling(LoginTestCase):
    app_kwargs = {
        "user_credential": CREDENTIAL,
        "use_frontend_client_polling": True,
    }

    def _open(self, route, headers):
        if route == "/socket_wrap":
            return self.fetch(route, headers=headers)
        return self.fetch(
            route,
            method="POST",
            body=json.dumps({"message_type": "init"}),
            headers=headers,
        )

    def _poll(self, route, sid, message_type, headers, message=None):
        body = {"sid": sid, "message_type": message_type}
        if message is not None:
            body["message"] = json.dumps(message)
        return self.fetch(route, method="POST", body=json.dumps(body), headers=headers)

    def _assert_handshake(self, route, command, registry):
        headers = self.session_headers()
        response = self._open(route, headers)
        self.assertEqual(response.code, 200)
        opened = json.loads(response.body)
        self.assertTrue(opened["success"])
        sid = opened["sid"]
        self.assertIn(sid, registry)

        response = self._poll(route, sid, "query", headers)
        self.assertEqual(response.code, 200)
        queried = json.loads(response.body)
        self.assertTrue(queried["success"])
        messages = [json.loads(message) for message in queried["messages"]]
        self.assertEqual(messages[0]["command"], command)
        self.assertEqual(
            messages[0]["data"], sid if command == "register" else "vis_alive"
        )

        # Knowing a sid never replaces authentication on later requests.
        for message_type in ("query", "send"):
            response = self._poll(route, sid, message_type, {}, {"cmd": "save_all"})
            self.assertEqual(response.code, 401)
        self.assertIn(sid, registry)

    def test_a_logged_in_subscriber_receives_its_handshake(self):
        self._assert_handshake("/socket_wrap", "register", self._app.subs)

    def test_a_logged_in_source_receives_its_handshake(self):
        self._assert_handshake("/vis_socket_wrap", "alive", self._app.sources)

    def _assert_rejected(self, headers):
        for route in ("/socket_wrap", "/vis_socket_wrap"):
            self.assertEqual(self._open(route, headers).code, 401)
        self.assertEqual(self._app.subs, {})
        self.assertEqual(self._app.sources, {})

    def test_missing_cookies_cannot_create_polling_connections(self):
        self._assert_rejected({})

    def test_forged_cookies_cannot_create_polling_connections(self):
        self._assert_rejected({"Cookie": "user_password=made_up"})


@pytest.fixture
def login_app(env_path, monkeypatch):
    """Login-enabled Application whose cookie secret lives in ``env_path``."""
    with open(os.path.join(env_path, "COOKIE_SECRET"), "w") as secret_file:
        secret_file.write(COOKIE_SECRET)
    monkeypatch.setattr(app_module, "DEFAULT_ENV_PATH", env_path + os.sep)
    return Application(port=8097, env_path=env_path, user_credential=CREDENTIAL)


def test_login_is_enabled_by_supplying_a_credential(login_app):
    assert login_app.login_enabled is True


def test_an_unauthenticated_subscriber_socket_is_closed(login_app):
    """``open`` closes before registering, so the socket never joins subs."""
    sub = socket_double(SocketWrapper, login_app)

    sub.open()

    assert login_app.subs == {}
    assert list(sub.messages) == []


def test_an_unauthenticated_source_socket_is_closed(login_app):
    source = socket_double(VisSocketWrapper, login_app)

    source.open()

    assert login_app.sources == {}
    assert list(source.messages) == []


def test_a_socket_opens_when_login_is_disabled(app):
    """The same double registers fine against a server without login."""
    sub = socket_double(SocketWrapper, app)

    sub.open()

    assert list(app.subs) == [sub.sid]


# -- Readonly enforcement ----------------------------------------------------


class TestReadonlyRejectsWrites(VisdomHTTPTestCase):
    """Every mutating route answers 403 and changes nothing."""

    app_kwargs = {"readonly": True}

    def _assert_403(self, path, body):
        resp = self.post_json(path, body)
        self.assertEqual(resp.code, 403, path)
        self.assertFalse(json.loads(resp.body)["success"])
        self.assertIn("readonly", json.loads(resp.body)["error"])
        return resp

    def _seed(self, eid="main"):
        """Put a pane in state directly, since /events is refused here."""
        self._app.state.setdefault(eid, {"jsons": {}, "reload": {}})
        self._app.state[eid]["jsons"]["win_seed"] = {
            "id": "win_seed",
            "type": "text",
            "content": "seeded",
            "i": 0,
            "version": 1,
        }
        return "win_seed"

    def test_creating_a_window_is_refused(self):
        self._assert_403(
            "/events", {"eid": "main", "data": [{"type": "text", "content": "hi"}]}
        )

        self.assertEqual(self.panes(), {})

    def test_updating_a_window_is_refused(self):
        win = self._seed()

        self._assert_403(
            "/update",
            {"eid": "main", "win": win, "data": [{"type": "text", "content": "new"}]},
        )

        self.assertEqual(self.panes()[win]["content"], "seeded")

    def test_closing_a_window_is_refused(self):
        win = self._seed()

        self._assert_403("/close", {"eid": "main", "win": win})

        self.assertIn(win, self.panes())

    def test_deleting_an_environment_is_refused(self):
        self._app.state["expt"] = {"jsons": {}, "reload": {}}

        self._assert_403("/delete_env", {"eid": "expt"})

        self.assertIn("expt", self._app.state)

    def test_saving_is_refused(self):
        """The pane held in memory never reaches the env file on disk.

        ``main.json`` itself exists either way — ``load_state`` writes it at
        startup, before any request has been served — so the assertion is on
        its contents.
        """
        self._seed()

        self._assert_403("/save", {"data": ["main"]})

        with open(os.path.join(self.env_path, "main.json")) as env_file:
            self.assertEqual(json.load(env_file)["jsons"], {})

    def test_forking_is_refused(self):
        self._assert_403("/fork_env", {"prev_eid": "main", "eid": "copy"})

        self.assertNotIn("copy", self._app.state)

    def test_pushing_window_data_is_refused(self):
        """The write behind /win_data, which also serves reads."""
        self._assert_403(
            "/win_data", {"eid": "main", "win": None, "data": json.dumps({})}
        )

    def test_uploading_an_environment_is_refused(self):
        resp = self.post_json("/upload_env", {})

        self.assertEqual(resp.code, 403)
        self.assertFalse(json.loads(resp.body)["success"])

    def test_logging_an_experiment_is_refused(self):
        resp = self.post_json("/experiments/log", {"eid": "main", "params": {"a": 1}})

        self.assertEqual(resp.code, 403)

    def test_restoring_a_run_is_refused(self):
        self._assert_403("/restore_run", {"path": "whatever.json"})


class TestReadonlyAllowsReads(VisdomHTTPTestCase):
    app_kwargs = {"readonly": True}

    def test_the_environment_list_is_served(self):
        resp = self.post_json("/env_state", {})

        self.assertEqual(resp.code, 200)
        self.assertEqual(json.loads(resp.body), ["main"])

    def test_window_data_is_served(self):
        resp = self.post_json("/win_data", {"eid": "main", "win": None})

        self.assertEqual(resp.code, 200)
        self.assertEqual(json.loads(resp.body), {})

    def test_window_existence_is_answered(self):
        resp = self.post_json("/win_exists", {"eid": "main", "win": "nope"})

        self.assertEqual(resp.code, 200)
        self.assertEqual(resp.body, b"false")

    def test_the_environment_page_renders(self):
        self.assertEqual(self.fetch("/env/main").code, 200)

    def test_health_is_served(self):
        self.assertEqual(self.fetch("/health").code, 200)


class TestWritesSurviveWithoutReadonly(VisdomHTTPTestCase):
    """The decorator must not be refusing writes on an ordinary server."""

    def test_every_guarded_route_still_answers_200(self):
        win = self.create_text_window(content="writable")

        self.assertEqual(
            [
                self.update(win, [{"type": "text", "content": "more"}]).code,
                self.post_json("/save", {"data": ["main"]}).code,
                self.post_json("/fork_env", {"prev_eid": "main", "eid": "copy"}).code,
                self.post_json(
                    "/win_data", {"eid": "main", "win": None, "data": json.dumps({})}
                ).code,
                self.close_window(win).code,
                self.post_json("/delete_env", {"eid": "copy"}).code,
            ],
            [200] * 6,
        )


if __name__ == "__main__":
    unittest.main()
