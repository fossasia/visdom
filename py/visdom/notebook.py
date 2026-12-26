#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""The ``%visdom`` line magic.

    %load_ext visdom.notebook
    %visdom --port 8097 --env run-7

Embeds a visdom dashboard in the output cell.

IPython is never imported here, and ``visdom/__init__.py`` does not import
this module, so ``import visdom`` costs what it always did.
"""

import argparse
import re
import shlex
import warnings
from urllib.parse import urlparse, urlunparse

from visdom import Visdom, _embed_size, _without_userinfo
from visdom.server.defaults import DEFAULT_PORT

DEFAULT_SERVER = "http://localhost"
DEFAULT_ENV = "main"
DEFAULT_HEIGHT = 600
DEFAULT_WIDTH = "100%"
# Not run_server's validator: that one sits behind a tornado import.
MAX_PORT = 65535
# requests' (connect, read) for this client's POSTs, in seconds.
CONNECT_TIMEOUT = 20
READ_TIMEOUT = 20

# A CSS length with its unit, such as "100%" or "40vh", a calc(), min(), max() or
# clamp() of such lengths, or a sizing keyword.
_CSS_SIZE = re.compile(
    r"(?:\d+(?:\.\d*)?|\.\d+)"
    r"(?:px|%|r?em|ex|ch|[sld]?v(?:h|w|min|max)|cq(?:w|h|i|b|min|max)|cm|mm|q|in|pt|pc)"
    r"|(?:calc|min|max|clamp|fit-content)\([\w%.+\-*/, ()]*\)"
    r"|auto|(?:min|max|fit)-content",
    re.IGNORECASE,
)

# (server, port, base_url, env) -> client, reused because a Visdom's session reaper
# lives as long as the process and holds its client.
_clients = {}


class _Parser(argparse.ArgumentParser):
    """Reports a bad flag to the caller instead of ending the kernel.

    argparse's own answer is ``SystemExit``, which reads as a crashed cell.
    """

    def error(self, message):
        raise ValueError("%visdom: {0}\n{1}".format(message, self.format_usage()))

    def exit(self, status=0, message=None):
        raise ValueError(message or "%visdom: could not parse the command line")


def _port(value):
    """A port from the command line.

    ``ArgumentTypeError`` because argparse replaces a ``ValueError`` with
    "invalid _port value", which names this function rather than the problem.
    """
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "port must be a number, got {0!r}".format(value)
        )
    if not 1 <= port <= MAX_PORT:
        raise argparse.ArgumentTypeError(
            "port must be between 1 and {0}, got {1}".format(MAX_PORT, port)
        )
    return port


def _as_number(text):
    """The number ``text`` spells, or ``None`` when it spells something else.

    ``int`` first so a whole number stays whole: ``show()`` renders a float
    as ``600.0px``, a length nobody typed.
    """
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return None


def _dimension(value):
    """An iframe dimension from the command line: a number is pixels, else CSS.

    Any number, not only a whole one: read as CSS, ``600.5`` reaches the
    browser as a length with no unit and is dropped rather than refused.

    Checked here, at parse time, and not left to ``show()``: the
    environment is registered between parsing and the embed, so a dimension
    only the embed refuses would create one on its way to the error.
    """
    text = value.strip()
    number = _as_number(text)
    dimension = value if number is None else number
    try:
        _embed_size(dimension)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None
    if number is None and not _CSS_SIZE.fullmatch(text):
        # The browser would drop it and draw the frame at its default size.
        raise argparse.ArgumentTypeError(
            "iframe dimensions must be a CSS length, got {0!r}".format(value)
        )
    return dimension


def _normalize_server(server):
    """A server url as ``Visdom`` keeps it, and the port the url named.

    Returns ``(url, port)``, ``port`` being ``None`` unless the url carried
    one: the client builds every request as ``server:port/...``, so a port
    left in the url asks for ``http://localhost:8097:8097/env/main``.

    ``http://`` is filled in for a bare host only. Re-parsing any other
    scheme as a host reads ``htps://box`` as the host ``htps:``, turning a
    typo into an address nothing listens on.

    Anything after the host is refused rather than dropped: a dashboard under
    a proxy path is a different address, and framing the server root instead
    would show whatever else answers there. That path goes in ``--base-url``.

    No error quotes the url: it can carry a password, and a notebook is saved
    and shared with its output.
    """
    text = server.strip()
    try:
        parsed = urlparse(text if "://" in text else "http://{0}".format(text))
    except ValueError:
        # Its own message can quote the part that holds the password.
        raise ValueError("%visdom: --server is not a valid url") from None
    if parsed.scheme not in ("http", "https"):
        raise ValueError("%visdom: --server must be an http or https url")

    try:
        port = parsed.port
    except ValueError:
        # urlparse reads the port only when asked, and raises for both a
        # non-numeric one and one out of range.
        raise ValueError("%visdom: --server does not name a usable port") from None
    if port is not None and not 1 <= port <= MAX_PORT:
        raise ValueError(
            "%visdom: --server names port {0}; it must be between 1 and {1}".format(
                port, MAX_PORT
            )
        )
    if not parsed.hostname:
        raise ValueError("%visdom: --server names no host")
    if parsed.path.strip("/") or parsed.params or parsed.query or parsed.fragment:
        raise ValueError(
            "%visdom: --server is a scheme, a host and a port, with nothing "
            "after them; a proxy path goes in --base-url"
        )

    netloc = parsed.netloc
    if port is not None or netloc.endswith(":"):
        # rsplit: an IPv6 host and a 'user:password@host' keep their colons.
        netloc = netloc.rsplit(":", 1)[0]
    return urlunparse((parsed.scheme, netloc, "", "", "", "")), port


def _base_url(value):
    """A proxy path from the command line, in the form ``Visdom`` expects.

    ``/dashboard``, ``dashboard`` and ``/dashboard/`` all name the same mount,
    so the slashes are settled here rather than left to the client's asserts.
    The root is ``/``, which is also the default.
    """
    path = value.strip().strip("/")
    if not path:
        return "/"
    if any(part in ("", ".", "..") for part in path.split("/")) or any(
        char in path for char in "?#\\ "
    ):
        raise argparse.ArgumentTypeError(
            "--base-url is a path such as /dashboard, got {0!r}".format(value)
        )
    return "/" + path


def _resolve_port(in_url, flag):
    """The port to talk to, from the one in ``--server`` and the one in ``--port``.

    Either spelling is fine, but a line that gives both has said two things,
    and picking one is how ``--port 9000`` ends up silently ignored.
    """
    if in_url is None:
        return DEFAULT_PORT if flag is None else flag
    if flag is not None and flag != in_url:
        raise ValueError(
            "%visdom: --server names port {0} and --port says {1}; "
            "give the port once".format(in_url, flag)
        )
    return in_url


def _build_parser():
    parser = _Parser(
        prog="%visdom",
        add_help=False,
        description="Embed a visdom dashboard in this notebook.",
    )
    parser.add_argument(
        "-h", "--help", action="store_true", help="print this message and stop"
    )
    # No default: 'the user did not say' is what tells a port given only in
    # --server apart from the two of them disagreeing.
    parser.add_argument(
        "--port",
        type=_port,
        default=None,
        help="server port, if it is not part of --server. Default {0}".format(
            DEFAULT_PORT
        ),
    )
    parser.add_argument(
        "--server", default=DEFAULT_SERVER, help="server url, with or without the port"
    )
    parser.add_argument(
        "--base-url",
        type=_base_url,
        default="/",
        help="path the server is mounted under behind a proxy, e.g. /dashboard",
    )
    parser.add_argument(
        "--env", default=DEFAULT_ENV, help="environment to open in the frame"
    )
    parser.add_argument(
        "--height",
        type=_dimension,
        default=DEFAULT_HEIGHT,
        help="iframe height: a number is pixels, anything else is CSS",
    )
    parser.add_argument(
        "--width", type=_dimension, default=DEFAULT_WIDTH, help="iframe width"
    )
    return parser


class _NotebookClient(Visdom):
    """A client whose POSTs cannot hold the cell that ran them open forever.

    ``Visdom`` leaves the read half unbounded so a send can carry a video the
    server is still writing out. Registering an env is not that, and a cell
    has nothing to interrupt it.
    """

    post_timeout = (CONNECT_TIMEOUT, READ_TIMEOUT)


def _client_for(server, port, env, base_url="/"):
    """The client for this address and environment, built once per kernel.

    Constructing it registers the environment, so the frame deep-links to one
    the dashboard knows. No incoming socket: this client only names the env.

    Cached to save the session reaper thread each ``Visdom`` starts, which a
    notebook re-running the same cell all day would otherwise leak. A cached
    client registers its environment again on every reuse: the server creates
    an env only when it is missing, so this costs one small POST, and it is
    what keeps the frame from pointing at a ``404`` when the env was deleted
    on the server, or when the first ``%visdom`` ran before the server was up.
    """
    key = (server, port, base_url, env)
    client = _clients.get(key)
    if client is None:
        client = _NotebookClient(
            server=server,
            port=port,
            base_url=base_url,
            env=env,
            use_incoming_socket=False,
        )
        _clients[key] = client
    else:
        client._register_env(env)
    return client


def _release_clients():
    """Stop every cached client's reaper thread and forget the clients."""
    clients = list(_clients.values())
    _clients.clear()
    for client in clients:
        client._stop_session_reaper()


