#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""The command line that starts the server, and the asset fetch behind it.

``run_server.main`` is the only place several policies live: what counts as a
port, how ``-base_url`` is normalised, and how credentials are taken from the
environment instead of a prompt. It ends in a blocking ``start_server``, so
every test here patches that out and asserts on the arguments it was handed.

``build.download_scripts`` is exercised with a fake opener. The point is the URL
table, the subdirectory routing and the ``version.built`` cache stamp -- never
the network, so both the urllib opener and ``requests.get`` are replaced.
"""

import argparse
import asyncio
import logging
import os
import signal
import stat
import time
from unittest import mock
from urllib.error import HTTPError, URLError

import pytest
import requests

import visdom
from visdom.server import build, run_server
from visdom.server.run_server import MAX_PORT, PortValidationError, valid_port

pytestmark = pytest.mark.unit


# -- Port validation ----------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        ("1", 1),
        ("8097", 8097),
        (str(MAX_PORT), MAX_PORT),
        (8097, 8097),
        (MAX_PORT, MAX_PORT),
        (" 8097 ", 8097),
    ],
)
def test_a_port_in_range_is_returned_as_an_int(value, expected):
    assert valid_port(value) == expected


@pytest.mark.parametrize("value", [0, -1, MAX_PORT + 1, "0", "-1", "70000"])
def test_a_port_outside_the_range_is_rejected(value):
    """Port 0 is excluded on purpose -- browsers refuse it with ERR_UNSAFE_PORT."""
    with pytest.raises(PortValidationError) as excinfo:
        valid_port(value)
    assert "between 1 and {0}".format(MAX_PORT) in str(excinfo.value)


@pytest.mark.parametrize("value", ["abc", "", None, [], "8097.0"])
def test_a_port_that_is_not_a_whole_number_is_rejected(value):
    with pytest.raises(PortValidationError) as excinfo:
        valid_port(value)
    assert "must be an integer" in str(excinfo.value)


@pytest.mark.parametrize("value", [True, False, 8097.0, 1.5])
def test_bools_and_floats_are_rejected_before_int_coercion(value):
    """``int(True)`` is 1 and ``int(8097.0)`` is 8097; neither is a port a user meant."""
    with pytest.raises(PortValidationError):
        valid_port(value)


def test_the_error_is_both_a_value_error_and_an_argparse_error():
    """argparse keeps the custom message; programmatic callers still see ValueError."""
    error = PortValidationError("boom")
    assert isinstance(error, ValueError)
    assert isinstance(error, argparse.ArgumentTypeError)


# -- main(): argument handling -------------------------------------------------


@pytest.fixture
def started(monkeypatch, tmp_path):
    """Run ``main()`` with a given argv and capture ``start_server``'s kwargs."""
    captured = {}

    def fake_start_server(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(run_server, "start_server", fake_start_server)

    def run(*argv):
        args = ["visdom", "-env_path", str(tmp_path)] + list(argv)
        monkeypatch.setattr("sys.argv", args)
        run_server.main()
        return captured

    return run


@pytest.fixture(autouse=True)
def restore_root_log_level():
    """``main()`` sets the root level globally; put it back for the next test."""
    previous = logging.getLogger().level
    yield
    logging.getLogger().setLevel(previous)


def test_the_default_base_url_becomes_an_empty_prefix(started):
    """Routes append their own leading slash, so the default must not add one."""
    assert started()["base_url"] == ""


def test_an_explicit_base_url_is_passed_through(started):
    assert started("-base_url", "/visdom")["base_url"] == "/visdom"


def test_a_base_url_without_a_leading_slash_is_refused(started):
    with pytest.raises(AssertionError):
        started("-base_url", "visdom")


def test_a_base_url_with_a_trailing_slash_is_refused(started):
    with pytest.raises(AssertionError):
        started("-base_url", "/visdom/")


def test_the_port_reaches_the_server_as_an_int(started):
    assert started("-port", "8123")["port"] == 8123


def test_an_invalid_port_stops_the_command(started):
    with pytest.raises(SystemExit) as excinfo:
        started("-port", "0")
    assert excinfo.value.code == 2


def test_the_switch_flags_default_to_off(started):
    kwargs = started()
    assert kwargs["readonly"] is False
    assert kwargs["bind_local"] is False
    assert kwargs["eager_data_loading"] is False
    assert kwargs["use_frontend_client_polling"] is False
    assert kwargs["user_credential"] is None


def test_the_switch_flags_are_forwarded(started):
    kwargs = started(
        "-readonly",
        "-bind_local",
        "-eager_data_loading",
        "-use_frontend_client_polling",
    )
    assert kwargs["readonly"] is True
    assert kwargs["bind_local"] is True
    assert kwargs["eager_data_loading"] is True
    assert kwargs["use_frontend_client_polling"] is True


def test_the_internal_port_is_off_unless_given(started):
    assert started()["internal_port"] is None


def test_the_internal_port_and_its_certificate_are_forwarded(started):
    kwargs = started(
        "-internal_port",
        "8098",
        "-internal_ssl_certfile",
        "internal.crt",
        "-internal_ssl_keyfile",
        "internal.key",
    )
    assert kwargs["internal_port"] == 8098
    assert kwargs["internal_ssl_certfile"] == "internal.crt"
    assert kwargs["internal_ssl_keyfile"] == "internal.key"


def test_the_internal_port_without_a_certificate_stops_the_command(started):
    with pytest.raises(SystemExit) as excinfo:
        started("-internal_port", "8098")
    assert excinfo.value.code == 2


def test_the_internal_port_is_never_served_in_the_clear():
    with pytest.raises(ValueError):
        run_server.start_server(internal_port=8098)


def test_the_ssl_pair_is_forwarded(started):
    kwargs = started("-ssl_certfile", "cert.pem", "-ssl_keyfile", "key.pem")
    assert (kwargs["ssl_certfile"], kwargs["ssl_keyfile"]) == ("cert.pem", "key.pem")


@pytest.mark.parametrize("flag", ["-ssl_certfile", "-ssl_keyfile"])
def test_half_an_ssl_pair_stops_the_command(started, flag):
    with pytest.raises(SystemExit) as excinfo:
        started(flag, "only.pem")
    assert excinfo.value.code == 2


@pytest.mark.parametrize("value,expected", [("DEBUG", 10), ("20", 20), ("WARNING", 30)])
def test_the_logging_level_accepts_a_name_or_a_number(started, value, expected):
    started("-logging_level", value)
    assert logging.getLogger().level == expected


def test_an_unknown_logging_level_is_reported(started):
    with pytest.raises(KeyError):
        started("-logging_level", "CHATTY")


# -- main(): credentials from the environment ---------------------------------


@pytest.fixture
def env_login(monkeypatch, started):
    """``-enable_login`` reading credentials from the environment, cookie stubbed."""
    cookies = []
    monkeypatch.setattr(run_server, "set_cookie", lambda value: cookies.append(value))
    monkeypatch.setenv("VISDOM_USE_ENV_CREDENTIALS", "1")

    def run(*argv):
        return started("-enable_login", "-force_new_cookie", *argv), cookies

    return run


def test_env_credentials_are_hashed_before_they_are_stored(env_login, monkeypatch):
    """The password is never handed to the Application in the clear."""
    monkeypatch.setenv("VISDOM_USERNAME", "admin")
    monkeypatch.setenv("VISDOM_PASSWORD", "hunter2")
    monkeypatch.setenv("VISDOM_COOKIE", "cookie-value")
    kwargs, _ = env_login()
    credential = kwargs["user_credential"]
    assert credential["username"] == "admin"
    assert "hunter2" not in credential["password"]


def test_the_cookie_is_taken_from_the_environment_too(env_login, monkeypatch):
    monkeypatch.setenv("VISDOM_USERNAME", "admin")
    monkeypatch.setenv("VISDOM_PASSWORD", "hunter2")
    monkeypatch.setenv("VISDOM_COOKIE", "cookie-value")
    _, cookies = env_login()
    assert cookies == ["cookie-value"]


@pytest.mark.parametrize("missing", ["VISDOM_USERNAME", "VISDOM_PASSWORD"])
def test_half_a_credential_pair_stops_the_command(env_login, monkeypatch, missing):
    monkeypatch.setenv("VISDOM_USERNAME", "admin")
    monkeypatch.setenv("VISDOM_PASSWORD", "hunter2")
    monkeypatch.setenv("VISDOM_COOKIE", "cookie-value")
    monkeypatch.delenv(missing)
    with pytest.raises(SystemExit) as excinfo:
        env_login()
    assert excinfo.value.code == 1


def test_a_missing_cookie_variable_stops_the_command(env_login, monkeypatch):
    """Without a cookie there is nothing to sign sessions with, so it is fatal."""
    monkeypatch.setenv("VISDOM_USERNAME", "admin")
    monkeypatch.setenv("VISDOM_PASSWORD", "hunter2")
    monkeypatch.delenv("VISDOM_COOKIE", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        env_login()
    assert excinfo.value.code == 1


# -- start_server(): SSL material ---------------------------------------------


def test_a_missing_certificate_is_reported_before_the_port_is_bound(tmp_path):
    keyfile = tmp_path / "key.pem"
    keyfile.write_text("key")
    with pytest.raises(FileNotFoundError) as excinfo:
        run_server.start_server(
            env_path=str(tmp_path),
            ssl_certfile=str(tmp_path / "absent.pem"),
            ssl_keyfile=str(keyfile),
        )
    assert "certificate" in str(excinfo.value)


def test_a_missing_key_is_reported_too(tmp_path):
    certfile = tmp_path / "cert.pem"
    certfile.write_text("cert")
    with pytest.raises(FileNotFoundError) as excinfo:
        run_server.start_server(
            env_path=str(tmp_path),
            ssl_certfile=str(certfile),
            ssl_keyfile=str(tmp_path / "absent.pem"),
        )
    assert "key" in str(excinfo.value)


@pytest.mark.parametrize("present", ["ssl_certfile", "ssl_keyfile"])
def test_half_an_ssl_pair_is_refused_rather_than_served_in_the_clear(tmp_path, present):
    """``main`` rejects this at the command line; ``start_server`` is also a
    public entry point, and there half a pair used to mean "no TLS" -- so the
    server bound the port and quietly listened on plain HTTP where the caller
    had asked for HTTPS.

    Asserted against ``_build_ssl_context`` rather than ``start_server``: it is
    the function that has to refuse, and without the guard ``start_server``
    would not raise at all, it would serve.
    """
    pem = tmp_path / "material.pem"
    pem.write_text("material")
    paths = {"ssl_certfile": None, "ssl_keyfile": None}
    paths[present] = str(pem)
    with pytest.raises(ValueError) as excinfo:
        run_server._build_ssl_context(**paths)
    assert "together" in str(excinfo.value)


def test_no_ssl_material_at_all_is_still_plain_http():
    """Neither path set is the ordinary no-TLS case, not a misconfiguration."""
    assert run_server._build_ssl_context(None, None) is None


# -- _install_stop_handlers() -------------------------------------------------


def test_the_loop_handles_both_signals_on_the_main_thread():
    """The graceful path: the callback runs on the loop, so the drain is an
    ordinary awaited shutdown rather than something racing interpreter exit."""
    installed = {}

    class FakeLoop:
        def add_signal_handler(self, sig, cb):
            installed[sig] = cb

    async def go():
        stop = asyncio.Event()
        run_server._install_stop_handlers(stop)
        return stop

    with mock.patch("asyncio.get_running_loop", return_value=FakeLoop()):
        stop = asyncio.run(go())

    assert set(installed) == {signal.SIGINT, signal.SIGTERM}
    installed[signal.SIGTERM]()
    assert stop.is_set()


def test_sigterm_falls_back_to_the_exit_handler_when_the_loop_cannot_take_it():
    """Windows has no ``add_signal_handler``; SystemExit still lets ``atexit``
    save."""
    handlers = {}

    class FakeLoop:
        def add_signal_handler(self, sig, cb):
            raise NotImplementedError

    async def go():
        run_server._install_stop_handlers(asyncio.Event())

    with mock.patch("asyncio.get_running_loop", return_value=FakeLoop()):
        with mock.patch("signal.signal", handlers.__setitem__):
            asyncio.run(go())

    # ``asyncio.run`` installs its own SIGINT handler, so only SIGTERM is ours.
    assert handlers[signal.SIGTERM] is run_server._exit_cleanly


def test_a_server_on_a_worker_thread_warns_that_sigterm_will_not_drain(caplog):
    """Neither API works off the main thread -- CPython only delivers signals to
    the main thread -- so SIGTERM keeps its default disposition and kills the
    process before the storage drain. Swallowing that left the operator with a
    silent data-loss window; the warning is the whole fix."""

    class FakeLoop:
        def add_signal_handler(self, sig, cb):
            raise RuntimeError("not the main thread")

    def refuse(sig, handler):
        raise ValueError("signal only works in main thread")

    async def go():
        run_server._install_stop_handlers(asyncio.Event())

    with mock.patch("asyncio.get_running_loop", return_value=FakeLoop()):
        with mock.patch("signal.signal", refuse):
            with caplog.at_level(logging.WARNING):
                asyncio.run(go())

    assert "main thread" in caplog.text
    assert "SIGTERM" in caplog.text


def test_exit_cleanly_raises_system_exit_so_atexit_runs():
    with pytest.raises(SystemExit) as excinfo:
        run_server._exit_cleanly(signal.SIGTERM, None)
    assert excinfo.value.code == 0


# -- build.download_scripts() --------------------------------------------------


class FakeOpener:
    """Stands in for the urllib opener, recording what would have been fetched."""

    def __init__(self, failures=None, bodies=None):
        self.requested = []
        self.open_calls = []
        self.failures = failures or {}
        self.bodies = bodies or {}

    def open(self, req, timeout=None):
        url = req.get_full_url()
        self.requested.append(url)
        self.open_calls.append((url, timeout))
        if url in self.failures:
            raise self.failures[url]
        body = self.bodies.get(url, b"asset-bytes")
        return body if isinstance(body, _FakeResponse) else _FakeResponse(body)


class _FakeResponse:
    def __init__(
        self,
        body,
        on_chunk=None,
        headers=None,
        max_chunk_size=None,
        delay=0,
        status_code=200,
    ):
        self._body = body
        self._offset = 0
        self._on_chunk = on_chunk
        self.headers = headers or {}
        self._max_chunk_size = max_chunk_size
        self._delay = delay
        self.status_code = status_code
        self.read_calls = 0
        self.read1_calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *_exc_info):
        return False

    def getcode(self):
        return self.status_code

    def read(self, chunk_size):
        self.read_calls += 1
        return self._read_chunk(chunk_size)

    def read1(self, chunk_size):
        self.read1_calls += 1
        return self._read_chunk(chunk_size)

    def _read_chunk(self, chunk_size):
        if self._delay:
            time.sleep(self._delay)
        if self._on_chunk is not None:
            self._on_chunk()
        if self._max_chunk_size is not None:
            chunk_size = min(chunk_size, self._max_chunk_size)
        chunk = self._body[self._offset : self._offset + chunk_size]
        self._offset += len(chunk)
        return chunk


class _MathjaxResponse:
    """What ``requests.get`` returns for the MathJax bundle."""

    def __init__(
        self,
        content=b"mathjax",
        status_code=200,
        on_chunk=None,
        delay=0,
        headers=None,
        without_read1=False,
        close_socket_after_body=False,
        read_error=None,
    ):
        self.content = content
        self.status_code = status_code
        self.headers = headers or {}
        self._on_chunk = on_chunk
        self._delay = delay
        self._close_socket_after_body = close_socket_after_body
        self._read_error = read_error
        self._offset = 0
        self.iter_chunk_sizes = []
        self.read1_chunk_sizes = []
        self.decode_content_values = []
        self.socket = _FakeSocket()
        self.sock = self.socket
        self.raw = self
        self._connection = self
        if without_read1:
            self.read1 = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc_info):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            response = requests.Response()
            response.status_code = self.status_code
            raise requests.exceptions.HTTPError(
                "HTTP {}".format(self.status_code), response=response
            )

    def read1(self, chunk_size, decode_content=False):
        self.read1_chunk_sizes.append(chunk_size)
        self.decode_content_values.append(decode_content)
        if self._delay:
            wait = min(self._delay, self.socket.timeout)
            time.sleep(wait)
            if wait < self._delay:
                raise requests.exceptions.Timeout("read timed out")
        if self._read_error is not None:
            raise self._read_error
        if self._on_chunk is not None:
            self._on_chunk()
        chunk = self.content[self._offset : self._offset + chunk_size]
        self._offset += len(chunk)
        if self._close_socket_after_body and self._offset == len(self.content):
            self.socket.close()
        return chunk

    def tell(self):
        return self._offset

    def iter_content(self, chunk_size):
        self.iter_chunk_sizes.append(chunk_size)
        if self._read_error is not None:
            raise self._read_error
        for offset in range(0, len(self.content), chunk_size):
            if self._delay:
                time.sleep(self._delay)
            if self._on_chunk is not None:
                self._on_chunk()
            chunk = self.content[offset : offset + chunk_size]
            self._offset += len(chunk)
            yield chunk


