# SPDX-License-Identifier: Apache-2.0
# Copyright 2017-present, The Visdom Authors

"""Bounded experiment and dashboard results for read-only clients."""

import json
import math

from visdom.experiments.compare import comparison_sections
from visdom.experiments.models import LazyMetricList
from visdom.experiments.query import build_record
from visdom.utils.shared_utils import NanSafeEncoder


MAX_BYTES = 64 * 1024
VERSION_HEADER = "X-Visdom-Read-Version"
VERSION = "1"
ROW_DEFAULT, ROW_MAX = 20, 50
POINT_DEFAULT, POINT_MAX = 100, 500


class ResultTooLarge(ValueError):
    """One indivisible result exceeds the response budget."""


def encode(result):
    text = json.dumps(result, cls=NanSafeEncoder, separators=(",", ":"))
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .encode("ascii")
    )


def bounded(result):
    if len(encode(result)) > MAX_BYTES:
        raise ResultTooLarge("result_too_large")
    return result


def page(field, rows, total, offset, **metadata):
    """Fit complete rows and the outgoing cursor into the wire budget."""
    result = {**metadata, field: [], "total": total, "next_offset": None}
    size_with_null_cursor = len(encode(result))
    if size_with_null_cursor > MAX_BYTES:
        raise ResultTooLarge("result_too_large")
    for row in rows:
        end = offset + len(result[field]) + 1
        next_offset = end if end < total else None
        row_bytes = len(encode(row)) + bool(result[field])
        # The running size always reserves four bytes for a null cursor.
        cursor_bytes = len(str(next_offset)) - 4 if next_offset is not None else 0
        if size_with_null_cursor + row_bytes + cursor_bytes > MAX_BYTES:
            if not result[field]:
                raise ResultTooLarge("result_too_large")
            break
        result[field].append(row)
        result["next_offset"] = next_offset
        size_with_null_cursor += row_bytes
    return result


def _observations(run):
    if isinstance(run.metrics, LazyMetricList):
        return run.metrics.publish()
    return (metric.to_dict() for metric in run.metrics)


def _evidence(sample):
    return {key: sample.get(key) for key in ("value", "step", "timestamp")}


def _identity(run):
    return {
        "env_id": run.env_id,
        "name": run.name,
        "status": run.status,
        "created_at": run.created_at,
        "finished_at": run.finished_at,
    }


def search(store, query, sort_by, descending, offset, limit):
    runs, total = store.search_page(query, sort_by, descending, offset, limit)
    rows = (
        {**_identity(run), "sort_value": build_record(run).get(sort_by)} for run in runs
    )
    return page("runs", rows, total, offset)


def detail(run):
    latest = {}
    for sample in _observations(run):
        if sample.get("key") is not None:
            latest[sample["key"]] = sample
    return {
        **_identity(run),
        "description": run.description,
        "params": {p.key: p.value for p in run.params},
        "tags": {t.key: t.value for t in run.tags},
        "metrics": {key: _evidence(sample) for key, sample in latest.items()},
    }


def history(run, metric, offset, limit):
    points = []
    total = 0
    for sample in _observations(run):
        if sample.get("key") == metric:
            if offset <= total < offset + limit:
                points.append(_evidence(sample))
            total += 1
    if not total:
        raise KeyError("Metric not found")
    return page("points", points, total, offset)


def numeric(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _selected(run, metric, statistic):
    selected = None
    for sample in _observations(run):
        if sample.get("key") != metric:
            continue
        value = sample.get("value")
        if statistic == "last":
            selected = sample
        elif numeric(value) and (
            selected is None
            or (statistic == "min" and value < selected["value"])
            or (statistic == "max" and value > selected["value"])
        ):
            selected = sample
    if selected is not None and numeric(selected.get("value")):
        return _evidence(selected)
    return None


def compare(runs, metric=None, statistic=None, order=None):
    result = {"env_ids": [run.env_id for run in runs]}
    if len(runs) == 1:
        result["run"] = detail(runs[0])
    else:
        result.update(comparison_sections(runs))
    if (metric, statistic, order) == (None, None, None):
        return bounded(result)
    if (
        not isinstance(metric, str)
        or not metric
        or statistic not in ("last", "min", "max")
        or order not in ("ascending", "descending")
    ):
        raise ValueError(
            "Ranking needs a metric, statistic (last/min/max) and order (ascending/descending)"
        )
    ranked, missing = [], []
    for run in runs:
        sample = _selected(run, metric, statistic)
        if sample is None:
            missing.append(run.env_id)
        else:
            ranked.append({"env_id": run.env_id, **sample})
    ranked.sort(key=lambda row: row["value"], reverse=order == "descending")
    previous = None
    for index, row in enumerate(ranked, 1):
        if row["value"] != previous:
            rank = index
            previous = row["value"]
        row["rank"] = rank
    result.update(
        metric=metric,
        statistic=statistic,
        order=order,
        ranking=ranked,
        unranked=missing,
    )
    return bounded(result)
