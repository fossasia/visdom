# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Optional features must never start pip without an explicit terminal response."""

import io
import os
from pathlib import Path
import runpy
import shlex
import subprocess
import sys
from unittest.mock import Mock

import numpy as np
import pytest

import visdom

pytestmark = pytest.mark.unit
EXAMPLES = Path(__file__).resolve().parents[3] / "example"


@pytest.fixture
def terminal(monkeypatch):
    monkeypatch.delenv("CI", raising=False)
    for stream in (sys.stdin, sys.stdout):
        monkeypatch.setattr(stream, "isatty", lambda: True)
    if hasattr(os, "tcgetpgrp"):
        monkeypatch.setattr(sys.stdin, "fileno", lambda: 0)
        monkeypatch.setattr(os, "tcgetpgrp", lambda fd: os.getpgrp())
    answer = Mock(return_value="no")
    run = Mock()
    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(subprocess, "run", run)
    return answer, run


def test_yes_installs_in_current_interpreter_and_continues(
    terminal, monkeypatch, capture_send
):
    import networkx

    answer, run = terminal
    monkeypatch.setitem(sys.modules, "networkx", None)
    answer.return_value = " YES "
    run.side_effect = lambda *a, **kw: monkeypatch.setitem(
        sys.modules, "networkx", networkx
    )
    for _ in range(2):
        sent = capture_send(lambda v: v.graph([(0, 1)]))
        assert sent["payload"]["data"][0]["type"] == "network"
    answer.assert_called_once()
    assert "networkx" in answer.call_args.args[0]
    run.assert_called_once_with(
        [sys.executable, "-P", "-m", "pip", "install", "--no-input", "networkx"],
        check=True,
        shell=False,
        stdin=subprocess.DEVNULL,
    )


@pytest.mark.parametrize("reply", ["", "n", "no", "maybe", EOFError()])
def test_only_an_explicit_yes_installs(terminal, monkeypatch, offline_client, reply):
    answer, run = terminal
    answer.side_effect = [reply]
    monkeypatch.setitem(sys.modules, "networkx", None)
    with pytest.raises(RuntimeError, match=r"visdom\[graph\]"):
        offline_client.graph([(0, 1)])
    answer.assert_called_once()
    run.assert_not_called()


@pytest.mark.parametrize(
    "noninteractive", ["CI", "stdin", "stdout", "closed", "background"]
)
def test_unattended_audio_never_prompts(
    terminal, monkeypatch, offline_client, noninteractive
):
    answer, run = terminal
    if noninteractive == "CI":
        monkeypatch.setenv("CI", "true")
    elif noninteractive == "background":
        if not hasattr(os, "tcgetpgrp"):
            pytest.skip("requires terminal job control")
        monkeypatch.setattr(os, "tcgetpgrp", lambda fd: os.getpgrp() + 1)
    elif noninteractive == "closed":
        stream = io.StringIO()
        stream.close()
        monkeypatch.setattr(sys, "stdin", stream)
    else:
        monkeypatch.setattr(getattr(sys, noninteractive), "isatty", lambda: False)
    monkeypatch.setitem(sys.modules, "scipy", None)
    with pytest.raises(RuntimeError, match=r"scipy.*visdom\[audio\]"):
        offline_client.audio(tensor=np.zeros(5))
    answer.assert_not_called()
    run.assert_not_called()


def test_broken_dependency_does_not_trigger_install(
    terminal, monkeypatch, offline_client
):
    answer, run = terminal
    broken = ModuleNotFoundError("missing dependency", name="other")
    monkeypatch.setattr(
        "visdom._optional.importlib.import_module", Mock(side_effect=broken)
    )
    with pytest.raises(ModuleNotFoundError) as error:
        offline_client.graph([(0, 1)])
    assert error.value is broken
    answer.assert_not_called()
    run.assert_not_called()


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_failed_install_shows_recovery_command(
    terminal, monkeypatch, offline_client, platform
):
    answer, run = terminal
    executable = (
        r"C:\My&Env\O'Brien\python.exe" if platform == "win32" else "/my env/bin/python"
    )
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(sys, "executable", executable)
    answer.return_value = "y"
    run.side_effect = subprocess.CalledProcessError(1, ["pip"])
    monkeypatch.setitem(sys.modules, "networkx", None)
    with pytest.raises(RuntimeError, match=r"pip install .*visdom\[graph\]") as error:
        offline_client.graph([(0, 1)])
    assert error.value.__cause__ is run.side_effect
    command = str(error.value).split("Run ", 1)[1]
    if platform == "win32":
        assert command == (
            "in PowerShell\n"
            r"& 'C:\My&Env\O''Brien\python.exe' -m pip install 'visdom[graph]'"
        )
    else:
        assert shlex.split(command) == [
            executable,
            "-m",
            "pip",
            "install",
            "visdom[graph]",
        ]
    run.assert_called_once()


def test_declining_embeddings_leaves_no_loading_window(
    terminal, monkeypatch, offline_client
):
    answer, run = terminal
    monkeypatch.setattr(visdom, "_tsne_backend", None)
    monkeypatch.setitem(sys.modules, "openTSNE", None)
    monkeypatch.setitem(sys.modules, "visdom.extra_deps.bhtsne.bhtsne", None)
    send = Mock()
    monkeypatch.setattr(offline_client, "_send", send)
    with pytest.raises(RuntimeError, match=r"visdom\[embeddings\]"):
        offline_client.embeddings(np.zeros((3, 2)), [1, 2, 3])
    answer.assert_called_once()
    run.assert_not_called()
    send.assert_not_called()


def test_demo_skips_missing_plot_extras(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(EXAMPLES))
    from components.misc import misc_audio_basic
    from components.plot_special import plot_special_graph

    monkeypatch.setitem(sys.modules, "networkx", None)
    monkeypatch.setitem(sys.modules, "scipy", None)
    viz = Mock()
    plot_special_graph(viz, "demo", [])
    misc_audio_basic(viz, "demo", [])
    viz.graph.assert_not_called()
    viz.audio.assert_not_called()
    output = capsys.readouterr().out
    assert "visdom[graph]" in output and "visdom[audio]" in output


def test_mnist_demo_skips_before_loading_data_without_a_backend(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "openTSNE", None)
    monkeypatch.setitem(sys.modules, "visdom.extra_deps.bhtsne", None)
    monkeypatch.setattr(np, "loadtxt", Mock(side_effect=AssertionError))
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(str(EXAMPLES / "mnist-embeddings.py"))
    assert exit_info.value.code in (None, 0)
    assert "visdom[embeddings]" in capsys.readouterr().out
