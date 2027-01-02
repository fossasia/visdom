#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Plot a snapshot of a Keras layer's weights."""

import operator

import numpy as np


def plot_keras_weights(
    viz, model, layer_name, *, weight_index=0, win=None, env=None, opts=None
):
    """Plot one weight array from a built Keras layer using ``viz.histogram``.

    ``weight_index`` selects an array in Keras's ``layer.get_weights()``
    order (usually kernel then bias). Pass the same ``win`` to replace a
    previous snapshot. This function does not install a training callback.
    Keras copies all arrays in the layer to host memory in ``get_weights()``.
    Empty, non-real and non-finite arrays are rejected before sending a plot.
    """
    if isinstance(weight_index, (bool, np.bool_)):
        raise ValueError("weight_index must be a non-negative integer")
    try:
        index = operator.index(weight_index)
    except TypeError as exc:
        raise ValueError("weight_index must be a non-negative integer") from exc
    if index < 0:
        raise ValueError("weight_index must be a non-negative integer")
    layer = model.get_layer(name=layer_name)
    weights = layer.get_weights()
    if index >= len(weights):
        raise ValueError(
            "layer {!r} has no weight array at index {}".format(layer_name, index)
        )
    values = np.asarray(weights[index])
    # NumPy represents ml_dtypes.bfloat16 as kind "V"; widen it before
    # validation. Booleans need conversion because histogram binning uses
    # arithmetic that is not defined for boolean arrays.
    if values.dtype.name == "bfloat16" or values.dtype.kind == "b":
        values = values.astype(np.float64)
    if (
        values.size == 0
        or values.dtype.kind not in "iuf"
        or not np.isfinite(values).all()
    ):
        raise ValueError("selected weight array must be non-empty, real and finite")
    plot_opts = dict(opts or {})
    plot_opts.setdefault("title", "{} weights [{}]".format(layer_name, index))
    # Widen low-precision floats before computing narrow histogram bins.
    if values.dtype.kind == "f" and values.dtype.itemsize < 8:
        values = values.astype(np.float64)
    return viz.histogram(values.reshape(-1), win=win, env=env, opts=plot_opts)
