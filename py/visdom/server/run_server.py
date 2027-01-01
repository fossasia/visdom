#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""
Provides simple entrypoints to set up and run the main visdom server.
"""

import asyncio
import atexit
import argparse
import getpass
import hashlib
import logging
import os
import signal
import ssl
import sys
import errno
import socket
import tornado.httpserver
import tornado.netutil
from visdom.server.app import Application
from visdom.server import webhooks
from visdom.server.defaults import (
    DEFAULT_BASE_URL,
    DEFAULT_ENV_PATH,
    DEFAULT_HOSTNAME,
    DEFAULT_PORT,
    DEFAULT_ENV_IDLE_SECONDS,
    MIN_ENV_IDLE_SECONDS,
    DEFAULT_SAVE_INTERVAL,
    DEFAULT_SAVE_THRESHOLD,
)
from visdom.server.build import download_scripts
from visdom.utils.server_utils import hash_password, set_cookie

MAX_PORT = 65535


class PortValidationError(ValueError, argparse.ArgumentTypeError):
    """Validation error for port values that work for argparse and callers."""


def valid_port(value):
    """
    Validate that the port is an integer in the range [1, 65535].
    Note: Port 0 is excluded for HTTP/browser use because browsers block it
    with `ERR_UNSAFE_PORT`.
    It raises PortValidationError so argparse preserves the custom message when
    used as a `type=` argument, while programmatic callers can still treat it
    as a ValueError.
    """
    if isinstance(value, (bool, float)):
        raise PortValidationError(f"Port must be an integer, got: '{value}'")
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise PortValidationError(f"Port must be an integer, got: '{value}'")
    if not (1 <= port <= MAX_PORT):
        raise PortValidationError(f"Port must be between 1 and {MAX_PORT}, got: {port}")
    return port


def _exit_cleanly(signum, frame):
    """Turn a termination signal into a normal interpreter shutdown.

    Python's default disposition for SIGTERM ends the process outright, so the
    ``atexit`` save never runs and ``docker stop`` discards every unsaved
    environment. Raising SystemExit instead unwinds and lets that handler fire.
    """
    sys.exit(0)


def start_server(
    port=DEFAULT_PORT,
    hostname=DEFAULT_HOSTNAME,
    base_url=DEFAULT_BASE_URL,
    env_path=DEFAULT_ENV_PATH,
    readonly=False,
    print_func=None,
    user_credential=None,
    use_frontend_client_polling=False,
    bind_local=False,
    eager_data_loading=False,
    ssl_certfile=None,
    ssl_keyfile=None,
    save_interval=DEFAULT_SAVE_INTERVAL,
    save_threshold=DEFAULT_SAVE_THRESHOLD,
    internal_port=None,
    internal_ssl_certfile=None,
    internal_ssl_keyfile=None,
    env_idle_seconds=DEFAULT_ENV_IDLE_SECONDS,
    *,
    max_poll_queue_bytes=0,
    max_poll_queue_messages=0,
    allow_webhooks=False,
    webhook_hosts=(),
    allow_local_webhooks=False,
):
    logging.info("Server started")
    # Reading the certificate before anything is constructed keeps a bad path
    # from leaving a storage worker and an open port behind.
    ssl_ctx = _build_ssl_context(ssl_certfile, ssl_keyfile)
    internal_ssl_ctx = _build_internal_ssl_context(
        internal_port, internal_ssl_certfile, internal_ssl_keyfile
    )
    asyncio.run(
        _serve(
            port=port,
            hostname=hostname,
            base_url=base_url,
            env_path=env_path,
            readonly=readonly,
            print_func=print_func,
            user_credential=user_credential,
            use_frontend_client_polling=use_frontend_client_polling,
            bind_local=bind_local,
            eager_data_loading=eager_data_loading,
            ssl_ctx=ssl_ctx,
            save_interval=save_interval,
            save_threshold=save_threshold,
            env_idle_seconds=env_idle_seconds,
            max_poll_queue_bytes=max_poll_queue_bytes,
            max_poll_queue_messages=max_poll_queue_messages,
            internal_port=internal_port,
            internal_ssl_ctx=internal_ssl_ctx,
            allow_webhooks=allow_webhooks,
            webhook_hosts=webhook_hosts,
            allow_local_webhooks=allow_local_webhooks,
        )
    )


def _build_internal_ssl_context(internal_port, certfile, keyfile):
    if internal_port is None:
        return None
    if not (certfile and keyfile):
        raise ValueError(
            "the internal port is only served over TLS: pass "
            "internal_ssl_certfile and internal_ssl_keyfile"
        )
    return _build_ssl_context(certfile, keyfile)


def _build_ssl_context(ssl_certfile, ssl_keyfile):
    """Load the certificate pair, or return ``None`` when TLS is not configured.

    Half a pair is a configuration error, not "TLS off". ``main`` already
    rejects it at the command line, but ``start_server`` takes the two paths as
    independent arguments, so a direct caller that sets only one would otherwise
    get a plain ``HTTPServer`` advertising ``http`` -- serving in the clear
    exactly where it asked for TLS.
    """
    if bool(ssl_certfile) != bool(ssl_keyfile):
        raise ValueError("ssl_certfile and ssl_keyfile must be provided together")
    if not (ssl_certfile and ssl_keyfile):
        return None
    if not os.path.isfile(ssl_certfile):
        raise FileNotFoundError(f"SSL certificate file not found: {ssl_certfile}")
    if not os.path.isfile(ssl_keyfile):
        raise FileNotFoundError(f"SSL key file not found: {ssl_keyfile}")
    ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ssl_ctx.load_cert_chain(ssl_certfile, ssl_keyfile)
    logging.info("SSL enabled")
    return ssl_ctx


def _install_stop_handlers(stop):
    """Ask for a graceful stop on SIGINT/SIGTERM, falling back to SystemExit.

    ``loop.add_signal_handler`` runs the callback *on* the loop, so the drain
    below is an ordinary awaited shutdown rather than something racing an
    interpreter teardown. It is POSIX-and-main-thread only, hence the fallback
    to the old ``signal.signal`` behaviour everywhere else -- Windows, and any
    caller running the server from a worker thread.

    Off the main thread neither API is available: ``signal.signal`` is itself
    main-thread-only and raises ``ValueError``. Nothing here can install a
    handler in that case -- CPython only delivers signals to the main thread --
    so the remaining job is to say so. SIGTERM keeps its default disposition,
    which ends the process without unwinding, so the ``atexit`` drain never runs
    and whatever the storage worker still had queued is lost. A caller that
    embeds the server in a thread has to install ``_exit_cleanly`` (or its own
    handler) from the main thread *before* starting that thread.
    """
    loop = asyncio.get_running_loop()
    for signame in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, signame, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, stop.set)
            continue
        except (NotImplementedError, RuntimeError, ValueError):
            pass
        if sig != getattr(signal, "SIGTERM", None):
            continue
        try:
            signal.signal(sig, _exit_cleanly)
        except ValueError:
            logging.warning(
                "Could not install a SIGTERM handler: the server is not running "
                "on the main thread. SIGTERM will terminate the process without "
                "saving queued environment writes. Install a handler from the "
                "main thread before starting the server thread, or stop the "
                "server from the main thread instead of signalling it."
            )


async def _serve(
    port,
    hostname,
    base_url,
    env_path,
    readonly,
    print_func,
    user_credential,
    use_frontend_client_polling,
    bind_local,
    eager_data_loading,
    ssl_ctx,
    save_interval,
    save_threshold,
    internal_port=None,
    internal_ssl_ctx=None,
    env_idle_seconds=DEFAULT_ENV_IDLE_SECONDS,
    *,
    max_poll_queue_bytes=0,
    max_poll_queue_messages=0,
    allow_webhooks=False,
    webhook_hosts=(),
    allow_local_webhooks=False,
):
    """Build the server on a running loop, then serve until asked to stop.

    Everything here used to run before ``IOLoop.current().start()``, so the
    autosave timer and the storage executor were attached to a loop that
    tornado conjured out of the current asyncio policy. Constructing them
    inside ``asyncio.run`` means there is exactly one loop, it is already
    running, and it is closed on the way out.
    """
    app = Application(
        port=port,
        base_url=base_url,
        env_path=env_path,
        readonly=readonly,
        user_credential=user_credential,
        use_frontend_client_polling=use_frontend_client_polling,
        eager_data_loading=eager_data_loading,
        save_interval=save_interval,
        save_threshold=save_threshold,
        allow_webhooks=allow_webhooks,
        webhook_hosts=webhook_hosts,
        allow_local_webhooks=allow_local_webhooks,
        env_idle_seconds=env_idle_seconds,
        max_poll_queue_bytes=max_poll_queue_bytes,
        max_poll_queue_messages=max_poll_queue_messages,
    )
    bind_addr = "127.0.0.1" if bind_local else None
    family = socket.AF_INET if bind_local else socket.AF_UNSPEC

    server = tornado.httpserver.HTTPServer(
        app, max_buffer_size=1024**3, ssl_options=ssl_ctx
    )

    try:
        sockets = tornado.netutil.bind_sockets(port, address=bind_addr, family=family)
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            logging.warning(f"Port {port} is already in use, assigning a free port")
            sockets = tornado.netutil.bind_sockets(0, address=bind_addr, family=family)
        else:
            logging.error(f"Failed to bind to port {port}: {e}")
            raise
    port = sockets[0].getsockname()[1]
    app.port = port
    server.add_sockets(sockets)

    internal_server = None
    if internal_port is not None:
        internal_server = tornado.httpserver.HTTPServer(
            app.internal_application(), ssl_options=internal_ssl_ctx
        )
        internal_server.add_sockets(
            tornado.netutil.bind_sockets(
                internal_port, address=bind_addr, family=family
            )
        )
        logging.info(f"Internal endpoints on port {internal_port}")

    logging.info("Application Started")
    work_dir = os.path.abspath(env_path) if env_path is not None else "None (in-memory)"
    logging.info("Working directory: %s", work_dir)

    # Still registered: the graceful path below covers a signal or a normal
    # exit, this covers the ones that never unwind through it. The drain is
    # idempotent, so running twice costs nothing.
    atexit.register(app.shutdown_storage)

    stop = asyncio.Event()
    _install_stop_handlers(stop)

    app.start_autosave()
    app.start_env_eviction()
    app.start_ownership_monitor()

    if "HOSTNAME" in os.environ and hostname == DEFAULT_HOSTNAME:
        hostname = os.environ["HOSTNAME"]

    scheme = "https" if ssl_ctx else "http"

    if print_func is None:
        print("You can navigate to %s://%s:%s%s" % (scheme, hostname, port, base_url))
    else:
        print_func(port)

    try:
        await stop.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        logging.info("Shutting down")
        server.stop()
        if internal_server is not None:
            internal_server.stop()
        # Alert webhooks already in flight are given a moment to land, so the
        # loop closing does not take them with it.
        await webhooks.drain(
            app.server_state.pending_webhooks, timeout=webhooks.SHUTDOWN_DRAIN
        )
        app.drain_sockets()
        # Through the state that owns them: rebinding ``app.subs`` left both
        # the live sockets and the dictionaries the handlers share untouched.
        app.server_state.close_connections()
        # Blocking, but nothing is being served by now: the listening sockets
        # are closed and this is the last thing the loop does.
        app.shutdown_storage()
        # The drain has happened, so the interpreter-exit copy has nothing left
        # to do; leaving it registered would pin this Application and its state
        # in memory until the process ends, and add one more callback per
        # ``serve`` call in a process that serves more than once (the tests do).
        atexit.unregister(app.shutdown_storage)


def main(print_func=None):
    """
    Run a server from the command line, first parsing arguments from the
    command line
    """
    parser = argparse.ArgumentParser(description="Start the visdom server.")
    parser.add_argument(
        "-port",
        metavar="port",
        type=valid_port,
        default=DEFAULT_PORT,
        help="port to run the server on.",
    )
    parser.add_argument(
        "-internal_port",
        metavar="internal_port",
        type=valid_port,
        default=None,
        help="port for the endpoints a gateway calls, which only answer signed "
        "requests. They are not served at all when this is unset.",
    )
    parser.add_argument(
        "-internal_ssl_certfile",
        metavar="internal_ssl_certfile",
        type=str,
        default=None,
        help="certificate the internal port is served with. Required with "
        "-internal_port.",
    )
    parser.add_argument(
        "-internal_ssl_keyfile",
        metavar="internal_ssl_keyfile",
        type=str,
        default=None,
        help="private key for -internal_ssl_certfile.",
    )
    parser.add_argument(
        "-hostname",
        metavar="hostname",
        type=str,
        default=DEFAULT_HOSTNAME,
        help="host to run the server on.",
    )
    parser.add_argument(
        "-base_url",
        metavar="base_url",
        type=str,
        default=DEFAULT_BASE_URL,
        help="base url for server (default = /).",
    )
    parser.add_argument(
        "-env_path",
        metavar="env_path",
        type=str,
        default=DEFAULT_ENV_PATH,
        help="path to serialized session to reload.",
    )
    parser.add_argument(
        "-logging_level",
        metavar="logger_level",
        default="INFO",
        help="logging level (default = INFO). Can take "
        "logging level name or int (example: 20)",
    )
    parser.add_argument("-readonly", help="start in readonly mode", action="store_true")
    parser.add_argument(
        "-enable_login",
        default=False,
        action="store_true",
        help="start the server with authentication",
    )
    parser.add_argument(
        "-force_new_cookie",
        default=False,
        action="store_true",
        help="start the server with the new cookie, "
        "available when -enable_login provided",
    )
    parser.add_argument(
        "-use_frontend_client_polling",
        default=False,
        action="store_true",
        help="Have the frontend communicate via polling "
        "rather than over websockets.",
    )
    parser.add_argument(
        "-bind_local",
        default=False,
        action="store_true",
        help="Make server only accessible only from " "localhost.",
    )
    parser.add_argument(
        "-eager_data_loading",
        default=False,
        action="store_true",
        help="Load data from filesystem when starting server (and not lazily upon first request).",
    )
    parser.add_argument(
        "-save_interval",
        metavar="save_interval",
        type=int,
        default=DEFAULT_SAVE_INTERVAL,
        help="Seconds between automatic saves of changed environments. "
        "0 disables the timer; with -save_threshold 0 as well, environments are "
        "only written to disk when asked and at shutdown.",
    )
    parser.add_argument(
        "-save_threshold",
        metavar="save_threshold",
        type=int,
        default=DEFAULT_SAVE_THRESHOLD,
        help="Save an environment early once it has taken this many updates, "
        "so a busy one is not left unsaved for a whole interval. 0 disables.",
    )
    parser.add_argument(
        "-max_poll_queue_bytes",
        type=int,
        default=0,
        help="Maximum queued payload bytes per HTTP polling session. "
        "Close the session on overflow. 0 disables the limit.",
    )
    parser.add_argument(
        "-max_poll_queue_messages",
        type=int,
        default=0,
        help="Maximum queued messages per HTTP polling session. "
        "Close the session on overflow. 0 disables the limit.",
    )
    parser.add_argument(
        "-allow_webhooks",
        default=False,
        action="store_true",
        help="Let alert rules post to a webhook when they fire. Off by "
        "default: the url is written by whoever can reach the endpoint and "
        "the server is what makes the request, so an upgrade adds no "
        "outbound traffic until an operator asks for it. The hosts that may "
        "be reached still have to be named with -webhook_hosts.",
    )
    parser.add_argument(
        "-webhook_hosts",
        metavar="webhook_hosts",
        type=str,
        default="",
        help="Comma-separated hosts an alert webhook may be posted to, for "
        "example 'hooks.slack.com,.example.com'. An entry with a leading dot "
        "matches that domain and its subdomains. Empty (the default) refuses "
        "every target, so this is required alongside -allow_webhooks.",
    )
    parser.add_argument(
        "-allow_local_webhooks",
        default=False,
        action="store_true",
        help="Allow webhook targets that are loopback, link-local or private "
        "addresses. Refused by default, which is what keeps a rule from "
        "reading a cloud metadata service. Does not skip -webhook_hosts.",
    )
    parser.add_argument(
        "-env_idle_seconds",
        metavar="env_idle_seconds",
        type=int,
        default=DEFAULT_ENV_IDLE_SECONDS,
        help="Drop a saved environment from memory once nothing has touched "
        "it for this many seconds; it is read back from disk on next use. "
        "Bounds the memory a long-running server holds. 0 (default) keeps "
        "every environment loaded; otherwise at least %d. Has no effect "
        "without an env_path." % MIN_ENV_IDLE_SECONDS,
    )
    parser.add_argument(
        "-ssl_certfile",
        metavar="ssl_certfile",
        type=str,
        default=None,
        help="Path to SSL certificate file (.pem or .crt) to enable HTTPS. "
        "Must be used together with -ssl_keyfile.",
    )
    parser.add_argument(
        "-ssl_keyfile",
        metavar="ssl_keyfile",
        type=str,
        default=None,
        help="Path to SSL private key file (.pem or .key) to enable HTTPS. "
        "Must be used together with -ssl_certfile.",
    )
    FLAGS = parser.parse_args()
    if FLAGS.max_poll_queue_bytes < 0 or FLAGS.max_poll_queue_messages < 0:
        parser.error("polling queue limits must be non-negative")

    # Process base_url
    base_url = FLAGS.base_url if FLAGS.base_url != DEFAULT_BASE_URL else ""
    assert base_url == "" or base_url.startswith("/"), "base_url should start with /"
    assert base_url == "" or not base_url.endswith(
        "/"
    ), "base_url should not end with / as it is appended automatically"

    if bool(FLAGS.ssl_certfile) != bool(FLAGS.ssl_keyfile):
        parser.error("-ssl_certfile and -ssl_keyfile must be provided together.")
    if FLAGS.internal_port is not None and not (
        FLAGS.internal_ssl_certfile and FLAGS.internal_ssl_keyfile
    ):
        parser.error(
            "-internal_port needs -internal_ssl_certfile and -internal_ssl_keyfile."
        )

    try:
        logging_level = int(FLAGS.logging_level)
    except ValueError:
        try:
            logging_level = logging._checkLevel(FLAGS.logging_level)
        except ValueError:
            raise KeyError("Invalid logging level : {0}".format(FLAGS.logging_level))

    logging.getLogger().setLevel(logging_level)

    if FLAGS.enable_login:
        enable_env_login = "VISDOM_USE_ENV_CREDENTIALS"
        use_env = os.environ.get(enable_env_login, False)
        if use_env:
            username_var = "VISDOM_USERNAME"
            password_var = "VISDOM_PASSWORD"
            username = os.environ.get(username_var)
            password = os.environ.get(password_var)
            if not (username and password):
                print(
                    "*** Warning ***\n"
                    "You have set the {0} env variable but probably "
                    "forgot to setup one (or both) {{ {1}, {2} }} "
                    "variables.\nYou should setup these variables with "
                    "proper username and password to enable logging. Try to "
                    "setup the variables, or unset {0} to input credentials "
                    "via command line prompt instead.\n".format(
                        enable_env_login, username_var, password_var
                    )
                )
                sys.exit(1)

        else:
            username = input("Please input your username: ")
            password = getpass.getpass(prompt="Please input your password: ")

        client_hash = hashlib.sha256(password.encode("utf-8")).hexdigest()
        user_credential = {
            "username": username,
            "password": hash_password(client_hash),
            # Derives the session token; the app does not keep it.
            "client_hash": client_hash,
        }

        need_to_set_cookie = (
            not os.path.isfile(DEFAULT_ENV_PATH + "COOKIE_SECRET")
            or FLAGS.force_new_cookie
        )

        if need_to_set_cookie:
            if use_env:
                cookie_var = "VISDOM_COOKIE"
                env_cookie = os.environ.get(cookie_var)
                if env_cookie is None:
                    print(
                        "The cookie file is not found. Please setup {0} env "
                        "variable to provide a cookie value, or unset {1} env "
                        "variable to input credentials and cookie via command "
                        "line prompt.".format(cookie_var, enable_env_login)
                    )
                    sys.exit(1)
            else:
                env_cookie = None
            set_cookie(env_cookie)

    else:
        user_credential = None

    if FLAGS.env_idle_seconds < 0 or 0 < FLAGS.env_idle_seconds < MIN_ENV_IDLE_SECONDS:
        parser.error(
            "-env_idle_seconds must be 0 (off) or at least %d seconds"
            % MIN_ENV_IDLE_SECONDS
        )

    start_server(
        port=FLAGS.port,
        hostname=FLAGS.hostname,
        base_url=base_url,
        env_path=FLAGS.env_path,
        readonly=FLAGS.readonly,
        print_func=print_func,
        user_credential=user_credential,
        use_frontend_client_polling=FLAGS.use_frontend_client_polling,
        bind_local=FLAGS.bind_local,
        eager_data_loading=FLAGS.eager_data_loading,
        ssl_certfile=FLAGS.ssl_certfile,
        ssl_keyfile=FLAGS.ssl_keyfile,
        save_interval=FLAGS.save_interval,
        save_threshold=FLAGS.save_threshold,
        env_idle_seconds=FLAGS.env_idle_seconds,
        max_poll_queue_bytes=FLAGS.max_poll_queue_bytes,
        max_poll_queue_messages=FLAGS.max_poll_queue_messages,
        internal_port=FLAGS.internal_port,
        internal_ssl_certfile=FLAGS.internal_ssl_certfile,
        internal_ssl_keyfile=FLAGS.internal_ssl_keyfile,
        allow_webhooks=FLAGS.allow_webhooks,
        webhook_hosts=FLAGS.webhook_hosts,
        allow_local_webhooks=FLAGS.allow_local_webhooks,
    )


def download_scripts_and_run():
    download_scripts()
    main()


if __name__ == "__main__":
    download_scripts_and_run()
