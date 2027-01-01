#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import numpy as np
import torch
import visdom
from torch.profiler import ProfilerActivity, profile


def main():
    torch.manual_seed(42)

    model = torch.nn.Sequential(
        torch.nn.Linear(128, 256),
        torch.nn.ReLU(),
        torch.nn.Linear(256, 64),
        torch.nn.ReLU(),
        torch.nn.Linear(64, 10),
    )
    inputs = torch.randn(32, 128)
    viz = visdom.Visdom(env="pytorch-profiler", raise_exceptions=True)

    with profile(activities=[ProfilerActivity.CPU]) as prof:
        for _ in range(10):
            model(inputs)

    # Self time excludes time spent in child operators.
    events = sorted(
        prof.key_averages(),
        key=lambda event: event.self_cpu_time_total,
        reverse=True,
    )
    top_events = [event for event in events if event.self_cpu_time_total > 0][:8]

    if not top_events:
        print("No operators with self CPU time were recorded.")
        return

    operator_names = [event.key for event in top_events]
    self_cpu_times_ms = np.asarray(
        [event.self_cpu_time_total / 1000 for event in top_events]
    )
    rows = [
        [event.key, event.count, round(event.self_cpu_time_total / 1000, 3)]
        for event in top_events
    ]

    viz.table(
        data=rows,
        headers=["Operator", "Calls", "Self CPU time (ms)"],
        env=viz.env,
        opts={"title": "Top operators by self CPU time"},
    )
    viz.bar(
        X=self_cpu_times_ms,
        env=viz.env,
        opts={
            "title": "Top operators by self CPU time",
            "rownames": operator_names,
        },
    )

    print("Profiling results sent to Visdom environment:", viz.env)


if __name__ == "__main__":
    main()
