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


def test_trace_benchmark_checks_multiple_pages_and_the_live_tail():
    trace = run_benchmark(
        "trace",
        "--points-per-trace",
        "10001",
        "--updates",
        "2",
        "--batch-size",
        "3",
        "--max-points",
        "9",
        "--archive-history",
    )["trace"]
    assert trace["archived_points"] == 10_007
    assert trace["retained_points"] == 9


def run_benchmark(*args):
    root = Path(__file__).resolve().parents[3]
    process = subprocess.Popen(
        [
            sys.executable,
            str(root / "example/benchmarks/server_memory.py"),
            *args,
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
    return json.loads(output)["results"]


def test_memory_benchmark_measures_all_three_workloads():
    results = run_benchmark(
        "--updates",
        "3",
        "--batch-size",
        "4",
        "--points-per-trace",
        "10",
        "--dashboards",
        "2",
    )
    assert results["trace"]["retained_points"] == 22
    assert results["dashboards"]["dashboards_visited"] == 2
    assert results["polling"]["retained_points"] == 10
    assert not results["polling"]["queue_limit_exceeded"]
    assert results["polling"]["queued_messages"] == 3
    assert results["polling"]["queued_message_bytes"] > 0
    for metrics in results.values():
        assert 0 < metrics["baseline_rss_kib"] <= metrics["sampled_peak_rss_kib"]
        assert 0 < metrics["after_requests_rss_kib"] <= metrics["sampled_peak_rss_kib"]
        assert 0 <= metrics["p50_ms"] <= metrics["p95_ms"]


@pytest.mark.parametrize("limit, overflow", [(4096, True), (65536, False)])
def test_polling_benchmark_reports_only_actual_overflow(limit, overflow):
    metrics = run_benchmark(
        "polling",
        "--points-per-trace",
        "10",
        "--updates",
        "20",
        "--max-poll-queue-bytes",
        str(limit),
    )["polling"]
    assert metrics["requests"] == 20
    assert metrics["queue_limit_exceeded"] is overflow
    assert metrics["queued_messages"] == (0 if overflow else 20)
    assert metrics["queued_message_bytes"] <= limit