class _FakeSocket:
    def __init__(self):
        self.timeout = build._DOWNLOAD_TIMEOUT_SECONDS
        self.timeouts = []
        self.closed = False

    def settimeout(self, timeout):
        if self.closed:
            raise OSError(9, "Bad file descriptor")
        self.timeout = timeout
        self.timeouts.append(timeout)

    def fileno(self):
        return -1 if self.closed else 1

    def close(self):
        self.closed = True


@pytest.fixture
def offline_downloads(monkeypatch):
    """Replace both fetch paths -- urllib for assets, requests for MathJax."""
    monkeypatch.setattr(visdom, "__version__", "9.9.9")
    mathjax = []
    mathjax_responses = {}
    handlers = []

    def install(opener):
        def fake_build_opener(handler):
            handlers.append(handler)
            return opener

        monkeypatch.setattr(build.request, "build_opener", fake_build_opener)
        monkeypatch.setattr(build.request, "install_opener", lambda _opener: None)

        def fake_requests_get(url, **kwargs):
            mathjax.append((url, kwargs))
            response = mathjax_responses.get(url, _MathjaxResponse())
            if isinstance(response, Exception):
                raise response
            return response

        monkeypatch.setattr("requests.get", fake_requests_get)
        return handlers

    install.mathjax = mathjax
    install.mathjax_responses = mathjax_responses
    return install


