#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""
Contain the basic web request handlers that all other handlers derive from
"""

import asyncio
import json
import logging
import os
import re
import traceback
import http.client
import time
from collections.abc import Mapping

import tornado.escape
import tornado.web
import tornado.websocket

from visdom.server.server_state import StateAccessorsMixin
from visdom.server.workspace_manager import WorkspaceAuthError
from visdom.utils.server_utils import current_session_user
from visdom.utils.shared_utils import NanSafeEncoder

# POST endpoints that mutate environment state; viewers are denied these.
WRITE_ENDPOINTS = {
    "events",
    "update",
    "close",
    "delete_env",
    "save",
    "fork_env",
    "upload_env",
    "restore_run",
    # Viewers read alert rules over GET, which this does not block.
    "alerts",
}

FILL_ENDPOINTS = (WRITE_ENDPOINTS - {"close", "delete_env"}) | {"log", "hparams"}

# Methods that must not change server state, so they need no origin check.
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

# Sec-Fetch-Site values a browser sends for a request made by the visdom page
# itself ("same-origin") or typed by the user ("none").
TRUSTED_FETCH_SITES = {"same-origin", "none"}


def is_cross_site_request(request, get_changes_state=False):
    """True when a browser sent this request from another site's page.

    Non-browser clients send neither header and are not affected.
    """
    if request.method in SAFE_METHODS and not get_changes_state:
        return False
    fetch_site = request.headers.get("Sec-Fetch-Site")
    if fetch_site is not None:
        # Compares no host names, so it holds behind a reverse proxy too.
        return fetch_site not in TRUSTED_FETCH_SITES
    origin = request.headers.get("Origin")
    if origin is None:
        return False
    if origin == "null":
        return True
    # Older browsers send only Origin. Compare it with our own origin, taking
    # scheme, host and port from X-Forwarded-* when a proxy sets them.
    wanted = _parse_origin(origin)
    if wanted is None:
        return True
    scheme = _first_forwarded(request, "X-Forwarded-Proto") or request.protocol
    forwarded_port = _first_forwarded(request, "X-Forwarded-Port")
    ours = set()
    for host in (request.host, _first_forwarded(request, "X-Forwarded-Host")):
        own = _parse_origin("{0}://{1}".format(scheme, host), forwarded_port)
        if host and own is not None:
            ours.add(own)
    if wanted in ours:
        return False
    if any(wanted[1] == hostname for _, hostname, _ in ours):
        _warn_unmatched_proxy_origin(origin)
    return True


DEFAULT_PORTS = {"http": 80, "https": 443}


def _parse_origin(origin, port_if_missing=""):
    """``(scheme, hostname, port)`` of an origin, or None if malformed."""
    scheme, sep, authority = origin.lower().partition("://")
    if not sep or scheme not in DEFAULT_PORTS or not authority:
        return None
    if any(c in authority for c in "/?#@\\"):
        return None
    hostname, colon, port = authority.rpartition(":")
    if not colon or hostname.endswith(":") or "]" in port:
        hostname, port = authority, port_if_missing
    if not hostname:
        return None
    try:
        port = int(port) if port else DEFAULT_PORTS[scheme]
    except ValueError:
        return None
    return scheme, hostname, port


_warned_unmatched_proxy_origin = False


def _warn_unmatched_proxy_origin(origin):
    """Say once why a page on this server's own hostname was refused."""
    global _warned_unmatched_proxy_origin
    if _warned_unmatched_proxy_origin:
        return
    _warned_unmatched_proxy_origin = True
    logging.warning(
        "Refused a request from %s: the host name matches this server, but "
        "the scheme or port the browser used does not reach Visdom. If Visdom "
        "runs behind a proxy, have it pass them on, e.g. for nginx: "
        "proxy_set_header X-Forwarded-Proto $scheme; "
        "proxy_set_header X-Forwarded-Port $server_port;",
        origin,
    )


def _first_forwarded(request, header):
    """First value of a proxy header, which may list one entry per hop."""
    return request.headers.get(header, "").split(",")[0].strip().lower()


