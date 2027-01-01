#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Start a Visdom server, then run this example with Keras 3 installed."""

import keras

import visdom
from visdom.loggers.keras_graph import plot_keras_model


def main():
    inputs = keras.Input(shape=(16,), name="features")
    shared = keras.layers.Dense(8, activation="relu", name="shared_dense")
    first = shared(inputs)
    second = shared(inputs)
    merged = keras.layers.Add(name="merge")([first, second])
    outputs = keras.layers.Dense(1, name="prediction")(merged)
    model = keras.Model(inputs, outputs, name="branching_model")

    plot_keras_model(visdom.Visdom(), model, env="keras_graph", win="model")


if __name__ == "__main__":
    main()
