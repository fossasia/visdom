# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Unit tests for the Keras layer weight histogram snapshot helper."""

from unittest.mock import Mock

import numpy as np
import pytest

import visdom.loggers as loggers
from visdom.loggers import plot_keras_weights

pytestmark = pytest.mark.unit


class _DummyLayer:
    def __init__(self, weights):
        self._weights = weights

    def get_weights(self):
        return self._weights


class _DummyModel:
    def __init__(self, layers):
        self._layers = layers

    def get_layer(self, name):
        if name not in self._layers:
            raise ValueError("No such layer: {}".format(name))
        return self._layers[name]


def _make_model():
    kernel = np.array([[0.1, -0.2, 0.3], [0.4, -0.5, 0.6]], dtype=np.float32)
    bias = np.array([0.01, -0.02, 0.03], dtype=np.float32)
    return _DummyModel(
        {
            "dense_1": _DummyLayer([kernel, bias]),
            "conv_1": _DummyLayer(
                [np.arange(12, dtype=np.float32).reshape(2, 2, 1, 3)]
            ),
            "scalar_1": _DummyLayer([np.array(1.5, dtype=np.float32)]),
            "dropout_1": _DummyLayer([]),
        }
    )


def test_exported_from_loggers_package():
    assert "plot_keras_weights" in loggers.__all__
    assert loggers.plot_keras_weights is plot_keras_weights


def test_plots_default_weight_index_flattened_with_default_opts():
    viz = Mock()
    viz.histogram.return_value = "win_kernel"
    model = _make_model()

    win = plot_keras_weights(viz, model, "dense_1")

    assert win == "win_kernel"
    viz.histogram.assert_called_once()
    args, kwargs = viz.histogram.call_args
    np.testing.assert_allclose(args[0], [0.1, -0.2, 0.3, 0.4, -0.5, 0.6])
    assert args[0].ndim == 1
    assert args[0].dtype == np.float64
    assert kwargs["win"] is None
    assert kwargs["env"] is None
    assert kwargs["opts"] == {
        "title": "dense_1 weights[0]",
        "xlabel": "weight value",
        "ylabel": "count",
    }


@pytest.mark.parametrize("index", [1, np.int64(1)])
def test_selects_requested_weight_index(index):
    viz = Mock()
    viz.histogram.return_value = "win_bias"
    model = _make_model()

    win = plot_keras_weights(viz, model, "dense_1", weight_index=index)

    assert win == "win_bias"
    args, kwargs = viz.histogram.call_args
    np.testing.assert_allclose(args[0], [0.01, -0.02, 0.03])
    assert kwargs["opts"]["title"] == "dense_1 weights[1]"


def test_flattens_high_dim_and_scalar_weights():
    viz = Mock()
    model = _make_model()

    plot_keras_weights(viz, model, "conv_1")
    conv_vals = viz.histogram.call_args.args[0]
    assert conv_vals.shape == (12,)
    np.testing.assert_array_equal(conv_vals, np.arange(12, dtype=np.float64))

    viz.histogram.reset_mock()
    plot_keras_weights(viz, model, "scalar_1")
    scalar_vals = viz.histogram.call_args.args[0]
    assert scalar_vals.shape == (1,)
    np.testing.assert_allclose(scalar_vals, [1.5])


def test_forwards_win_env_and_opts_without_mutating_caller_opts():
    viz = Mock()
    viz.histogram.return_value = False
    model = _make_model()
    caller_opts = {"title": "Custom Kernel", "numbins": 12}
    original = caller_opts.copy()

    result = plot_keras_weights(
        viz,
        model,
        "dense_1",
        weight_index=0,
        win="w1",
        env="keras_eval",
        opts=caller_opts,
    )

    assert result is False
    assert caller_opts == original
    _, kwargs = viz.histogram.call_args
    assert kwargs["win"] == "w1"
    assert kwargs["env"] == "keras_eval"
    assert kwargs["opts"] == {
        "title": "Custom Kernel",
        "numbins": 12,
        "xlabel": "weight value",
        "ylabel": "count",
    }


def test_end_to_end_histogram_payload_with_visdom_client(capture_send):
    model = _make_model()

    sent = capture_send(
        lambda client: plot_keras_weights(
            client,
            model,
            "dense_1",
            weight_index=0,
            win="dense_hist",
            env="keras_snap",
            opts={"numbins": 4},
        )
    )

    assert sent["payload"]["win"] == "dense_hist"
    assert sent["payload"]["eid"] == "keras_snap"
    trace = sent["payload"]["data"][0]
    assert trace["type"] == "bar"
    assert len(trace["y"]) == 4
    assert sum(trace["y"]) == 6
    assert sent["payload"]["layout"]["title"]["text"] == "dense_1 weights[0]"


@pytest.mark.parametrize("dtype", [np.float16, np.float32, np.float64])
def test_low_precision_floats_are_widened_to_float64(dtype):
    viz = Mock()
    model = _DummyModel({"l": _DummyLayer([np.array([1.0, 2.0, 3.0], dtype=dtype)])})

    plot_keras_weights(viz, model, "l")

    passed = viz.histogram.call_args.args[0]
    assert passed.dtype == np.float64
    np.testing.assert_allclose(passed, [1.0, 2.0, 3.0])