def visdom_magic(line=""):
    """Embed a dashboard in the output cell. Registered as ``%visdom``.

    Returns the object ``Visdom.show`` returns, which the notebook renders as
    an iframe and anything else prints as the dashboard URL.
    """
    parser = _build_parser()
    args = parser.parse_args(shlex.split(line))
    if args.help:
        # Printed, not returned: a cell shows a returned string through its
        # repr, line breaks spelled '\n'.
        print(parser.format_help(), end="")
        return None

    server, port_in_url = _normalize_server(args.server)
    port = _resolve_port(port_in_url, args.port)
    client = _client_for(server, port, args.env, args.base_url)
    if not client._env_registered:
        # The magic only embeds a server; it does not start one. Without the
        # environment the frame shows an error, so say what to do about it.
        warnings.warn(
            "%visdom: the server at {0}:{1} did not register environment {2!r}, "
            "so the frame may show an error. Start it with "
            "`python -m visdom.server -port {1}` (or check that it accepts "
            "writes) and run this cell again.".format(
                _without_userinfo(server), port, args.env
            ),
            stacklevel=2,
        )
    return client.show(height=args.height, width=args.width)


def load_ipython_extension(ipython):
    """Register ``%visdom``. IPython calls this for ``%load_ext``."""
    ipython.register_magic_function(visdom_magic, "line", "visdom")


def unload_ipython_extension(ipython):
    """Unregister ``%visdom``. IPython calls this for ``%unload_ext``.

    Only this extension's own entry: whoever took the name over since
    ``%load_ext`` keeps it. The cached clients are released either way, so
    their session reaper threads do not outlive the extension.
    """
    _release_clients()
    manager = getattr(ipython, "magics_manager", None)
    if manager is None:
        return
    line_magics = manager.magics.get("line", {})
    if line_magics.get("visdom") is visdom_magic:
        del line_magics["visdom"]