def build_cloud_context(slug, role):
    """Serialise the console context for the index template, or None when not in a workspace."""
    if not slug:
        return None
    payload = json.dumps({"slug": slug, "role": role})
    return payload.replace("</", "<\\/")


class WorkspaceScopedMixin:
    """Shared workspace resolution and state-binding for HTTP and socket handlers.

    ``resolve_workspace`` maps the request's X-Visdom-Workspace header plus its
    credential (the X-API-KEY header on the write path, or the ``session_token``
    cookie on the browser read path) to (workspace_id, role) via the gateway.

    ``bind_workspace`` then swaps the handler's ``server_state`` for that
    workspace's own one. Every accessor a handler reads through resolves against
    whichever state is bound, so the handler bodies need to know nothing about
    workspaces. Returns None (no binding) for ordinary keyless or local traffic,
    which leaves the server's own state in place.
    """

    workspace_id = None
    workspace_slug = None
    workspace_role = None

    @property
    def readonly(self):
        return self.workspace_role == "viewer" or super().readonly

    @property
    def workspace_manager(self):
        """The gateway resolver, carried on the state every handler is given.

        Passing it as a handler argument instead would mean every handler that
        overrides ``initialize`` with its own signature had to accept it.
        """
        return getattr(self._bound_state, "workspace_manager", None)

    @property
    def workspace_env_manager(self):
        return getattr(self._bound_state, "workspace_env_manager", None)

    @property
    def _bound_state(self):
        """The state this handler was given, if it was given one at all.

        A handler registered without one, such as the health endpoint, has no
        state to scope and no managers to find; it must not raise on the way to
        discovering that.
        """
        return getattr(self, "server_state", None)

    def resolve_workspace(self):
        asked = self._workspace_credential()
        if asked is None:
            return None
        method, credential, workspace_slug = asked
        return getattr(self.workspace_manager, method)(credential, workspace_slug)

    async def resolve_workspace_off_loop(self):
        asked = self._workspace_credential()
        if asked is None:
            return None
        return await self.workspace_manager.resolve_off_loop(*asked)

    def _workspace_credential(self):
        if self.workspace_manager is None:
            return None
        # Socket test doubles stand in a bare object for the request, and a
        # connection with no headers carries no workspace to resolve either way.
        headers = getattr(getattr(self, "request", None), "headers", None)
        if headers is None:
            return None
        workspace_slug = headers.get("X-Visdom-Workspace")
        if not workspace_slug:
            return None
        api_key = headers.get("X-API-KEY")
        session_token = self.get_cookie("session_token")
        if api_key:
            return "resolve", api_key, workspace_slug
        if session_token:
            return "resolve_session", session_token, workspace_slug
        raise WorkspaceAuthError(401, "Sign in to use this workspace.")

    def storage_refusal(self):
        if self.workspace_id is None or self.workspace_manager is None:
            return None
        return self.workspace_manager.storage_refusal(self.workspace_id)

    def bind_workspace(self, workspace_id, slug=None):
        self.workspace_id = workspace_id
        if self.workspace_env_manager is None:
            return
        if slug is None:
            # Socket test doubles have no request, hence the guard rather than
            # a direct attribute read.
            request = getattr(self, "request", None)
            if request is not None:
                slug = request.headers.get("X-Visdom-Workspace")
        self.server_state = self.workspace_env_manager.space(workspace_id, slug=slug)


class NosniffMixin:
    """Stop browsers from guessing another type than the one a response declares.

    Tornado calls ``set_default_headers`` again when it resets a response to
    report an error, so error pages carry the header too.
    """

    def set_default_headers(self):
        super().set_default_headers()
        self.set_header("X-Content-Type-Options", "nosniff")


class VisdomStaticFileHandler(NosniffMixin, tornado.web.StaticFileHandler):
    """Serve static files with ``nosniff`` and a dependable script type.

    With ``nosniff`` a browser refuses a script or stylesheet that is declared
    as anything else. Tornado takes the type from the operating system, and a
    Windows registry can map ``.js`` to ``text/plain``, so these are fixed here.
    """

    CONTENT_TYPES = {".js": "text/javascript", ".css": "text/css"}

    def get_content_type(self):
        extension = os.path.splitext(self.absolute_path)[1].lower()
        return self.CONTENT_TYPES.get(extension) or super().get_content_type()


