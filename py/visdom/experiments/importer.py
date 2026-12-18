#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Validate an experiment document before it is imported into a store.

The document is the existing :meth:`~visdom.experiments.models.Experiment.to_dict`
form. :meth:`Experiment.from_dict` reads that form leniently, because it reads what
Visdom itself wrote; an import comes from outside, so :func:`parse_experiment`
checks every field first.

Not every experiment Visdom can store is therefore importable: the logging
methods check far less than this does. Refused here, though logging accepts them:

* tags that break the tagging API's rules -- more than 20 of them, a name over
  50 characters, or a value that is not a string;
* metric values that are not a number or null, and steps that are not whole;
* blank param, metric and tag names, and a ``name`` or ``description`` that is
  not a string.

Further rules apply to the document itself:

* ``env_id``, ``status`` and ``created_at`` are required, as is the ``timestamp``
  of every metric. The model fills a missing time with the current one, which is
  right for a live run and would silently misdate a historical one;
* times are finite, non-negative seconds, ``finished_at`` is not before
  ``created_at``, and a running experiment has no ``finished_at``;
* param and tag names are unique; an explicit ``dtype`` must be supported by
  the model, and dtype is inferred only when it is omitted;
* unknown fields are refused, and every value must be storable as JSON;
* ``env_id`` is normalised by ``escape_eid`` like any other, and must then be
  usable as a filename: no null bytes and nothing UTF-8 cannot encode.
