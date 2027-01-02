# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors

"""A single configured Visdom connection used only for compact reads."""

import json
import os
from threading import Lock
from urllib.parse import urlsplit

import requests

from visdom import _is_loopback, _KeySession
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
        if bool(workspace) != bool(api_key):
            raise ValueError("Set VISDOM_WORKSPACE and VISDOM_API_KEY together")
        local = _is_loopback(parts.hostname)
        if not local:
            if not api_key:
                raise ValueError(
                    "Remote Visdom requires VISDOM_WORKSPACE and VISDOM_API_KEY"
                )
            if parts.scheme != "https":
                raise ValueError("Credentials require HTTPS outside loopback")
        self.base = url.rstrip("/") + "/"
        self.workspace = workspace
        self.session = _KeySession()
        if local:
            # A loopback key must stay on this machine even without NO_PROXY.
            self.session.trust_env = False
            # Requests also ignores custom CA bundles when trust_env is false.
            self.session.verify = (
                os.environ.get("REQUESTS_CA_BUNDLE")
                or os.environ.get("CURL_CA_BUNDLE")
                or True
            )
        # Never sign in implicitly via .netrc on a hosted connection.
        self.session.auth = lambda request: request
        if api_key:
            self.session.headers.update(
                {"X-API-KEY": api_key, "X-Visdom-Workspace": workspace}
            )
        self._version_checked = False
        self.lock = Lock()

    @classmethod
    def from_environment(cls):
        if os.environ.get("VISDOM_USERNAME") or os.environ.get("VISDOM_PASSWORD"):
            raise ValueError(
                "Visdom MCP does not support password login. "
                "Unset VISDOM_USERNAME and VISDOM_PASSWORD in the MCP process."
            )
        return cls(
            os.environ.get("VISDOM_MCP_URL", "http://localhost:8097"),
            api_key=os.environ.get("VISDOM_API_KEY"),
            workspace=os.environ.get("VISDOM_WORKSPACE"),
        )

    def _check(self, response, stage):
        code = response.status_code
        if code == 200:
            return
        if 300 <= code < 400:
            raise ReaderError(
                "Visdom returned a redirect. Check the configured base URL."
            )
        if code in (401, 403):
            hint = (
                "Check the API key and workspace access."
                if self.workspace
                else "Visdom MCP does not support password login."
            )
            raise ReaderError(f"Visdom HTTP {code}. {hint}")
        if code == 404:
            hint = (
                "Check the base URL."
                if stage == "health"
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

    def _read_body(self, route, arguments):
        if not self._version_checked:
            with self.session.get(self.base + "health", **self.options) as response:
                self._check(response, "health")
                if response.headers.get(VERSION_HEADER) != VERSION:
                    raise ReaderError(
                        "Please upgrade the configured Visdom server to a version with compact reads"
                    )
            self._version_checked = True

        with self.session.post(
            self.base + route,
            json={**arguments, "view": "summary"},
            **self.options,
        ) as response:
            self._check(response, "read")
            if response.headers.get(VERSION_HEADER) != VERSION:
                raise ReaderError(
                    "Visdom did not confirm a compact read. Check the server version."
                )
            if (
                self.workspace
                and response.headers.get("X-Visdom-Workspace") != self.workspace
            ):
                raise ReaderError("Visdom did not confirm the configured workspace.")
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
