#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Regression tests: ``line``, ``scatter`` and ``stem`` accept dates.

NumPy can't stack dates next to numbers and JSON has no date type, so real
dates used to raise. They are sent as ISO 8601 text, which Plotly reads as
dates.
"""

import datetime
import json

import numpy as np
import pytest

from visdom.utils.shared_utils import NanSafeEncoder

pytestmark = pytest.mark.unit

TEXT = ["2026-01-01", "2026-01-02", "2026-01-05"]
DAYS = np.array(TEXT, dtype="datetime64[D]")
Y = np.array([1.0, 2.0, 4.0])


def _sent(capture_send, call, **kwargs):
    """Return the message as the server reads it, after a trip through JSON."""
    sent = capture_send(call, **kwargs)
    return json.loads(json.dumps(sent["payload"], cls=NanSafeEncoder))


def _traces(capture_send, call, **kwargs):
    return _sent(capture_send, call, **kwargs)["data"]


@pytest.mark.parametrize(
    "days, expected",
    [
        (DAYS, TEXT),
        (DAYS.astype("datetime64[s]"), [day + "T00:00:00" for day in TEXT]),
        (
            DAYS.astype("datetime64[ns]"),
            [day + "T00:00:00.000000000" for day in TEXT],
        ),
        ([datetime.date.fromisoformat(day) for day in TEXT], TEXT),
        (
            [datetime.datetime.fromisoformat(day) for day in TEXT],
            [day + "T00:00:00" for day in TEXT],
        ),
        (np.array(list(DAYS), dtype=object), TEXT),
    ],
    ids=["days", "seconds", "nanoseconds", "date", "datetime", "object-datetime64"],
)
def test_line_sends_dates_as_text_and_values_as_numbers(capture_send, days, expected):
    (trace,) = _traces(capture_send, lambda v: v.line(Y=Y, X=days))

    assert trace["x"] == expected
    assert trace["y"] == [1.0, 2.0, 4.0]


@pytest.mark.parametrize(
    "years",
    [
        np.array(["2025", "2026"], dtype="datetime64[Y]"),
        np.array([np.datetime64("2025"), np.datetime64("2026")], dtype=object),
    ],
    ids=["datetime64", "object"],
)
def test_years_are_not_sent_as_text_that_looks_like_a_number(capture_send, years):
    (trace,) = _traces(capture_send, lambda v: v.line(Y=Y[:2], X=years))

    assert trace["x"] == ["2025-01-01", "2026-01-01"]


def _at(hour, offset):
    zone = datetime.timezone(datetime.timedelta(hours=offset))
    return datetime.datetime(2026, 1, 1, hour, tzinfo=zone)


@pytest.mark.parametrize("method", ["line", "scatter", "stem"])
def test_times_with_a_time_zone_are_sent_in_utc(capture_send, method):
    """Plotly ignores the zone, so 10:00+02:00 was drawn after 09:00 UTC."""
    times = [_at(10, 2), _at(9, 0), _at(20, -5)]
    call = {
        "line": lambda v: v.line(Y=Y, X=times),
        "scatter": lambda v: v.scatter(np.array(list(zip(times, Y)), dtype=object)),
        "stem": lambda v: v.stem(X=Y, Y=times),
    }[method]
    (trace,) = _traces(capture_send, call)

    assert trace["x"][:: 3 if method == "stem" else 1] == [
        "2026-01-01T08:00:00+00:00",
        "2026-01-01T09:00:00+00:00",
        "2026-01-02T01:00:00+00:00",
    ]


@pytest.mark.parametrize(
    "times, expected",
    [
        (
            [_at(10, 2), _at(9, 0)],
            ["2026-01-01T08:00:00+00:00", "2026-01-01T09:00:00+00:00"],
        ),
        (np.array(["2026", "NaT"], dtype="datetime64[Y]"), ["2026-01-01", None]),
        ([datetime.date(2026, 1, 1), None], ["2026-01-01", None]),
    ],
)
def test_dual_axis_lines_uses_the_same_dates_for_both_traces(
    capture_send, times, expected
):
    first, second = _traces(
        capture_send, lambda v: v.dual_axis_lines(X=times, Y1=Y[:2], Y2=Y[1:])
    )
    assert first["x"] == second["x"] == expected


def test_dual_axis_lines_keeps_gaps_when_the_only_date_is_masked(capture_send):
    times = np.ma.array([datetime.date(2026, 1, 1), None], mask=[True, False])
    sent = _sent(capture_send, lambda v: v.dual_axis_lines(X=times, Y1=Y[:2], Y2=Y[1:]))

    first, second = sent["data"]
    assert first["x"] == second["x"] == [None, None]
    assert "xaxis" not in sent["layout"]


def test_appended_times_are_sent_in_utc(capture_send):
    (trace,) = _traces(
        capture_send,
        lambda v: v.line(Y=Y[:1], X=[_at(10, 2)], win="w", update="append", name="a"),
        win_exists=True,
    )

    assert trace["x"] == ["2026-01-01T08:00:00+00:00"]


def test_times_without_a_time_zone_are_not_changed(capture_send):
    class NoOffset(datetime.tzinfo):
        def utcoffset(self, when):
            return None

    plain = datetime.datetime(2026, 1, 1, 10)
    times = [plain, plain.replace(tzinfo=NoOffset())]
    (trace,) = _traces(capture_send, lambda v: v.line(Y=Y[:2], X=times))

    assert trace["x"] == ["2026-01-01T10:00:00"] * 2


@pytest.mark.parametrize("column", [False, True])
def test_lines_share_dates(capture_send, column):
    days = DAYS[:, None] if column else DAYS
    first, second = _traces(
        capture_send, lambda v: v.line(Y=np.column_stack((Y, -Y)), X=days)
    )

    assert first["x"] == second["x"] == TEXT
    assert first["y"] == [1.0, 2.0, 4.0]
    assert second["y"] == [-1.0, -2.0, -4.0]


def test_lines_with_their_own_dates(capture_send):
    later = DAYS + np.timedelta64(31, "D")
    first, second = _traces(
        capture_send,
        lambda v: v.line(Y=np.column_stack((Y, Y)), X=np.column_stack((DAYS, later))),
    )

    assert first["x"] == TEXT
    assert second["x"] == ["2026-02-01", "2026-02-02", "2026-02-05"]


@pytest.mark.parametrize(
    "days",
    [
        np.array(["2026-01-01", "NaT", "2026-01-05"], dtype="datetime64[D]"),
        np.array([DAYS[0], np.datetime64("NaT", "D"), DAYS[2]], dtype=object),
        [datetime.date(2026, 1, 1), None, datetime.date(2026, 1, 5)],
        np.ma.array(DAYS, mask=[False, True, False]),
        np.ma.array(DAYS.astype(object), mask=[False, True, False]),
    ],
    ids=["nat", "object-nat", "none", "masked", "object-masked"],
)
def test_a_missing_date_is_sent_as_null(capture_send, days):
    (trace,) = _traces(capture_send, lambda v: v.line(Y=Y, X=days))

    assert trace["x"] == ["2026-01-01", None, "2026-01-05"]
    assert trace["y"] == [1.0, 2.0, 4.0]


def test_a_missing_pandas_date_is_sent_as_null(capture_send):
    """``pandas.NaT`` is a ``datetime`` whose text would be ``"NaT"``."""

    class NaT(datetime.datetime):
        def __ne__(self, other):
            return True

    days = [datetime.date(2026, 1, 1), NaT(2026, 1, 2), datetime.date(2026, 1, 5)]
    (trace,) = _traces(capture_send, lambda v: v.line(Y=Y, X=days))

    assert trace["x"] == ["2026-01-01", None, "2026-01-05"]


@pytest.mark.parametrize(
    "values",
    [np.array([1.0, np.nan, 4.0]), np.ma.array(Y, mask=[False, True, False])],
    ids=["nan", "masked"],
)
def test_a_missing_value_stays_a_gap_next_to_dates(capture_send, values):
    (trace,) = _traces(capture_send, lambda v: v.line(Y=values, X=DAYS))

    assert trace["x"] == TEXT
    assert trace["y"] == [1.0, None, 4.0]


@pytest.mark.parametrize("method", ["line", "scatter"])
def test_booleans_next_to_dates_are_sent_as_numbers(capture_send, method):
    """As they are next to numbers. Plotly doesn't read ``true`` as 1."""
    (trace,) = _traces(
        capture_send,
        lambda v: getattr(v, method)(
            X=DAYS, Y=Y > 1, win="w", update="append", name="a"
        ),
        win_exists=True,
    )

    assert trace["x"] == TEXT
    assert json.dumps(trace["y"]) == "[0, 1, 1]"


