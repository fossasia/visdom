# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Smoke-test the memory benchmark against real server processes."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        sys.platform not in ("darwin", "linux"), reason="requires ps RSS reporting"
    ),
]


def test_memory_benchmark_measures_all_three_workloads():
    root = Path(__file__).resolve().parents[3]
    process = subprocess.Popen(
        [
            sys.executable,
            str(root / "example/benchmarks/server_memory.py"),
            "--updates",
            "3",
            "--batch-size",
            "4",
            "--points-per-trace",
            "10",
            "--dashboards",
            "2",
        ],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        output, _ = process.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        # The benchmark's server shares its session; kill both.
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise
    assert process.returncode == 0
    results = json.loads(output)["results"]
    assert results["trace"]["retained_points"] == 22
    assert results["dashboards"]["dashboards_visited"] == 2
    assert results["polling"]["retained_points"] == 10
    assert results["polling"]["queued_messages"] == 3
    assert results["polling"]["queued_message_bytes"] > 0
    for metrics in results.values():
        assert 0 < metrics["baseline_rss_kib"] <= metrics["sampled_peak_rss_kib"]
        assert 0 < metrics["after_requests_rss_kib"] <= metrics["sampled_peak_rss_kib"]
        assert 0 <= metrics["p50_ms"] <= metrics["p95_ms"]
