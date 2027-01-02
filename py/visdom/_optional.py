# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Load optional plotting dependencies on demand."""

import importlib
from importlib.util import find_spec
import os
import shlex
import subprocess
import sys
import threading


_PACKAGES = {
    "audio": "scipy",
    "graph": "networkx",
    "embeddings": "openTSNE",
}


def _interactive():
    # Worker threads (including AsyncVisdom) must never read the caller's input.
    if (
        threading.current_thread() is not threading.main_thread()
        or os.environ.get("CI")
        or not sys.executable
    ):
        return False
    try:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            return False
        # Reading from a background shell job can suspend it with SIGTTIN.
        if (
            hasattr(os, "tcgetpgrp")
            and os.tcgetpgrp(sys.stdin.fileno()) != os.getpgrp()
        ):
            return False
    except (AttributeError, OSError, ValueError):
        # A closed stream or an output wrapper may not support isatty().
        return False
    return True


def _ask(question):
    try:
        return input(question).strip().lower()
    except (EOFError, OSError, ValueError):
        return ""


def choose_install_mode(enabled):
    """Ask once per opted-in client. Never install anything during setup."""
    if enabled is not True or not _interactive():
        return "never"
    if all(
        sys.modules.get(name) is not None or find_spec(name) is not None
        for name in _PACKAGES.values()
    ):
        return "never"
    answer = _ask(
        "Allow this client to install missing plotting packages "
        f"({', '.join(_PACKAGES.values())}) and their dependencies as needed? "
        f"pip may change package versions in {sys.executable}. "
        "[y = allow, n = ask each time, Enter = never] "
    )
    if answer in {"y", "yes"}:
        return "auto"
    if answer in {"n", "no"}:
        return "ask"
    return "never"


def _confirm_install(feature, package, mode):
    # An opted-in client may later be used by a worker or a background job.
    if mode == "never" or not _interactive():
        return False
    if mode == "auto":
        return True
    return _ask(
        f"vis.{feature}() needs {package}. "
        f"Install it and its dependencies with pip using {sys.executable}? [y/N] "
    ) in {"y", "yes"}


def _install_command(feature):
    """Format a copyable recovery command for the current interpreter."""
    executable = sys.executable or "python"
    extra = f"visdom[{feature}]"
    if sys.platform == "win32":
        executable = executable.replace("'", "''")
        return f"in PowerShell\n& '{executable}' -m pip install '{extra}'"
    return shlex.join([executable, "-m", "pip", "install", extra])


def require(feature, install_mode):
    """Import the feature's module, respecting this client's install choice."""
    package = _PACKAGES[feature]
    try:
        return importlib.import_module(package)
    except ModuleNotFoundError as exc:
        # A broken installation or a missing transitive dependency needs repair.
        if exc.name != package:
            raise

    command = _install_command(feature)
    if not _confirm_install(feature, package, install_mode):
        alternative = " (or use bhtsne)" if feature == "embeddings" else ""
        raise RuntimeError(
            f"{package} must be installed for {feature}{alternative}. Run {command}"
        )

    try:
        # Only the current interpreter and a package from _PACKAGES reach pip.
        # The prompt response never becomes part of the command.
        subprocess.run(
            [sys.executable, "-P", "-m", "pip", "install", "--no-input", package],
            check=True,
            shell=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(f"Could not install {package}. Run {command}") from exc

    importlib.invalidate_caches()
    try:
        return importlib.import_module(package)
    except ImportError as exc:
        raise RuntimeError(
            f"Cannot import {package} after installation. Restart Python or run {command}"
        ) from exc