class BaseWebSocketHandler(
    NosniffMixin,
    WorkspaceScopedMixin,
    StateAccessorsMixin,
    tornado.websocket.WebSocketHandler,
):
    """
    Implements any required overriden functionality from the basic tornado
    websocket handler. Also contains some shared logic for all WebSocketHandler
    classes.
    """

    def initialize(self, server_state=None):
        """Common initialization shared by WebSocket handlers."""
        self.server_state = server_state

    def get_current_user(self):
        """
        This method determines the self.current_user
        based the value of cookies that set in POST method
        at IndexHandler by self.set_secure_cookie
        """
        return current_session_user(self)

    def check_origin(self, origin):
        """Check the socket handshake like the HTTP handlers do."""
        return not is_cross_site_request(self.request, get_changes_state=True)

    def write_message(self, message, binary=False):
        try:
            return super().write_message(message, binary)
        except tornado.websocket.WebSocketClosedError:
            logging.debug("Dropped a message for a closed socket")
            return None

    async def get(self, *args, **kwargs):
        try:
            await self.resolve_workspace_off_loop()
        except WorkspaceAuthError:
            pass
        return await super().get(*args, **kwargs)


def _reason_phrase(text):
    """Return ``text`` as a reason phrase that is safe on the status line.

    A reason can name what the client sent: an env id, a window, a query.
    Depending on its version, Tornado sends other characters than ASCII as
    UTF-8 or replaces the whole phrase with "Unknown". So whitespace with a line
    break or a tab in it becomes one space, and anything else outside printable
    ASCII is escaped.
    """
    text = re.sub(
        r"\s+", lambda run: " " if re.search(r"[\t\n\v\f\r]", run[0]) else run[0], text
    )
    return re.sub(
        r"[^ -~]", lambda c: c[0].encode("unicode_escape").decode("ascii"), text
    )


