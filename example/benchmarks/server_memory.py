#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Measure the resident memory of a fresh Visdom server per workload."""

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
import time

import requests

import _harness as harness
from visdom.server.handlers.socket_handlers import POLL_QUEUE_OVERFLOW


@contextmanager
def server(env_dir, idle_seconds, max_poll_queue_bytes=0):
    """Launch only the HTTP server, without downloading browser assets."""
    port_file = env_dir.parent / "port"
    port_file.unlink(missing_ok=True)
    env_dir.mkdir(exist_ok=True)
    command = """
import sys
from pathlib import Path
from visdom.server.run_server import start_server

start_server(port=0, bind_local=True, base_url="", env_path=sys.argv[1],
             env_idle_seconds=int(sys.argv[3]),
             max_poll_queue_bytes=int(sys.argv[4]),
             print_func=lambda port: Path(sys.argv[2]).write_text(str(port)))
"""
    with (
        tempfile.TemporaryFile() as log,
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                command,
                str(env_dir),
                str(port_file),
                str(idle_seconds),
                str(max_poll_queue_bytes),
            ],
            cwd=harness._PY,
            stdout=log,
            stderr=subprocess.STDOUT,
        ) as process,
        requests.Session() as session,
    ):
        session.trust_env = False
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and process.poll() is None:
                if port_file.exists() and (port := port_file.read_text()):
                    break
                time.sleep(0.02)
            else:
                log.seek(0)
                raise RuntimeError(
                    f"Visdom failed to start: {log.read().decode(errors='replace')}"
                )

            def call(route, payload=None):
                url = f"http://127.0.0.1:{port}/{route}"
                response = (
                    session.get(url, timeout=30)
                    if payload is None
                    else session.post(url, json=payload, timeout=30)
                )
                response.raise_for_status()
                return response

            yield process.pid, call, log
        except requests.RequestException as exc:
            log.seek(0)
            raise RuntimeError(log.read().decode(errors="replace")) from exc
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def rss_kib(pid):
    return int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)]).strip())


def measure(pid, operation, args):
    """Sample RSS during the operation and optional settle period."""
    stop = Event()
    baseline = rss_kib(pid)

    def sample():
        peak = baseline
        while not stop.wait(args.sample_interval_ms / 1000):
            peak = max(peak, rss_kib(pid))
        return peak

    with ThreadPoolExecutor(max_workers=1) as pool:
        sampled_peak = pool.submit(sample)
        try:
            latencies = operation()
            after_requests = rss_kib(pid)
            time.sleep(args.settle_seconds)
            settled = rss_kib(pid)
        finally:
            stop.set()
    latency = harness.Result(latencies)
    return {
        "baseline_rss_kib": baseline,
        "after_requests_rss_kib": after_requests,
        "settled_rss_kib": settled,
        "sampled_peak_rss_kib": max(sampled_peak.result(), after_requests, settled),
        "requests": len(latencies),
        "p50_ms": latency.p50,
        "p95_ms": latency.p95,
    }


def timed_requests(call, route, payloads, expected_window=None):
    durations = []
    for payload in payloads:
        start = time.perf_counter()
        response = call(route, payload)
        durations.append((time.perf_counter() - start) * 1000)
        if expected_window is not None and response.text != expected_window:
            raise RuntimeError(f"{route} did not acknowledge {expected_window!r}")
    return durations


