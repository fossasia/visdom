#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import datetime
import math
import warnings


class VisdomProfilerLogger:
    """Visualize PyTorch profiler statistics in Visdom.

    Accepts a completed PyTorch profiler session and displays:
    - An operator statistics summary table.
    - A bar chart of operators ranked by CPU execution time.
    - A bar chart of operators ranked by device execution time, when available.
    - A grouped memory chart when memory statistics are available.

    PyTorch is not imported by this module. The profiler object is
    consumed through its public key_averages() interface, keeping
    PyTorch an optional dependency.

    Usage::

        import torch
        from torch.profiler import profile, ProfilerActivity

        from visdom import Visdom
        from visdom.loggers import VisdomProfilerLogger

        viz = Visdom()
        logger = VisdomProfilerLogger(viz, env="model_profile")

        model = torch.nn.Linear(128, 10)
        inputs = torch.randn(32, 128)

        with profile(
            activities=[ProfilerActivity.CPU],
            profile_memory=True,
        ) as prof:
            model(inputs)

        logger.log(prof)
    """

    def __init__(
        self,
        viz,
        env=None,
        top_k=20,
        summary_win="profiler_summary",
        cpu_win="profiler_cpu_time",
        device_win="profiler_device_time",
        memory_win="profiler_memory",
    ):
        if isinstance(top_k, bool) or not isinstance(top_k, int):
            raise TypeError("top_k must be a positive integer")
        if top_k < 1:
            raise ValueError("top_k must be >= 1")

        for name, value in (
            ("summary_win", summary_win),
            ("cpu_win", cpu_win),
            ("device_win", device_win),
            ("memory_win", memory_win),
        ):
            if not isinstance(value, str) or not value:
                raise TypeError("{} must be a non-empty string".format(name))

        self.viz = viz
        viz_env = getattr(viz, "env", None)
        self.env = (
            env
            or (viz_env if viz_env and viz_env != "main" else None)
            or "profiler_{}".format(datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
        )

        self.top_k = top_k
        self.summary_win = summary_win
        self.cpu_win = cpu_win
        self.device_win = device_win
        self.memory_win = memory_win

    @staticmethod
    def _number(event, *attributes):
        """Return the first available finite numeric event attribute."""
        for attribute in attributes:
            try:
                value = getattr(event, attribute)
                number = float(value)
            except (
                AttributeError,
                TypeError,
                ValueError,
                OverflowError,
            ):
                continue

            if math.isfinite(number):
                return number

        return 0.0

    @classmethod
    def _extract_events(cls, profiler):
        """Extract normalized statistics from a profiler session."""
        key_averages = getattr(profiler, "key_averages", None)

        if not callable(key_averages):
            raise TypeError("profiler must provide a callable key_averages() method")

        events = list(key_averages())
        results = []

        for event in events:
            name = getattr(event, "key", None)
            if name is None:
                name = "<unknown>"

            count = int(max(0, cls._number(event, "count")))

            results.append(
                {
                    "name": str(name),
                    "count": count,
                    "cpu_time": cls._number(event, "cpu_time_total"),
                    "self_cpu_time": cls._number(event, "self_cpu_time_total"),
                    "device_time": cls._number(
                        event,
                        "device_time_total",
                        "cuda_time_total",
                    ),
                    "cpu_memory": cls._number(event, "cpu_memory_usage"),
                    "device_memory": cls._number(
                        event,
                        "device_memory_usage",
                        "cuda_memory_usage",
                    ),
                }
            )

        results.sort(
            key=lambda item: max(
                item["cpu_time"],
                item["device_time"],
            ),
            reverse=True,
        )

        return results

    def log(self, profiler):
        """Send profiler statistics and charts to Visdom.

        The summary table uses combined CPU/device execution-time
        ranking. Each chart independently ranks all available
        operators by its corresponding metric.

        Returns:
            A list of normalized statistics for the top operators
            included in the summary table.
        """
        all_events = self._extract_events(profiler)

        if not all_events:
            warnings.warn("VisdomProfilerLogger received no profiler events")
            return []

        events = all_events[: self.top_k]

        headers = [
            "Operator",
            "Calls",
            "CPU total (ms)",
            "CPU self (ms)",
            "Device total (ms)",
            "CPU memory delta (MiB)",
            "Device memory delta (MiB)",
        ]

        rows = [
            {
                "Operator": event["name"],
                "Calls": event["count"],
                "CPU total (ms)": round(event["cpu_time"] / 1000, 3),
                "CPU self (ms)": round(event["self_cpu_time"] / 1000, 3),
                "Device total (ms)": round(event["device_time"] / 1000, 3),
                "CPU memory delta (MiB)": round(event["cpu_memory"] / (1024**2), 3),
                "Device memory delta (MiB)": round(
                    event["device_memory"] / (1024**2), 3
                ),
            }
            for event in events
        ]

        # Operator statistics summary.
        self.viz.table(
            rows,
            headers=headers,
            win=self.summary_win,
            env=self.env,
            opts={
                "title": "PyTorch Profiler Summary",
                "editable": False,
            },
        )

        # CPU execution-time chart.
        cpu_events = sorted(
            all_events,
            key=lambda item: item["cpu_time"],
            reverse=True,
        )[: self.top_k]

        self.viz.bar(
            X=[event["cpu_time"] / 1000 for event in cpu_events],
            win=self.cpu_win,
            env=self.env,
            opts={
                "title": "Top Operators by CPU Time (ms)",
                "rownames": [event["name"] for event in cpu_events],
            },
        )

        # Device execution-time chart.
        device_events = sorted(
            (event for event in all_events if event["device_time"] != 0),
            key=lambda item: item["device_time"],
            reverse=True,
        )[: self.top_k]

        if device_events:
            self.viz.bar(
                X=[event["device_time"] / 1000 for event in device_events],
                win=self.device_win,
                env=self.env,
                opts={
                    "title": "Top Operators by Device Time (ms)",
                    "rownames": [event["name"] for event in device_events],
                },
            )

        # Memory allocation/release delta chart.
        memory_events = sorted(
            (
                event
                for event in all_events
                if (event["cpu_memory"] != 0 or event["device_memory"] != 0)
            ),
            key=lambda item: (abs(item["cpu_memory"]) + abs(item["device_memory"])),
            reverse=True,
        )[: self.top_k]

        if memory_events:
            self.viz.bar(
                X=[
                    [
                        event["cpu_memory"] / (1024**2),
                        event["device_memory"] / (1024**2),
                    ]
                    for event in memory_events
                ],
                win=self.memory_win,
                env=self.env,
                opts={
                    "title": "Operator Memory Delta (MiB)",
                    "rownames": [event["name"] for event in memory_events],
                    "legend": [
                        "CPU memory",
                        "Device memory",
                    ],
                },
            )

        return events
