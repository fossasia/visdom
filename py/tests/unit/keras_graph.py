#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

from unittest.mock import Mock

import pytest

keras = pytest.importorskip("keras")
if int(keras.__version__.split(".")[0]) < 3:
    pytest.skip("Keras 3 is required", allow_module_level=True)

from visdom.loggers.keras_graph import plot_keras_model

pytestmark = pytest.mark.unit


def test_functional_graph_preserves_branches_and_shared_calls():
    inputs = keras.Input(shape=(3,), name="input")
    shared = keras.layers.Dense(3, name="shared")
    output = keras.layers.Add(name="sum")([shared(inputs), shared(inputs)])
    model = keras.Model(inputs, output, name="branching")
    viz = Mock()
    options = {"width": 640}

    result = plot_keras_model(viz, model, env="run", win="structure", opts=options)

    assert result == viz.scatter.return_value
    points = viz.scatter.call_args.args[0].tolist()
    kwargs = viz.scatter.call_args.kwargs
    labels = kwargs["opts"]["textlabels"]
    arrows = kwargs["opts"]["layoutopts"]["plotly"]["annotations"]
    edges = [
        (
            points.index([arrow["ax"], arrow["ay"]]),
            points.index([arrow["x"], arrow["y"]]),
        )
        for arrow in arrows
    ]
    assert len(labels) == 4
    assert sum(label.startswith("shared (") for label in labels) == 2
    assert len(edges) == 4
    assert {
        labels[src].split(" (")[0]
        for src, dst in edges
        if labels[dst].startswith("sum (")
    } == {"shared"}
    input_index = next(
        i for i, label in enumerate(labels) if label.startswith("input (")
    )
    shared_indices = {
        i for i, label in enumerate(labels) if label.startswith("shared (")
    }
    output_index = next(
        i for i, label in enumerate(labels) if label.startswith("sum (")
    )
    assert set(edges) == {(input_index, i) for i in shared_indices} | {
        (i, output_index) for i in shared_indices
    }
    assert options == {"width": 640}
    assert all(arrow["showarrow"] for arrow in arrows)
    assert kwargs["env"] == "run" and kwargs["win"] == "structure"


def test_sequential_graph_and_unsupported_model():
    model = keras.Sequential([keras.Input(shape=(3,)), keras.layers.Dense(1)])
    viz = Mock()
    plot_keras_model(viz, model)
    assert len(viz.scatter.call_args.args[0]) == 2
    arrows = viz.scatter.call_args.kwargs["opts"]["layoutopts"]["plotly"]["annotations"]
    assert len(arrows) == 1
    assert arrows[0]["ax"] != arrows[0]["x"]
    with pytest.raises(ValueError, match="Functional or Sequential"):
        plot_keras_model(viz, keras.Model())


def test_single_input_model_keeps_isolated_operation():
    inputs = keras.Input(shape=(3,))
    viz = Mock()
    plot_keras_model(viz, keras.Model(inputs, inputs))
    assert len(viz.scatter.call_args.args[0]) == 1
    assert not viz.scatter.call_args.kwargs["opts"]["layoutopts"]["plotly"][
        "annotations"
    ]


def test_residual_connection_uses_separate_lane_and_preserves_options():
    from copy import deepcopy

    inputs = keras.Input(shape=(3,), name="input")
    dense = keras.layers.Dense(3, name="dense")(inputs)
    output = keras.layers.Add(name="sum")([inputs, dense])
    model = keras.Model(inputs, output)
    opts = {
        "layoutopts": {
            "plotly": {
                "paper_bgcolor": "pink",
                "annotations": [{"text": "custom", "x": 0, "y": 0}],
                "xaxis": {"showgrid": True},
            }
        },
        "traceopts": {"plotly": {"1": {"marker": {"color": "red"}}}},
    }
    original = deepcopy(opts)
    viz = Mock()
    plot_keras_model(viz, model, opts=opts)
    sent = viz.scatter.call_args.kwargs["opts"]
    layout = sent["layoutopts"]["plotly"]
    assert opts == original
    assert layout["paper_bgcolor"] == "pink"
    assert layout["xaxis"]["showgrid"] is True
    assert layout["annotations"][0]["text"] == "custom"
    assert sent["traceopts"]["plotly"]["1"]["marker"]["color"] == "red"
    assert sent["traceopts"]["plotly"]["1"]["textposition"] == "top center"
    assert len(layout["shapes"]) == 5
    assert min(shape["y0"] for shape in layout["shapes"]) < 0
    assert layout["yaxis"]["range"][0] < min(shape["y0"] for shape in layout["shapes"])


