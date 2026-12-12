# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors

"""A single configured Visdom connection used only for compact reads."""

import json
import os
from threading import Lock
from urllib.parse import urlsplit

import requests

from visdom import _is_loopback, _KeySession, _login_password_digest
from visdom.experiments.read_views import MAX_BYTES, VERSION, VERSION_HEADER


class ReaderError(RuntimeError):
    """A configuration, access or data error suitable for a tool result."""


class Reader:
    routes = frozenset(
        (
            "experiments/search",
            "experiments/compare",
            "experiments/history",
            "env_state",
        )
    )
    options = {"timeout": (5, 30), "allow_redirects": False, "stream": True}

    def __init__(
        self,
        url="http://localhost:8097",
        *,
        api_key=None,
        workspace=None,
        username=None,
        password=None,
    ):
        parts = urlsplit(url)
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            raise ValueError(
                "VISDOM_MCP_URL must be an HTTP(S) base URL without embedded credentials, query or fragment"
            )
        if (
            bool(workspace) != bool(api_key)
            or bool(username) != bool(password)
            or (api_key and username)
        ):
            raise ValueError(
                "Configure either a workspace and API key or a username and password together"
            )
        if parts.hostname == "visdom.dev" and not api_key:
            raise ValueError("visdom.dev requires a workspace and its API key")
        if (
            (api_key or username)
            and parts.scheme != "https"
            and not _is_loopback(parts.hostname)
        ):
            raise ValueError("Credentials require HTTPS outside loopback")
        self.base = url.rstrip("/") + "/"
        self.workspace = workspace
        self.session = _KeySession()
        if api_key:
            self.session.headers.update(
                {"X-API-KEY": api_key, "X-Visdom-Workspace": workspace}
            )
        self.username = username
        self.password_hash = _login_password_digest(password) if password else None
        self._version_checked = False
        self._login_required = bool(username)
        self.lock = Lock()

    @classmethod
    def from_environment(cls):
        return cls(
            os.environ.get("VISDOM_MCP_URL", "http://localhost:8097"),
            api_key=os.environ.get("VISDOM_API_KEY"),
            workspace=os.environ.get("VISDOM_WORKSPACE"),
            username=os.environ.get("VISDOM_USERNAME"),
            password=os.environ.get("VISDOM_PASSWORD"),
        )

    @staticmethod
    def _check(response, stage):
        code = response.status_code
        if code == 200:
            return
        if 300 <= code < 400:
            raise ReaderError(
                "Visdom returned a redirect. Check the configured base URL."
            )
        if code in (400, 401, 403) and stage == "login":
            raise ReaderError(
                f"Visdom HTTP {code}. Visdom refused the username or password."
            )
        if code in (401, 403):
            raise ReaderError(
                f"Visdom HTTP {code}. Check credentials and workspace access."
            )
        if code == 404:
            hint = (
                "Check the base URL."
                if stage in ("health", "login")
                else "Check the workspace and requested ID."
            )
            raise ReaderError(f"Visdom HTTP 404. {hint}")
        if code == 422:
            raise ReaderError(
                "result_too_large: request fewer runs or a smaller result"
            )
        if code == 400:
            # Only the bounded error object from a configured Visdom endpoint is useful here.
            chunk = next(response.iter_content(2048), b"")
            try:
                reason = json.loads(chunk).get("error", "Invalid read arguments")
            except (ValueError, AttributeError):
                reason = "Invalid read arguments"
            raise ReaderError(f"Visdom HTTP 400. {reason}")
        raise ReaderError(f"Visdom HTTP {code} during {stage}")

    def _prepare(self):
        if not self._version_checked:
            with self.session.get(self.base + "health", **self.options) as response:
                self._check(response, "health")
                if response.headers.get(VERSION_HEADER) != VERSION:
                    raise ReaderError(
                        "Please upgrade the configured Visdom server to a version with compact reads"
                    )
            self._version_checked = True
        if self._login_required:
            with self.session.login(
                self.base, self.username, self.password_hash, **self.options
            ) as response:
                self._check(response, "login")
            self._login_required = False

    def _read_body(self, route, arguments):
        for attempt in range(2):
            self._prepare()
            with self.session.post(
                self.base + route,
                json={**arguments, "view": "summary"},
                **self.options,
            ) as response:
                if self.username and response.status_code == 401:
                    self._login_required = True
                    if attempt == 0:
                        continue
                self._check(response, "read")
                if response.headers.get(VERSION_HEADER) != VERSION:
                    raise ReaderError(
                        "Visdom did not confirm a compact read. Check the server version."
                    )
                if (
                    self.workspace
                    and response.headers.get("X-Visdom-Workspace") != self.workspace
                ):
                    raise ReaderError(
                        "Visdom did not confirm the configured workspace."
                    )
                body = bytearray()
                for chunk in response.iter_content(16384):
                    if len(body) + len(chunk) > MAX_BYTES:
                        raise ReaderError("Visdom response exceeds 64 KiB")
                    body.extend(chunk)
                return body

    def read(self, route, arguments):
        if route not in self.routes:
            raise ValueError("Unsupported Visdom read")
        with self.lock:
            try:
                body = self._read_body(route, arguments)
            except requests.RequestException as error:
                raise ReaderError(
                    "Visdom connection failed. Check the base URL and network."
                ) from error
        try:
            data = json.loads(body)
        except (ValueError, UnicodeError) as error:
            raise ReaderError("Visdom returned invalid JSON") from error
        if not isinstance(data, dict):
            raise ReaderError("Visdom returned an unsupported read response")
        return data

    def close(self):
        self.session.close()
