# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Compare model latency distributions with horizontal boxplots."""

import numpy as np
from visdom import Visdom


if __name__ == "__main__":
    vis = Visdom()
    latency = np.array([[12, 18], [14, 20], [13, 23], [17, 24], [15, 22]])
    vis.boxplot(
        latency,
        opts={
            "orientation": "h",
            "legend": ["Baseline model", "Optimized model"],
            "xlabel": "Inference latency (ms)",
            "title": "Model latency distributions",
        },
    )
