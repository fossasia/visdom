#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

from unittest.mock import Mock

import numpy as np
import pytest

from visdom.loggers.keras_weights import plot_keras_weights

pytestmark = pytest.mark.unit


def test_selected_weight_array_and_options():
    model = Mock()
    model.get_layer.return_value.get_weights.return_value = [
        np.ones((2, 2)),
        np.array([2.0, 3.0]),
    ]
    viz = Mock()
    opts = {"numbins": 2}
    result = plot_keras_weights(
        viz, model, "dense", weight_index=1, win="weights", env="run", opts=opts
    )
    model.get_layer.assert_called_once_with(name="dense")
    np.testing.assert_array_equal(viz.histogram.call_args.args[0], [2.0, 3.0])
    assert viz.histogram.call_args.kwargs == {
        "win": "weights",
        "env": "run",
        "opts": {"numbins": 2, "title": "dense weights [1]"},
    }
    assert opts == {"numbins": 2}
    assert result is viz.histogram.return_value


@pytest.mark.parametrize("index", [-1, True, 1.5, "0"])
def test_invalid_index_never_sends(index):
    viz = Mock()
    with pytest.raises(ValueError, match="weight_index"):
        plot_keras_weights(viz, Mock(), "dense", weight_index=index)
    viz.histogram.assert_not_called()


@pytest.mark.parametrize("values", [[], [float("nan")], [float("inf")], [1j], ["2"]])
def test_invalid_weights_never_send(values):
    model = Mock()
    model.get_layer.return_value.get_weights.return_value = [np.asarray(values)]
    viz = Mock()
    with pytest.raises(ValueError, match="weight array"):
        plot_keras_weights(viz, model, "dense")
    viz.histogram.assert_not_called()


def test_missing_weights_never_send():
    model = Mock()
    model.get_layer.return_value.get_weights.return_value = []
    viz = Mock()
    with pytest.raises(ValueError, match="no weight array"):
        plot_keras_weights(viz, model, "dense")
    viz.histogram.assert_not_called()


def test_low_precision_values_are_widened_before_plotting():
    model = Mock()
    original = np.array(
        [1.0, np.nextafter(np.float32(1), np.float32(2))], dtype=np.float32
    )
    model.get_layer.return_value.get_weights.return_value = [original]
    viz = Mock()
    plot_keras_weights(viz, model, "dense")
    sent = viz.histogram.call_args.args[0]
    assert sent.dtype == np.float64
    np.testing.assert_array_equal(sent, original.astype(np.float64))


def test_real_keras_dense_weights_make_histogram_payload(tmp_path):
    keras = pytest.importorskip("keras")
    from visdom import Visdom

    model = keras.Sequential(
        [keras.Input(shape=(2,)), keras.layers.Dense(2, name="dense")]
    )
    model.get_layer("dense").set_weights(
        [np.array([[-2.0, -1.0], [1.0, 2.0]]), np.array([0.0, 1.0])]
    )
    viz = Visdom(offline=True, log_to_filename=str(tmp_path / "offline.log"))
    viz._send = Mock(return_value="window")
    assert plot_keras_weights(viz, model, "dense", opts={"numbins": 2}) == "window"
    data = viz._send.call_args.args[0]["data"][0]
    assert sum(data["y"]) == 4
    assert data["y"] == [2, 2]


@pytest.mark.parametrize("dtype", ["bfloat16", "bool"])
def test_real_keras_special_weight_dtypes(dtype, tmp_path):
    keras = pytest.importorskip("keras")
    from visdom import Visdom

    class WeightLayer(keras.layers.Layer):
        def build(self, input_shape):
            self.weight = self.add_weight(
                shape=(2,), dtype=dtype, initializer="zeros", trainable=False
            )

        def call(self, inputs):
            return inputs

    model = keras.Sequential([keras.Input(shape=(2,)), WeightLayer(name="special")])
    model.get_layer("special").weight.assign([0, 1])
    viz = Visdom(offline=True, log_to_filename=str(tmp_path / "offline.log"))
    viz._send = Mock(return_value="window")
    assert plot_keras_weights(viz, model, "special", opts={"numbins": 2}) == "window"
    assert sum(viz._send.call_args.args[0]["data"][0]["y"]) == 2


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_nonfinite_bfloat16_is_rejected(value):
    ml_dtypes = pytest.importorskip("ml_dtypes")
    model = Mock()
    model.get_layer.return_value.get_weights.return_value = [
        np.array([value], dtype=ml_dtypes.bfloat16)
    ]
    viz = Mock()
    with pytest.raises(ValueError, match="weight array"):
        plot_keras_weights(viz, model, "dense")
    viz.histogram.assert_not_called()
