#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Start a Visdom server before running this example with Keras installed."""

import keras

import visdom
from visdom.loggers.keras_weights import plot_keras_weights


def main():
    model = keras.Sequential(
        [keras.Input(shape=(16,)), keras.layers.Dense(8, name="dense")]
    )
    plot_keras_weights(
        visdom.Visdom(), model, "dense", env="keras_weights", win="weights"
    )


if __name__ == "__main__":
    main()