"""

import json
import math
import re

from visdom.experiments.models import (
    Experiment,
    Metric,
    Param,
    STATUS_RUNNING,
    VALID_STATUSES,
    infer_dtype,
)
from visdom.experiments.tags import normalize_tags
from visdom.utils.server_utils import escape_eid
from visdom.utils.shared_utils import NanSafeEncoder

VALID_DTYPES = ("bool", "int", "float", "str")
MAX_IMPORT_METRICS = 100_000
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    "CONIN$",
    "CONOUT$",
    *("COM" + str(number) for number in range(1, 10)),
    *("LPT" + str(number) for number in range(1, 10)),
    *("COM" + number for number in ("¹", "²", "³")),
    *("LPT" + number for number in ("¹", "²", "³")),
}

_EXPERIMENT_FIELDS = (
    "env_id",
    "name",
    "description",
    "status",
    "created_at",
    "finished_at",
    "params",
    "metrics",
    "tags",
)


class ExperimentImportError(ValueError):
    """Raised when a document is not a valid experiment to import."""


def _require_object(data, where, required, allowed):
    """Return ``data`` if it is a dict with exactly the expected fields.

    An unknown field is refused rather than dropped: ignoring a misspelt
    ``"metrcs"`` would report success for an import that lost its data.
    """
    if not isinstance(data, dict):
        raise ExperimentImportError("{0} must be an object".format(where))
    unknown = [field for field in data if field not in allowed]
    if unknown:
        raise ExperimentImportError(
            "{0} has unknown field(s) {1}".format(where, ", ".join(map(repr, unknown)))
        )
    missing = [field for field in required if field not in data]
    if missing:
        raise ExperimentImportError(
            "{0} is missing {1}".format(where, ", ".join(map(repr, missing)))
        )
    return data


def _require_list(data, field):
    value = data.get(field, [])
    if not isinstance(value, list):
        raise ExperimentImportError("{0!r} must be a list".format(field))
    return value


def _require_text(value, where, blank=False):
    if not isinstance(value, str):
        raise ExperimentImportError("{0} must be a string".format(where))
    if not blank and not value.strip():
        raise ExperimentImportError("{0} must not be blank".format(where))
    return value


def _require_storable(value, where):
    """Raise unless ``value`` can be encoded the way an environment is saved."""
    try:
        json.dumps(value, cls=NanSafeEncoder)
    except (TypeError, ValueError, RecursionError) as error:
        raise ExperimentImportError(
            "{0} cannot be stored as JSON: {1}".format(where, error)
        ) from error


def _parse_env_id(value):
    """Return the normalised env id, if an environment can be saved under it.

    ``escape_eid`` leaves both of these in place, and either would otherwise
    surface only once the backend tried to turn the id into a filename.
    """
    env_id = escape_eid(_require_text(value, "'env_id'"))
    if "\0" in env_id:
        raise ExperimentImportError("'env_id' must not contain null bytes")
    if re.search(r'[<>:"|?*]', env_id) or any(ord(char) < 32 for char in env_id):
        raise ExperimentImportError("'env_id' contains a character Windows forbids")
    if (
        env_id.endswith(".")
        or env_id.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES
    ):
        raise ExperimentImportError("'env_id' is not a valid Windows filename")
    try:
        env_id.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ExperimentImportError("'env_id' must be valid Unicode") from error
    return env_id


def _require_timestamp(value, where):
    """Return ``value`` if it is a finite, non-negative epoch time in seconds."""
    valid = isinstance(value, (int, float)) and not isinstance(value, bool)
    if valid:
        try:
            valid = math.isfinite(value) and value >= 0
        except OverflowError:
            valid = False
    if not valid:
        raise ExperimentImportError(
            "{0} must be a non-negative number of seconds".format(where)
        )
    return value


def _parse_params(entries):
    params = []
    seen = set()
    for index, entry in enumerate(entries):
        where = "params[{0}]".format(index)
        _require_object(entry, where, ("key", "value"), ("key", "value", "dtype"))
        key = _require_text(entry["key"], where + ".key")
        if key in seen:
            raise ExperimentImportError("param {0!r} appears twice".format(key))
        seen.add(key)
        dtype_was_supplied = "dtype" in entry
        dtype = entry.get("dtype")
        if dtype_was_supplied and dtype not in VALID_DTYPES:
            raise ExperimentImportError(
                "{0}.dtype must be one of {1}, got {2!r}".format(
                    where, ", ".join(VALID_DTYPES), dtype
                )
            )
        _validate_param_json_keys(entry["value"], where + ".value")
        try:
            # A value may be nested, so it is copied as well as checked: the
            # stored experiment must not share structure with the caller's.
            value = json.loads(json.dumps(entry["value"], cls=NanSafeEncoder))
        except (TypeError, ValueError, RecursionError) as error:
            raise ExperimentImportError(
                "{0}.value cannot be stored as JSON: {1}".format(where, error)
            ) from error
        # Inferred from the original: the copy holds null where it held a NaN.
        if not dtype_was_supplied:
            dtype = infer_dtype(entry["value"])
        params.append(Param(key=key, value=value, dtype=dtype))
    return params


def _parse_metrics(entries):
    """Return the series in document order, which is what "latest" reads.

    A value may be ``None`` or non-finite: that is how a diverged observation
    looks after and before it has been written to disk, respectively.
    """
    fields = ("key", "value", "step", "timestamp")
    if len(entries) > MAX_IMPORT_METRICS:
        raise ExperimentImportError(
            "metrics may contain at most {0} observations".format(MAX_IMPORT_METRICS)
        )
    metrics = []
    for index, entry in enumerate(entries):
        where = "metrics[{0}]".format(index)
        _require_object(entry, where, ("key", "value", "timestamp"), fields)
        key = _require_text(entry["key"], where + ".key")
        value = entry["value"]
        if isinstance(value, bool) or not isinstance(value, (int, float, type(None))):
            raise ExperimentImportError(
                "{0}.value must be a number or null, got {1!r}".format(where, value)
            )
        _require_storable(value, where + ".value")
        step = entry.get("step")
        if isinstance(step, float) and step.is_integer():
            step = int(step)
        if step is not None and (isinstance(step, bool) or not isinstance(step, int)):
            raise ExperimentImportError(
                "{0}.step must be an integer or null, got {1!r}".format(where, step)
            )
        _require_storable(step, where + ".step")
        timestamp = _require_timestamp(entry["timestamp"], where + ".timestamp")
        metrics.append(Metric(key=key, value=value, step=step, timestamp=timestamp))
    return metrics


def _validate_param_json_keys(value, where):
    """Reject cycles and dict keys JSON could coerce or collapse."""
    pending = [(value, False)]
    active = set()
    while pending:
        current, leaving = pending.pop()
        if not isinstance(current, (dict, list, tuple)):
            continue
        identity = id(current)
        if leaving:
            active.remove(identity)
            continue
        if identity in active:
            raise ExperimentImportError(
                "{0} cannot contain cyclic values".format(where)
            )
        active.add(identity)
        pending.append((current, True))
        if isinstance(current, dict):
            for key, item in current.items():
                if type(key) is not str:
                    raise ExperimentImportError(
                        "{0} object keys must be strings (plain strings only); got {1!r}".format(
                            where, key
                        )
                    )
                pending.append((item, False))
        else:
            pending.extend((item, False) for item in current)


def _parse_tags(entries):
    """Return ``{name: value}`` under the same rules the tagging API applies."""
    tags = {}
    for index, entry in enumerate(entries):
        where = "tags[{0}]".format(index)
        _require_object(entry, where, ("key", "value"), ("key", "value"))
        key = _require_text(entry["key"], where + ".key")
        if key in tags:
            raise ExperimentImportError("tag {0!r} appears twice".format(key))
        tags[key] = entry["value"]
    try:
        return normalize_tags(tags)
    except (TypeError, ValueError) as error:
        raise ExperimentImportError(str(error)) from error


def parse_experiment(data):
    """Validate ``data`` and return the :class:`Experiment` it describes.

    Raises :class:`ExperimentImportError`, naming the offending field, if the
    document is not valid. ``env_id`` is sanitised as every request's is, so the
    import addresses the environment the server would serve under that name.
    """
    _require_object(
        data, "experiment", ("env_id", "status", "created_at"), _EXPERIMENT_FIELDS
    )
    env_id = _parse_env_id(data["env_id"])
    name = _require_text(data.get("name", ""), "'name'", blank=True)
    description = _require_text(
        data.get("description", ""), "'description'", blank=True
    )
    status = data["status"]
    if status not in VALID_STATUSES:
        raise ExperimentImportError(
            "invalid status {0!r}; expected one of {1}".format(
                status, ", ".join(VALID_STATUSES)
            )
        )
    created_at = _require_timestamp(data["created_at"], "'created_at'")
    finished_at = data.get("finished_at")
    if finished_at is not None:
        _require_timestamp(finished_at, "'finished_at'")
        if status == STATUS_RUNNING:
            raise ExperimentImportError("a running experiment has no 'finished_at'")
        if finished_at < created_at:
            raise ExperimentImportError("'finished_at' is before 'created_at'")

    experiment = Experiment(
        env_id=env_id,
        name=name,
        description=description,
        status=status,
        created_at=created_at,
        finished_at=finished_at,
        params=_parse_params(_require_list(data, "params")),
        metrics=_parse_metrics(_require_list(data, "metrics")),
    )
    for key, value in _parse_tags(_require_list(data, "tags")).items():
        experiment.set_tag(key, value)
    return experiment
