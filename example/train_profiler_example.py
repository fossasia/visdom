#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import torch
import visdom
from torch.profiler import ProfilerActivity, profile

from visdom.loggers import VisdomProfilerLogger


def main():
    torch.manual_seed(42)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

    model = torch.nn.Sequential(
        torch.nn.Linear(128, 256),
        torch.nn.ReLU(),
        torch.nn.Linear(256, 64),
        torch.nn.ReLU(),
        torch.nn.Linear(64, 10),
    ).to(device)

    inputs = torch.randn(32, 128, device=device)

    activities = [ProfilerActivity.CPU]
    if device.type == "cuda":
        activities.append(ProfilerActivity.CUDA)

    viz = visdom.Visdom()
    logger = VisdomProfilerLogger(
        viz,
        env="pytorch-profiler",
        top_k=20,
    )

    with profile(
        activities=activities,
        record_shapes=True,
        profile_memory=True,
    ) as prof:
        for _ in range(10):
            model(inputs)

    events = logger.log(prof)

    print("Profiling completed.")
    print("Operators visualized:", len(events))
    print("Visdom environment:", logger.env)


if __name__ == "__main__":
    main()