def _run_download(offline_downloads, install_dir, failures=None):
    opener = FakeOpener(failures=failures)
    handlers = offline_downloads(opener)
    build.download_scripts(install_dir=str(install_dir))
    return opener, handlers


def test_every_asset_is_fetched_over_https_from_a_known_host(
    offline_downloads, tmp_path
):
    opener, _ = _run_download(offline_downloads, tmp_path)
    hosts = {url.split("/")[2] for url in opener.requested}
    assert all(url.startswith("https://") for url in opener.requested)
    assert hosts == {"unpkg.com", "cdn.plot.ly", "d3js.org"}


def test_assets_are_filed_by_extension(offline_downloads, tmp_path):
    """Each asset lands in the directory its extension implies.

    Nothing in the current list is extensionless, so the ``fonts/`` fallback in
    ``build.download_scripts`` only ever makes the directory and leaves it empty.
    """
    _run_download(offline_downloads, tmp_path)
    static = tmp_path / "static"
    assert (static / "js" / "plotly-plotly.min.js").exists()
    assert (static / "js" / "sjcl.js").exists()
    assert (static / "js" / "layout-bin-packer.js.map").exists()
    assert (static / "js" / "layout_bin_packer.js").exists()
    assert (static / "js" / "d3.v3.min.js").exists()
    assert (static / "js" / "d3-selection-multi.v1.js").exists()
    assert (static / "js" / "saveSvgAsPng.js").exists()
    assert (static / "css" / "react-resizable-styles.css").exists()
    assert (static / "css" / "react-grid-layout-styles.css").exists()
    assert (static / "fonts").is_dir()
    assert list((static / "fonts").iterdir()) == []