@pytest.mark.parametrize("method", ["line", "scatter", "stem"])
@pytest.mark.parametrize("boolean", [bool, np.bool_])
def test_booleans_in_an_object_array_with_dates_are_sent_as_numbers(
    capture_send, method, boolean
):
    """``scatter`` keeps dates and values in one array, which has to be object."""
    flags = np.array([boolean(value > 1) for value in Y], dtype=object)
    call = {
        "line": lambda v: v.line(Y=flags, X=DAYS),
        "scatter": lambda v: v.scatter(np.array(list(zip(DAYS, flags)), dtype=object)),
        "stem": lambda v: v.stem(X=flags, Y=DAYS),
    }[method]
    (trace,) = _traces(capture_send, call)
    step = slice(1, None, 3) if method == "stem" else slice(None)

    assert trace["x"][step] == TEXT
    assert json.dumps(trace["y"][step]) == "[0, 1, 1]"


@pytest.mark.parametrize("dtype", [bool, object, "category"])
def test_pandas_booleans_next_to_dates_are_sent_as_numbers(capture_send, dtype):
    """``scatter`` gets them as a ``Series``, which can be read-only."""
    pandas = pytest.importorskip("pandas")
    flags = pandas.Series([False, True, True], dtype=dtype)
    (trace,) = _traces(
        capture_send,
        lambda v: v.scatter(
            pandas.Series(TEXT).map(datetime.date.fromisoformat),
            flags,
            win="w",
            update="append",
            name="a",
        ),
        win_exists=True,
    )

    assert trace["x"] == TEXT
    assert json.dumps(trace["y"]) == "[0, 1, 1]"