def verify_rolling_trace(call, create, live, args, total):
    """Check the live suffix and, when enabled, the entire archive one page at a time."""
    initial = create["data"][0]

    def check(index, x, y):
        if index < args.points_per_trace:
            expected_y = initial["y"][index]
        else:
            expected_y = 1 + (index - args.points_per_trace) // args.batch_size
        if x != index or y != expected_y:
            raise RuntimeError(f"Unexpected trace point at {index}: {(x, y)}")

    start = max(0, total - args.max_points)
    if len(live["x"]) != total - start or len(live["y"]) != total - start:
        raise RuntimeError(f"Expected {total - start} retained points")
    for index, (x, y) in enumerate(zip(live["x"], live["y"]), start):
        check(index, x, y)

    if not args.archive_history:
        return

    limit = 10_000
    for offset in range(0, total, limit):
        payload = {
            "eid": create["eid"],
            "win": create["win"],
            "history": {"offset": offset, "limit": limit},
        }
        page = call("win_data", payload).json()
        if (
            page["offset"] != offset
            or len(page["points"]) != min(limit, total - offset)
            or page["has_more"] is not (offset + limit < total)
        ):
            raise RuntimeError(f"Unexpected archive page at offset {offset}")
        for index, point in enumerate(page["points"], offset):
            if point["trace"] != initial["name"]:
                raise RuntimeError(f"Unexpected trace name at {index}")
            check(index, point["x"], point["y"])


def poll(call, sid):
    result = call("socket_wrap", {"sid": sid, "message_type": "query"}).json()
    if not result["success"]:
        raise RuntimeError(f"Polling viewer disconnected: {result}")
    return result["messages"]


def polling_backlog(call, sid, log, updates, limit):
    result = call("socket_wrap", {"sid": sid, "message_type": "query"}).json()
    if not result["success"]:
        # This server has exactly one viewer. A stale-session timeout also
        # returns "closed", but only a queue overflow emits this warning.
        log.seek(0)
        if not (
            limit
            and result["reason"] == "closed"
            and POLL_QUEUE_OVERFLOW.encode() in log.read()
        ):
            raise RuntimeError(f"Unexpected polling disconnect: {result}")
        return dict(
            queue_limit_exceeded=True, queued_messages=0, queued_message_bytes=0
        )

    messages = result["messages"]
    size = sum(len(msg.encode("utf-8")) for msg in messages)
    if len(messages) != updates:
        raise RuntimeError(f"Expected {updates} queued updates, got {len(messages)}")
    if limit and size > limit:
        raise RuntimeError(f"Queue exceeded its {limit} byte limit: {size}")
    return dict(
        queue_limit_exceeded=False,
        queued_messages=len(messages),
        queued_message_bytes=size,
    )


def trace_workload(env_dir, args, stalled):
    eid, win = "benchmark", "trace"
    limit = args.max_poll_queue_bytes if stalled else 0

    create, _ = harness.line_payloads(args.points_per_trace, win=win, env=eid)
    if not stalled and args.max_points is not None:
        create["opts"]["max_points"] = args.max_points
        if args.archive_history:
            create["opts"]["archive_history"] = True
    with server(env_dir, args.env_idle_seconds, limit) as (pid, call, log):
        call("events", create)
        if stalled:
            viewer = call("socket_wrap").json()
            if not viewer["success"]:
                raise RuntimeError(f"Polling handshake failed: {viewer}")
            sid = viewer["sid"]
            call(f"env/{eid}", {"sid": sid})
            poll(call, sid)

        def updates():
            for step in range(args.updates):
                offset = (
                    args.points_per_trace + step * args.batch_size if not stalled else 0
                )
                size = args.batch_size if not stalled else args.points_per_trace
                x = list(range(offset, offset + size))
                payload = {
                    "eid": eid,
                    "win": win,
                    "data": [{"type": "scatter", "x": x, "y": [step + 1] * size}],
                }

                if stalled:
                    payload["layout"] = {}
                else:
                    payload["append"] = True
                yield payload

        route = "events" if stalled else "update"
        metrics = measure(
            pid, lambda: timed_requests(call, route, updates(), win), args
        )
        if stalled:
            metrics.update(polling_backlog(call, sid, log, args.updates, limit))

        pane = call("win_data", {"eid": eid, "win": win}).json()
        trace = pane["content"]["data"][0]
        if stalled and trace["y"] != [args.updates] * args.points_per_trace:
            raise RuntimeError("The final update is missing from the stored trace")
        retained = len(trace["x"])
        expected = args.points_per_trace + (
            0 if stalled else args.updates * args.batch_size
        )
        if not stalled and args.max_points is not None:
            verify_rolling_trace(
                call, create, pane["content"]["data"][0], args, expected
            )
            if args.archive_history:
                metrics["archived_points"] = expected
        elif retained != expected:
            raise RuntimeError(f"Expected {expected} retained points, got {retained}")
        return dict(metrics, retained_points=retained)