def test_the_mathjax_bundle_is_fetched_into_its_versioned_path(
    offline_downloads, tmp_path
):
    _run_download(offline_downloads, tmp_path)
    bundle = tmp_path / "static" / "js" / "mathjax" / "3.2.2" / "es5" / "tex-mml-svg.js"
    assert bundle.exists()
    assert offline_downloads.mathjax


def test_an_empty_cached_mathjax_bundle_is_refetched(offline_downloads, tmp_path):
    bundle = tmp_path / "static" / "js" / "mathjax" / "3.2.2" / "es5" / "tex-mml-svg.js"
    bundle.parent.mkdir(parents=True)
    bundle.write_bytes(b"")

    _run_download(offline_downloads, tmp_path)

    assert bundle.read_bytes() == b"mathjax"
    assert len(offline_downloads.mathjax) == 1


def test_an_empty_cached_urllib_asset_is_refetched_with_matching_build_stamp(
    offline_downloads, tmp_path
):
    _run_download(offline_downloads, tmp_path)
    target = tmp_path / "static" / "js" / "plotly-plotly.min.js"
    target.write_bytes(b"")

    opener, _ = _run_download(offline_downloads, tmp_path)

    assert opener.requested == ["https://cdn.plot.ly/plotly-3.7.0.min.js"]
    assert target.read_bytes() == b"asset-bytes"


def test_the_build_stamp_records_the_installed_version(offline_downloads, tmp_path):
    """The stamp is the version plus a fingerprint of the asset list.

    Editing the list of files to fetch changes the fingerprint, so a checkout
    that gained an asset refetches instead of trusting the version alone.
    """
    _run_download(offline_downloads, tmp_path)
    stamp = (tmp_path / "static" / "version.built").read_text().strip()
    version, _, assets_hash = stamp.partition(":")

    assert version == "9.9.9"
    assert len(assets_hash) == 64


def test_a_second_run_downloads_nothing(offline_downloads, tmp_path):
    """The stamp plus the files on disk is what keeps `visdom` startup offline."""
    _run_download(offline_downloads, tmp_path)
    mathjax_call_count = len(offline_downloads.mathjax)
    opener, _ = _run_download(offline_downloads, tmp_path)
    assert opener.requested == []
    assert opener.open_calls == []
    assert len(offline_downloads.mathjax) == mathjax_call_count


def test_every_network_download_uses_the_configured_timeout(
    offline_downloads, tmp_path
):
    opener, _ = _run_download(offline_downloads, tmp_path)

    assert opener.open_calls
    assert all(
        timeout == build._DOWNLOAD_TIMEOUT_SECONDS for _, timeout in opener.open_calls
    )
    assert offline_downloads.mathjax
    assert all(
        kwargs["timeout"] == build._DOWNLOAD_TIMEOUT_SECONDS
        for _, kwargs in offline_downloads.mathjax
    )
    assert all(kwargs["stream"] is True for _, kwargs in offline_downloads.mathjax)


def test_valid_downloads_replace_assets_atomically(
    offline_downloads, monkeypatch, tmp_path
):
    original_replace = os.replace
    replacements = []

    def checked_replace(source, target):
        assert os.path.samefile(os.path.dirname(source), os.path.dirname(target))
        assert os.path.isfile(source)
        replacements.append((source, target))
        original_replace(source, target)

    monkeypatch.setattr(build.os, "replace", checked_replace)
    opener, _ = _run_download(offline_downloads, tmp_path)

    assert len(replacements) == len(opener.requested) + len(offline_downloads.mathjax)
    assert all(os.path.isfile(target) for _, target in replacements)
    assert not list(tmp_path.rglob("*.tmp"))
    assert (
        tmp_path / "static" / "js" / "plotly-plotly.min.js"
    ).read_bytes() == b"asset-bytes"
    assert (
        tmp_path / "static" / "js" / "mathjax" / "3.2.2" / "es5" / "tex-mml-svg.js"
    ).read_bytes() == b"mathjax"