class BaseHandler(
    NosniffMixin, WorkspaceScopedMixin, StateAccessorsMixin, tornado.web.RequestHandler
):
    """
    Implements any required overriden functionality from the basic tornado
    request handlers, and contains any convenient shared logic helpers.
    """

    def initialize(self, server_state=None):
        """Common initialization shared by most handlers.

        Stores the shared ``ServerState`` facade; the ``StateAccessorsMixin``
        exposes its fields as ``self.state``, ``self.env_path``, etc.
        Subclasses that need additional attributes should call
        ``super().initialize(server_state)`` and then set their own.

        The ``server_state`` parameter defaults to ``None`` so that handlers
        registered without initialization arguments (e.g. HealthHandler) still work;
        such handlers simply never touch the state accessors.
        """
        self.server_state = server_state

    def set_status(self, status_code, reason=None):
        """Set the status, with a reason that is safe on the status line."""
        if reason is not None:
            reason = _reason_phrase(reason)
        super().set_status(status_code, reason)

    def write_json(self, payload):
        """Answer with ``payload`` as a JSON body, typed and inert.

        ``self.write(a_dict)`` would already do this, but the endpoints that
        echo experiment data serialize through :class:`NanSafeEncoder` first,
        so a NaN metric reaches the client as ``null`` rather than as the
        ``NaN`` literal no JSON parser accepts. Handing the resulting *string*
        back to ``write`` would leave Tornado's default ``text/html`` on a body
        that repeats the caller's own query verbatim, which a browser is then
        free to render as a page — so the type is declared, ``nosniff`` stops
        it being guessed back to HTML, and the three characters that could open
        a tag are written as JSON escapes, which decode to the same string.
        """
        body = (
            json.dumps(payload, cls=NanSafeEncoder)
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
        )
        self.set_header("Content-Type", "application/json; charset=UTF-8")
        self.finish(body)

    def render(self, template_name, **kwargs):
        kwargs.setdefault(
            "cloud_context",
            build_cloud_context(self.workspace_slug, self.workspace_role),
        )
        return super().render(template_name, **kwargs)

    def write_text(self, body):
        """Answer with ``body`` as a plain-text body, typed and inert.

        The routes that answer with a bare identifier -- ``/update`` returns
        the window it updated, which the Python client hands back as the return
        value of ``vis.line()`` -- cannot wrap it in JSON without changing what
        every existing client reads off the wire. So the bytes stay exactly as
        they were and only the type is fixed: ``self.write(a_str)`` leaves
        Tornado's default ``text/html`` on a body that repeats an identifier
        the caller chose, which a browser is free to render as a page, and
        ``nosniff`` stops the declared type being guessed back to HTML.
        """
        self.set_header("Content-Type", "text/plain; charset=UTF-8")
        self.finish(body)

    def is_authorized(self):
        """Update access time and validate authentication for protected methods."""
        self.last_access = time.time()
        if self.login_enabled and not self.current_user:
            self.set_status(401)
            return False
        return True

    # True on handlers whose GET creates server-side state.
    get_changes_state = False

    def __init__(self, *request, **kwargs):
        self.include_host = False
        super(BaseHandler, self).__init__(*request, **kwargs)

    async def prepare(self):
        """Bind a workspace-authenticated request to its workspace's state slice.

        Engages only when the request carries the X-Visdom-Workspace header (set
        by the python client on the write path, or injected by nginx from the
        ``/vis/w/<slug>/`` path on the browser read path), so ordinary visdom
        traffic (health checks, keyless clients) is unaffected. Authenticates via
        either the X-API-KEY header (write path) or the ``session_token`` cookie
        (browser read path), denies writes for the viewer role, denies new data
        while the gateway says the workspace is out of storage, and re-points this
        handler's state/storage/subs/sources at that workspace's isolated space so
        all subsequent handler logic operates on that workspace's environments.
        """
        if is_cross_site_request(self.request, self.get_changes_state):
            self.set_status(403)
            self.finish({"error": "Cross-site requests are not allowed."})
            return
        if self.request.method == "POST" and "pending_posts" in self.settings:
            pending = self.settings["pending_posts"]
            if pending is None:  # A keep-alive connection during shutdown.
                raise tornado.web.HTTPError(503)
            task = asyncio.current_task()
            pending.add(task)
            task.add_done_callback(pending.discard)
        try:
            resolved = await self.resolve_workspace_off_loop()
        except WorkspaceAuthError as exc:
            self.set_status(exc.status_code)
            self.finish({"error": exc.message})
            return
        if resolved is None:
            return

        workspace_id, role = resolved
        self.workspace_slug = self.request.headers.get("X-Visdom-Workspace")
        self.workspace_role = role
        if role == "viewer" and self._writes():
            self.set_status(403)
            self.finish({"error": "Your role is read-only in this workspace."})
            return
        refusal = self.workspace_manager.storage_refusal(workspace_id)
        if refusal and self._writes(FILL_ENDPOINTS) and self.body_fills():
            self.set_status(402)
            self.finish({"error": refusal})
            return

        self.bind_workspace(workspace_id)

    def _writes(self, endpoints=WRITE_ENDPOINTS):
        endpoint = self.request.path.rstrip("/").rsplit("/", 1)[-1]
        return (
            self.request.method == "POST"
            and not self.path_args
            and endpoint in endpoints
            and self.body_writes()
        )

    def body_fills(self):
        """Whether this write can add data, for a handler whose path cannot say.

        A write that only removes is what lets a full workspace be cleaned up,
        which is why ``close`` and ``delete_env`` are left out of
        :data:`FILL_ENDPOINTS`. An endpoint that carries the operation in its
        body overrides this to exempt its removals the same way. Like
        :meth:`body_writes`, it decides on the request body alone, must not
        raise, and answers yes for a body it cannot read.
        """
        return True

    def body_writes(self):
        """Whether this POST's body asks for a change, for a handler whose path cannot say.

        Every other endpoint in :data:`WRITE_ENDPOINTS` is a write by virtue of
        being posted to at all, so the default answer is yes and the question
        never comes up. An endpoint that carries the operation in its body --
        ``/experiments/alerts`` reads with ``action: get`` and writes with the
        other two -- would otherwise have its reads refused for a viewer and for
        a workspace that is out of storage, which is the same read that answers
        from GET on the same handler.

        A handler overriding this answers for the body it is about to be given,
        before it has been given it, so it must decide on the request body alone
        and must not raise: a body it cannot read is not a read it can vouch
        for, and the safe answer there is the default one.
        """
        return True

    def get_current_user(self):
        """
        This method determines the self.current_user
        based the value of cookies that set in POST method
        at IndexHandler by self.set_secure_cookie
        """
        return current_session_user(self)

    def write_error(self, status_code, **kwargs):
        logging.error("ERROR: %s: %s" % (status_code, kwargs))
        if "exc_info" in kwargs:
            logging.info(
                "Traceback: {}".format(traceback.format_exception(*kwargs["exc_info"]))
            )
            show_details = self.settings.get("show_error_details", False)
            title = http.client.responses.get(status_code, "Unknown Error")
            logging.error("rendering error page")
            exc_info = kwargs["exc_info"]
            # exc_info is a tuple consisting of:
            # 1. The class of the Exception
            # 2. The actual Exception that was thrown
            # 3. The traceback object
            try:
                params = {
                    "error": exc_info[1] if show_details else None,
                    "trace_info": (
                        traceback.format_exception(*exc_info) if show_details else None
                    ),
                    "request": self.request.__dict__ if show_details else None,
                    "status_code": status_code,
                    "title": title,
                }
                self.render("error.html", **params)
                logging.error("rendering complete")
                return
            except Exception as e:
                logging.error(e)
            self.set_status(status_code)
            self.write(
                f"""
                <h1>{status_code} - {title}</h1>
                """
            )


