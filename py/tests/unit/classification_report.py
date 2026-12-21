#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for ``Visdom.classification_report``."""

import datetime
import random
import warnings

import numpy as np
import pytest

from visdom import _compute_classification_report

pytestmark = pytest.mark.unit

HEADERS = ["class", "precision", "recall", "f1-score", "support"]
Y_TRUE = ["cat", "cat", "cat", "dog", "dog", "bird"]
Y_PRED = ["cat", "cat", "dog", "dog", "bird", "bird"]


def report(capture_send, *args, **kwargs):
    sent = capture_send(lambda v: v.classification_report(*args, **kwargs))
    return sent


def content(sent):
    block = sent["payload"]["data"][0]
    assert block["type"] == "table"
    return block["content"]


def test_sends_a_read_only_table_pane(capture_send):
    sent = report(capture_send, Y_TRUE, Y_PRED, win="r", env="e")

    assert sent["endpoint"] == "events"
    assert sent["payload"]["win"] == "r"
    assert sent["payload"]["eid"] == "e"
    assert content(sent) == {
        "headers": HEADERS,
        "rows": [
            ["bird", "0.50", "1.00", "0.67", 1],
            ["cat", "1.00", "0.67", "0.80", 3],
            ["dog", "0.50", "0.50", "0.50", 2],
            ["accuracy", "", "", "0.67", 6],
            ["macro avg", "0.67", "0.72", "0.66", 6],
            ["weighted avg", "0.75", "0.67", "0.68", 6],
        ],
    }
    opts = sent["payload"]["opts"]
    assert opts["title"] == "Classification Report"
    assert opts["editable"] is False


def test_digits_sets_the_decimals_shown(capture_send):
    rows = content(report(capture_send, Y_TRUE, Y_PRED, digits=3))["rows"]
    assert rows[1] == ["cat", "1.000", "0.667", "0.800", 3]

    rows = content(report(capture_send, Y_TRUE, Y_PRED, digits=0))["rows"]
    assert rows[1] == ["cat", "1", "1", "1", 3]


def test_labels_pick_and_order_the_rows(capture_send):
    rows = content(report(capture_send, Y_TRUE, Y_PRED, labels=["dog", "cat"]))["rows"]
    assert [r[0] for r in rows] == [
        "dog",
        "cat",
        "micro avg",
        "macro avg",
        "weighted avg",
    ]
    assert rows[2] == ["micro avg", "0.75", "0.60", "0.67", 5]


def test_target_names_label_the_rows(capture_send):
    rows = content(
        report(capture_send, [0, 1, 2, 2], [0, 2, 2, 2], target_names=["a", "b", "c"])
    )["rows"]
    assert [r[0] for r in rows[:3]] == ["a", "b", "c"]


def test_a_class_named_accuracy_keeps_its_numbers(capture_send):
    rows = content(report(capture_send, ["accuracy", "b"], ["accuracy", "b"]))["rows"]
    assert rows[0] == ["accuracy", "1.00", "1.00", "1.00", 1]
    assert rows[2] == ["accuracy", "", "", "1.00", 2]


def test_opts_can_override_the_defaults(capture_send):
    opts = {"title": "val", "editable": True, "width": 900, "height": 200}
    sent = report(capture_send, Y_TRUE, Y_PRED, opts=opts)
    assert sent["payload"]["opts"] == opts


def test_the_pane_fits_the_table(capture_send):
    small = report(capture_send, Y_TRUE, Y_PRED)["payload"]["opts"]
    large = report(capture_send, np.arange(100), np.arange(100))["payload"]["opts"]
    assert small["width"] == 620
    assert small["height"] == 60 + 28 * 6
    assert large["height"] == 600


def test_leaves_the_callers_opts_untouched(capture_send):
    opts = {"title": "t"}
    report(capture_send, Y_TRUE, Y_PRED, opts=opts)
    assert opts == {"title": "t"}