def test_a_masked_boolean_next_to_dates_stays_hidden(capture_send):
    points = np.ma.array(
        np.array([[DAYS[0], True], [DAYS[1], True]], dtype=object),
        mask=[[False, False], [False, True]],
    )
    (trace,) = _traces(capture_send, lambda v: v.scatter(points))

    assert trace["x"] == TEXT[:2]
    assert json.dumps(trace["y"]) == "[1, null]"


@pytest.mark.parametrize("method", ["line", "stem"])
def test_a_masked_date_shared_by_two_series_stays_hidden(capture_send, method):
    days = np.ma.array(DAYS, mask=[False, True, False])
    values = np.column_stack((Y, Y))
    if method == "line":
        traces = _traces(capture_send, lambda v: v.line(Y=values, X=days))
        points = [trace["x"] for trace in traces]
    else:
        traces = _traces(capture_send, lambda v: v.stem(X=values, Y=days))
        points = [trace["x"][::3] for trace in traces]

    assert points == [["2026-01-01", None, "2026-01-05"]] * 2


def test_3d_line_accepts_dates(capture_send):
    (trace,) = _traces(capture_send, lambda v: v.line(Y=Y, X=DAYS, Z=Y))

    assert trace["type"] == "scatter3d"
    assert trace["x"] == TEXT
    assert trace["y"] == trace["z"] == [1.0, 2.0, 4.0]


@pytest.mark.parametrize("name", [None, "loss"])
def test_dates_can_be_appended(capture_send, name):
    sent = _sent(
        capture_send,
        lambda v: v.line(Y=Y[:1], X=DAYS[:1], win="w", update="append", name=name),
        win_exists=True,
    )

    assert sent["append"] is True
    assert sent["data"][0]["x"] == ["2026-01-01"]
    assert sent["data"][0]["y"] == [1.0]


def test_append_with_dates_creates_a_missing_window(capture_send):
    sent = _sent(
        capture_send,
        lambda v: v.line(Y=Y, X=DAYS, win="w", update="append"),
        win_exists=False,
    )

    assert sent["data"][0]["x"] == TEXT


