#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Visualize the symbolic structure of a Keras 3 model in Visdom."""

import numpy as np


def plot_keras_model(viz, model, *, env=None, win=None, opts=None):
    """Draw a built Keras 3 Functional or Sequential model as a directed graph.

    Each vertex represents one symbolic operation call, so a shared layer
    called twice has two vertices. Nested models are shown as single calls.
    Subclassed models are not supported. This shows
    the symbolic structure, not the low-level TensorFlow execution graph.

    ``viz`` is a Visdom client. ``opts`` is copied and forwarded to
    ``Visdom.scatter``; the helper controls labels and graph layout.
    The return value is the window ID returned by ``Visdom.scatter``.
    """
    graph = getattr(model, "_functional", None) or model
    by_depth = getattr(graph, "_nodes_by_depth", None)
    if not by_depth:
        raise ValueError("A built Keras 3 Functional or Sequential model is required")

    nodes = [
        node for depth in sorted(by_depth, reverse=True) for node in by_depth[depth]
    ]
    if any(
        not hasattr(node, "operation") or not hasattr(node, "parent_nodes")
        for node in nodes
    ):
        raise ValueError("A built Keras 3 Functional or Sequential model is required")
    indices = {id(node): index for index, node in enumerate(nodes)}
    edges = []
    for target, node in enumerate(nodes):
        for parent in node.parent_nodes:
            if id(parent) not in indices:
                raise ValueError("The model graph contains an external dependency")
            edges.append((indices[id(parent)], target))

    labels = [
        "{} ({})".format(node.operation.name, type(node.operation).__name__)
        for node in nodes
    ]
    # Fixed columns by depth make the data flow readable on first load. The
    # plot remains zoomable for larger models and retains isolated operations.
    coordinates = []
    for column, depth in enumerate(sorted(by_depth, reverse=True)):
        group = by_depth[depth]
        for row in range(len(group)):
            coordinates.append((float(column), float((len(group) - 1) / 2 - row)))

    arrows = [
        {
            "x": coordinates[target][0],
            "y": coordinates[target][1],
            "ax": coordinates[source][0],
            "ay": coordinates[source][1],
            "xref": "x",
            "yref": "y",
            "axref": "x",
            "ayref": "y",
            "text": "",
            "showarrow": True,
            "arrowhead": 2,
            "standoff": 10,
            "startstandoff": 10,
        }
        for source, target in edges
    ]
    graph_opts = dict(opts or {})
    graph_opts.update(
        textlabels=labels,
        traceopts={"plotly": {"1": {"textposition": "top center"}}},
        layoutopts={
            "plotly": {
                "annotations": arrows,
                "xaxis": {
                    "visible": False,
                    "range": [-0.6, max(x for x, _ in coordinates) + 0.6],
                },
                "yaxis": {
                    "visible": False,
                    "range": [
                        min(y for _, y in coordinates) - 0.7,
                        max(y for _, y in coordinates) + 0.7,
                    ],
                },
            }
        },
    )
    graph_opts.setdefault("width", 1000)
    graph_opts.setdefault("height", 600)
    graph_opts.setdefault("title", "Model structure: {}".format(model.name))
    return viz.scatter(np.asarray(coordinates), opts=graph_opts, env=env, win=win)