@pytest.mark.parametrize(
    "y_true, y_pred",
    [
        (np.array([[0], [1], [1]]), np.array([[0], [1], [0]])),
        ((0, 1, 1), (0, 1, 0)),
        (np.array([0.0, 1.0, 1.0]), np.array([0, 1, 0])),
        (np.array([0, 1, 1], dtype=object), [0, 1, 0]),
    ],
    ids=["columns", "tuples", "whole-floats", "object"],
)
def test_accepts_label_vectors_of_any_form(y_true, y_pred):
    rows, averages = _compute_classification_report(y_true, y_pred)
    assert [r[4] for r in rows] == [1, 2]
    assert averages[0][0] == "accuracy"
    assert averages[0][3] == pytest.approx(2 / 3)


def test_accepts_torch_tensors():
    torch = pytest.importorskip("torch")
    rows, _ = _compute_classification_report(
        torch.tensor([0, 1, 1]), torch.tensor([0, 1, 0]), labels=torch.tensor([1, 0])
    )
    assert [r[0] for r in rows] == ["1", "0"]


def test_large_integers_are_compared_exactly():
    rows, _ = _compute_classification_report([2**53 + 1, 2**53], [2**53, 2**53])
    assert [(r[0], r[4]) for r in rows] == [
        (str(2**53), 1),
        (str(2**53 + 1), 1),
    ]


@pytest.mark.parametrize(
    "y_true, y_pred, names",
    [
        ([1, 2], np.array([1.0, 2.0]), ["1.0", "2.0"]),
        (np.array([1.0, 2.0]), [2, 3], ["1.0", "2.0", "3.0"]),
        ([True, False], np.array([1, 0], dtype=np.int8), ["0", "1"]),
        ([True, False], [True, True], ["False", "True"]),
        ([-0.0, 1.0], [0.0, 1.0], ["0.0", "1.0"]),
    ],
    ids=["int-and-float", "float-and-int", "bool-and-int", "bool", "minus-zero"],
)
def test_number_labels_are_shown_in_one_style(y_true, y_pred, names):
    rows, _ = _compute_classification_report(y_true, y_pred)
    assert [r[0] for r in rows] == names


def test_explicit_labels_are_shown_as_given():
    rows, _ = _compute_classification_report([0, 1], [0.0, 1.0], labels=[1, 0])
    assert [r[0] for r in rows] == ["1", "0"]


def test_a_score_in_the_error_is_shown_as_written():
    with pytest.raises(ValueError, match=r"not scores: 0\.3 is"):
        _compute_classification_report([0, 1], np.array([0.3, 1], dtype=np.float32))


def test_bytes_labels_are_shown_as_text():
    rows, _ = _compute_classification_report([b"a", b"b"], [b"a", b"b"])
    assert [r[0] for r in rows] == ["a", "b"]


@pytest.mark.parametrize(
    "y_true, y_pred, match",
    [
        ([0, 1], [0.5, 1], "not scores: 0.5"),
        ([0, 1], [np.nan, 1], "no missing values"),
        ([0, 1], [np.inf, 1], "no missing values"),
        ([0, None], [0, 1], "no missing values"),
        ([0, "a"], [0, "a"], "only numbers or only strings"),
        (["0", "1"], [0, 1], "same kind"),
        ([], [], "non-empty"),
        ([0, 1], [0], "same length"),
        (np.zeros((3, 2)), np.zeros((3, 2)), "1 dim"),
        (np.array([[0, 1]]), np.array([[0, 1]]), "1 dim"),
        (np.ma.array([0, 1, 2], mask=[0, 0, 1]), [0, 1, 1], "no missing values"),
        (np.array([1j]), np.array([1j]), "only numbers or only strings"),
        (
            np.array(["2020-01-01"], dtype="datetime64[D]"),
            np.array(["2020-01-01"], dtype="datetime64[D]"),
            "only numbers or only strings",
        ),
        ([datetime.date(2020, 1, 1)], [datetime.date(2020, 1, 1)], "only numbers"),
    ],
    ids=[
        "scores",
        "nan",
        "inf",
        "none",
        "mixed",
        "str-vs-int",
        "empty",
        "length",
        "2d",
        "row",
        "masked",
        "complex",
        "datetime64",
        "date",
    ],
)
def test_rejects_invalid_labels(y_true, y_pred, match):
    with pytest.raises(ValueError, match=match):
        _compute_classification_report(y_true, y_pred)


