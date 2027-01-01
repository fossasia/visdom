# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Load optional plotting dependencies on demand."""

import importlib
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


def _confirm_install(feature, package):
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
        answer = input(
            f"vis.{feature}() needs {package}. "
            f"Install it and its dependencies with pip using {sys.executable}? [y/N] "
        )
    except (AttributeError, EOFError, OSError, ValueError):
        # A closed stream or an output wrapper may not support isatty().
        return False
    return answer.strip().lower() in {"y", "yes"}


def _install_command(feature):
    """Format a copyable recovery command for the current interpreter."""
    executable = sys.executable or "python"
    extra = f"visdom[{feature}]"
    if sys.platform == "win32":
        executable = executable.replace("'", "''")
        return f"in PowerShell\n& '{executable}' -m pip install '{extra}'"
    return shlex.join([executable, "-m", "pip", "install", extra])


def require(feature):
    """Import the feature's module, offering one installation on a terminal."""
    package = _PACKAGES[feature]
    try:
        return importlib.import_module(package)
    except ModuleNotFoundError as exc:
        # A broken installation or a missing transitive dependency needs repair.
        if exc.name != package:
            raise

    command = _install_command(feature)
    if not _confirm_install(feature, package):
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
