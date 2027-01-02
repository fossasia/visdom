#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Visualize the symbolic structure of a Keras 3 model in Visdom."""

from copy import deepcopy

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
            # Zero standoffs keep short edges visible in dense graphs.
            "standoff": 0,
            "startstandoff": 0,
        }
        for source, target in edges
        if abs(coordinates[target][0] - coordinates[source][0]) <= 1
    ]
    shapes = []
    bottom = min(y for _, y in coordinates)
    columns = {}
    for index, (column, _) in enumerate(coordinates):
        columns.setdefault(column, []).append(index)

    def offset(index):
        members = columns[coordinates[index][0]]
        return 0.1 + 0.35 * (members.index(index) + 1) / (len(members) + 1)

    for source, target in edges:
        sx, sy = coordinates[source]
        tx, ty = coordinates[target]
        if abs(tx - sx) <= 1:
            continue
        lane = bottom - 0.7 - len(shapes) * 0.15
        direction = 1 if tx > sx else -1
        points = [
            (sx, sy),
            (sx + direction * offset(source), sy),
            (sx + direction * offset(source), lane),
            (tx - direction * offset(target), lane),
            (tx - direction * offset(target), ty),
            (tx, ty),
        ]
        for start, end in zip(points, points[1:]):
            shapes.append(
                {
                    "type": "line",
                    "xref": "x",
                    "yref": "y",
                    "x0": start[0],
                    "y0": start[1],
                    "x1": end[0],
                    "y1": end[1],
                    "line": {"color": "#444", "width": 2},
                }
            )
        arrows.append(
            {
                "x": tx,
                "y": ty,
                "ax": points[-2][0],
                "ay": points[-2][1],
                "xref": "x",
                "yref": "y",
                "axref": "x",
                "ayref": "y",
                "text": "",
                "showarrow": True,
                "arrowhead": 2,
                "standoff": 0,
            }
        )
    graph_opts = deepcopy(opts or {})
    trace_opts = graph_opts.setdefault("traceopts", {}).setdefault("plotly", {})
    trace_opts.setdefault("1", {}).setdefault("textposition", "top center")
    layout = graph_opts.setdefault("layoutopts", {}).setdefault("plotly", {})
    layout["annotations"] = list(layout.get("annotations", [])) + arrows
    layout["shapes"] = list(layout.get("shapes", [])) + shapes
    xaxis = layout.setdefault("xaxis", {})
    xaxis.setdefault("visible", False)
    xaxis.setdefault("range", [-0.6, max(x for x, _ in coordinates) + 0.6])
    yaxis = layout.setdefault("yaxis", {})
    yaxis.setdefault("visible", False)
    yaxis.setdefault(
        "range",
        [
            min(
                [bottom]
                + [shape["y0"] for shape in shapes]
                + [shape["y1"] for shape in shapes]
            )
            - 0.7,
            max(y for _, y in coordinates) + 0.7,
        ],
    )
    graph_opts.update(
        textlabels=labels,
    )
    # Keep routed arrowheads long enough at the initial zoom of deep models.
    # An explicit caller width remains authoritative.
    graph_opts.setdefault("width", max(1000, 200 + 20 * len(by_depth)))
    graph_opts.setdefault("height", 600)
    graph_opts.setdefault("title", "Model structure: {}".format(model.name))
    return viz.scatter(np.asarray(coordinates), opts=graph_opts, env=env, win=win)