@pytest.mark.parametrize(
    "kwargs, match",
    [
        ({"labels": [0, 0]}, "unique"),
        ({"labels": [1, True]}, "unique"),
        ({"labels": []}, "non-empty"),
        ({"labels": ["a"]}, "same kind"),
        ({"labels": 0}, "1 dim"),
        ({"target_names": ["a"]}, "one name per label"),
        ({"target_names": "ab"}, "list of names"),
        ({"target_names": [["a"], ["b"]]}, "list of names"),
    ],
    ids=[
        "dup-labels",
        "true-is-1",
        "no-labels",
        "label-kind",
        "scalar-labels",
        "names-count",
        "names-string",
        "names-2d",
    ],
)
def test_rejects_invalid_labels_or_names(kwargs, match):
    with pytest.raises(ValueError, match=match):
        _compute_classification_report([0, 1], [0, 1], **kwargs)


@pytest.mark.parametrize(
    "digits",
    [-1, 18, 10**9, True, 2.0, "2", None],
    ids=["negative", "18", "huge", "bool", "float", "str", "none"],
)
def test_rejects_invalid_digits(capture_send, digits):
    with pytest.raises(ValueError, match="digits"):
        report(capture_send, [0, 1], [0, 1], digits=digits)


def test_warns_once_per_metric_with_the_undefined_classes():
    with pytest.warns(UserWarning) as record:
        rows, _ = _compute_classification_report(
            ["a", "a"], ["a", "b"], labels=["a", "b", "c"]
        )
    messages = sorted(str(w.message) for w in record)
    assert messages == [
        "precision is 0.0 for labels with no predicted samples: c",
        "recall is 0.0 for labels with no true samples: b, c",
    ]
    assert rows[1][1:4] == (0.0, 0.0, 0.0)


def test_does_not_warn_when_every_value_is_defined():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _compute_classification_report(Y_TRUE, Y_PRED)


def _random_case(rng):
    pool = rng.choice(
        [
            list(range(rng.randint(1, 6))),
            ["cat", "dog", "bird", "émeu", "狗"][: rng.randint(1, 5)],
            [-3.0, 0.0, 7.0],
        ]
    )
    n = rng.randint(1, 30)
    y_true = [rng.choice(pool) for _ in range(n)]
    y_pred = [rng.choice(pool) for _ in range(n)]
    seen = sorted(set(y_true) | set(y_pred))
    labels = None
    if len(seen) > 1 and rng.random() < 0.3:
        labels = rng.sample(seen, rng.randint(1, len(seen) - 1))
    elif rng.random() < 0.3:
        labels = seen[:]
        rng.shuffle(labels)
    return y_true, y_pred, labels


def test_every_cell_matches_sklearn():
    sklearn_metrics = pytest.importorskip("sklearn.metrics")
    rng = random.Random(0)
    for _ in range(500):
        y_true, y_pred, labels = _random_case(rng)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            expected = sklearn_metrics.classification_report(
                np.array(y_true), np.array(y_pred), labels=labels, output_dict=True
            )
            rows, averages = _compute_classification_report(
                y_true, y_pred, labels=labels
            )
        got = {}
        for name, p, r, f, support in rows + averages[1:]:
            got[name] = {
                "precision": p,
                "recall": r,
                "f1-score": f,
                "support": support,
            }
        name, p, r, f, support = averages[0]
        if name == "accuracy":
            got[name] = f
        else:
            got[name] = {"precision": p, "recall": r, "f1-score": f, "support": support}
        assert got.keys() == expected.keys()
        for key, value in expected.items():
            if isinstance(value, dict):
                assert got[key] == pytest.approx(value, abs=1e-12), key
            else:
                assert got[key] == pytest.approx(value, abs=1e-12), key