def test_failed_atomic_replace_cleans_temp_file_and_preserves_asset(
    offline_downloads, monkeypatch, tmp_path, caplog
):
    target = tmp_path / "static" / "js" / "plotly-plotly.min.js"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing-valid-asset")
    (tmp_path / "static" / "version.built").write_text("stale")
    opener = FakeOpener()
    offline_downloads(opener)
    original_replace = os.replace

    def fail_replace(source, destination):
        if (
            os.path.samefile(destination, target)
            if os.path.exists(destination)
            else False
        ):
            raise OSError("disk error")
        original_replace(source, destination)

    monkeypatch.setattr(build.os, "replace", fail_replace)
    with caplog.at_level(logging.WARNING):
        build.download_scripts(install_dir=str(tmp_path))

    assert "Could not safely install downloaded asset" in caplog.text
    assert target.read_bytes() == b"existing-valid-asset"
    assert (tmp_path / "static" / "version.built").read_text() == "stale"
    assert not list(tmp_path.rglob("*.tmp"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits are not portable")
def test_replacing_an_asset_preserves_its_existing_mode(offline_downloads, tmp_path):
    target = tmp_path / "static" / "js" / "plotly-plotly.min.js"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing-valid-asset")
    target.chmod(0o640)
    (tmp_path / "static" / "version.built").write_text("stale")

    _run_download(offline_downloads, tmp_path)

    assert stat.S_IMODE(target.stat().st_mode) == 0o640


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits are not portable")
def test_new_assets_use_the_process_umask(offline_downloads, tmp_path):
    previous_umask = os.umask(0o022)
    try:
        _run_download(offline_downloads, tmp_path)
        observed_umask = os.umask(0)
        os.umask(observed_umask)
    finally:
        os.umask(previous_umask)

    target = tmp_path / "static" / "js" / "plotly-plotly.min.js"
    assert observed_umask == 0o022
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def test_a_stale_stamp_forces_a_refetch(offline_downloads, tmp_path):
    _run_download(offline_downloads, tmp_path)
    (tmp_path / "static" / "version.built").write_text("0.0.1")
    opener, _ = _run_download(offline_downloads, tmp_path)
    assert opener.requested
    assert (
        (tmp_path / "static" / "version.built").read_text().strip().startswith("9.9.9:")
    )


@pytest.mark.parametrize(
    "error",
    [
        HTTPError("https://d3js.org/d3-selection-multi.v1.js", 404, "nf", {}, None),
        URLError("offline"),
    ],
)
def test_a_failed_download_warns_and_preserves_existing_asset(
    offline_downloads, tmp_path, caplog, error
):
    """A failed fetch logs a warning and retains an existing valid asset."""
    url = "https://d3js.org/d3-selection-multi.v1.js"
    target = tmp_path / "static" / "js" / "d3-selection-multi.v1.js"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing-valid-asset")
    (tmp_path / "static" / "version.built").write_text("stale")
    opener = FakeOpener(failures={url: error})
    offline_downloads(opener)

    with caplog.at_level(logging.WARNING):
        build.download_scripts(install_dir=str(tmp_path))

    if isinstance(error, HTTPError):
        assert "HTTP 404" in caplog.text
    else:
        assert "Unable to download" in caplog.text
    assert url in opener.requested
    assert target.read_bytes() == b"existing-valid-asset"
    assert (tmp_path / "static" / "version.built").read_text() == "stale"
    assert not list(tmp_path.rglob("*.tmp"))


def test_a_failed_download_for_an_empty_cached_asset_raises(
    offline_downloads, tmp_path
):
    url = "https://d3js.org/d3-selection-multi.v1.js"
    target = tmp_path / "static" / "js" / "d3-selection-multi.v1.js"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"")
    (tmp_path / "static" / "version.built").write_text("stale")
    opener = FakeOpener(failures={url: URLError("offline")})
    offline_downloads(opener)

    with pytest.raises(RuntimeError, match="Unable to download"):
        build.download_scripts(install_dir=str(tmp_path))

    assert target.read_bytes() == b""
    assert (tmp_path / "static" / "version.built").read_text() == "stale"
    assert not list(tmp_path.rglob("*.tmp"))


def test_a_urllib_timeout_has_an_actionable_error(offline_downloads, tmp_path):
    url = "https://d3js.org/d3-selection-multi.v1.js"
    error = URLError(TimeoutError("timed out"))
    opener = FakeOpener(failures={url: error})
    offline_downloads(opener)

    with pytest.raises(
        RuntimeError,
        match="timed out after {} seconds".format(build._DOWNLOAD_TIMEOUT_SECONDS),
    ):
        build.download_scripts(install_dir=str(tmp_path))

    target = tmp_path / "static" / "js" / "d3-selection-multi.v1.js"
    assert not target.exists()
    assert not list(tmp_path.rglob("*.tmp"))


def test_a_non_2xx_mathjax_response_raises_without_writing_an_asset(
    offline_downloads, tmp_path
):
    url = "https://cdnjs.cloudflare.com/ajax/libs/mathjax/3.2.2/" "es5/tex-mml-svg.js"
    offline_downloads.mathjax_responses[url] = _MathjaxResponse(
        content=b"error body", status_code=503
    )

    with pytest.raises(RuntimeError, match="HTTP 503"):
        _run_download(offline_downloads, tmp_path)

    target = tmp_path / "static" / "js" / "mathjax" / "3.2.2" / "es5" / "tex-mml-svg.js"
    assert not target.exists()
    assert not list(tmp_path.rglob("*.tmp"))


def test_urllib_partial_content_is_rejected_without_replacing_asset(
    offline_downloads, tmp_path, caplog
):
    url = "https://cdn.plot.ly/plotly-3.7.0.min.js"
    target = tmp_path / "static" / "js" / "plotly-plotly.min.js"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing-valid-asset")
    (tmp_path / "static" / "version.built").write_text("stale")
    response = _FakeResponse(
        b"partialJS",
        headers={"Content-Range": "bytes 0-8/100", "Content-Length": "9"},
        status_code=206,
    )
    offline_downloads(FakeOpener(bodies={url: response}))

    with caplog.at_level(logging.WARNING):
        build.download_scripts(install_dir=str(tmp_path))

    assert "expected HTTP 200" in caplog.text
    assert target.read_bytes() == b"existing-valid-asset"
    assert (tmp_path / "static" / "version.built").read_text() == "stale"
    assert not list(tmp_path.rglob("*.tmp"))


def test_mathjax_partial_content_is_rejected_without_replacing_asset(
    offline_downloads, monkeypatch, tmp_path
):
    _run_download(offline_downloads, tmp_path)
    url = "https://cdnjs.cloudflare.com/ajax/libs/mathjax/3.2.2/" "es5/tex-mml-svg.js"
    target = tmp_path / "static" / "js" / "mathjax" / "3.2.2" / "es5" / "tex-mml-svg.js"
    target.write_bytes(b"existing-valid-asset")
    (tmp_path / "static" / "version.built").write_text("stale")
    monkeypatch.setattr(build.os.path, "getsize", lambda _path: 0)
    offline_downloads.mathjax_responses[url] = _MathjaxResponse(
        content=b"partialJS",
        status_code=206,
        headers={"Content-Range": "bytes 0-8/100", "Content-Length": "9"},
    )

    with pytest.raises(RuntimeError, match="expected HTTP 200"):
        _run_download(offline_downloads, tmp_path)

    assert target.read_bytes() == b"existing-valid-asset"
    assert (tmp_path / "static" / "version.built").read_text() == "stale"
    assert not list(tmp_path.rglob("*.tmp"))


def test_a_closed_mathjax_socket_does_not_prevent_installing_the_full_asset(
    offline_downloads, tmp_path
):
    url = "https://cdnjs.cloudflare.com/ajax/libs/mathjax/3.2.2/" "es5/tex-mml-svg.js"
    content = b"complete MathJax asset"
    response = _MathjaxResponse(content=content, close_socket_after_body=True)
    offline_downloads.mathjax_responses[url] = response

    _run_download(offline_downloads, tmp_path)

    target = tmp_path / "static" / "js" / "mathjax" / "3.2.2" / "es5" / "tex-mml-svg.js"
    assert target.read_bytes() == content
    assert response.socket.closed


def test_a_short_read1less_mathjax_response_preserves_the_existing_asset(
    offline_downloads, monkeypatch, tmp_path
):
    url = "https://cdnjs.cloudflare.com/ajax/libs/mathjax/3.2.2/" "es5/tex-mml-svg.js"
    response = _MathjaxResponse(
        content=b"short",
        headers={"Content-Length": "10"},
        without_read1=True,
    )
    offline_downloads.mathjax_responses[url] = response
    target = tmp_path / "static" / "js" / "mathjax" / "3.2.2" / "es5" / "tex-mml-svg.js"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing-valid-asset")
    (tmp_path / "static" / "version.built").write_text("stale")
    monkeypatch.setattr(build.os.path, "getsize", lambda _path: 0)

    with pytest.raises(RuntimeError, match="Content-Length declared 10 bytes"):
        _run_download(offline_downloads, tmp_path)

    assert response.iter_chunk_sizes == [build._MATHJAX_CHUNK_SIZE]
    assert target.read_bytes() == b"existing-valid-asset"
    assert (tmp_path / "static" / "version.built").read_text() == "stale"
    assert not list(tmp_path.rglob("*.tmp"))


@pytest.mark.parametrize("without_read1", [False, True])
def test_non_timeout_mathjax_request_errors_are_not_classified_as_deadlines(
    offline_downloads, monkeypatch, tmp_path, without_read1
):
    monkeypatch.setattr(build, "_DOWNLOAD_TOTAL_TIMEOUT_SECONDS", 0.18)
    url = "https://cdnjs.cloudflare.com/ajax/libs/mathjax/3.2.2/" "es5/tex-mml-svg.js"
    offline_downloads.mathjax_responses[url] = _MathjaxResponse(
        without_read1=without_read1,
        read_error=requests.exceptions.ConnectionError("connection reset"),
    )

    with pytest.raises(RuntimeError, match="Unable to download.*connection reset"):
        _run_download(offline_downloads, tmp_path)


def test_a_mathjax_timeout_has_an_actionable_error(offline_downloads, tmp_path):
    url = "https://cdnjs.cloudflare.com/ajax/libs/mathjax/3.2.2/" "es5/tex-mml-svg.js"
    offline_downloads.mathjax_responses[url] = requests.exceptions.Timeout("timed out")

    with pytest.raises(
        RuntimeError,
        match="timed out after {} seconds".format(build._DOWNLOAD_TIMEOUT_SECONDS),
    ):
        _run_download(offline_downloads, tmp_path)


def test_an_empty_response_does_not_replace_an_existing_asset(
    offline_downloads, tmp_path, caplog
):
    url = "https://cdn.plot.ly/plotly-3.7.0.min.js"
    target = tmp_path / "static" / "js" / "plotly-plotly.min.js"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing-valid-asset")
    (tmp_path / "static" / "version.built").write_text("stale")
    opener = FakeOpener(bodies={url: b""})
    offline_downloads(opener)

    with caplog.at_level(logging.WARNING):
        build.download_scripts(install_dir=str(tmp_path))

    assert "empty response" in caplog.text
    assert target.read_bytes() == b"existing-valid-asset"
    assert (tmp_path / "static" / "version.built").read_text() == "stale"
    assert not list(tmp_path.rglob("*.tmp"))


def test_an_empty_mathjax_response_does_not_leave_an_asset(offline_downloads, tmp_path):
    url = "https://cdnjs.cloudflare.com/ajax/libs/mathjax/3.2.2/" "es5/tex-mml-svg.js"
    offline_downloads.mathjax_responses[url] = _MathjaxResponse(content=b"")

    with pytest.raises(RuntimeError, match="empty response"):
        _run_download(offline_downloads, tmp_path)

    target = tmp_path / "static" / "js" / "mathjax" / "3.2.2" / "es5" / "tex-mml-svg.js"
    assert not target.exists()
    assert not list(tmp_path.rglob("*.tmp"))


def test_an_oversized_urllib_response_preserves_existing_asset(
    offline_downloads, monkeypatch, tmp_path, caplog
):
    monkeypatch.setattr(build, "_MAX_ASSET_BYTES", 16)
    url = "https://cdn.plot.ly/plotly-3.7.0.min.js"
    target = tmp_path / "static" / "js" / "plotly-plotly.min.js"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing-valid-asset")
    (tmp_path / "static" / "version.built").write_text("stale")
    opener = FakeOpener(bodies={url: _FakeResponse(b"x" * 17)})
    offline_downloads(opener)

    with caplog.at_level(logging.WARNING):
        build.download_scripts(install_dir=str(tmp_path))

    assert "exceeds the maximum size" in caplog.text
    assert target.read_bytes() == b"existing-valid-asset"
    assert (tmp_path / "static" / "version.built").read_text() == "stale"
    assert not list(tmp_path.rglob("*.tmp"))


def test_an_oversized_mathjax_response_leaves_no_asset(
    offline_downloads, monkeypatch, tmp_path
):
    monkeypatch.setattr(build, "_MAX_ASSET_BYTES", 16)
    url = "https://cdnjs.cloudflare.com/ajax/libs/mathjax/3.2.2/" "es5/tex-mml-svg.js"
    offline_downloads.mathjax_responses[url] = _MathjaxResponse(content=b"x" * 17)

    with pytest.raises(RuntimeError, match="exceeds the maximum size"):
        _run_download(offline_downloads, tmp_path)

    target = tmp_path / "static" / "js" / "mathjax" / "3.2.2" / "es5" / "tex-mml-svg.js"
    assert not target.exists()
    assert not list(tmp_path.rglob("*.tmp"))


def test_a_slow_urllib_response_exceeding_the_deadline_preserves_asset(
    offline_downloads, monkeypatch, tmp_path, caplog
):
    clock = [0.0]
    monkeypatch.setattr(build.time, "monotonic", lambda: clock[0])

    def exceed_deadline():
        clock[0] = build._DOWNLOAD_TOTAL_TIMEOUT_SECONDS + 1

    url = "https://cdn.plot.ly/plotly-3.7.0.min.js"
    target = tmp_path / "static" / "js" / "plotly-plotly.min.js"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing-valid-asset")
    (tmp_path / "static" / "version.built").write_text("stale")
    opener = FakeOpener(bodies={url: _FakeResponse(b"asset", on_chunk=exceed_deadline)})
    offline_downloads(opener)

    with caplog.at_level(logging.WARNING):
        build.download_scripts(install_dir=str(tmp_path))

    assert "total deadline" in caplog.text
    assert target.read_bytes() == b"existing-valid-asset"
    assert (tmp_path / "static" / "version.built").read_text() == "stale"
    assert not list(tmp_path.rglob("*.tmp"))


def test_a_slow_mathjax_response_exceeding_the_deadline_keeps_empty_cache(
    offline_downloads, monkeypatch, tmp_path
):
    clock = [0.0]
    monkeypatch.setattr(build.time, "monotonic", lambda: clock[0])

    def exceed_deadline():
        clock[0] = build._DOWNLOAD_TOTAL_TIMEOUT_SECONDS + 1

    url = "https://cdnjs.cloudflare.com/ajax/libs/mathjax/3.2.2/" "es5/tex-mml-svg.js"
    offline_downloads.mathjax_responses[url] = _MathjaxResponse(
        content=b"mathjax", on_chunk=exceed_deadline
    )
    target = tmp_path / "static" / "js" / "mathjax" / "3.2.2" / "es5" / "tex-mml-svg.js"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"")

    with pytest.raises(RuntimeError, match="total deadline"):
        _run_download(offline_downloads, tmp_path)

    assert target.read_bytes() == b""
    assert not list(tmp_path.rglob("*.tmp"))


