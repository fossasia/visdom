#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Dependency-free experiment parameter suggestions.

The baseline deliberately has no random state or optimizer dependency.  A
valid space is either a two-number range, a non-empty list of choices, or a
boolean choice list.  With history, the run with the highest mean of its latest
numeric metric values is replayed.  Without a complete run, numeric ranges use
their midpoint, categorical spaces use their first choice, and boolean spaces
use ``False`` when available.
"""

import math
from collections.abc import Mapping
from fractions import Fraction
from numbers import Real


class SearchSpaceError(ValueError):
    """Raised when a suggestion search space cannot be interpreted."""


def _number(value):
    """Return whether ``value`` is a numeric value, including non-finite ones."""
    return isinstance(value, Real) and not isinstance(value, bool)


def _numeric(value):
    """Return whether ``value`` is a finite numeric value.

    ``math.isfinite`` converts integers to floats.  That conversion raises for
    integers outside the float range, so invalid input must be treated as a
    non-finite number rather than escaping as an ``OverflowError``.
    """
    if not _number(value):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def _choices(value, name):
    if not isinstance(value, list) or not value:
        raise SearchSpaceError("'{0}' choices must be a non-empty list".format(name))
    if not all(not _number(choice) or _numeric(choice) for choice in value):
        raise SearchSpaceError("'{0}' choices must be finite numbers".format(name))
    return "choices", value


def _parse_spec(name, spec):
    if isinstance(spec, Mapping):
        kind = spec.get("type")
        if kind in ("numeric", "number", "range") or (
            kind is None and ("min" in spec or "max" in spec)
        ):
            low = spec.get("min", spec.get("low"))
            high = spec.get("max", spec.get("high"))
            if not (_numeric(low) and _numeric(high) and low <= high):
                raise SearchSpaceError(
                    "'{0}' numeric space must have finite min/max with min <= max".format(
                        name
                    )
                )
            return "numeric", (low, high)
        if kind in ("boolean", "bool"):
            choices = spec.get("choices", [False, True])
            if (
                not isinstance(choices, list)
                or not choices
                or not all(isinstance(choice, bool) for choice in choices)
            ):
                raise SearchSpaceError(
                    "'{0}' boolean choices must be booleans".format(name)
                )
            return "boolean", choices
        if kind in ("categorical", "category", None):
            return _choices(spec.get("choices", spec.get("values")), name)
        raise SearchSpaceError("'{0}' has an unknown search-space type".format(name))

    if isinstance(spec, bool):
        return "boolean", [False, True]
    if isinstance(spec, list):
        if not spec:
            raise SearchSpaceError(
                "'{0}' choices must be a non-empty list".format(name)
            )
        if len(spec) == 2 and all(_number(value) for value in spec):
            low, high = spec
            if not (_numeric(low) and _numeric(high)):
                raise SearchSpaceError(
                    "'{0}' numeric range must contain finite numbers".format(name)
                )
            if low > high:
                raise SearchSpaceError(
                    "'{0}' numeric range must be ordered".format(name)
                )
            return "numeric", (low, high)
        if all(isinstance(choice, bool) for choice in spec):
            return "boolean", spec
        return _choices(spec, name)
    raise SearchSpaceError(
        "'{0}' must be a numeric range, choices list, or boolean".format(name)
    )


def _default(kind, values):
    if kind == "numeric":
        low, high = values
        if isinstance(low, int) and isinstance(high, int):
            whole, remainder = divmod(high - low, 2)
            return low + whole + (0.5 if remainder else 0)
        if low == high:
            return low
        if low <= 0 <= high:
            return low / 2 + high / 2
        return low + (high - low) / 2
    if kind == "boolean" and False in values:
        return False
    return values[0]


def _metric_score(experiment):
    values = experiment.latest_metric_values()
    numeric = [value for value in values.values() if _numeric(value)]
    if not numeric:
        return None
    count = len(numeric)
    return float(sum((Fraction(value) for value in numeric), Fraction()) / count)


def _matches(kind, values, observed):
    if kind == "numeric":
        return _numeric(observed) and values[0] <= observed <= values[1]
    if kind == "boolean":
        return isinstance(observed, bool) and observed in values
    return any(
        (_number(observed) and _number(choice) and observed == choice)
        or (type(observed) is type(choice) and observed == choice)
        for choice in values
    )


def suggest(experiments, params):
    """Return a stable baseline suggestion for ``params`` and ``experiments``."""
    if not isinstance(params, Mapping):
        raise SearchSpaceError("'params' must be an object")
    parsed = {name: _parse_spec(name, spec) for name, spec in params.items()}
    defaults = {name: _default(kind, values) for name, (kind, values) in parsed.items()}

    observations = 0
    considered = 0
    best = None
    best_score = None
    best_observed = None

    for experiment in experiments:
        observations += 1
        observed = {param.key: param.value for param in experiment.params}
        if not all(name in observed for name in parsed):
            continue
        if not all(
            _matches(kind, values, observed[name])
            for name, (kind, values) in parsed.items()
        ):
            continue
        considered += 1
        score = _metric_score(experiment)
        if score is None:
            continue
        key = (
            score,
            experiment.created_at,
            experiment.env_id,
        )
        if best is None or key > best[0]:
            best = (key, experiment)
            best_score = score
            best_observed = observed

    if best is None:
        return {
            "status": "empty",
            "suggestion": defaults,
            "observations": observations,
            "considered": considered,
            "best_experiment": None,
        }

    return {
        "status": "ok",
        "suggestion": {name: best_observed[name] for name in parsed},
        "observations": observations,
        "considered": considered,
        "best_experiment": best[1].env_id,
        "metric_score": best_score,
    }
