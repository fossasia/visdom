# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Smoke-test the memory benchmark against real server processes."""

import json
from pathlib import Path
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
    output = subprocess.check_output(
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
        timeout=60,
    )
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