def test_slow_trickled_urllib_chunks_observe_the_total_deadline(
    offline_downloads, monkeypatch, tmp_path, caplog
):
    monkeypatch.setattr(build, "_DOWNLOAD_TOTAL_TIMEOUT_SECONDS", 0.18)
    url = "https://cdn.plot.ly/plotly-3.7.0.min.js"
    target = tmp_path / "static" / "js" / "plotly-plotly.min.js"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing-valid-asset")
    (tmp_path / "static" / "version.built").write_text("stale")
    response = _FakeResponse(b"x" * 40, max_chunk_size=1, delay=0.05)
    opener = FakeOpener(bodies={url: response})
    offline_downloads(opener)

    started = time.monotonic()
    with caplog.at_level(logging.WARNING):
        build.download_scripts(install_dir=str(tmp_path))
    elapsed = time.monotonic() - started

    assert "total deadline" in caplog.text
    assert 0.18 <= elapsed < 1.5
    assert response.read1_calls > 0
    assert response.read_calls == 0
    assert response._offset < len(response._body)
    assert target.read_bytes() == b"existing-valid-asset"
    assert (tmp_path / "static" / "version.built").read_text() == "stale"
    assert not list(tmp_path.rglob("*.tmp"))


def test_slow_trickled_mathjax_chunks_observe_the_total_deadline(
    offline_downloads, monkeypatch, tmp_path
):
    monkeypatch.setattr(build, "_DOWNLOAD_TOTAL_TIMEOUT_SECONDS", 0.18)
    url = "https://cdnjs.cloudflare.com/ajax/libs/mathjax/3.2.2/" "es5/tex-mml-svg.js"
    response = _MathjaxResponse(
        content=b"x" * (build._MATHJAX_CHUNK_SIZE * 8), delay=0.05
    )
    offline_downloads.mathjax_responses[url] = response
    target = tmp_path / "static" / "js" / "mathjax" / "3.2.2" / "es5" / "tex-mml-svg.js"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"")

    started = time.monotonic()
    with pytest.raises(RuntimeError, match="total deadline"):
        _run_download(offline_downloads, tmp_path)
    elapsed = time.monotonic() - started

    assert 0.18 <= elapsed < 1.5
    assert response.read1_chunk_sizes
    assert all(size == build._MATHJAX_CHUNK_SIZE for size in response.read1_chunk_sizes)
    assert all(response.decode_content_values)
    assert response.socket.timeouts[-1] < build._DOWNLOAD_TIMEOUT_SECONDS
    assert response._offset < len(response.content)
    assert target.read_bytes() == b""
    assert not (tmp_path / "static" / "version.built").exists()
    assert not list(tmp_path.rglob("*.tmp"))