def dashboard_workload(env_dir, args):
    ids = [f"dashboard-{i}" for i in range(args.dashboards)]
    create, _ = harness.line_payloads(args.points_per_trace)
    with server(env_dir, args.env_idle_seconds) as (_, call, _):
        for eid in ids:
            call("events", dict(create, eid=eid))
        saved = call("save", {"data": ids}).json()
        if set(saved) != set(ids):
            raise RuntimeError(f"Unexpected saved environments: {saved}")

    with server(env_dir, args.env_idle_seconds) as (pid, call, _):
        sid = call("socket_wrap").json()["sid"]
        poll(call, sid)

        def visit():
            durations = []
            for eid in ids:
                durations.extend(timed_requests(call, f"env/{eid}", [{"sid": sid}]))
                if not any(
                    msg.get("command") == "window" and msg.get("eid") == eid
                    for msg in map(json.loads, poll(call, sid))
                ):
                    raise RuntimeError(f"{eid!r} did not send its saved window")
            return durations

        metrics = measure(pid, visit, args)
        return dict(
            metrics,
            dashboards_visited=len(ids),
            points_per_dashboard=args.points_per_trace,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "scenario",
        choices=("all", "trace", "dashboards", "polling"),
        nargs="?",
        default="all",
    )
    parser.add_argument("--points-per-trace", type=harness.positive_int, default=5_000)
    parser.add_argument("--updates", type=harness.positive_int, default=200)
    parser.add_argument("--batch-size", type=harness.positive_int, default=100)
    parser.add_argument(
        "--max-points",
        type=harness.positive_int,
        help="Keep the newest N points in the trace workload",
    )
    parser.add_argument(
        "--archive-history",
        action="store_true",
        help="Archive and verify the full trace on disk (requires --max-points)",
    )
    parser.add_argument("--dashboards", type=harness.positive_int, default=12)
    parser.add_argument("--sample-interval-ms", type=harness.positive_int, default=100)
    parser.add_argument("--settle-seconds", type=harness.non_negative_int, default=0)
    parser.add_argument("--env-idle-seconds", type=harness.non_negative_int, default=0)
    parser.add_argument(
        "--max-poll-queue-bytes",
        type=harness.non_negative_int,
        default=0,
        help="Per-viewer byte limit for the polling workload only (default unlimited)",
    )
    args = parser.parse_args()
    if args.max_poll_queue_bytes and args.scenario not in ("all", "polling"):
        parser.error("--max-poll-queue-bytes requires the polling workload")
    if 0 < args.env_idle_seconds < 10:
        parser.error("--env-idle-seconds must be 0 (off) or at least 10")
    if args.archive_history and args.max_points is None:
        parser.error("--archive-history requires --max-points")
    if args.max_points is not None and args.scenario not in ("trace", "all"):
        parser.error("--max-points requires the trace workload")
    workloads = {
        "trace": lambda directory: trace_workload(directory, args, stalled=False),
        "dashboards": lambda directory: dashboard_workload(directory, args),
        "polling": lambda directory: trace_workload(directory, args, stalled=True),
    }
    results = {}
    for name in workloads if args.scenario == "all" else [args.scenario]:
        with tempfile.TemporaryDirectory(prefix="visdom-memory-") as directory:
            results[name] = workloads[name](Path(directory) / "environments")
    print(json.dumps({"parameters": vars(args), "results": results}, indent=2))


if __name__ == "__main__":
    main()
