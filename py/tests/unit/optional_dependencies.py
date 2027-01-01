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
from concurrent.futures import ThreadPoolExecutor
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


def _client(**kwargs):
    return visdom.Visdom(offline=True, log_to_filename=os.devnull, **kwargs)


def test_no_startup_prompt_when_all_plot_packages_are_loaded(terminal, monkeypatch):
    answer, run = terminal
    for name in ("networkx", "scipy", "openTSNE"):
        monkeypatch.setitem(sys.modules, name, object())
    _client(prompt_install=True)
    answer.assert_not_called()
    run.assert_not_called()


@pytest.mark.parametrize("replies", [(" YES ",), ("no", "y")])
def test_install_consent_is_per_client_and_only_used_when_needed(
    terminal, monkeypatch, replies
):
    import networkx

    answer, run = terminal
    monkeypatch.setitem(sys.modules, "networkx", None)
    answer.side_effect = replies
    client = _client(prompt_install=True)
    answer.assert_called_once()
    run.assert_not_called()
    with pytest.raises(RuntimeError, match=r"visdom\[graph\]"):
        _client().graph([(0, 1)])
    answer.assert_called_once()
    run.assert_not_called()
    run.side_effect = lambda *a, **kw: monkeypatch.setitem(
        sys.modules, "networkx", networkx
    )
    client._send = Mock()
    for _ in range(2):
        client.graph([(0, 1)])
    assert client._send.call_count == 2
    assert client._send.call_args.args[0]["data"][0]["type"] == "network"
    assert answer.call_count == len(replies)
    assert "networkx" in answer.call_args.args[0]
    run.assert_called_once_with(
        [sys.executable, "-P", "-m", "pip", "install", "--no-input", "networkx"],
        check=True,
        shell=False,
        stdin=subprocess.DEVNULL,
    )


@pytest.mark.parametrize(
    "replies",
    [("",), ("maybe",), (EOFError(),), ("n", ""), ("no", "n"), ("n", "maybe")],
)
def test_only_an_explicit_yes_installs(terminal, monkeypatch, replies):
    answer, run = terminal
    answer.side_effect = replies
    monkeypatch.setitem(sys.modules, "networkx", None)
    client = _client(prompt_install=True)
    with pytest.raises(RuntimeError, match=r"visdom\[graph\]"):
        client.graph([(0, 1)])
    assert answer.call_count == len(replies)
    run.assert_not_called()


def test_startup_permission_does_not_extend_to_worker_threads(terminal, monkeypatch):
    answer, run = terminal
    answer.return_value = "yes"
    monkeypatch.setitem(sys.modules, "networkx", None)
    client = _client(prompt_install=True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with pytest.raises(RuntimeError, match=r"visdom\[graph\]"):
            pool.submit(client.graph, [(0, 1)]).result()
    answer.assert_called_once()
    run.assert_not_called()


@pytest.mark.parametrize(
    "noninteractive", ["CI", "stdin", "stdout", "closed", "background"]
)
def test_unattended_audio_never_prompts(terminal, monkeypatch, noninteractive):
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
        _client(prompt_install=True).audio(tensor=np.zeros(5))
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
def test_failed_install_shows_recovery_command(terminal, monkeypatch, platform):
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
        _client(prompt_install=True).graph([(0, 1)])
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


def test_declining_embeddings_leaves_no_loading_window(terminal, monkeypatch):
    answer, run = terminal
    monkeypatch.setattr(visdom, "_tsne_backend", None)
    monkeypatch.setitem(sys.modules, "openTSNE", None)
    monkeypatch.setitem(sys.modules, "visdom.extra_deps.bhtsne.bhtsne", None)
    client = _client(prompt_install=True)
    client._send = Mock()
    with pytest.raises(RuntimeError, match=r"visdom\[embeddings\]"):
        client.embeddings(np.zeros((3, 2)), [1, 2, 3])
    assert answer.call_count == 2
    run.assert_not_called()
    client._send.assert_not_called()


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
