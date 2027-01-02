# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Show repeated display labels in separate branches of a sunburst chart."""

from visdom import Visdom


if __name__ == "__main__":
    vis = Visdom()
    vis.sunburst(
        labels=["Root", "Train", "Validation", "Loss", "Loss"],
        parents=["", "root", "root", "train", "val"],
        values=[0, 0, 0, 3, 5],
        ids=["root", "train", "val", "train/loss", "val/loss"],
        opts={"title": "Sunburst with repeated labels"},
    )
