#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors


"""Compare full and compact HTTP reads using a fresh loopback server per row."""

import argparse
import asyncio
import http.client
import json
import logging
import multiprocessing
import os
import resource
import socket
import statistics
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from _harness import positive_int
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from visdom.data_model import JSONStore
from visdom.experiments import Experiment, Metric
from visdom.server.app import Application


def seed(path, count, points):
    store = JSONStore(path)
    for i in range(count):
        start = 1_710_000_000 + i
        run = Experiment(
            f"run-{i:03}",
            created_at=start,
            finished_at=start + points,
            status="finished",
        )
        run.set_param("lr", (i + 1) / 1000)
        run.set_tag("sweep", "baseline")
        run.metrics = [
            Metric("loss", round((i + 1) / (step + 11), 6), step, start + step)
            for step in range(points)
        ]
        store.save_env(
            run.env_id, {"jsons": {}, "reload": {}, "experiment": run.to_dict()}
        )


def peak_mib():
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return raw / (1024**2 if sys.platform == "darwin" else 1024)


async def serve(path, pipe):
    os.environ.pop("VISDOM_GATEWAY_URL", None)
    logging.disable(logging.WARNING)
    sockets = bind_sockets(0, address="127.0.0.1", family=socket.AF_INET)
    port = sockets[0].getsockname()[1]
    app = Application(port=port, env_path=path, readonly=True)
    server = HTTPServer(app)
    server.add_sockets(sockets)
    stop = asyncio.Event()

    def sample():
        if pipe.recv() == "sample":
            pipe.send((time.process_time_ns(), peak_mib()))
        else:
            stop.set()

    loop = asyncio.get_running_loop()
    loop.add_reader(pipe.fileno(), sample)
    pipe.send(port)
    try:
        await stop.wait()
    finally:
        loop.remove_reader(pipe.fileno())
        server.stop()
        await server.close_all_connections()
        app.shutdown_storage()


def start_server(path, pipe):
    with pipe:
        asyncio.run(serve(path, pipe))


def read(port, route, args):
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=60)) as client:
        client.request(
            "POST",
            "/experiments/" + route,
            json.dumps(args),
            {"Content-Type": "application/json", "Accept-Encoding": "identity"},
        )
        response = client.getresponse()
        data = response.read()
        if response.status != 200:
            raise RuntimeError(f"{route} returned {response.status}: {data[:120]!r}")
        return len(data)


def receive(pipe):
    if not pipe.poll(60):
        raise TimeoutError("Visdom benchmark server did not respond")
    return pipe.recv()


def measure(path, route, args, readers, repeat):
    context = multiprocessing.get_context("spawn")
    caller, worker = context.Pipe()
    process = context.Process(target=start_server, args=(path, worker))
    process.start()
    worker.close()
    try:
        port = receive(caller)
        times = []
        with ThreadPoolExecutor(max_workers=readers) as pool:
            for iteration in range(repeat + 1):
                caller.send("sample")
                before, _ = receive(caller)
                jobs = [pool.submit(read, port, route, args) for _ in range(readers)]
                sizes = [job.result() for job in jobs]
                caller.send("sample")
                after, peak = receive(caller)
                if len(set(sizes)) != 1:
                    raise ValueError(
                        "Concurrent readers received different response sizes"
                    )
                if iteration:
                    times.append((after - before) / (readers * 1e6))
        return statistics.median(times), sizes[0], peak
    finally:
        try:
            if process.is_alive():
                caller.send("stop")
                process.join(timeout=10)
        finally:
            if process.is_alive():
                process.terminate()
            process.join()
            caller.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=positive_int, default=100)
    parser.add_argument("--points", type=positive_int, default=1000)
    parser.add_argument("--repeat", type=positive_int, default=3)
    args = parser.parse_args()
    if args.runs < 2:
        parser.error("comparison needs at least two runs")
    search = {
        "query": "status = finished",
        "sort_by": "metric.loss",
        "descending": False,
        "limit": 10,
    }
    compare = {"env_ids": ["run-000", "run-001"]}
    scenarios = (
        ("top ten", ("search", search), ("search", search)),
        ("compare two", ("compare", compare), ("compare", compare)),
        (
            "loss curve",
            ("compare", {"env_ids": ["run-000"]}),
            ("history", {"eid": "run-000", "metric": "loss", "limit": 100}),
        ),
    )
    with tempfile.TemporaryDirectory() as path:
        seed(path, args.runs, args.points)
        print(
            f"{args.runs} runs, {args.points} observations/run, {args.repeat} measured batches"
        )
        print(
            f"{'Read':<13} {'Response':<8} {'Readers':>7} {'CPU ms/req':>11} {'Bytes/req':>10} {'Peak MiB':>10}"
        )
        for name, full, summary in scenarios:
            for readers in (1, 4):
                for mode, (route, body) in (("full", full), ("compact", summary)):
                    if mode == "compact":
                        body = {**body, "view": "summary"}
                    cpu, size, peak = measure(path, route, body, readers, args.repeat)
                    print(
                        f"{name:<13} {mode:<8} {readers:7} {cpu:11.2f} {size:10} {peak:10.1f}",
                        flush=True,
                    )


if __name__ == "__main__":
    main()
