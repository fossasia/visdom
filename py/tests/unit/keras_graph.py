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
