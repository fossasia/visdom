# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Snapshot helper for plotting a Keras layer's weight distribution in Visdom."""

from collections.abc import Sequence

import numpy as np


def _validate_weight_index(weight_index):
    if isinstance(weight_index, bool) or not isinstance(
        weight_index, (int, np.integer)
    ):
        raise TypeError(
            "weight_index must be an integer, got {!r}".format(
                type(weight_index).__name__
            )
        )
    return int(weight_index)


def _prepare_weight_values(raw_weights, layer_name, weight_index):
    if np.ma.isMaskedArray(raw_weights):
        arr = np.asarray(raw_weights.compressed())
    else:
        arr = np.asarray(raw_weights)

    if arr.dtype.kind not in ("i", "u", "f"):
        raise TypeError(
            "Unsupported weight array dtype {!r} for layer {!r} at index {}; "
            "expected real numeric values".format(arr.dtype, layer_name, weight_index)
        )

    flat = np.ravel(arr)
    if flat.size == 0:
        raise ValueError(
            "Weight array at index {} for layer {!r} is empty".format(
                weight_index, layer_name
            )
        )

    if flat.dtype.kind == "f":
        if not np.isfinite(flat).all():
            raise ValueError(
                "Weight array at index {} for layer {!r} contains non-finite "
                "values (NaN or Inf)".format(weight_index, layer_name)
            )
        if flat.dtype.itemsize < 8:
            flat = flat.astype(np.float64, copy=False)

    return flat


def plot_keras_weights(
    viz,
    model,
    layer_name,
    weight_index=0,
    win=None,
    env=None,
    opts=None,
):
    """Plot a histogram snapshot of one weight array from a built Keras layer.

    This is an explicitly invoked snapshot helper, not automatic per-epoch
    logging. Calling ``layer.get_weights()`` copies all of the layer's weight
    arrays to host memory.

    Parameters
    ----------
    viz : visdom.Visdom
        Connected Visdom client instance providing ``histogram()``.
    model : object
        Built Keras model exposing ``get_layer(name)``.
    layer_name : str
        Name of the layer to inspect.
    weight_index : int, optional
        Zero-based index into ``layer.get_weights()`` (default: ``0``).
    win : str, optional
        Visdom window ID to create or update.
    env : str, optional
        Visdom environment name (defaults to the client's environment).
    opts : dict, optional
        Histogram options forwarded to ``viz.histogram()`` (for example
        ``numbins``, ``title``, ``xlabel``, ``ylabel``). Not mutated in place.

    Returns
    -------
    str or bool
        The window ID returned by ``viz.histogram()`` (or ``False`` if the
        client could not send the plot).
    """
    if viz is None or not callable(getattr(viz, "histogram", None)):
        raise TypeError("viz must provide a callable histogram() method")

    if model is None or not callable(getattr(model, "get_layer", None)):
        raise TypeError("model must provide a callable get_layer() method")

    if not isinstance(layer_name, str):
        raise TypeError(
            "layer_name must be a non-empty string, got {!r}".format(
                type(layer_name).__name__
            )
        )
    if not layer_name.strip():
        raise ValueError("layer_name must be a non-empty string")

    idx = _validate_weight_index(weight_index)

    if opts is not None and not isinstance(opts, dict):
        raise TypeError(
            "opts must be a dict or None, got {!r}".format(type(opts).__name__)
        )

    layer = model.get_layer(layer_name)
    if layer is None or not callable(getattr(layer, "get_weights", None)):
        raise TypeError(
            "Layer {!r} must provide a callable get_weights() method".format(layer_name)
        )

    weights = layer.get_weights()
    if isinstance(weights, (str, bytes, np.ndarray)) or not isinstance(
        weights, Sequence
    ):
        raise TypeError(
            "layer.get_weights() for layer {!r} must return a sequence of "
            "weight arrays".format(layer_name)
        )

    if len(weights) == 0:
        raise ValueError(
            "Layer {!r} has no weights; ensure the layer has weights and the "
            "model is built".format(layer_name)
        )

    if idx < 0 or idx >= len(weights):
        raise IndexError(
            "weight_index {} is out of range for layer {!r} with {} weight "
            "array(s)".format(idx, layer_name, len(weights))
        )

    values = _prepare_weight_values(weights[idx], layer_name, idx)

    plot_opts = {} if opts is None else dict(opts)
    plot_opts.setdefault("title", "{} weights[{}]".format(layer_name, idx))
    plot_opts.setdefault("xlabel", "weight value")
    plot_opts.setdefault("ylabel", "count")

    return viz.histogram(values, win=win, env=env, opts=plot_opts)
