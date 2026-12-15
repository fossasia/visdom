# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SCRIPT = Path(__file__).resolve().parents[3] / "download.sh"


@pytest.fixture
def download_runner(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("download.sh requires a POSIX shell")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    static_dir = tmp_path / "py/visdom/static"
    static_dir.mkdir(parents=True)

    (static_dir.parent / "VERSION").write_text("0.3.1\n")

    wget = bin_dir / "wget"
    wget.write_text(
        """#!/bin/sh
set -eu

while [ "$#" -gt 0 ]; do
    case "$1" in
        -O)
            destination="$2"
            shift 2
            ;;
        *)
            url="$1"
            shift
            ;;
    esac
done

case "$url" in
    *plotly*)
        case "${DOWNLOAD_MODE:-success}" in
            partial)
                printf 'partial data' > "$destination"
                exit 1
                ;;
            empty)
                : > "$destination"
                exit 0
                ;;
        esac
        ;;
esac

printf 'complete asset' > "$destination"
"""
    )
    wget.chmod(0o755)

    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    def run(mode="success"):
        monkeypatch.setenv("DOWNLOAD_MODE", mode)
        return subprocess.run(
            ["sh", str(SCRIPT)],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=15,
        )

    return static_dir, run


@pytest.mark.parametrize("mode", ["partial", "empty"])
@pytest.mark.parametrize("existing", [True, False])
def test_failed_download(download_runner, mode, existing):
    static_dir, run = download_runner
    destination = static_dir / "js/plotly-plotly.min.js"
    destination.parent.mkdir()

    if existing:
        destination.write_bytes(b"working asset")

    result = run(mode)

    assert result.returncode != 0

    if existing:
        assert destination.read_bytes() == b"working asset"
    else:
        assert not destination.exists()

    assert not (static_dir / "js/sjcl.js").exists()
    assert not (static_dir / "version.built").exists()
    assert not list(static_dir.rglob("*.tmp.*"))

    assert run().returncode == 0
    assert destination.read_bytes() == b"complete asset"


def test_successful_download(download_runner):
    static_dir, run = download_runner

    result = run()

    assert result.returncode == 0, result.stderr

    assets = [
        "js/mathjax/3.2.2/es5/tex-mml-svg.js",
        "js/plotly-plotly.min.js",
        "js/sjcl.js",
        "js/d3.v3.min.js",
        "js/d3-selection-multi.v1.js",
        "js/saveSvgAsPng.js",
        "js/layout_bin_packer.js",
        "css/react-resizable-styles.css",
        "css/react-grid-layout-styles.css",
    ]

    for asset in assets:
        assert (static_dir / asset).read_bytes() == b"complete asset"

    assert (static_dir / "version.built").read_text() == "0.3.1\n"
    assert not list(static_dir.rglob("*.tmp.*"))
