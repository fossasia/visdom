# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import time

from visdom.experiments.models import (
    Experiment,
    LazyMetricList,
    Param,
    STATUS_FAILED,
    STATUS_FINISHED,
    Tag,
)

MAX_TIMESTAMP = 100_000_000_000


def _field(args, field, kind, default):
    value = args.get(field)
    if value is None:
        return default
    if not isinstance(value, kind):
        expected = "a string" if kind is str else "an object"
        raise ValueError("'{0}' must be {1}".format(field, expected))
    return value


def _date(value, field, default=None):
    if value is None:
        return default
    if type(value) not in (int, float) or not 0 <= value < MAX_TIMESTAMP:
        raise ValueError("'{0}' must be a Unix timestamp in seconds".format(field))
    return value


def _observation(key, row, created_at):
    if (
        not isinstance(row, list)
        or len(row) != 3
        or type(row[0]) not in (int, type(None))
        or type(row[1]) not in (int, float, type(None))
    ):
        raise ValueError(f"metric {key!a} rows must be [step, value, timestamp]")
    step, value, timestamp = row
    timestamp = _date(timestamp, "timestamp", created_at)
    return {"key": key, "value": value, "step": step, "timestamp": timestamp}


def build_imported_experiment(env_id, args):
    source = _field(args, "source", str, "").strip()
    if not source:
        raise ValueError("'source' must name the tool the run came from")
    status = _field(args, "status", str, STATUS_FINISHED)
    if status not in (STATUS_FINISHED, STATUS_FAILED):
        raise ValueError("an imported run must be 'finished' or 'failed'")
    tags = _field(args, "tags", dict, {})
    if not all(isinstance(value, str) for value in tags.values()):
        raise ValueError("tag values must be strings")
    created_at = _date(args.get("created_at"), "created_at", time.time())
    observations = []
    for key, rows in _field(args, "metrics", dict, {}).items():
        if not isinstance(rows, list):
            raise ValueError("metric {0!a} must be a list of rows".format(key))
        observations.extend(_observation(key, row, created_at) for row in rows)
    return Experiment(
        env_id=env_id,
        name=_field(args, "name", str, ""),
        description=_field(args, "description", str, ""),
        status=status,
        created_at=created_at,
        finished_at=_date(args.get("finished_at"), "finished_at"),
        params=[Param(*item) for item in _field(args, "params", dict, {}).items()],
        metrics=LazyMetricList(observations),
        tags=[Tag(*item) for item in tags.items()],
        source=source,
    )