@pytest.mark.parametrize("update", ["replace", "insert", "new"])
def test_a_named_line_can_be_replaced_with_dates(capture_send, update):
    sent = _sent(
        capture_send,
        lambda v: v.line(Y=Y, X=DAYS, win="w", update=update, name="loss"),
    )

    assert sent["append"] is False
    assert sent["data"][0]["x"] == TEXT


def test_scatter_accepts_dates_with_labels(capture_send):
    points = np.array(list(zip(DAYS, Y)), dtype=object)
    first, second = _traces(capture_send, lambda v: v.scatter(points, [1, 2, 1]))

    assert (first["x"], first["y"]) == (["2026-01-01", "2026-01-05"], [1.0, 4.0])
    assert (second["x"], second["y"]) == (["2026-01-02"], [2.0])


@pytest.mark.parametrize("dates_on_y", [False, True])
def test_named_scatter_update_accepts_dates(capture_send, dates_on_y):
    x, y = (Y, DAYS) if dates_on_y else (DAYS, Y)
    (trace,) = _traces(
        capture_send,
        lambda v: v.scatter(X=x, Y=y, win="w", update="append", name="a"),
        win_exists=True,
    )

    assert trace["y" if dates_on_y else "x"] == TEXT
    assert trace["x" if dates_on_y else "y"] == [1.0, 2.0, 4.0]


def test_stem_accepts_dates(capture_send):
    (trace,) = _traces(capture_send, lambda v: v.stem(X=Y[:2], Y=DAYS[:2]))

    assert trace["x"] == [TEXT[0], TEXT[0], None, TEXT[1], TEXT[1], None]
    assert trace["y"] == [0.0, 1.0, None, 0.0, 2.0, None]


@pytest.mark.parametrize(
    "day, expected",
    [
        (np.datetime64("2026-01-01"), "2026-01-01"),
        (np.datetime64("2026", "Y"), "2026-01-01"),
        (np.datetime64("NaT", "D"), None),
        (datetime.date(2026, 1, 1), "2026-01-01"),
    ],
    ids=["datetime64", "year", "nat", "date"],
)
def test_stem_accepts_a_single_date(capture_send, day, expected):
    (trace,) = _traces(capture_send, lambda v: v.stem(X=Y[:1], Y=day))

    assert trace["x"] == [expected, expected, None]
    assert trace["y"] == [0.0, 1.0, None]


def test_stem_series_share_dates(capture_send):
    traces = _traces(capture_send, lambda v: v.stem(X=np.column_stack((Y, -Y)), Y=DAYS))

    assert len(traces) == 2
    assert traces[0]["x"] == traces[1]["x"]
    assert traces[0]["x"][::3] == TEXT


@pytest.mark.parametrize("days", [DAYS, DAYS.astype(object)], ids=["dates", "object"])
@pytest.mark.parametrize("timestamps", [None, Y], ids=["alone", "with-timestamps"])
def test_stem_rejects_dates_as_values(capture_send, days, timestamps):
    """A stem starts at zero, which is no date. They were meant as ``Y``."""
    with pytest.raises(AssertionError, match="pass dates as Y"):
        capture_send(lambda v: v.stem(X=days, Y=timestamps))


def test_learning_curve_accepts_dates(capture_send):
    traces = _traces(
        capture_send,
        lambda v: v.learning_curve({"train": Y, "val": -Y}, step=DAYS),
    )

    assert [trace["x"] for trace in traces] == [TEXT, TEXT]


def test_the_callers_arrays_are_not_changed(capture_send):
    days, flags = DAYS.astype(object), (Y > 1).astype(object)
    capture_send(lambda v: v.line(Y=flags, X=days))

    assert days.tolist() == DAYS.tolist()
    assert [type(flag) for flag in flags] == [bool] * 3


def test_numbers_and_text_are_sent_as_before(capture_send):
    (numbers,) = _traces(capture_send, lambda v: v.line(Y=Y, X=np.arange(3)))
    (words,) = _traces(capture_send, lambda v: v.line(Y=Y, X=np.array(list("abc"))))

    assert numbers["x"] == [0.0, 1.0, 2.0]
    assert words["x"] == ["a", "b", "c"]
