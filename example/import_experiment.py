#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Import an exported experiment JSON file into a Visdom data directory."""

import argparse
import json

from visdom.data_model import JSONStore
from visdom.experiments import ExperimentStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "experiment_json", help="path to an exported experiment JSON file"
    )
    parser.add_argument("--env-path", default="./visdom-data")
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="replace experiment metadata if the environment already has it",
    )
    args = parser.parse_args()

    with open(args.experiment_json, encoding="utf-8") as source:
        document = json.load(source)
    experiment = ExperimentStore(JSONStore(args.env_path)).import_experiment(
        document, overwrite=args.overwrite
    )
    print(
        "Imported experiment {0!r} into environment {1!r}".format(
            experiment.name, experiment.env_id
        )
    )


if __name__ == "__main__":
    main()