@pytest.mark.parametrize("dtype", [np.int32, np.uint8])
def test_integer_weights_are_accepted(capture_send, dtype):
    model = _DummyModel({"q": _DummyLayer([np.array([[1, 2], [3, 4]], dtype=dtype)])})

    sent = capture_send(
        lambda client: plot_keras_weights(client, model, "q", opts={"numbins": 2})
    )

    assert sum(sent["payload"]["data"][0]["y"]) == 4


def test_large_constant_float32_weights_plot_without_error(capture_send):
    model = _DummyModel({"big": _DummyLayer([np.full((4,), 2**54, dtype=np.float32)])})

    sent = capture_send(
        lambda client: plot_keras_weights(client, model, "big", opts={"numbins": 3})
    )

    trace = sent["payload"]["data"][0]
    assert sum(trace["y"]) == 4
    assert np.isfinite(trace["x"]).all()


def test_masked_weights_compress_or_reject_when_all_masked():
    viz = Mock()
    partially_masked = np.ma.array([1.0, 2.0, 3.0], mask=[False, True, False])
    all_masked = np.ma.array([1.0, 2.0], mask=[True, True])
    model = _DummyModel(
        {
            "partial": _DummyLayer([partially_masked]),
            "empty_mask": _DummyLayer([all_masked]),
        }
    )

    plot_keras_weights(viz, model, "partial")
    np.testing.assert_allclose(viz.histogram.call_args.args[0], [1.0, 3.0])

    with pytest.raises(ValueError, match="empty"):
        plot_keras_weights(viz, model, "empty_mask")


@pytest.mark.parametrize("bad_viz", [None, object()])
def test_invalid_viz_raises_type_error(bad_viz):
    with pytest.raises(TypeError, match="histogram"):
        plot_keras_weights(bad_viz, _make_model(), "dense_1")


@pytest.mark.parametrize("bad_model", [None, object()])
def test_invalid_model_raises_type_error(bad_model):
    with pytest.raises(TypeError, match="get_layer"):
        plot_keras_weights(Mock(), bad_model, "dense_1")


def test_invalid_layer_name_raises():
    viz = Mock()
    model = _make_model()

    with pytest.raises(TypeError, match="layer_name"):
        plot_keras_weights(viz, model, 123)

    with pytest.raises(ValueError, match="layer_name"):
        plot_keras_weights(viz, model, "   ")

    with pytest.raises(ValueError, match="No such layer"):
        plot_keras_weights(viz, model, "missing_layer")


def test_layer_without_get_weights_or_bad_return_raises_type_error():
    viz = Mock()
    bad_model = _DummyModel(
        {
            "no_method": object(),
            "returns_none": _DummyLayer(None),
            "returns_ndarray": _DummyLayer(np.array([1.0, 2.0])),
            "returns_str": _DummyLayer("not_a_list"),
        }
    )

    with pytest.raises(TypeError, match="get_weights"):
        plot_keras_weights(viz, bad_model, "no_method")

    for name in ("returns_none", "returns_ndarray", "returns_str"):
        with pytest.raises(TypeError, match="sequence"):
            plot_keras_weights(viz, bad_model, name)


def test_layer_with_no_weights_raises_value_error():
    viz = Mock()
    with pytest.raises(ValueError, match="no weights"):
        plot_keras_weights(viz, _make_model(), "dropout_1")


@pytest.mark.parametrize("bad_index", [True, False, 0.5, "0", None])
def test_non_integer_weight_index_raises_type_error(bad_index):
    with pytest.raises(TypeError, match="weight_index"):
        plot_keras_weights(Mock(), _make_model(), "dense_1", weight_index=bad_index)


@pytest.mark.parametrize("oob_index", [-1, 2, 10])
def test_out_of_range_weight_index_raises_index_error(oob_index):
    with pytest.raises(IndexError, match="out of range"):
        plot_keras_weights(Mock(), _make_model(), "dense_1", weight_index=oob_index)


@pytest.mark.parametrize(
    "empty_arr", [np.array([], dtype=np.float32), np.empty((0, 4))]
)
def test_empty_weight_array_raises_value_error(empty_arr):
    model = _DummyModel({"empty": _DummyLayer([empty_arr])})
    with pytest.raises(ValueError, match="empty"):
        plot_keras_weights(Mock(), model, "empty")


@pytest.mark.parametrize(
    "bad_values",
    [
        np.array([0.1, np.nan, 0.3], dtype=np.float32),
        np.array([0.1, np.inf, 0.3], dtype=np.float32),
        np.array([0.1, -np.inf, 0.3], dtype=np.float32),
    ],
)
def test_non_finite_weights_raise_value_error(bad_values):
    model = _DummyModel({"bad": _DummyLayer([bad_values])})
    with pytest.raises(ValueError, match="non-finite"):
        plot_keras_weights(Mock(), model, "bad")


@pytest.mark.parametrize(
    "bad_arr",
    [
        np.array([True, False]),
        np.array([1 + 2j, 3 + 4j], dtype=np.complex64),
        np.array(["a", "b"]),
        np.array([{"a": 1}], dtype=object),
    ],
)
def test_unsupported_dtype_raises_type_error(bad_arr):
    model = _DummyModel({"bad": _DummyLayer([bad_arr])})
    with pytest.raises(TypeError, match="Unsupported weight array dtype"):
        plot_keras_weights(Mock(), model, "bad")


def test_invalid_opts_raises_type_error():
    with pytest.raises(TypeError, match="opts"):
        plot_keras_weights(Mock(), _make_model(), "dense_1", opts=["numbins"])