def test_deep_chain_adjacent_arrows_have_no_standoff():
    inputs = keras.Input(shape=(3,))
    x = inputs
    for _ in range(60):
        x = keras.layers.Dense(3)(x)
    viz = Mock()
    plot_keras_model(viz, keras.Model(inputs, x))
    layout = viz.scatter.call_args.kwargs["opts"]["layoutopts"]["plotly"]
    assert len(layout["annotations"]) == 60
    assert all(a["standoff"] == a["startstandoff"] == 0 for a in layout["annotations"])


def test_deep_model_default_width_grows_but_explicit_width_is_preserved():
    inputs = keras.Input(shape=(3,))
    x = inputs
    for _ in range(120):
        x = keras.layers.Dense(3)(x)
    model = keras.Model(inputs, keras.layers.Add()([inputs, x]))
    viz = Mock()
    plot_keras_model(viz, model)
    assert viz.scatter.call_args.kwargs["opts"]["width"] == 200 + 20 * 122
    plot_keras_model(viz, model, opts={"width": 700})
    assert viz.scatter.call_args.kwargs["opts"]["width"] == 700


def test_deep_residual_arrow_stays_within_target_column_gap():
    inputs = keras.Input(shape=(3,))
    x = inputs
    for _ in range(25):
        x = keras.layers.Dense(3)(x)
    output = keras.layers.Add()([inputs, x])
    viz = Mock()
    plot_keras_model(viz, keras.Model(inputs, output))
    layout = viz.scatter.call_args.kwargs["opts"]["layoutopts"]["plotly"]
    last = layout["shapes"][-1]
    skip = [
        a
        for a in layout["annotations"]
        if a["x"] == last["x1"]
        and a["y"] == last["y1"]
        and a["ax"] == last["x0"]
        and a["ay"] == last["y0"]
    ]
    assert len(skip) == 1
    assert skip[0]["axref"] == "x" and skip[0]["ayref"] == "y"
    assert 0 < skip[0]["x"] - skip[0]["ax"] < 0.5
    assert skip[0]["standoff"] == 0
    assert any(
        shape["x1"] == skip[0]["x"] and shape["y1"] == skip[0]["y"]
        for shape in layout["shapes"]
    )


def test_parallel_residuals_use_distinct_vertical_lanes():
    a = keras.Input(shape=(3,), name="a")
    b = keras.Input(shape=(3,), name="b")
    out_a = keras.layers.Add()([a, keras.layers.Dense(3)(a)])
    out_b = keras.layers.Add()([b, keras.layers.Dense(3)(b)])
    viz = Mock()
    plot_keras_model(viz, keras.Model([a, b], [out_a, out_b]))
    shapes = viz.scatter.call_args.kwargs["opts"]["layoutopts"]["plotly"]["shapes"]
    assert len(shapes) == 10
    assert shapes[1]["x0"] != shapes[6]["x0"]
    assert shapes[3]["x0"] != shapes[8]["x0"]


def test_reversed_axis_keeps_skip_arrow_aligned_with_last_segment():
    inputs = keras.Input(shape=(3,))
    output = keras.layers.Add()([inputs, keras.layers.Dense(3)(inputs)])
    viz = Mock()
    plot_keras_model(
        viz,
        keras.Model(inputs, output),
        opts={"layoutopts": {"plotly": {"xaxis": {"range": [2.6, -0.6]}}}},
    )
    layout = viz.scatter.call_args.kwargs["opts"]["layoutopts"]["plotly"]
    last = layout["shapes"][-1]
    skip = [
        a
        for a in layout["annotations"]
        if (a["ax"], a["ay"], a["x"], a["y"])
        == (last["x0"], last["y0"], last["x1"], last["y1"])
    ]
    assert len(skip) == 1
    assert skip[0]["axref"] == "x" and skip[0]["ayref"] == "y"
    assert layout["xaxis"]["range"] == [2.6, -0.6]


def test_deep_trunk_short_output_arrow_does_not_reach_previous_column():
    inputs = keras.Input(shape=(3,))
    trunk = inputs
    for _ in range(60):
        trunk = keras.layers.Dense(3)(trunk)
    outputs = [
        keras.layers.Activation("linear")(trunk),
        keras.layers.Activation("linear")(inputs),
        keras.layers.Activation("linear")(trunk),
    ]
    viz = Mock()
    plot_keras_model(viz, keras.Model(inputs, outputs))
    layout = viz.scatter.call_args.kwargs["opts"]["layoutopts"]["plotly"]
    last = layout["shapes"][-1]
    arrow = next(
        a
        for a in layout["annotations"]
        if (a["ax"], a["ay"], a["x"], a["y"])
        == (last["x0"], last["y0"], last["x1"], last["y1"])
    )
    assert arrow["axref"] == "x" and arrow["ayref"] == "y"
    assert 0 < arrow["x"] - arrow["ax"] < 0.5