def test_content_length_truncation_preserves_asset_and_does_not_write_stamp(
    offline_downloads, tmp_path, caplog
):
    url = "https://cdn.plot.ly/plotly-3.7.0.min.js"
    target = tmp_path / "static" / "js" / "plotly-plotly.min.js"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing-valid-asset")
    (tmp_path / "static" / "version.built").write_text("stale")
    response = _FakeResponse(b"short", headers={"Content-Length": "10"})
    opener = FakeOpener(bodies={url: response})
    offline_downloads(opener)

    with caplog.at_level(logging.WARNING):
        build.download_scripts(install_dir=str(tmp_path))

    assert "Content-Length declared 10 bytes" in caplog.text
    assert target.read_bytes() == b"existing-valid-asset"
    assert (tmp_path / "static" / "version.built").read_text() == "stale"
    assert not list(tmp_path.rglob("*.tmp"))


def test_chunked_urllib_response_ignores_content_length(offline_downloads, tmp_path):
    url = "https://cdn.plot.ly/plotly-3.7.0.min.js"
    response = _FakeResponse(
        b"chunked body",
        headers={
            "Content-Length": "100",
            "Transfer-Encoding": "gzip, chunked",
        },
    )
    opener = FakeOpener(bodies={url: response})
    offline_downloads(opener)

    build.download_scripts(install_dir=str(tmp_path))

    target = tmp_path / "static" / "js" / "plotly-plotly.min.js"
    assert target.read_bytes() == b"chunked body"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Content-Length": "invalid"},
        {"Content-Length": "-1"},
    ],
)
def test_missing_invalid_or_negative_content_length_is_ignored(headers):
    response = _FakeResponse(b"body", headers=headers)

    assert b"".join(build._urllib_response_chunks(response)) == b"body"


