# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Opt-in, persistent local dashboards for Python clients."""

import asyncio
import errno
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import quote
import webbrowser

from requests import Request

_HOST = "127.0.0.1"
_STARTUP_TIMEOUT = 60
_BUSY = 75


def _root():
    return Path.home() / ".visdom" / "autostart"


def _directory(port, base_url):
    # A shared home must not give two hosts the same lock or saved plots.
    # Keep hostnames out of paths, including separators and reserved names.
    host = sha256(os.fsencode(socket.gethostname())).hexdigest()[:16]
    # Keep the store stable even if Tornado picks a different port next time.
    # Preserve case even on case-insensitive filesystems and bound path length.
    suffix = "-" + sha256(base_url.encode("utf-8")).hexdigest() if base_url else ""
    return _root() / f"host-{host}" / f"{port}{suffix}"


def _get(port, path, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    conn = HTTPConnection(_HOST, port, timeout=remaining)
    try:
        conn.connect()
        sock = conn.sock

        # Socket timeouts limit the gap between reads. A streaming listener
        # could otherwise hold the probe open indefinitely by trickling bytes.
        def expire():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        timer = threading.Timer(deadline - time.monotonic(), expire)
        timer.daemon = True
        timer.start()
        try:
            conn.request("GET", path)
            with conn.getresponse() as response:
                return response.read(8192) if response.status == 200 else b""
        finally:
            timer.cancel()
    finally:
        conn.close()


def _is_visdom(port, base_url, deadline=float("inf")):
    # Public markers check compatibility only. Require a live local
    # registration as well before reusing any listener.
    deadline = min(deadline, time.monotonic() + 1)
    try:
        health = _get(port, base_url + "/health", deadline)
        if json.loads(health) != {"status": "ok"}:
            return False
        page = _get(port, base_url + "/", deadline).lower()
    except (OSError, HTTPException, ValueError, RecursionError):
        return False
    if b"<title>visdom login</title>" in page:
        raise ConnectionError(
            "Visdom requires login. Connect with username and password."
        )
    if b"<title>visdom</title>" not in page or b"js/main.js" not in page:
        return False
    try:
        with _listener_path(port, base_url).open("rb") as marker:
            # Multiple probes must never lock one another out on a stale file.
            # Windows byte locks deny reads, even its read locks are exclusive.
            if os.name == "nt":
                try:
                    marker.read(1)
                except PermissionError:
                    return True
                return False
            return not _try_lock(marker, shared=True)
    except (OSError, RuntimeError):
        return False


def _listener_path(port, base_url):
    # Match the exact prefix even if the server's route matches another URL.
    store = _directory(port, base_url)
    directory = store.parent / "listeners"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        info = directory.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError(f"Visdom needs a private directory: {directory}")
    return directory / store.name


def _register_listener(port, base_url=""):
    """Register this host, bound port and base URL while the server runs."""
    marker = _listener_path(port, base_url).open("a+b")
    try:
        if os.name == "nt":
            if not marker.tell():
                marker.write(b"\0")
            marker.seek(0)
        if not _try_lock(marker):
            raise OSError(f"Visdom port {port} is already registered")
        return marker
    except BaseException:
        marker.close()
        raise


def _try_lock(file, *, shared=False):
    """Try to take a lock without blocking the startup deadline."""
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            fcntl.flock(file, mode | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EAGAIN):
            raise
        return False
    return True


def _launch(port, base_url, directory, launch_id):
    # No inherited terminal or output pipes: a short script can exit while
    # its dashboard stays up. Only its own client can write to the stop pipe.
    with (directory / "server.log").open("ab") as log:
        return subprocess.Popen(
            [sys.executable, "-m", "visdom._local_server", str(port), base_url],
            shell=False,
            env={**os.environ, "_VISDOM_LAUNCH_ID": launch_id},
            cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=log,
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )


def _terminate(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    process.stdin.close()


class _OwnedServer:
    def __init__(self, process, directory, pid):
        self.process = process
        self.pid = pid
        self.log = directory / "server.log"
        self.owner = os.getpid()
        self._stop_lock = threading.Lock()

    def stop(self):
        # A forked training worker inherits the pipe, not ownership.
        if self.owner != os.getpid():
            return
        with self._stop_lock:
            pipe = self.process.stdin
            if not pipe.closed:
                try:
                    with pipe:
                        pipe.write(b"s")
                except BrokenPipeError:
                    pass
        try:
            status = self.process.wait(timeout=30)
        except subprocess.TimeoutExpired as exc:
            # Never kill a live server in the middle of its final save.
            raise TimeoutError(
                f"Visdom is still shutting down. Retry stop_server() or check {self.log}"
            ) from exc
        if status:
            raise RuntimeError(f"Visdom exited with status {status}. See {self.log}")


def ensure_running(port, base_url):
    """Return the actual port and a stop handle only for a new server."""
    from visdom.server.run_server import valid_port

    port = valid_port(port)
    if base_url:
        # Discovery, Tornado routes and client POSTs must agree on the path.
        # Preparing a request checks URL normalization without sending it.
        path = Request("GET", f"http://{_HOST}{base_url}/").prepare().path_url
        if path != base_url + "/" or quote(base_url, safe="/%:@!&',;=") != base_url:
            raise ValueError(
                "Use a literal base_url path without dot segments for autostart. "
                "Encode special characters with uppercase escapes, e.g. '/lab%20one'."
            )
    deadline = time.monotonic() + _STARTUP_TIMEOUT
    if _is_visdom(port, base_url, deadline):
        return port, None

    directory = _directory(port, base_url)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    ready = directory / "port"
    process = None
    waited = False
    try:
        while True:
            if process is None:
                # The competing starter may have exited before publishing a port.
                with (directory / "lock").open("a+b") as lock:
                    launch = _try_lock(lock)
                    if launch:
                        ready.unlink(missing_ok=True)
                if launch:
                    if waited and _is_visdom(port, base_url, deadline):
                        return port, None
                    # A virtual environment may launch a separate interpreter.
                    # Its PID can differ from the process we wait on.
                    launch_id = secrets.token_hex(16)
                    process = _launch(port, base_url, directory, launch_id)
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for Visdom. See {directory / 'server.log'}"
                )
            if process is not None:
                status = process.poll()
                if status == 0 and _is_visdom(port, base_url, deadline):
                    # A manual dashboard won the preferred port during startup.
                    process.stdin.close()
                    return port, None
                if status == _BUSY:
                    process.stdin.close()
                    process = None
                elif status is not None:
                    raise RuntimeError(
                        f"Visdom failed to start. See {directory / 'server.log'}"
                    )
            try:
                pid, actual, started = ready.read_text().split()
                pid, actual = int(pid), int(actual)
            except (FileNotFoundError, ValueError):
                pass
            else:
                # A competing child can publish its port before ours exits.
                # The file is for discovery only, never for signalling a PID.
                if (process is None or launch_id == started) and _is_visdom(
                    actual, base_url, deadline
                ):
                    if process is None:
                        return actual, None
                    return actual, _OwnedServer(process, directory, pid)
            waited = True
            time.sleep(0.05)
    except BaseException:
        if process is not None:
            _terminate(process)
        raise


def show_dashboard(url, open_browser, server):
    detail = f" (server PID {server.pid})" if server else ""
    print(f"Visdom dashboard: {url}{detail}", flush=True)
    if open_browser:
        if sys.platform.startswith("linux") and not (
            os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        ):
            return  # A text browser would take over the training terminal.
        try:
            webbrowser.open(url)
        except (webbrowser.Error, OSError):
            # A browser is optional on headless machines. The URL still works.
            pass


def _serve(port, base_url):
    from visdom.server.run_server import download_scripts, start_server

    launch_id = os.environ.pop("_VISDOM_LAUNCH_ID")
    directory = _directory(port, base_url)
    ready = directory / "port"

    def listening(actual):
        # Cancelling _serve on its own loop runs the normal storage drain on
        # Windows too. EOF means the launching script has exited, so keep serving.
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        # Choose before publishing the fallback. Another client may attach
        # as soon as the port file appears, so never retire it after that.
        if actual != port and _is_visdom(port, base_url):
            task.cancel()
            return

        def watch():
            if os.read(0, 1) == b"s":
                loop.call_soon_threadsafe(task.cancel)

        threading.Thread(target=watch, daemon=True).start()
        ready.write_text(f"{os.getpid()} {actual} {launch_id}")

    with (directory / "lock").open("a+b") as lock:
        if not _try_lock(lock):
            sys.exit(_BUSY)
        # Separate stores still write the same browser assets. The parent
        # bounds startup, including time spent waiting for another download.
        with (_root() / "assets.lock").open("a+b") as assets:
            while not _try_lock(assets):
                time.sleep(0.05)
            download_scripts(strict=True)
        try:
            start_server(
                port=port,
                base_url=base_url,
                bind_local=True,
                env_path=str(directory),
                print_func=listening,
                _autostart=True,
            )
        finally:
            ready.unlink(missing_ok=True)


if __name__ == "__main__":
    _serve(int(sys.argv[1]), sys.argv[2])