# JSON permits only space, tab, line feed, and carriage return (RFC 8259).
# ``str.strip()`` also drops a non-breaking space and other Unicode spaces,
# which would turn a body of those into ``{}`` and let a write proceed.
_JSON_WHITESPACE = " \t\r\n"


def _decode_json_body(body, blank_body_reason=None, *, label="request body"):
    """Return a request body decoded into a dict of arguments.

    Shared by handlers whose bodies are JSON objects, so an empty body is read
    as an empty object and each handler decides on its own whether the arguments
    it needs are missing. Only JSON whitespace is trimmed, so a non-breaking
    space or any other Unicode space stays in the text and is rejected.
    Anything else that is not a JSON object is the caller's error: without
    this check, malformed JSON, a bare list, or nesting past the decoder's
    recursion limit would surface as an unhandled exception and a 500 rather
    than a 400 naming what was wrong with the request.

    ``blank_body_reason`` names the reason a blank body -- empty, or nothing
    but JSON whitespace once decoded -- is refused instead of read as an empty
    object. Routes such as ``/close`` and ``/socket_wrap`` pass it so an empty
    body is not accepted. Refusing the body here, where it is decoded, is what
    keeps what the guard refuses from ever differing from what the decoder
    would read.
    """
    if body is None:
        if blank_body_reason is not None:
            raise tornado.web.HTTPError(400, reason=blank_body_reason)
        return {}
    try:
        text = tornado.escape.to_basestring(body).strip(_JSON_WHITESPACE)
        if not text:
            if blank_body_reason is not None:
                raise tornado.web.HTTPError(400, reason=blank_body_reason)
            return {}
        args = tornado.escape.json_decode(text)
    except (ValueError, TypeError, RecursionError) as error:
        # A body nested past the recursion limit is as unreadable as one that
        # is not JSON at all; without the second catch it escaped the handler
        # and reached the client as a 500.
        raise tornado.web.HTTPError(
            400, reason=f"{label} must be valid JSON"
        ) from error
    if not isinstance(args, Mapping):
        raise tornado.web.HTTPError(400, reason=f"{label} must be an object")
    return args
