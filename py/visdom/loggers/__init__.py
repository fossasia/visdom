#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

from visdom.pytorch import VisdomLogger
from visdom.loggers.keras_weights import plot_keras_weights
from visdom.loggers.sklearn import VisdomSklearnLogger
from visdom.loggers.system_monitor import VisdomSystemMonitor

__all__ = [
    "VisdomLogger",
    "VisdomSklearnLogger",
    "VisdomSystemMonitor",
    "plot_keras_weights",
]

try:
    from visdom.loggers.xgboost import VisdomXGBLogger

    __all__.append("VisdomXGBLogger")
except ImportError:
    pass

try:
    from visdom.loggers.keras import VisdomKerasLogger

    __all__.append("VisdomKerasLogger")
except ImportError:
    pass

try:
    from visdom.loggers.lightning import VisdomLightningLogger

    __all__.append("VisdomLightningLogger")
except ImportError:
    pass


def __getattr__(name):
    # Loaded on first use: transformers pulls in torch, which users of the
    # other loggers should not have to wait for.
    if name == "VisdomCallback":
        from visdom.loggers.transformers import VisdomCallback

        return VisdomCallback
    raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))