def test_urllib_chunk_reader_falls_back_when_read1_is_unavailable():
    class ReadOnlyResponse:
        headers = {}

        def __init__(self):
            self.remaining = b"body"

        def read(self, _chunk_size):
            body, self.remaining = self.remaining, b""
            return body

    assert b"".join(build._urllib_response_chunks(ReadOnlyResponse())) == b"body"


def test_proxies_are_passed_to_the_opener(offline_downloads, tmp_path):
    handlers = offline_downloads(FakeOpener())
    build.download_scripts(
        proxies={"http": "http://proxy:3128"}, install_dir=str(tmp_path)
    )
    assert isinstance(handlers[0], build.request.ProxyHandler)


def test_the_static_tree_is_created_when_it_is_missing(offline_downloads, tmp_path):
    target = tmp_path / "fresh" / "install"
    _run_download(offline_downloads, target)
    for sub in ("js", "css", "fonts"):
        assert os.path.isdir(target / "static" / sub)


def test_idle_eviction_is_off_unless_given(started):
    assert started()["env_idle_seconds"] == 0


def test_idle_eviction_period_is_forwarded(started):
    assert started("-env_idle_seconds", "600")["env_idle_seconds"] == 600


@pytest.mark.parametrize("value", ["-1", "5"])
def test_a_negative_or_too_short_idle_period_stops_the_command(started, value):
    with pytest.raises(SystemExit) as excinfo:
        started("-env_idle_seconds", value)
    assert excinfo.value.code == 2


@pytest.mark.parametrize("option", ["max_poll_queue_bytes", "max_poll_queue_messages"])
def test_poll_queue_limits_are_opt_in(started, option):
    assert started()[option] == 0
    assert started("-" + option, "4096")[option] == 4096
    with pytest.raises(SystemExit) as excinfo:
        started("-" + option, "-1")
    assert excinfo.value.code == 2


def test_serve_allows_in_memory_env_path_none(caplog, monkeypatch):
    """_serve(env_path=None) logs cleanly and shuts down without TypeError."""
    fake_app = mock.MagicMock()
    fake_server = mock.MagicMock()
    fake_socket = mock.MagicMock()
    fake_socket.getsockname.return_value = ("127.0.0.1", 8097)

    monkeypatch.setattr(
        run_server, "Application", mock.MagicMock(return_value=fake_app)
    )
    monkeypatch.setattr(
        run_server.tornado.httpserver,
        "HTTPServer",
        mock.MagicMock(return_value=fake_server),
    )
    monkeypatch.setattr(
        run_server.tornado.netutil,
        "bind_sockets",
        mock.MagicMock(return_value=[fake_socket]),
    )
    monkeypatch.setattr(run_server, "_install_stop_handlers", lambda stop: stop.set())

    with caplog.at_level(logging.INFO):
        asyncio.run(
            run_server._serve(
                port=0,
                hostname="localhost",
                base_url="",
                env_path=None,
                readonly=False,
                print_func=lambda _port: None,
                user_credential=None,
                use_frontend_client_polling=False,
                bind_local=True,
                eager_data_loading=False,
                ssl_ctx=None,
                save_interval=0,
                save_threshold=0,
            )
        )

    assert any(
        "Working directory: None (in-memory)" in r.message for r in caplog.records
    )
    fake_server.stop.assert_called_once()
    fake_app.shutdown_storage.assert_called_once()
