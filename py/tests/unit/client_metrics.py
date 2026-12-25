#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for the client's metric and curve helpers.

``roc_curve``, ``pr_curve`` and ``confusion_matrix`` are built on ten private
numpy helpers near the top of ``visdom/__init__.py``. Nothing in the suite
touched any of them, which matters more here than elsewhere: these are the only
functions in the client that compute a *number* the user reads off the plot, so
a silent off-by-one in a threshold index shows up as a wrong AUC rather than as
a crash.

Two conventions worth knowing before editing this file:

* ``_compute_pr_curve`` returns ``(precision, recall)`` while its caller
  ``pr_curve`` immediately re-orders them into ``(recall, precision)`` for the
  x/y of the plot. The argument order is easy to swap; the tests name them.
* ``_compute_confusion_matrix`` indexes ``cm[actual, predicted]``. That
  orientation is invisible on a symmetric example, so the tests use a
  deliberately asymmetric one.
"""

import datetime
import warnings
from decimal import Decimal
from fractions import Fraction
from unittest.mock import patch

import numpy as np
import pytest

from testutils import recording_array
from visdom import (
    _average_precision,
    _binary_clf_curve,
    _compute_calibration_curve,
    _coerce_curve_xy,
    _compute_confusion_matrix,
    _compute_pr_curve,
    _compute_roc_curve,
    _curve_legend,
    _flatten_curve_values,
    _ravel_curve_input,
    _trapz_area,
    _validate_curve_range,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "y_true, y_score, message",
    [
        ([[0, 1], [1, 0]], [0.1, 0.2, 0.3, 0.4], "y_true should have 1 dim"),
        ([0, 1], [[0.1, 0.2]], "y_score should have 1 dim"),
        ([0, 1, 1], [0.1, 0.2], "y_true and y_score should match"),
        ([], [], "y_true and y_score should be non-empty"),
        ([0, 1], [0.1, float("nan")], "y_score should only contain finite values"),
        ([0, 1], [0.1, float("inf")], "y_score should only contain finite values"),
    ],
)
def test_binary_clf_curve_rejects_bad_input(y_true, y_score, message):
    """Each guard raises ValueError with its own message."""
    with pytest.raises(ValueError, match=message):
        _binary_clf_curve(np.asarray(y_true), np.asarray(y_score))


def test_binary_clf_curve_counts_at_each_threshold():
    """Scores descend, and each entry is the running count at that threshold."""
    fps, tps = _binary_clf_curve(
        np.array([0, 0, 1, 1]), np.array([0.1, 0.4, 0.35, 0.8])
    )
    np.testing.assert_array_equal(tps, [1.0, 1.0, 2.0, 2.0])
    np.testing.assert_array_equal(fps, [0.0, 1.0, 1.0, 2.0])


def test_binary_clf_curve_totals_are_the_class_sizes():
    """The last entry of each array is the total count of that class."""
    y_true = np.array([1, 0, 1, 1, 0])
    fps, tps = _binary_clf_curve(y_true, np.array([0.9, 0.8, 0.7, 0.6, 0.5]))
    assert tps[-1] == float((y_true == 1).sum())
    assert fps[-1] == float((y_true == 0).sum())


def test_binary_clf_curve_collapses_tied_scores():
    """Equal scores share one threshold, so four samples give two rows."""
    fps, tps = _binary_clf_curve(np.array([1, 0, 1, 0]), np.array([0.5, 0.5, 0.2, 0.2]))
    assert tps.shape == (2,)
    np.testing.assert_array_equal(tps, [1.0, 2.0])
    np.testing.assert_array_equal(fps, [1.0, 2.0])


def test_binary_clf_curve_keeps_the_fps_identity():
    """fps is defined as 1 + threshold_idx - tps; the sum is the sample count."""
    fps, tps = _binary_clf_curve(
        np.array([1, 0, 1, 0, 1]), np.array([0.9, 0.7, 0.5, 0.3, 0.1])
    )
    np.testing.assert_array_equal(fps + tps, [1.0, 2.0, 3.0, 4.0, 5.0])


def test_binary_clf_curve_honours_pos_label():
    """pos_label selects which class counts as positive."""
    y_true = np.array([2, 3, 2, 3])
    y_score = np.array([0.9, 0.8, 0.7, 0.6])
    _, tps_two = _binary_clf_curve(y_true, y_score, pos_label=2)
    _, tps_three = _binary_clf_curve(y_true, y_score, pos_label=3)
    assert tps_two[-1] == 2.0
    assert tps_three[-1] == 2.0
    np.testing.assert_array_equal(tps_two, [1.0, 1.0, 2.0, 2.0])
    np.testing.assert_array_equal(tps_three, [0.0, 1.0, 1.0, 2.0])


def test_binary_clf_curve_accepts_string_labels_via_pos_label():
    """y_true need not be numeric; it is compared against pos_label."""
    fps, tps = _binary_clf_curve(
        np.array(["spam", "ham", "spam"]),
        np.array([0.9, 0.5, 0.4]),
        pos_label="spam",
    )
    np.testing.assert_array_equal(tps, [1.0, 1.0, 2.0])
    np.testing.assert_array_equal(fps, [0.0, 1.0, 1.0])


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
@pytest.mark.parametrize(
    "y_true",
    [
        ["no", "yes", np.nan],
        ("no", "yes", np.nan),
        ["no", "yes", None],
        ("no", "yes", None),
    ],
    ids=["list-nan", "tuple-nan", "list-none", "tuple-none"],
)
def test_public_curves_reject_missing_string_labels(offline_client, method, y_true):
    with pytest.raises(ValueError, match="y_true should only contain finite values"):
        getattr(offline_client, method)(
            y_true=y_true, y_score=[0.1, 0.9, 0.8], pos_label="yes"
        )


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_reject_empty_inputs(offline_client, method):
    with pytest.raises(ValueError, match="y_true and y_score should be non-empty"):
        getattr(offline_client, method)(y_true=[], y_score=[])


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
@pytest.mark.parametrize(
    "y_true, y_score",
    [
        (np.array([], dtype=object), np.array([], dtype=object)),
        (
            np.ma.array(np.array([0, 1], dtype=object), mask=[True, True]),
            np.ma.array(np.array([0.1, 0.9], dtype=object), mask=[True, True]),
        ),
    ],
    ids=["empty-object-arrays", "all-masked-object-arrays"],
)
def test_public_curves_reject_empty_object_inputs(
    offline_client, method, y_true, y_score
):
    with pytest.raises(ValueError, match="y_true and y_score should be non-empty"):
        getattr(offline_client, method)(y_true=y_true, y_score=y_score)


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_accept_literal_nan_and_inf_labels(capture_send, method):
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=["no", "yes", "nan", "inf"],
            y_score=[0.1, 0.9, 0.2, 0.3],
            pos_label="yes",
        )
    )
    trace = sent["payload"]["data"][0]
    if method == "roc_curve":
        assert trace["x"] == [0.0, 0.0, 1 / 3, 2 / 3, 1.0]
        assert trace["y"] == [0.0, 1.0, 1.0, 1.0, 1.0]
    else:
        assert trace["x"] == [0.0, 1.0, 1.0, 1.0, 1.0]
        assert trace["y"] == [1.0, 1.0, 0.5, 1 / 3, 0.25]
        assert sent["payload"]["data"][1]["y"] == [0.25, 0.25]


@pytest.mark.parametrize("curve", [_compute_roc_curve, _compute_pr_curve])
@pytest.mark.parametrize(
    "y_true",
    [
        np.array([0.0, 1.0, np.nan]),
        np.array([0.0, 1.0, np.inf]),
        np.array([0.0, 1.0, -np.inf]),
        np.array([0, 1, None], dtype=object),
    ],
    ids=["nan", "positive-inf", "negative-inf", "none"],
)
def test_binary_clf_curves_reject_missing_or_nonfinite_labels(curve, y_true):
    with pytest.raises(ValueError, match="y_true should only contain finite values"):
        curve(y_true, np.array([0.1, 0.9, 0.8]))


@pytest.mark.parametrize(
    "label",
    [
        float("inf"),
        float("-inf"),
        complex(float("inf"), 0),
        Decimal("Infinity"),
        Decimal("NaN"),
    ],
    ids=["inf", "negative-inf", "complex-inf", "decimal-inf", "decimal-nan"],
)
@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_reject_nonfinite_numeric_labels(offline_client, method, label):
    with pytest.raises(ValueError, match="y_true should only contain finite values"):
        getattr(offline_client, method)(y_true=[0, label], y_score=[0.1, 0.9])


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_accept_arbitrary_precision_integer_labels(capture_send, method):
    label = 10**400
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=[0, label], y_score=[0.1, 0.9], pos_label=label
        )
    )
    trace = sent["payload"]["data"][0]
    if method == "roc_curve":
        assert trace["x"] == [0.0, 0.0, 1.0]
        assert trace["y"] == [0.0, 1.0, 1.0]
    else:
        assert trace["x"] == [0.0, 1.0, 1.0]
        assert trace["y"] == [1.0, 1.0, 0.5]
        assert sent["payload"]["data"][1]["y"] == [0.5, 0.5]


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_accept_fraction_labels(capture_send, method):
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=[Fraction(0), Fraction(1)], y_score=[0.1, 0.9]
        )
    )
    trace = sent["payload"]["data"][0]
    if method == "roc_curve":
        assert trace["x"] == [0.0, 0.0, 1.0]
        assert trace["y"] == [0.0, 1.0, 1.0]
    else:
        assert trace["x"] == [0.0, 1.0, 1.0]
        assert trace["y"] == [1.0, 1.0, 0.5]
        assert sent["payload"]["data"][1]["y"] == [0.5, 0.5]


@pytest.mark.parametrize("value", [np.array([0, 1, 0]), [0, 1, 0]])
def test_curve_input_fast_path_skips_recursive_flattening(value):
    with patch("visdom._flatten_curve_values", side_effect=AssertionError):
        result = _ravel_curve_input(value, preserve_labels=True)

    np.testing.assert_array_equal(result, [0, 1, 0])


def test_curve_input_masked_list_keeps_mask_aware_path():
    result = _ravel_curve_input([0, np.ma.masked, 1], preserve_labels=True)

    assert np.ma.isMaskedArray(result)
    np.testing.assert_array_equal(np.ma.getmaskarray(result), [False, True, False])


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_keep_numeric_inputs_vectorized(capture_send, method):
    y_true = np.tile([0, 1], 512)
    y_score = np.linspace(0.0, 1.0, y_true.size)

    with patch("visdom._flatten_curve_values", side_effect=AssertionError):
        array_sent = capture_send(
            lambda v: getattr(v, method)(y_true=y_true, y_score=y_score)
        )
        list_sent = capture_send(
            lambda v: getattr(v, method)(
                y_true=y_true.tolist(), y_score=y_score.tolist()
            )
        )

    array_trace = array_sent["payload"]["data"][0]
    list_trace = list_sent["payload"]["data"][0]
    assert list_trace["x"] == array_trace["x"]
    assert list_trace["y"] == array_trace["y"]


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_preserve_nested_masked_slot_alignment(capture_send, method):
    y_true = np.ma.array(
        np.array([[0, 1], [0, 1], 0, 1], dtype=object),
        mask=[True, False, False, False],
    )
    y_score = np.ma.array(
        np.array([[0.1, 0.9], [0.2, 0.8], 0.3, 0.7], dtype=object),
        mask=[False, True, False, False],
    )

    sent = capture_send(lambda v: getattr(v, method)(y_true=y_true, y_score=y_score))
    traces = sent["payload"]["data"]
    curve = traces[0]
    if method == "roc_curve":
        assert curve["x"] == [0.0, 0.0, 1.0]
        assert curve["y"] == [0.0, 1.0, 1.0]
    else:
        assert curve["x"] == [0.0, 1.0, 1.0]
        assert curve["y"] == [1.0, 1.0, 0.5]
        assert traces[1]["y"] == [0.5, 0.5]


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_handle_deeply_nested_masked_slot(capture_send, method):
    nested = [0, 1]
    for _ in range(2000):
        nested = [nested]
    labels_data = np.empty(3, dtype=object)
    labels_data[0] = nested
    labels_data[1:] = [0, 1]
    labels = np.ma.array(labels_data, mask=[True, False, False])

    flattened = _flatten_curve_values(labels)
    assert len(flattened) == 4
    assert all(np.ma.is_masked(value) for value in flattened[:2])

    sent = capture_send(
        lambda v: getattr(v, method)(y_true=labels, y_score=[0.1, 0.2, 0.3, 0.9])
    )
    traces = sent["payload"]["data"]
    curve = traces[0]
    if method == "roc_curve":
        assert curve["x"] == [0.0, 0.0, 1.0]
        assert curve["y"] == [0.0, 1.0, 1.0]
    else:
        assert curve["x"] == [0.0, 1.0, 1.0]
        assert curve["y"] == [1.0, 1.0, 0.5]
        assert traces[1]["y"] == [0.5, 0.5]


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_handle_deeply_nested_unmasked_input(capture_send, method):
    labels = [0, 1]
    scores = [0.1, 0.9]
    for _ in range(2000):
        labels = [labels]
        scores = [scores]

    sent = capture_send(lambda v: getattr(v, method)(y_true=labels, y_score=scores))
    trace = sent["payload"]["data"][0]
    if method == "roc_curve":
        assert trace["x"] == [0.0, 0.0, 1.0]
        assert trace["y"] == [0.0, 1.0, 1.0]
    else:
        assert trace["x"] == [0.0, 1.0, 1.0]
        assert trace["y"] == [1.0, 1.0, 0.5]


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_handle_deeply_nested_object_array(capture_send, method):
    nested_labels = [0, 1]
    nested_scores = [0.1, 0.9]
    for _ in range(2000):
        nested_labels = [nested_labels]
        nested_scores = [nested_scores]
    labels = np.empty(1, dtype=object)
    scores = np.empty(1, dtype=object)
    labels[0] = nested_labels
    scores[0] = nested_scores

    sent = capture_send(lambda v: getattr(v, method)(y_true=labels, y_score=scores))
    trace = sent["payload"]["data"][0]
    if method == "roc_curve":
        assert trace["x"] == [0.0, 0.0, 1.0]
        assert trace["y"] == [0.0, 1.0, 1.0]
    else:
        assert trace["x"] == [0.0, 1.0, 1.0]
        assert trace["y"] == [1.0, 1.0, 0.5]


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_reject_cyclic_masked_slot(offline_client, method):
    cycle = []
    cycle.append(cycle)
    values = np.empty(1, dtype=object)
    values[0] = cycle
    labels = np.ma.array(values, mask=[True])

    with pytest.raises(ValueError, match="cyclic curve input"):
        getattr(offline_client, method)(y_true=labels, y_score=[0.1])


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
@pytest.mark.parametrize("masked_input", ["label", "score"])
def test_public_curves_filter_embedded_masked_scalar_arrays(
    capture_send, method, masked_input
):
    masked = np.ma.array(1, mask=True)
    y_true = [0, masked, 1] if masked_input == "label" else [0, 1, 1]
    y_score = [0.1, 0.8, 0.9] if masked_input == "label" else [0.1, masked, 0.9]

    sent = capture_send(lambda v: getattr(v, method)(y_true=y_true, y_score=y_score))
    curve = sent["payload"]["data"][0]
    if method == "roc_curve":
        assert curve["x"] == [0.0, 0.0, 1.0]
        assert curve["y"] == [0.0, 1.0, 1.0]
    else:
        assert curve["x"] == [0.0, 1.0, 1.0]
        assert curve["y"] == [1.0, 1.0, 0.5]


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_preserve_mixed_numeric_label_identity(capture_send, method):
    positive = 2**53 + 1
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=[positive, 0.5],
            y_score=[0.9, 0.1],
            pos_label=positive,
        )
    )
    curve = sent["payload"]["data"][0]
    if method == "roc_curve":
        assert curve["x"] == [0.0, 0.0, 1.0]
        assert curve["y"] == [0.0, 1.0, 1.0]
    else:
        assert curve["x"] == [0.0, 1.0, 1.0]
        assert curve["y"] == [1.0, 1.0, 0.5]


@pytest.mark.parametrize(
    "method, expected_x, expected_y",
    [
        ("roc_curve", [0.0, 0.0, 0.5, 1.0], [0.0, 1.0, 1.0, 1.0]),
        (
            "pr_curve",
            [0.0, 1.0, 1.0, 1.0],
            [1.0, 1.0, 0.5, 1 / 3],
        ),
    ],
    ids=["roc", "pr"],
)
def test_public_curves_accept_scalar_tensor_scores(
    capture_send, method, expected_x, expected_y
):
    torch = pytest.importorskip("torch")
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=[0, 1, 0],
            y_score=[torch.tensor(0.1), torch.tensor(0.9), torch.tensor(0.5)],
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    assert trace["y"] == expected_y


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_accept_gradient_tensor_scores(capture_send, method):
    torch = pytest.importorskip("torch")
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=[0, 1],
            y_score=[
                torch.tensor(0.1, requires_grad=True),
                torch.tensor(0.9, requires_grad=True),
            ],
        )
    )
    trace = sent["payload"]["data"][0]
    if method == "roc_curve":
        assert trace["x"] == [0.0, 0.0, 1.0]
        assert trace["y"] == [0.0, 1.0, 1.0]
    else:
        assert trace["x"] == [0.0, 1.0, 1.0]
        assert trace["y"] == [1.0, 1.0, 0.5]


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_accept_nested_tensor_scores(capture_send, method):
    torch = pytest.importorskip("torch")
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=[0, 1],
            y_score=[(torch.tensor(0.1),), [torch.tensor(0.9)]],
        )
    )
    trace = sent["payload"]["data"][0]
    if method == "roc_curve":
        assert trace["x"] == [0.0, 0.0, 1.0]
        assert trace["y"] == [0.0, 1.0, 1.0]
    else:
        assert trace["x"] == [0.0, 1.0, 1.0]
        assert trace["y"] == [1.0, 1.0, 0.5]


def test_public_curves_filter_tensor_scores_with_mask(capture_send):
    torch = pytest.importorskip("torch")
    sent = capture_send(
        lambda v: v.pr_curve(
            y_true=[0, 1, 1],
            y_score=[torch.tensor(0.1), np.ma.masked, torch.tensor(0.9)],
        )
    )
    assert sent["payload"]["data"][0]["x"] == [0.0, 1.0, 1.0]
    assert sent["payload"]["data"][0]["y"] == [1.0, 1.0, 0.5]


@pytest.mark.parametrize(
    "curve, expected",
    [
        (_compute_roc_curve, (np.array([0.0, 0.0, 1.0]), np.array([0.0, 1.0, 1.0]))),
        (_compute_pr_curve, (np.array([1.0, 1.0, 0.5]), np.array([0.0, 1.0, 1.0]))),
    ],
    ids=["roc", "pr"],
)
def test_binary_clf_curves_drop_masked_samples_in_pairs(curve, expected):
    y_true = np.ma.masked_array([0, 1, np.nan], mask=[False, False, True])
    y_score = np.ma.masked_array([0.1, 0.9, np.inf], mask=[False, False, True])
    actual = curve(y_true, y_score)
    np.testing.assert_array_equal(actual[0], expected[0])
    np.testing.assert_array_equal(actual[1], expected[1])


@pytest.mark.parametrize(
    "curve, expected",
    [
        (_compute_roc_curve, (np.array([0.0, 0.0, 1.0]), np.array([0.0, 1.0, 1.0]))),
        (_compute_pr_curve, (np.array([1.0, 1.0, 0.5]), np.array([0.0, 1.0, 1.0]))),
    ],
    ids=["roc", "pr"],
)
def test_binary_clf_curves_union_independent_masks(curve, expected):
    y_true = np.ma.masked_array([0, 1, 1, np.nan], mask=[False, False, False, True])
    y_score = np.ma.masked_array(
        [0.1, 0.9, np.inf, 0.8], mask=[False, False, True, False]
    )
    actual = curve(y_true, y_score)
    np.testing.assert_array_equal(actual[0], expected[0])
    np.testing.assert_array_equal(actual[1], expected[1])


@pytest.mark.parametrize(
    "curve, expected",
    [
        (_compute_roc_curve, (np.array([0.0, 0.0, 1.0]), np.array([0.0, 1.0, 1.0]))),
        (_compute_pr_curve, (np.array([1.0, 1.0, 0.5]), np.array([0.0, 1.0, 1.0]))),
    ],
    ids=["roc", "pr"],
)
def test_binary_clf_curves_drop_masked_scores_in_pairs(curve, expected):
    y_true = np.array([0, 1, 1])
    y_score = np.ma.masked_array([0.1, 0.9, 0.2], mask=[False, True, False])
    actual = curve(y_true, y_score)
    np.testing.assert_array_equal(actual[0], expected[0])
    np.testing.assert_array_equal(actual[1], expected[1])


@pytest.mark.parametrize(
    "method, expected_x, expected_y",
    [
        ("roc_curve", [0.0, 0.0, 1.0], [0.0, 1.0, 1.0]),
        ("pr_curve", [0.0, 1.0, 1.0], [1.0, 1.0, 0.5]),
    ],
    ids=["roc", "pr"],
)
def test_public_curves_drop_masked_scalar_from_label_list(
    capture_send, method, expected_x, expected_y
):
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=[0, np.ma.masked, 1], y_score=[0.1, 0.9, 0.8]
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    assert trace["y"] == expected_y


@pytest.mark.parametrize(
    "method, expected_x, expected_y",
    [
        ("roc_curve", [0.0, 0.0, 1.0], [0.0, 1.0, 1.0]),
        ("pr_curve", [0.0, 1.0, 1.0], [1.0, 1.0, 0.5]),
    ],
    ids=["roc", "pr"],
)
def test_public_curves_drop_masked_scalar_from_score_list(
    capture_send, method, expected_x, expected_y
):
    sent = capture_send(
        lambda v: getattr(v, method)(y_true=[0, 1, 1], y_score=[0.1, np.ma.masked, 0.8])
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    assert trace["y"] == expected_y


@pytest.mark.parametrize(
    "nested_score",
    [
        [[0.1, np.ma.masked], [0.5, 0.9]],
        ((0.1, np.ma.masked), (0.5, 0.9)),
    ],
    ids=["nested-list", "nested-tuple"],
)
@pytest.mark.parametrize(
    "method, expected_x, expected_y",
    [
        ("roc_curve", [0.0, 0.0, 0.5, 1.0], [0.0, 1.0, 1.0, 1.0]),
        ("pr_curve", [0.0, 1.0, 1.0, 1.0], [1.0, 1.0, 0.5, 1 / 3]),
    ],
    ids=["roc", "pr"],
)
def test_public_curves_filter_nested_masked_scores(
    capture_send, nested_score, method, expected_x, expected_y
):
    sent = capture_send(
        lambda v: getattr(v, method)(y_true=[0, 1, 0, 1], y_score=nested_score)
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    np.testing.assert_allclose(trace["y"], expected_y)


@pytest.mark.parametrize(
    "method, expected_x, expected_y",
    [
        ("roc_curve", [0.0, 0.0, 0.5, 1.0], [0.0, 1.0, 1.0, 1.0]),
        ("pr_curve", [0.0, 1.0, 1.0, 1.0], [1.0, 1.0, 0.5, 1 / 3]),
    ],
    ids=["roc", "pr"],
)
def test_public_curves_filter_row_masked_scores(
    capture_send, method, expected_x, expected_y
):
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=[0, 1, 0, 1],
            y_score=[
                np.ma.array([0.1, 0.8], mask=[False, True]),
                np.ma.array([0.5, 0.9]),
            ],
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    np.testing.assert_allclose(trace["y"], expected_y)


@pytest.mark.parametrize(
    "method, expected_x, expected_y",
    [
        ("roc_curve", [0.0, 0.0, 0.0, 0.5, 1.0], [0.0, 0.5, 1.0, 1.0, 1.0]),
        ("pr_curve", [0.0, 0.5, 1.0, 1.0, 1.0], [1.0, 1.0, 1.0, 2 / 3, 0.5]),
    ],
    ids=["roc", "pr"],
)
def test_public_curves_flatten_ndarray_rows(
    capture_send, method, expected_x, expected_y
):
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=[np.array([0, 1]), [0, 1]],
            y_score=[0.1, 0.9, 0.2, 0.8],
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    np.testing.assert_allclose(trace["y"], expected_y)


@pytest.mark.parametrize(
    "method, expected_x, expected_y",
    [
        ("roc_curve", [0.0, 0.0, 1.0], [0.0, 1.0, 1.0]),
        ("pr_curve", [0.0, 1.0, 1.0], [1.0, 1.0, 0.5]),
    ],
    ids=["roc", "pr"],
)
def test_public_curves_accept_valid_object_ndarrays(
    capture_send, method, expected_x, expected_y
):
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=np.array([0, 1], dtype=object),
            y_score=np.array([0.1, 0.9], dtype=object),
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    assert trace["y"] == expected_y


@pytest.mark.parametrize(
    "method, expected_x, expected_y",
    [
        ("roc_curve", [0.0, 1.0, 1.0], [0.0, 0.0, 1.0]),
        ("pr_curve", [0.0, 0.0, 1.0], [1.0, 0.0, 0.5]),
    ],
    ids=["roc", "pr"],
)
def test_public_curves_compare_numpy_label_scalars_exactly(
    capture_send, method, expected_x, expected_y
):
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=[np.float32(0.1), 0.1],
            y_score=[0.9, 0.1],
            pos_label=0.1,
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    assert trace["y"] == expected_y
    if method == "roc_curve":
        assert sent["payload"]["opts"]["title"] == "ROC Curve (AUC=0.0000)"
    else:
        assert sent["payload"]["data"][1]["y"] == [0.5, 0.5]


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_reject_nested_object_array_labels(capture_send, method):
    with pytest.raises(ValueError, match="y_true and y_score should match"):
        capture_send(
            lambda v: getattr(v, method)(
                y_true=np.array([[0, 1], 1, 0, 1], dtype=object),
                y_score=[0.1, 0.2, 0.3, 0.4],
            )
        )


@pytest.mark.parametrize(
    "method, expected_x, expected_y",
    [
        ("roc_curve", [0.0, 0.0, 0.0, 0.5, 1.0], [0.0, 0.5, 1.0, 1.0, 1.0]),
        ("pr_curve", [0.0, 0.5, 1.0, 1.0, 1.0], [1.0, 1.0, 1.0, 2 / 3, 0.5]),
    ],
    ids=["roc", "pr"],
)
def test_public_curves_flatten_nested_object_array_scores(
    capture_send, method, expected_x, expected_y
):
    score = np.array([np.array([0.1, 0.9]), np.array([0.5, 0.8])], dtype=object)
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=[0, 1, 0, 1],
            y_score=score,
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    np.testing.assert_allclose(trace["y"], expected_y)


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_reject_nested_list_in_masked_object_labels(capture_send, method):
    values = np.array([[0, 1], 1, 0, 1], dtype=object)
    labels = np.ma.MaskedArray(values, mask=[False, True, False, False])
    with pytest.raises(ValueError, match="y_true and y_score should match"):
        capture_send(
            lambda v: getattr(v, method)(
                y_true=labels,
                y_score=[0.1, 0.2, 0.3, 0.4],
            )
        )


@pytest.mark.parametrize(
    "method, expected_x, expected_y",
    [
        ("roc_curve", [0.0, 0.0, 1.0], [0.0, 1.0, 1.0]),
        ("pr_curve", [0.0, 1.0, 1.0], [1.0, 1.0, 0.5]),
    ],
    ids=["roc", "pr"],
)
def test_public_curves_keep_scalar_masked_object_labels_aligned(
    capture_send, method, expected_x, expected_y
):
    labels = np.ma.MaskedArray(
        np.array([0, 1, 1], dtype=object), mask=[False, True, False]
    )
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=labels,
            y_score=[0.1, 0.9, 0.8],
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    assert trace["y"] == expected_y


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_reject_fully_masked_object_labels(capture_send, method):
    labels = np.ma.MaskedArray(np.array([0, 1], dtype=object), mask=[True, True])
    with pytest.raises(ValueError, match="y_true and y_score should be non-empty"):
        capture_send(
            lambda v: getattr(v, method)(
                y_true=labels,
                y_score=[0.1, 0.9],
            )
        )


@pytest.mark.parametrize(
    "method, expected_x, expected_y",
    [
        ("roc_curve", [0.0, 0.0, 0.5, 1.0], [0.0, 1.0, 1.0, 1.0]),
        ("pr_curve", [0.0, 1.0, 1.0, 1.0], [1.0, 1.0, 0.5, 1 / 3]),
    ],
    ids=["roc", "pr"],
)
def test_public_curves_flatten_partially_masked_nested_scores(
    capture_send, method, expected_x, expected_y
):
    score = np.ma.array(
        [np.ma.array([0.1, 0.8], mask=[False, True]), 0.5, 0.9],
        dtype=object,
        mask=[False, False, False],
    )
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=[0, 1, 0, 1],
            y_score=score,
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    np.testing.assert_allclose(trace["y"], expected_y)


@pytest.mark.parametrize(
    "method, expected_x, expected_y",
    [
        ("roc_curve", [0.0, 0.0, 0.5, 1.0], [0.0, 1.0, 1.0, 1.0]),
        ("pr_curve", [0.0, 1.0, 1.0, 1.0], [1.0, 1.0, 0.5, 1 / 3]),
    ],
    ids=["roc", "pr"],
)
def test_public_curves_flatten_partially_masked_nested_labels(
    capture_send, method, expected_x, expected_y
):
    labels = np.ma.array(
        [np.ma.array([0, 1], mask=[False, True]), 0, 1],
        dtype=object,
        mask=[False, False, False],
    )
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=labels,
            y_score=[0.1, 0.9, 0.5, 0.8],
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    np.testing.assert_allclose(trace["y"], expected_y)


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_preserve_outer_mask_for_nested_slot(capture_send, method):
    labels = np.ma.array(
        [np.array([0, 1]), 0, 1], dtype=object, mask=[True, False, False]
    )
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=labels,
            y_score=[0.1, 0.2, 0.3, 0.9],
        )
    )
    trace = sent["payload"]["data"][0]
    if method == "roc_curve":
        assert trace["x"] == [0.0, 0.0, 1.0]
        assert trace["y"] == [0.0, 1.0, 1.0]
    else:
        assert trace["x"] == [0.0, 1.0, 1.0]
        assert trace["y"] == [1.0, 1.0, 0.5]


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_combine_outer_and_nested_masks(capture_send, method):
    score = np.ma.array(
        [np.ma.array([0.1, 0.8], mask=[False, True]), 0.5, 0.9],
        dtype=object,
        mask=[False, True, False],
    )
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=[0, 1, 0, 1],
            y_score=score,
        )
    )
    trace = sent["payload"]["data"][0]
    if method == "roc_curve":
        assert trace["x"] == [0.0, 0.0, 1.0]
        assert trace["y"] == [0.0, 1.0, 1.0]
    else:
        assert trace["x"] == [0.0, 1.0, 1.0]
        assert trace["y"] == [1.0, 1.0, 0.5]


def test_pr_curve_uses_one_prepared_snapshot_for_curve_and_baseline(capture_send):
    import visdom

    original_prepare = visdom._prepare_binary_clf_inputs
    calls = []

    def prepare_and_mutate(y_true, y_score):
        prepared = original_prepare(y_true, y_score)
        calls.append(prepared)
        y_true[:] = 1
        y_score[:] = 0
        return prepared

    with patch.object(
        visdom, "_prepare_binary_clf_inputs", side_effect=prepare_and_mutate
    ):
        sent = capture_send(
            lambda v: v.pr_curve(y_true=[0, 1, 0, 1], y_score=[0.1, 0.9, 0.2, 0.8])
        )

    assert len(calls) == 1
    assert sent["payload"]["data"][0]["x"] == [0.0, 0.5, 1.0, 1.0, 1.0]
    assert sent["payload"]["data"][0]["y"] == [1.0, 1.0, 1.0, 2 / 3, 0.5]
    assert sent["payload"]["data"][1]["y"] == [0.5, 0.5]


@pytest.mark.parametrize(
    "method, expected_x, expected_y",
    [
        ("roc_curve", [0.0, 0.0, 1.0], [0.0, 1.0, 1.0]),
        ("pr_curve", [0.0, 1.0, 1.0], [1.0, 1.0, 0.5]),
    ],
    ids=["roc", "pr"],
)
def test_public_curves_drop_masked_scalars_from_object_arrays(
    capture_send, method, expected_x, expected_y
):
    y_true = np.array([0, np.ma.masked, 1], dtype=object)
    y_score = np.array([0.1, 0.9, 0.8], dtype=object)

    sent = capture_send(lambda v: getattr(v, method)(y_true=y_true, y_score=y_score))
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    assert trace["y"] == expected_y


@pytest.mark.parametrize(
    "method, expected_x, expected_y",
    [
        ("roc_curve", [0.0, 0.0, 1.0], [0.0, 1.0, 1.0]),
        ("pr_curve", [0.0, 1.0, 1.0], [1.0, 1.0, 0.5]),
    ],
    ids=["roc", "pr"],
)
def test_public_curves_drop_masked_scalar_from_object_score_array(
    capture_send, method, expected_x, expected_y
):
    y_true = np.array([0, 1, 1], dtype=object)
    y_score = np.array([0.1, np.ma.masked, 0.8], dtype=object)

    sent = capture_send(lambda v: getattr(v, method)(y_true=y_true, y_score=y_score))
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    assert trace["y"] == expected_y


@pytest.mark.parametrize(
    "method, expected_x, expected_y",
    [
        ("roc_curve", [0.0, 0.0, 1.0], [0.0, 1.0, 1.0]),
        ("pr_curve", [0.0, 1.0, 1.0], [1.0, 1.0, 0.5]),
    ],
    ids=["roc", "pr"],
)
def test_public_curves_drop_masked_scalar_from_tuple_input(
    capture_send, method, expected_x, expected_y
):
    sent = capture_send(
        lambda v: getattr(v, method)(
            y_true=(0, np.ma.masked, 1), y_score=(0.1, 0.9, 0.8)
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    assert trace["y"] == expected_y


@pytest.mark.parametrize(
    "method, expected_x, expected_y",
    [
        ("roc_curve", [0.0, 0.0, 1.0], [0.0, 1.0, 1.0]),
        ("pr_curve", [0.0, 1.0, 1.0], [1.0, 1.0, 0.5]),
    ],
    ids=["roc", "pr"],
)
def test_public_curves_union_array_and_scalar_masks(
    capture_send, method, expected_x, expected_y
):
    y_true = np.ma.array(
        np.array([0, 1, np.ma.masked, 1, 1], dtype=object),
        mask=[False, True, False, False, False],
    )
    y_score = np.ma.array(
        np.array([0.1, 0.9, 0.8, np.ma.masked, 0.5], dtype=object),
        mask=[False, False, False, True, False],
    )

    sent = capture_send(lambda v: getattr(v, method)(y_true=y_true, y_score=y_score))
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    assert trace["y"] == expected_y


@pytest.mark.parametrize("curve", [_compute_roc_curve, _compute_pr_curve])
def test_binary_clf_curves_reject_all_masked_samples(curve):
    y_true = np.ma.masked_array([0, 1], mask=[True, True])
    with pytest.raises(ValueError, match="y_true and y_score should be non-empty"):
        curve(y_true, np.array([0.1, 0.9]))


def test_roc_curve_starts_at_origin_and_ends_at_one():
    """np.r_ prepends the origin, and both rates reach 1 at the last point."""
    fpr, tpr = _compute_roc_curve(
        np.array([0, 0, 1, 1]), np.array([0.1, 0.2, 0.8, 0.9])
    )
    assert fpr[0] == 0.0 and tpr[0] == 0.0
    assert fpr[-1] == 1.0 and tpr[-1] == 1.0


def test_roc_curve_of_a_perfect_classifier_hugs_the_corner():
    """Perfect separation reaches tpr 1 while fpr is still 0."""
    fpr, tpr = _compute_roc_curve(
        np.array([0, 0, 1, 1]), np.array([0.1, 0.2, 0.8, 0.9])
    )
    assert _trapz_area(tpr, fpr) == pytest.approx(1.0)
    assert tpr[np.argmax(fpr > 0) - 1] == 1.0


def test_roc_curve_of_a_scoreless_classifier_is_the_diagonal():
    """All scores tied means no discrimination, so the area is one half."""
    fpr, tpr = _compute_roc_curve(
        np.array([0, 1, 0, 1]), np.array([0.5, 0.5, 0.5, 0.5])
    )
    np.testing.assert_array_equal(fpr, [0.0, 1.0])
    np.testing.assert_array_equal(tpr, [0.0, 1.0])
    assert _trapz_area(tpr, fpr) == pytest.approx(0.5)


def test_roc_curve_of_an_inverted_classifier_falls_below_the_diagonal():
    """Ranking positives last gives an area under one half."""
    fpr, tpr = _compute_roc_curve(
        np.array([0, 1, 0, 1]), np.array([0.4, 0.3, 0.2, 0.1])
    )
    assert _trapz_area(tpr, fpr) == pytest.approx(0.25)


def test_roc_curve_is_monotone():
    """Both rates are non-decreasing, which is what makes the area meaningful."""
    rng = np.random.RandomState(0)
    y_true = rng.randint(0, 2, size=40)
    fpr, tpr = _compute_roc_curve(y_true, rng.rand(40))
    assert (np.diff(fpr) >= 0).all()
    assert (np.diff(tpr) >= 0).all()


@pytest.mark.parametrize(
    "y_true, message",
    [
        ([0, 0, 0], "y_true has no positive samples"),
        ([1, 1, 1], "y_true has no negative samples"),
    ],
)
def test_roc_curve_needs_both_classes(y_true, message):
    """A single-class y_true cannot produce a rate, so it raises."""
    with pytest.raises(ValueError, match=message):
        _compute_roc_curve(np.asarray(y_true), np.array([0.1, 0.2, 0.3]))


def test_pr_curve_starts_at_precision_one_and_recall_zero():
    """np.r_ prepends the (0 recall, 1 precision) anchor point."""
    precision, recall = _compute_pr_curve(
        np.array([0, 1, 1, 0]), np.array([0.1, 0.9, 0.8, 0.2])
    )
    assert precision[0] == 1.0
    assert recall[0] == 0.0


def test_pr_curve_recall_is_monotone_and_reaches_one():
    """Recall never decreases and ends at every positive being retrieved."""
    precision, recall = _compute_pr_curve(
        np.array([1, 0, 1, 0, 1]), np.array([0.9, 0.8, 0.7, 0.6, 0.5])
    )
    assert (np.diff(recall) >= 0).all()
    assert recall[-1] == pytest.approx(1.0)


def test_pr_curve_precision_stays_in_range():
    """Precision is tps/(tps+fps), so it can never leave [0, 1]."""
    rng = np.random.RandomState(7)
    y_true = np.concatenate([np.ones(10), np.zeros(10)]).astype(int)
    precision, _ = _compute_pr_curve(y_true, rng.rand(20))
    assert ((precision >= 0.0) & (precision <= 1.0)).all()


def test_pr_curve_of_a_perfect_classifier_holds_precision_at_one():
    """With perfect separation precision stays 1 until recall is exhausted."""
    precision, recall = _compute_pr_curve(
        np.array([0, 0, 1, 1]), np.array([0.1, 0.2, 0.8, 0.9])
    )
    assert precision[recall <= 1.0][: int((recall == 1.0).argmax()) + 1].min() == 1.0


def test_pr_curve_needs_a_positive_sample():
    """Recall is undefined with no positives, so it raises rather than divide."""
    with pytest.raises(ValueError, match="y_true has no positive samples"):
        _compute_pr_curve(np.array([0, 0, 0]), np.array([0.1, 0.2, 0.3]))


@pytest.mark.parametrize(
    "x, y, message",
    [
        ([[0.0, 1.0]], [0.0, 1.0], "fpr should have 1 dim"),
        ([0.0, 1.0], [[0.0, 1.0]], "tpr should have 1 dim"),
        ([0.0, 0.5, 1.0], [0.0, 1.0], "fpr and tpr should match"),
        ([0.0], [1.0], "fpr and tpr should have at least 2 points"),
        ([], [], "fpr and tpr should have at least 2 points"),
    ],
)
def test_coerce_curve_xy_rejects_bad_input(x, y, message):
    """The guards raise ValueError, quoting the caller's names for the axes."""
    with pytest.raises(ValueError, match=message):
        _coerce_curve_xy(x, y, "fpr", "tpr")


def test_coerce_curve_xy_sorts_y_alongside_x():
    """Points are paired: reordering x must carry each y with it."""
    x, y = _coerce_curve_xy([0.9, 0.1, 0.5], [3.0, 1.0, 2.0], "fpr", "tpr")
    np.testing.assert_array_equal(x, [0.1, 0.5, 0.9])
    np.testing.assert_array_equal(y, [1.0, 2.0, 3.0])


def test_coerce_curve_xy_is_stable_on_ties():
    """Equal x keep their input order, so a flat segment is not shuffled."""
    x, y = _coerce_curve_xy([0.5, 0.5, 0.1], [1.0, 2.0, 0.0], "fpr", "tpr")
    np.testing.assert_array_equal(x, [0.1, 0.5, 0.5])
    np.testing.assert_array_equal(y, [0.0, 1.0, 2.0])


def test_coerce_curve_xy_accepts_lists_and_returns_arrays():
    """Plain Python sequences are coerced, so callers need not import numpy."""
    x, y = _coerce_curve_xy([0.0, 1.0], (2.0, 3.0), "recall", "precision")
    assert isinstance(x, np.ndarray) and isinstance(y, np.ndarray)


def test_coerce_curve_xy_uses_the_given_names_in_messages():
    """The names are parameters, not hardcoded, so pr_curve reads correctly."""
    with pytest.raises(ValueError, match="recall and precision should match"):
        _coerce_curve_xy([0.0, 0.5, 1.0], [0.0, 1.0], "recall", "precision")


@pytest.mark.parametrize(
    "values",
    [
        [0.0, float("nan")],
        [0.0, float("inf")],
        [0.0, float("-inf")],
        [-0.1, 0.5],
        [0.5, 1.1],
    ],
)
def test_validate_curve_range_rejects_out_of_range(values):
    """Non-finite or outside [0, 1] is rejected, naming the offending array."""
    with pytest.raises(ValueError, match="fpr"):
        _validate_curve_range(values, "fpr")


@pytest.mark.parametrize("values", [[0.0, 1.0], [0.0], [1.0], [0.5, 0.5], []])
def test_validate_curve_range_accepts_the_boundaries(values):
    """Both endpoints are inclusive, and an empty array is vacuously valid."""
    assert _validate_curve_range(values, "tpr") is None


def test_validate_curve_range_reports_non_finite_before_range():
    """NaN fails the finite check, whose message is the more useful one."""
    with pytest.raises(ValueError, match="should only contain finite values"):
        _validate_curve_range([float("nan")], "tpr")


def test_curve_legend_returns_a_copy_of_the_default():
    """The default list must not be handed out for a caller to mutate."""
    default = ["ROC", "Chance"]
    result = _curve_legend(None, default)
    assert result == default
    result.append("extra")
    assert default == ["ROC", "Chance"]


def test_curve_legend_falls_back_silently_on_none():
    """No legend at all is the normal case and must not warn."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert _curve_legend(None, ["PR", "Baseline"]) == ["PR", "Baseline"]


@pytest.mark.parametrize("legend", [["only"], "ROC", 5, {}, ()])
def test_curve_legend_warns_when_a_legend_is_unusable(legend):
    """A supplied but unusable legend is a mistake worth telling the user about."""
    with pytest.warns(UserWarning, match="at least 2 elements"):
        assert _curve_legend(legend, ["ROC", "Chance"]) == ["ROC", "Chance"]


def test_curve_legend_passes_a_valid_legend_through():
    """A legend of the required length is accepted verbatim, as a list."""
    assert _curve_legend(("a", "b"), ["ROC", "Chance"]) == ["a", "b"]


def test_curve_legend_drops_labels_beyond_the_required_count():
    """Extra labels would name traces the plot does not draw."""
    assert _curve_legend(["a", "b", "c"], ["ROC", "Chance"]) == ["a", "b"]
    assert _curve_legend(["a", "b"], ["PR", "Baseline"], required=1) == ["a"]


@pytest.mark.parametrize(
    "y, x, expected",
    [
        ([0.0, 1.0], [0.0, 1.0], 0.5),
        ([1.0, 1.0], [0.0, 1.0], 1.0),
        ([0.0, 0.0], [0.0, 1.0], 0.0),
        ([0.0, 1.0, 1.0], [0.0, 0.5, 1.0], 0.75),
    ],
)
def test_trapz_area(y, x, expected):
    """The trapezoid rule over a few shapes with an obvious area."""
    assert _trapz_area(np.asarray(y), np.asarray(x)) == pytest.approx(expected)


def test_trapz_area_returns_a_plain_float():
    """The result is formatted into a title, so it must not be a numpy scalar."""
    assert type(_trapz_area(np.array([0.0, 1.0]), np.array([0.0, 1.0]))) is float


def test_trapz_area_falls_back_when_numpy_has_no_trapezoid():
    """numpy < 2.0 has only np.trapz, and np.trapezoid is what 2.0 renamed it to.

    np.trapz was removed outright in numpy 2.0, so on the version this suite
    runs against the fallback branch is unreachable without standing both
    attributes up by hand.
    """
    with patch.object(np, "trapezoid", None):
        with patch.object(np, "trapz", lambda y, x: 42.0, create=True):
            assert _trapz_area(np.array([0.0, 1.0]), np.array([0.0, 1.0])) == 42.0


@pytest.mark.parametrize(
    "precision, recall, expected",
    [
        ([1.0, 1.0], [0.0, 1.0], 1.0),
        ([1.0, 0.5], [0.0, 1.0], 0.5),
        ([1.0, 1.0, 0.5], [0.0, 0.5, 1.0], 0.75),
        ([1.0, 1.0], [0.0, 0.0], 0.0),
    ],
)
def test_average_precision(precision, recall, expected):
    """AP weights each precision by the recall gained at that step."""
    assert _average_precision(precision, recall) == pytest.approx(expected)


def test_average_precision_ignores_the_first_precision():
    """The anchor point contributes nothing, since diff(recall) is one shorter."""
    assert _average_precision([0.0, 1.0], [0.0, 1.0]) == pytest.approx(1.0)


def test_average_precision_returns_a_plain_float():
    """Like the ROC area, it is formatted into the default title."""
    assert type(_average_precision([1.0, 1.0], [0.0, 1.0])) is float


def test_confusion_matrix_of_a_perfect_prediction_is_diagonal():
    """Every sample lands on the diagonal when the prediction is right."""
    cm = _compute_confusion_matrix(
        np.array([0, 1, 2, 1]), np.array([0, 1, 2, 1]), [0, 1, 2]
    )
    np.testing.assert_array_equal(cm, np.diag([1, 2, 1]))


def test_confusion_matrix_is_indexed_actual_then_predicted():
    """One sample, actual 0 predicted 1, sits at cm[0][1] and not cm[1][0]."""
    cm = _compute_confusion_matrix(np.array([0]), np.array([1]), [0, 1])
    assert cm[0][1] == 1
    assert cm[1][0] == 0


def test_confusion_matrix_counts_repeated_pairs():
    """Repeats accumulate in the same cell."""
    cm = _compute_confusion_matrix(np.array([1, 1, 1]), np.array([0, 0, 1]), [0, 1])
    assert cm[1][0] == 2
    assert cm[1][1] == 1


def test_confusion_matrix_has_integer_dtype():
    """Counts are ints; normalization in the caller casts to float afterwards."""
    cm = _compute_confusion_matrix(np.array([0]), np.array([0]), [0])
    assert np.issubdtype(cm.dtype, np.integer)


def test_confusion_matrix_supports_string_labels():
    """Labels are dict keys, so any hashable works."""
    cm = _compute_confusion_matrix(
        np.array(["cat", "dog"]), np.array(["dog", "dog"]), ["cat", "dog"]
    )
    np.testing.assert_array_equal(cm, [[0, 1], [0, 1]])


def test_confusion_matrix_keeps_an_unused_label_as_an_empty_row_and_column():
    """A label present only in `labels` still gets its slot in the matrix."""
    cm = _compute_confusion_matrix(np.array([0, 0]), np.array([0, 0]), [0, 1, 2])
    assert cm.shape == (3, 3)
    assert cm[1].sum() == 0 and cm[:, 1].sum() == 0


def test_confusion_matrix_skips_unknown_labels_with_a_warning():
    """Samples outside `labels` are dropped, and the count is reported."""
    with pytest.warns(UserWarning, match="2 samples had labels not in"):
        cm = _compute_confusion_matrix(np.array([0, 1, 9]), np.array([0, 9, 1]), [0, 1])
    assert cm.sum() == 1
    assert cm[0][0] == 1


def test_confusion_matrix_does_not_warn_when_everything_is_known():
    """The warning is conditional on skipped > 0."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _compute_confusion_matrix(np.array([0, 1]), np.array([1, 0]), [0, 1])


@pytest.mark.parametrize(
    "y_true, y_pred, message",
    [
        ([0, 1, 1], [0, 1], "must have the same length"),
        ([], [], "must be non-empty"),
    ],
)
def test_confusion_matrix_rejects_bad_input(y_true, y_pred, message):
    """Length mismatch and an empty pair raise before the counting loop."""
    with pytest.raises(ValueError, match=message):
        _compute_confusion_matrix(np.asarray(y_true), np.asarray(y_pred), [0, 1])


def test_confusion_matrix_counts_without_iterating_the_samples():
    """The label dict is consulted per distinct value, not per sample.

    The counting used to be a Python ``for t, p in zip(y_true, y_pred)`` with
    two dict lookups and an in-place matrix increment per sample, so a run of
    20k predictions cost 11 ms to tally ten labels.
    """
    y_true = recording_array([0, 1, 1, 2, 0, 1], dtype=int)
    y_pred = recording_array([0, 1, 2, 2, 1, 1], dtype=int)
    cm = _compute_confusion_matrix(y_true, y_pred, [0, 1, 2])
    np.testing.assert_array_equal(cm, [[1, 1, 0], [0, 2, 1], [0, 0, 1]])
    assert y_true.counts["iter"] == 0 and y_true.counts["getitem"] == 0
    assert y_pred.counts["iter"] == 0 and y_pred.counts["getitem"] == 0


@pytest.mark.parametrize("n", [1, 7, 300])
def test_confusion_matrix_matches_a_per_sample_tally(n):
    """Cross-check against the loop it replaced, unknown labels included.

    The value vectors carry labels that are deliberately absent from
    ``labels``, so both the kept and the skipped counts are exercised.
    """
    rng = np.random.default_rng(n)
    labels = [0, 1, 2]
    pool = np.array(labels + [9])
    y_true = pool[rng.integers(0, pool.shape[0], n)]
    y_pred = pool[rng.integers(0, pool.shape[0], n)]

    expected = np.zeros((len(labels), len(labels)), dtype=int)
    for actual, predicted in zip(y_true.tolist(), y_pred.tolist()):
        if actual in labels and predicted in labels:
            expected[labels.index(actual), labels.index(predicted)] += 1

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        cm = _compute_confusion_matrix(y_true, y_pred, labels)
    np.testing.assert_array_equal(cm, expected)


def test_confusion_matrix_tolerates_an_unsorted_label_list():
    """``labels`` fixes the row and column order; it is not re-sorted.

    The vectorised mapping goes through ``np.unique`` on the *values*, which is
    sorted, so the indices it produces have to come back out of the caller's
    own ``labels`` order.
    """
    cm = _compute_confusion_matrix(np.array([2, 0]), np.array([0, 2]), [2, 0, 1])
    assert cm[0][1] == 1
    assert cm[1][0] == 1
    assert cm.sum() == 2


@pytest.mark.parametrize(
    "y_true, y_pred, labels, expected, skipped",
    [
        ([0, None, 1], [0, 1, 1], [0, 1], [[1, 0], [0, 1]], 1),
        (["a", 1], [1, "a"], ["a", 1], [[0, 1], [1, 0]], 0),
        ([None, None], [None, None], [None], [[2]], 0),
    ],
)
def test_confusion_matrix_accepts_labels_that_cannot_be_sorted(
    y_true, y_pred, labels, expected, skipped
):
    """Object arrays keep the per-sample lookup, which only needs hashing.

    ``np.unique`` sorts, so an object array holding ``None`` beside numbers,
    or numbers beside strings, raises a TypeError on comparison. The loop this
    replaced never ordered anything, so those inputs used to work and still
    have to.
    """
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        cm = _compute_confusion_matrix(
            np.asarray(y_true, dtype=object),
            np.asarray(y_pred, dtype=object),
            labels,
        )
    np.testing.assert_array_equal(cm, expected)
    assert len(caught) == (1 if skipped else 0)


def test_roc_curve_from_raw_labels_sends_two_traces(capture_send):
    """The curve itself plus the dashed chance baseline."""
    sent = capture_send(
        lambda v: v.roc_curve(y_true=[0, 0, 1, 1], y_score=[0.1, 0.2, 0.8, 0.9])
    )
    data = sent["payload"]["data"]
    assert len(data) == 2
    assert data[0]["mode"] == "lines"
    assert data[1]["x"] == [0.0, 1.0] and data[1]["y"] == [0.0, 1.0]
    assert data[1]["line"]["dash"] == "dash"


def test_roc_curve_default_title_carries_the_area(capture_send):
    """A perfect classifier is reported as AUC 1.0000."""
    sent = capture_send(
        lambda v: v.roc_curve(y_true=[0, 0, 1, 1], y_score=[0.1, 0.2, 0.8, 0.9])
    )
    assert sent["payload"]["opts"]["title"] == "ROC Curve (AUC=1.0000)"


def test_roc_curve_default_axis_labels_and_legend(capture_send):
    """The rate names are filled in when the caller supplies no opts."""
    sent = capture_send(lambda v: v.roc_curve(y_true=[0, 1], y_score=[0.2, 0.8]))
    opts = sent["payload"]["opts"]
    assert opts["xlabel"] == "False Positive Rate"
    assert opts["ylabel"] == "True Positive Rate"
    assert opts["legend"] == ["ROC", "Chance"]


def test_roc_curve_respects_supplied_opts(capture_send):
    """User values win over every default, including the title."""
    sent = capture_send(
        lambda v: v.roc_curve(
            y_true=[0, 1],
            y_score=[0.2, 0.8],
            opts={"title": "mine", "xlabel": "x", "legend": ["a", "b"]},
        )
    )
    opts = sent["payload"]["opts"]
    assert opts["title"] == "mine"
    assert opts["xlabel"] == "x"
    assert sent["payload"]["data"][0]["name"] == "a"


@pytest.mark.parametrize(
    "fpr_dtype, tpr_dtype, middle, expected",
    [
        (float, bool, 1, "1.0000"),
        (bool, bool, 1, "1.0000"),
        (np.float16, np.float16, 0.99951171875, "0.9998"),
    ],
)
def test_roc_curve_precomputed_auc_precision(
    capture_send, fpr_dtype, tpr_dtype, middle, expected
):
    fpr = np.array([0, 0, 1], dtype=fpr_dtype)
    tpr = np.array([0, middle, 1], dtype=tpr_dtype)
    sent = capture_send(lambda v: v.roc_curve(fpr=fpr, tpr=tpr))
    assert sent["payload"]["opts"]["title"] == f"ROC Curve (AUC={expected})"


def test_roc_curve_from_precomputed_points(capture_send):
    """The (fpr, tpr) mode skips the metric helpers and plots what it is given."""
    sent = capture_send(lambda v: v.roc_curve(fpr=[0.0, 0.5, 1.0], tpr=[0.0, 0.9, 1.0]))
    assert sent["payload"]["data"][0]["x"] == [0.0, 0.5, 1.0]
    assert sent["payload"]["data"][0]["y"] == [0.0, 0.9, 1.0]


@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_public_curves_filter_masked_precomputed_points(capture_send, method):
    masked_x = np.ma.array([0.0, 0.5, 0.75, 1.0], mask=[False, True, False, False])
    masked_y = np.ma.array([0.0, 0.9, 0.8, 1.0], mask=[False, False, True, False])
    if method == "roc_curve":
        kwargs = {"fpr": masked_x, "tpr": masked_y}
        expected_x = [0.0, 1.0]
        expected_y = [0.0, 1.0]
    else:
        kwargs = {"recall": masked_x, "precision": masked_y}
        expected_x = [0.0, 1.0]
        expected_y = [0.0, 1.0]

    sent = capture_send(lambda v: getattr(v, method)(**kwargs))
    trace = sent["payload"]["data"][0]
    assert trace["x"] == expected_x
    assert trace["y"] == expected_y
    assert len(sent["payload"]["data"]) == (2 if method == "roc_curve" else 1)


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"y_true": [0, 1], "y_score": [0.2, 0.8], "fpr": [0.0, 1.0]},
        {"y_true": [0, 1], "tpr": [0.0, 1.0]},
    ],
)
def test_roc_curve_requires_exactly_one_input_mode(offline_client, kwargs):
    """Neither mode, or both at once, is ambiguous and refused."""
    with pytest.raises(ValueError, match="exactly one input mode"):
        offline_client.roc_curve(**kwargs)


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"y_true": [0, 1]}, "both y_true and y_score are required"),
        ({"y_score": [0.2, 0.8]}, "both y_true and y_score are required"),
        ({"fpr": [0.0, 1.0]}, "both fpr and tpr are required"),
        ({"tpr": [0.0, 1.0]}, "both fpr and tpr are required"),
    ],
)
def test_roc_curve_requires_both_halves_of_a_mode(offline_client, kwargs, message):
    """Half a pair picks a mode but cannot satisfy it."""
    with pytest.raises(ValueError, match=message):
        offline_client.roc_curve(**kwargs)


def test_roc_curve_rejects_points_outside_the_unit_square(offline_client):
    """Precomputed rates are validated, since nothing else would catch them."""
    with pytest.raises(ValueError, match="fpr should be within"):
        offline_client.roc_curve(fpr=[0.0, 1.5], tpr=[0.0, 1.0])


def test_pr_curve_plots_recall_against_precision(capture_send):
    """Recall is x and precision is y, the opposite order to the helper."""
    sent = capture_send(
        lambda v: v.pr_curve(y_true=[0, 1, 1, 0], y_score=[0.1, 0.9, 0.8, 0.2])
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"][0] == 0.0
    assert trace["y"][0] == 1.0
    assert (np.diff(trace["x"]) >= 0).all()


def test_pr_curve_accepts_column_vector_inputs(capture_send):
    sent = capture_send(
        lambda v: v.pr_curve(
            y_true=np.array([[0], [1]]), y_score=np.array([[0.1], [0.9]])
        )
    )
    trace = sent["payload"]["data"][0]
    assert trace["x"] == [0.0, 1.0, 1.0]
    assert trace["y"] == [1.0, 1.0, 0.5]
    assert sent["payload"]["data"][1]["y"] == [0.5, 0.5]


def test_pr_curve_baseline_is_the_positive_rate(capture_send):
    """The dashed line sits at the share of positives in y_true."""
    sent = capture_send(
        lambda v: v.pr_curve(y_true=[0, 0, 0, 1], y_score=[0.1, 0.2, 0.3, 0.9])
    )
    baseline = sent["payload"]["data"][1]
    assert baseline["y"] == [0.25, 0.25]
    assert baseline["line"]["dash"] == "dash"


def test_pr_curve_baseline_ignores_masked_samples(capture_send):
    y_true = np.ma.masked_array([0, 1, 1], mask=[False, False, True])
    y_score = np.ma.masked_array([0.1, 0.9, 0.2], mask=[False, False, False])

    sent = capture_send(lambda v: v.pr_curve(y_true=y_true, y_score=y_score))

    assert sent["payload"]["data"][1]["y"] == [0.5, 0.5]


def test_pr_curve_default_title_carries_the_average_precision(capture_send):
    """A perfect ranking gives AP 1.0000."""
    sent = capture_send(
        lambda v: v.pr_curve(y_true=[0, 0, 1, 1], y_score=[0.1, 0.2, 0.8, 0.9])
    )
    assert sent["payload"]["opts"]["title"] == "PR Curve (AUC=1.0000)"
    assert sent["payload"]["opts"]["xlabel"] == "Recall"
    assert sent["payload"]["opts"]["ylabel"] == "Precision"


def test_pr_curve_from_precomputed_points_omits_the_baseline(capture_send):
    """Precision at recall 0 is a curve endpoint, not the positive rate.

    Precision and recall are both ratios and neither carries the class
    counts, so the positive rate cannot be recovered from precomputed
    points -- not even when recall starts at 0.
    """
    sent = capture_send(
        lambda v: v.pr_curve(recall=[0.0, 0.5, 1.0], precision=[0.4, 0.4, 0.4])
    )
    assert len(sent["payload"]["data"]) == 1


def test_pr_curve_auc_matches_sklearn_when_recall_ties(capture_send):
    """Tied recall points must not skew the average precision.

    ``precision_recall_curve`` returns several points sharing a recall value
    for any data the classes overlap in. Sorting on recall alone leaves their
    order to the sort's tie-breaking, which pairs a recall with the wrong
    precision and quietly moves the area.
    """
    sklearn_metrics = pytest.importorskip("sklearn.metrics")

    for seed in range(10):
        rng = np.random.RandomState(seed)
        size = rng.randint(15, 60)
        y_true = rng.randint(0, 2, size=size)
        if y_true.sum() in (0, size):
            continue
        # Rounding the scores forces the ties this is about.
        y_score = np.round(
            y_true * rng.uniform(0.3, 0.7, size=size) + rng.uniform(0, 1, size=size), 1
        )
        precision, recall, _ = sklearn_metrics.precision_recall_curve(y_true, y_score)

        sent = capture_send(
            lambda v, precision=precision, recall=recall: v.pr_curve(
                precision=precision, recall=recall
            )
        )

        title = sent["payload"]["opts"]["title"]
        auc = float(title.rsplit("AUC=", 1)[1].rstrip(")"))
        expected = sklearn_metrics.average_precision_score(y_true, y_score)
        assert auc == pytest.approx(expected, abs=5e-5)


@pytest.mark.parametrize(
    "dtype", [np.uint8, np.int16, np.float32], ids=["uint8", "int16", "float32"]
)
def test_pr_curve_breaks_recall_ties_whatever_the_precision_dtype(dtype):
    """The tie-break must reorder the group, for signed and unsigned alike.

    The tied pair is given in ascending precision so that leaving it alone
    fails: a sort on recall with no tie-break would keep it, and negating an
    unsigned array wraps rather than changing sign, turning ``0``/``1`` into
    ``0``/``255`` and keeping it just the same.
    """
    recall = np.array([0.0, 0.5, 0.5, 1.0])
    precision = np.array([1, 0, 1, 0], dtype=dtype)

    _, ordered = _coerce_curve_xy(
        recall, precision, "recall", "precision", y_tiebreak_descending=True
    )

    assert list(ordered) == [1, 1, 0, 0]


def test_roc_curve_auc_is_unaffected_by_the_pr_tiebreak(capture_send):
    """ROC integrates a trapezoid, so its points keep their plain ordering."""
    sklearn_metrics = pytest.importorskip("sklearn.metrics")

    for seed in range(10):
        rng = np.random.RandomState(seed)
        size = rng.randint(15, 60)
        y_true = rng.randint(0, 2, size=size)
        if y_true.sum() in (0, size):
            continue
        y_score = np.round(
            y_true * rng.uniform(0.3, 0.7, size=size) + rng.uniform(0, 1, size=size), 1
        )
        fpr, tpr, _ = sklearn_metrics.roc_curve(y_true, y_score)

        sent = capture_send(lambda v, fpr=fpr, tpr=tpr: v.roc_curve(fpr=fpr, tpr=tpr))

        title = sent["payload"]["opts"]["title"]
        auc = float(title.rsplit("AUC=", 1)[1].rstrip(")"))
        expected = sklearn_metrics.roc_auc_score(y_true, y_score)
        assert auc == pytest.approx(expected, abs=5e-5)


def test_pr_curve_omits_the_baseline_when_it_cannot_be_inferred(capture_send):
    """Precomputed points that do not start at recall 0 get the curve only."""
    sent = capture_send(
        lambda v: v.pr_curve(recall=[0.2, 0.6, 1.0], precision=[0.4, 0.4, 0.4])
    )
    assert len(sent["payload"]["data"]) == 1


def test_pr_curve_keeps_a_single_legend_label_without_a_baseline(capture_send):
    """One label is enough when only the curve is drawn."""
    sent = capture_send(
        lambda v: v.pr_curve(
            recall=[0.0, 0.5, 1.0],
            precision=[0.4, 0.4, 0.4],
            opts={"legend": ["My Curve"]},
        )
    )
    assert [d["name"] for d in sent["payload"]["data"]] == ["My Curve"]
    assert sent["payload"]["opts"]["legend"] == ["My Curve"]


def test_pr_curve_drops_extra_legend_labels_without_a_baseline(capture_send):
    """A legend must not name traces the plot does not draw."""
    sent = capture_send(
        lambda v: v.pr_curve(
            recall=[0.0, 0.5, 1.0],
            precision=[0.4, 0.4, 0.4],
            opts={"legend": ["Curve", "Baseline", "Extra"]},
        )
    )
    assert [d["name"] for d in sent["payload"]["data"]] == ["Curve"]
    assert sent["payload"]["opts"]["legend"] == ["Curve"]


def test_pr_curve_drops_extra_legend_labels_with_a_baseline(capture_send):
    """The same holds for the two-trace case."""
    sent = capture_send(
        lambda v: v.pr_curve(
            y_true=[0, 0, 0, 1],
            y_score=[0.1, 0.2, 0.3, 0.9],
            opts={"legend": ["Curve", "Base", "Extra", "More"]},
        )
    )
    assert [d["name"] for d in sent["payload"]["data"]] == ["Curve", "Base"]
    assert sent["payload"]["opts"]["legend"] == ["Curve", "Base"]


def test_roc_curve_drops_extra_legend_labels(capture_send):
    """roc_curve always draws two traces, so it keeps exactly two labels."""
    sent = capture_send(
        lambda v: v.roc_curve(
            y_true=[0, 0, 0, 1],
            y_score=[0.1, 0.2, 0.3, 0.9],
            opts={"legend": ["Roc", "Chance", "Extra"]},
        )
    )
    assert [d["name"] for d in sent["payload"]["data"]] == ["Roc", "Chance"]
    assert sent["payload"]["opts"]["legend"] == ["Roc", "Chance"]


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({}, "exactly one input mode"),
        (
            {"y_true": [0, 1], "y_score": [0.2, 0.8], "recall": [0.0, 1.0]},
            "exactly one input mode",
        ),
        ({"recall": [0.0, 1.0]}, "both precision and recall are required"),
        ({"precision": [1.0, 1.0]}, "both precision and recall are required"),
    ],
)
def test_pr_curve_input_mode_errors(offline_client, kwargs, message):
    """Same two-mode contract as roc_curve, with its own message."""
    with pytest.raises(ValueError, match=message):
        offline_client.pr_curve(**kwargs)


def test_confusion_matrix_sends_a_heatmap_with_string_tick_labels(capture_send):
    """Labels become strings so plotly treats the axes as categorical."""
    sent = capture_send(
        lambda v: v.confusion_matrix(y_true=[0, 1, 1], y_pred=[0, 1, 0])
    )
    trace = sent["payload"]["data"][0]
    assert trace["type"] == "heatmap"
    assert trace["x"] == ["0", "1"] and trace["y"] == ["0", "1"]
    assert trace["z"] == [[1, 0], [1, 1]]


def test_confusion_matrix_defaults(capture_send):
    """Title, axis labels and colormap all have defaults."""
    sent = capture_send(lambda v: v.confusion_matrix(y_true=[0, 1], y_pred=[0, 1]))
    opts = sent["payload"]["opts"]
    assert opts["title"] == "Confusion Matrix"
    assert opts["xlabel"] == "Predicted" and opts["ylabel"] == "Actual"
    assert sent["payload"]["data"][0]["colorscale"] == "Blues"


def test_confusion_matrix_reverses_the_y_axis(capture_send):
    """Actual classes read top to bottom, which needs an explicit autorange."""
    sent = capture_send(lambda v: v.confusion_matrix(y_true=[0, 1], y_pred=[0, 1]))
    layout = sent["payload"]["layout"]
    assert layout["yaxis"]["autorange"] == "reversed"
    assert layout["xaxis"]["side"] == "bottom"


def test_confusion_matrix_annotates_every_cell(capture_send):
    """One annotation per cell, carrying the raw count."""
    sent = capture_send(
        lambda v: v.confusion_matrix(y_true=[0, 1, 1], y_pred=[0, 1, 0])
    )
    annotations = sent["payload"]["layout"]["annotations"]
    assert len(annotations) == 4
    assert [a["text"].split("<br>")[0] for a in annotations] == ["1", "0", "1", "1"]


def test_confusion_matrix_from_a_precomputed_matrix(capture_send):
    """The cm mode numbers its own labels when none are given."""
    sent = capture_send(lambda v: v.confusion_matrix(cm=[[5, 1], [2, 4]]))
    assert sent["payload"]["data"][0]["z"] == [[5, 1], [2, 4]]
    assert sent["payload"]["data"][0]["x"] == ["0", "1"]


def test_confusion_matrix_normalizes_by_row(capture_send):
    """normalize='true' turns each actual row into a distribution."""
    sent = capture_send(
        lambda v: v.confusion_matrix(cm=[[3, 1], [0, 4]], normalize="true")
    )
    assert sent["payload"]["data"][0]["z"] == [[0.75, 0.25], [0.0, 1.0]]


def test_confusion_matrix_normalized_cells_show_a_percentage(capture_send):
    """Normalizing switches showPercent on, keeping the raw count alongside."""
    sent = capture_send(
        lambda v: v.confusion_matrix(cm=[[3, 1], [0, 4]], normalize="all")
    )
    assert sent["payload"]["layout"]["annotations"][0]["text"] == "3<br>37.5%"


def test_confusion_matrix_remove_deletes_through_the_update_endpoint(capture_send):
    """update='remove' short-circuits before any matrix is built."""
    sent = capture_send(lambda v: v.confusion_matrix(win="cm1", update="remove"))
    assert sent["endpoint"] == "update"
    assert sent["payload"]["delete"] is True
    assert sent["payload"]["win"] == "cm1"
    assert sent["payload"]["data"] == []


def test_confusion_matrix_replace_marks_the_update_direction(capture_send):
    """update='replace' redraws in place rather than opening a new pane."""
    sent = capture_send(
        lambda v: v.confusion_matrix(cm=[[1, 0], [0, 1]], win="cm1", update="replace")
    )
    assert sent["endpoint"] == "update"
    assert sent["payload"]["updateDir"] == "replace"


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({}, "exactly one input mode"),
        ({"y_true": [0], "y_pred": [0], "cm": [[1]]}, "exactly one input mode"),
        ({"y_true": [0, 1]}, "both y_true and y_pred are required"),
        ({"cm": [[1, 2, 3], [4, 5, 6]]}, "cm must be a square 2D array"),
        ({"cm": [1, 2]}, "cm must be a square 2D array"),
        ({"cm": [[1, 0], [0, 1]], "labels": ["a"]}, "number of labels must match"),
        ({"cm": [[1, 0], [0, 1]], "labels": ["a", "a"]}, "labels must be unique"),
        ({"cm": [[1]], "normalize": "rows"}, "normalize must be one of"),
    ],
)
def test_confusion_matrix_input_errors(offline_client, kwargs, message):
    """Every ValueError guard on the public method."""
    with pytest.raises(ValueError, match=message):
        offline_client.confusion_matrix(**kwargs)


@pytest.mark.parametrize("strategy", ["uniform", "quantile"])
def test_calibration_curve_matches_sklearn(strategy):
    """Bins, fractions and mean probabilities are the same as sklearn's."""
    calibration = pytest.importorskip("sklearn.calibration")

    for seed in range(10):
        rng = np.random.RandomState(seed)
        y_prob = rng.rand(rng.randint(20, 500))
        y_true = (rng.rand(y_prob.size) < y_prob**1.5).astype(int)
        for n_bins in (1, 3, 10):
            expected_true, expected_pred = calibration.calibration_curve(
                y_true, y_prob, n_bins=n_bins, strategy=strategy
            )
            prob_true, prob_pred, counts, _ = _compute_calibration_curve(
                y_true, y_prob, n_bins=n_bins, strategy=strategy
            )
            np.testing.assert_allclose(prob_true, expected_true)
            np.testing.assert_allclose(prob_pred, expected_pred)
            assert counts.tolist() == _counts_by_hand(y_prob, n_bins, strategy)


def _counts_by_hand(y_prob, n_bins, strategy):
    """Samples per non-empty bin, in bin order, one sample at a time."""
    if strategy == "uniform":
        edges = np.linspace(0.0, 1.0, n_bins + 1)
    else:
        edges = np.percentile(y_prob, np.linspace(0, 1, n_bins + 1) * 100)
    per_bin = [0] * n_bins
    for p in y_prob:
        per_bin[sum(1 for edge in edges[1:-1] if edge < p)] += 1
    return [c for c in per_bin if c]


def test_calibration_curve_ece_by_hand():
    """Bins [0.1, 0.3] and [0.6, 0.8, 0.9]: ECE = (2*0.3 + 3*|2/3-0.7667|) / 5."""
    prob_true, prob_pred, counts, ece = _compute_calibration_curve(
        [0, 1, 1, 1, 0], [0.1, 0.3, 0.6, 0.8, 0.9], n_bins=2
    )
    np.testing.assert_allclose(prob_true, [0.5, 2 / 3])
    np.testing.assert_allclose(prob_pred, [0.2, 2.3 / 3])
    assert counts.tolist() == [2, 3]
    assert ece == pytest.approx((2 * 0.3 + 3 * abs(2 / 3 - 2.3 / 3)) / 5)


def test_calibration_curve_skips_empty_bins_and_uses_pos_label():
    """Empty bins are dropped and pos_label picks the positive class."""
    prob_true, prob_pred, counts, _ = _compute_calibration_curve(
        ["b", "a", "a"], [0.05, 0.95, 0.92], n_bins=10, pos_label="a"
    )
    assert counts.tolist() == [1, 2]
    np.testing.assert_allclose(prob_true, [0.0, 1.0])


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"y_true": [0, 1], "y_prob": [0.1]}, "y_true and y_prob should match"),
        ({"y_true": [], "y_prob": []}, "should be non-empty"),
        ({"y_true": [0, 1], "y_prob": [0.1, 1.2]}, "probabilities in"),
        ({"y_true": [0, 1], "y_prob": [0.1, float("nan")]}, "finite values"),
        ({"y_true": [0, 1], "y_prob": np.array([0.1 + 0.5j, 0.2])}, "real values"),
        ({"y_true": [0, 1, 2], "y_prob": [0.1, 0.2, 0.3]}, "binary labels only"),
        ({"y_true": [2, 3], "y_prob": [0.1, 0.2]}, "pos_label=1 is not one of"),
        (
            {"y_true": [2, 3], "y_prob": [0.1, 0.2], "pos_label": None},
            "pos_label is not specified",
        ),
        (
            {"y_true": [2, 3], "y_prob": [0.1, 0.2], "pos_label": 1},
            "pos_label=1 is not one of",
        ),
        ({"y_true": [1, float("nan")], "y_prob": [0.1, 0.2]}, "no missing values"),
        (
            {"y_true": np.array([1.0, np.inf]), "y_prob": [0.1, 0.2]},
            "y_true should only contain finite",
        ),
        ({"y_true": [[0, 1], [1, 0]], "y_prob": [[0.2, 0.8], [0.7, 0.3]]}, "1 dim"),
        ({"y_true": [0, 1], "y_prob": [0.1, 0.2], "n_bins": 0}, "positive integer"),
        ({"y_true": [0, 1], "y_prob": [0.1, 0.2], "n_bins": 2.5}, "positive integer"),
        ({"y_true": [0, 1], "y_prob": [0.1, 0.2], "strategy": "x"}, "strategy"),
    ],
)
def test_calibration_curve_input_errors(offline_client, kwargs, message):
    """Bad input is refused before anything is sent."""
    with pytest.raises(ValueError, match=message):
        offline_client.calibration_curve(**kwargs)


def test_calibration_curve_sends_curve_and_diagonal(capture_send):
    """The model trace carries per-bin counts, the diagonal is dashed."""
    sent = capture_send(
        lambda v: v.calibration_curve(
            y_true=[0, 1, 1, 1, 0], y_prob=[0.1, 0.3, 0.6, 0.8, 0.9], n_bins=2
        )
    )
    model, diagonal = sent["payload"]["data"]
    assert model["mode"] == "lines+markers"
    assert model["text"] == ["n=2", "n=3"]
    np.testing.assert_allclose(model["x"], [0.2, 2.3 / 3])
    np.testing.assert_allclose(model["y"], [0.5, 2 / 3])
    assert diagonal["x"] == [0.0, 1.0] and diagonal["y"] == [0.0, 1.0]
    assert diagonal["line"]["dash"] == "dash"
    opts = sent["payload"]["opts"]
    assert opts["legend"] == ["Model", "Perfectly calibrated"]
    # (2 * |0.5 - 0.2| + 3 * |2/3 - 2.3/3|) / 5 = 0.18
    assert opts["title"] == "Calibration Curve (ECE=0.1800)"
    assert opts["xlabel"] == "Mean predicted probability"
    layout = sent["payload"]["layout"]
    assert layout["title"]["text"] == "Calibration Curve (ECE=0.1800)"


def test_calibration_curve_keeps_a_custom_title_and_legend(capture_send):
    """User opts win over the defaults."""
    sent = capture_send(
        lambda v: v.calibration_curve(
            y_true=[0, 1],
            y_prob=[0.2, 0.7],
            opts={"title": "Calib", "legend": ["Net", "Ideal"]},
        )
    )
    assert sent["payload"]["opts"]["title"] == "Calib"
    assert sent["payload"]["layout"]["title"]["text"] == "Calib"
    assert [d["name"] for d in sent["payload"]["data"]] == ["Net", "Ideal"]


@pytest.mark.parametrize(
    "y_true, y_prob",
    [
        ([[0, 1]], [[0.3, 0.7]]),
        ([[1, 0]], [0.2, 0.8]),
        ([0, 1], [[0.2, 0.8]]),
        (np.zeros((3, 1, 1)), np.full((3, 1, 1), 0.5)),
    ],
    ids=["row-and-row", "row-labels", "row-probs", "3d"],
)
def test_calibration_curve_refuses_a_row_or_matrix(y_true, y_prob):
    """A (1, k) row may be one sample's class scores, so it is not flattened."""
    with pytest.raises(ValueError, match="1 dim"):
        _compute_calibration_curve(y_true, y_prob, n_bins=2)


@pytest.mark.parametrize(
    "y_true, pos_label",
    [
        (np.array(["2024-01-01", "NaT"], dtype="datetime64[D]"), None),
        (np.array(["2024-01-01", "2024-01-02"], dtype="datetime64[D]"), None),
        (np.array([1, "NaT"], dtype="timedelta64[s]"), None),
        (np.array([1 + 0j, complex(np.inf, 0)]), 1 + 0j),
        (np.array([1 + 0j, 0j]), 1),
        ([1 + 0j, 0j], 1),
        (np.array([b"\x00", b"\x01"], dtype="V1"), None),
        ([Decimal(1), Decimal(0)], 1),
        ([object(), object()], 1),
        ([datetime.date(2024, 1, 1), datetime.date(2024, 1, 2)], 1),
    ],
    ids=[
        "datetime-nat",
        "datetime",
        "timedelta-nat",
        "complex-inf",
        "complex",
        "complex-list",
        "void",
        "decimal",
        "objects",
        "dates",
    ],
)
def test_calibration_curve_refuses_labels_that_are_not_numbers_or_strings(
    y_true, pos_label
):
    with pytest.raises(ValueError, match="only numbers or only strings"):
        _compute_calibration_curve(y_true, [0.2, 0.7], pos_label=pos_label)


@pytest.mark.parametrize(
    "y_true, pos_label",
    [
        ([0, 0], "0"),
        ([0, 0], b"0"),
        (["a", "a"], 0),
        (["a", "a"], b"a"),
        ([b"a", b"a"], "a"),
        ([True, True], "True"),
        ([0.5, 0.5], "0.5"),
    ],
)
def test_calibration_curve_checks_pos_label_against_one_class(y_true, pos_label):
    """With one class, pos_label must still be a value of its kind."""
    with pytest.raises(ValueError, match="can't be a label"):
        _compute_calibration_curve(y_true, [0.2, 0.7], pos_label=pos_label)


@pytest.mark.parametrize("n_bins", [10**6 + 1, 10**12, np.int64(2**62)])
def test_calibration_curve_refuses_a_huge_n_bins(n_bins):
    """Refused up front, before any array of n_bins is made."""
    with pytest.raises(ValueError, match="up to 1000000"):
        _compute_calibration_curve([0, 1], [0.2, 0.7], n_bins=n_bins)


def test_calibration_curve_takes_the_largest_n_bins():
    prob_true, _, counts, _ = _compute_calibration_curve(
        [0, 1], [0.2, 0.7], n_bins=10**6
    )
    assert counts.tolist() == [1, 1] and prob_true.tolist() == [0.0, 1.0]


def test_calibration_curve_leaves_the_callers_opts_alone(capture_send):
    opts = {"title": 5, "legend": ("A", "B")}
    capture_send(lambda v: v.calibration_curve([0, 1], [0.2, 0.7], opts=opts))
    assert opts == {"title": 5, "legend": ("A", "B")}


def test_calibration_curve_accepts_a_single_column(capture_send):
    """An (n, 1) column is one vector, unlike a one-hot (n, 2) matrix."""
    sent = capture_send(
        lambda v: v.calibration_curve(
            y_true=[[0], [1], [1]], y_prob=[[0.2], [0.7], [0.9]], n_bins=2
        )
    )
    assert sent["payload"]["data"][0]["text"] == ["n=1", "n=2"]


def test_calibration_curve_allows_a_single_class():
    """A batch with no positives is still valid input, but not a silent one."""
    with pytest.warns(UserWarning, match="no samples of pos_label=1"):
        prob_true, _, _, _ = _compute_calibration_curve([0, 0], [0.2, 0.7])
    assert prob_true.tolist() == [0.0, 0.0]


@pytest.mark.parametrize(
    "y_true, expected",
    [
        ([1, 2, 2, 1], [0.0, 1.0]),
        ([0, 1, 1, 0], [1.0, 0.0]),
        ([-1, 1, 1, -1], [1.0, 0.0]),
        ([1.0, 2.0, 2.0, 1.0], [0.0, 1.0]),
    ],
)
def test_calibration_curve_treats_1_as_positive_by_default(y_true, expected):
    """pos_label defaults to 1, as in roc_curve and pr_curve."""
    y_prob = [0.9, 0.1, 0.2, 0.8]
    default = _compute_calibration_curve(y_true, y_prob, n_bins=2)
    explicit = _compute_calibration_curve(y_true, y_prob, n_bins=2, pos_label=1)
    assert default[0].tolist() == expected
    assert default[0].tolist() == explicit[0].tolist()
    assert default[3] == explicit[3]


def test_calibration_curve_defaults_match_roc_curve():
    import inspect

    from visdom import Visdom

    params = inspect.signature(Visdom.calibration_curve).parameters
    assert params["pos_label"].default == 1
    assert params["n_bins"].default == 10
    assert params["strategy"].default == "uniform"
    roc = inspect.signature(Visdom.roc_curve).parameters
    assert params["pos_label"].default == roc["pos_label"].default


def test_calibration_curve_refuses_string_labels_without_pos_label(offline_client):
    with pytest.raises(ValueError, match="pos_label=1 can't be a label"):
        offline_client.calibration_curve(["ham", "spam"], [0.2, 0.7])


def test_calibration_curve_points_the_warning_at_the_caller(capture_send):
    with pytest.warns(UserWarning, match="no samples") as record:
        capture_send(lambda v: v.calibration_curve([0, 0], [0.2, 0.7], pos_label=1))
    assert record[0].filename == __file__


@pytest.mark.parametrize(
    "y_true, pos_label, expected",
    [
        ([-1, -1], None, [0.0, 0.0]),
        ([False, False], None, [0.0, 0.0]),
        ([1, 1], None, [1.0, 1.0]),
        (["spam", "spam"], "spam", [1.0, 1.0]),
        ([0, 0], 1, [0.0, 0.0]),
        ([1, 1], 0, [0.0, 0.0]),
        ([False, False], True, [0.0, 0.0]),
        (["ham", "ham"], "spam", [0.0, 0.0]),
        ([0, 0], np.int64(1), [0.0, 0.0]),
        ([0, 0], 10**30, [0.0, 0.0]),
        ([b"ham", b"ham"], b"ham", [1.0, 1.0]),
    ],
    ids=[
        "minus-ones",
        "falses",
        "ones",
        "strings-present",
        "zeros-pos-1",
        "ones-pos-0",
        "falses-pos-true",
        "strings-absent",
        "numpy-int",
        "huge-int",
        "bytes-present",
    ],
)
def test_calibration_curve_single_class_with_a_known_positive(
    y_true, pos_label, expected
):
    """One class can't show what the other is, so an absent pos_label of the
    same kind is valid: every sample is negative, and a warning says so."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        prob_true, _, _, _ = _compute_calibration_curve(
            y_true, [0.2, 0.7], n_bins=2, pos_label=pos_label
        )
    assert prob_true.tolist() == expected
    assert bool(caught) == (expected == [0.0, 0.0])


@pytest.mark.parametrize(
    "y_true, pos_label, message",
    [
        (["spam", "spam"], None, "pos_label is not specified"),
        (["1", "1"], None, "pos_label is not specified"),
        ([2, 2], None, "pos_label is not specified"),
        (["ham", "spam"], 1, "pos_label=1 can't be a label"),
        ([0, 2], 1, "pos_label=1 is not one of"),
        ([0, 2], 10**30, "is not one of"),
        (["spam", "spam"], 1, "pos_label=1 can't be a label"),
        ([0, 0], "1", "pos_label='1' can't be a label"),
        ([True, True], "True", "can't be a label"),
        ([0, 0], float("nan"), "pos_label=nan can't be a label"),
        ([0.0, 0.0], float("inf"), "pos_label=inf can't be a label"),
        ([0, 0], [1], "can't be a label"),
        (["spam", "spam"], b"spam", "can't be a label"),
        ([b"spam", b"spam"], "spam", "can't be a label"),
    ],
    ids=[
        "strings-no-pos",
        "digit-strings-no-pos",
        "twos-no-pos",
        "number-for-two-strings",
        "absent-from-two",
        "huge-int-absent-from-two",
        "number-for-one-string",
        "string-for-numbers",
        "string-for-bools",
        "nan",
        "inf",
        "list",
        "bytes-for-str",
        "str-for-bytes",
    ],
)
def test_calibration_curve_refuses_an_unclear_pos_label(y_true, pos_label, message):
    """No pos_label for non-{0, 1} labels, one of another kind than the labels
    (with one class or two), or one matching neither of two classes."""
    with pytest.raises(ValueError, match=message):
        _compute_calibration_curve(y_true, [0.2, 0.7], pos_label=pos_label)


def test_calibration_curve_matches_sklearn_pos_label_rules():
    calibration = pytest.importorskip("sklearn.calibration")
    y_prob = np.array([0.1, 0.4, 0.6, 0.9])
    for y_true, pos_label in [
        ([0, 1, 1, 0], None),
        ([-1, 1, 1, -1], None),
        ([False, True, True, False], None),
        (["ham", "spam", "spam", "ham"], "spam"),
        ([0, 0, 0, 0], None),
        ([2, 2, 2, 2], 2),
        ([2, 2, 2, 2], 1),
        (["ham", "ham", "ham", "ham"], "spam"),
    ]:
        expected, _ = calibration.calibration_curve(
            y_true, y_prob, n_bins=2, pos_label=pos_label
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # the no-positives cases warn
            prob_true, _, _, _ = _compute_calibration_curve(
                y_true, y_prob, n_bins=2, pos_label=pos_label
            )
        np.testing.assert_allclose(prob_true, expected)


def test_calibration_curve_reads_object_arrays_by_their_values():
    """Object columns (pandas strings, categoricals) act like typed arrays."""
    prob_true, _, _, _ = _compute_calibration_curve(
        np.array([0, 1, 1, 0], dtype=object), [0.1, 0.6, 0.9, 0.4], n_bins=2
    )
    assert prob_true.tolist() == [0.0, 1.0]
    with pytest.raises(ValueError, match="pos_label=1 can't be a label"):
        _compute_calibration_curve(
            np.array(["ham", "spam"], dtype=object), [0.2, 0.7], pos_label=1
        )


@pytest.mark.parametrize(
    "y_true, y_prob, message",
    [
        (np.array([0, 1, None], dtype=object), [0.1, 0.4, 0.6], "no missing"),
        (np.array(["a", None], dtype=object), [0.1, 0.4], "no missing"),
        (np.array([0.0, np.nan], dtype=object), [0.1, 0.4], "no missing"),
        ([0, 1], ["0.1", "0.4"], "numeric probabilities"),
        ([0, 1], np.array([0.1, None], dtype=object), "numeric probabilities"),
    ],
)
def test_calibration_curve_refuses_missing_or_non_numeric_values(
    y_true, y_prob, message
):
    with pytest.raises(ValueError, match=message):
        _compute_calibration_curve(y_true, y_prob, pos_label="a")


@pytest.mark.parametrize(
    "y_true, pos_label",
    [
        (np.array(["yes", np.nan], dtype=object), "yes"),
        (["yes", np.nan], "yes"),
        (["yes", None], "yes"),
        ([0, np.nan], None),
        ([0, "1"], "1"),
        (np.array([0, "1"], dtype=object), "1"),
    ],
)
def test_calibration_curve_refuses_missing_or_mixed_labels(
    offline_client, y_true, pos_label
):
    """numpy would read ["yes", nan] as ["yes", "nan"], a silent negative."""
    with pytest.raises(ValueError, match="only numbers or only strings"):
        offline_client.calibration_curve(y_true, [0.2, 0.7], pos_label=pos_label)


def test_calibration_curve_refuses_a_ragged_label_list():
    with pytest.raises(ValueError, match="1 dim"):
        _compute_calibration_curve([[0], [1, 0]], [0.2, 0.7])


def test_calibration_curve_takes_pandas_columns():
    pd = pytest.importorskip("pandas")
    y_prob = pd.Series([0.1, 0.6, 0.9, 0.4])
    for y_true in (
        pd.Series(["no", "yes", "yes", "no"]),
        pd.Series(["no", "yes", "yes", "no"], dtype="string"),
        pd.Categorical(["no", "yes", "yes", "no"]),
    ):
        prob_true, _, _, _ = _compute_calibration_curve(
            y_true, y_prob, n_bins=2, pos_label="yes"
        )
        assert prob_true.tolist() == [0.0, 1.0]
    for y_true in (
        pd.Series(["no", None], dtype="string"),
        pd.Series(["yes", np.nan]),
    ):
        with pytest.raises(ValueError, match="no missing"):
            _compute_calibration_curve(y_true, [0.1, 0.4], pos_label="yes")


_WIDE = 2**63
_EXACT = 2**53  # floats skip ints above this one


@pytest.mark.parametrize("positive", [0, 1], ids=["first", "second"])
@pytest.mark.parametrize(
    "labels",
    [
        [_WIDE - 1, _WIDE],
        (_WIDE - 1, _WIDE),
        np.array([_WIDE - 1, _WIDE], dtype=object),
        [np.int64(_WIDE - 1), np.uint64(_WIDE)],
        [-1, _WIDE],
        [_WIDE, _WIDE + 1],
        [_EXACT + 1, float(_EXACT)],
        ["a", "a\0"],
        [b"a", b"a\0"],
        [0, 2**70],
        [0, 10**400],
    ],
    ids=[
        "int64_and_uint64",
        "tuple",
        "object_array",
        "numpy_scalars",
        "negative_and_uint64",
        "uint64",
        "int_and_float",
        "strings",
        "bytes",
        "wide",
        "wider_than_float",
    ],
)
def test_calibration_curve_keeps_labels_numpy_would_merge(labels, positive):
    """[2**63 - 1, 2**63] becomes one float64 value, so both were positive."""
    prob_true, _, _, _ = _compute_calibration_curve(
        labels, [0.1, 0.9], n_bins=2, pos_label=labels[positive]
    )
    assert prob_true.tolist() == ([1.0, 0.0] if positive == 0 else [0.0, 1.0])


@pytest.mark.parametrize("pos_label", [float(_EXACT), np.float64(_EXACT), _EXACT])
def test_calibration_curve_compares_pos_label_without_casting(pos_label):
    labels = np.array([_EXACT, _EXACT + 1])
    prob_true, _, _, _ = _compute_calibration_curve(
        labels, [0.1, 0.9], n_bins=2, pos_label=pos_label
    )
    assert prob_true.tolist() == [1.0, 0.0]


@pytest.mark.parametrize(
    "labels, pos_label, message",
    [
        ([_WIDE - 1, _WIDE], float(_WIDE) * 2, "is not one of the labels"),
        ([_WIDE - 1, _WIDE], "x", "can't be a label"),
        (["a", "a\0"], b"a", "can't be a label"),
        ([_WIDE - 1, _WIDE], None, "pos_label is not specified"),
        ([_WIDE - 1, _WIDE, _WIDE + 1], _WIDE, "binary labels only"),
        ([_WIDE - 1, float("inf")], _WIDE - 1, "only contain finite"),
        (["a", b"a"], "a", "only numbers or only strings"),
    ],
    ids=["absent", "text", "bytes", "default", "three", "infinite", "str_and_bytes"],
)
def test_calibration_curve_still_checks_labels_kept_as_objects(
    labels, pos_label, message
):
    probs = np.linspace(0.1, 0.9, len(labels))
    with pytest.raises(ValueError, match=message):
        _compute_calibration_curve(labels, probs, pos_label=pos_label)


def test_calibration_curve_takes_string_labels_with_pos_label(capture_send):
    sent = capture_send(
        lambda v: v.calibration_curve(
            y_true=["ham", "spam", "spam"],
            y_prob=[0.2, 0.7, 0.9],
            n_bins=2,
            pos_label="spam",
        )
    )
    assert sent["payload"]["data"][0]["y"] == [0.0, 1.0]


@pytest.mark.parametrize(
    "dtype,value", [(np.float16, 40000), (np.int64, 2**62), (np.uint64, 2**63)]
)
@pytest.mark.parametrize("normalize", [None, "true", "pred", "all"])
def test_confusion_matrix_accumulates_counts_without_overflow(
    capture_send, dtype, value, normalize
):
    matrix = np.full((2, 2), value, dtype=dtype)
    original = matrix.copy()
    with np.errstate(over="raise", invalid="raise"):
        sent = capture_send(
            lambda v: v.confusion_matrix(
                cm=matrix, normalize=normalize, opts={"showPercent": True}
            )
        )
    payload = sent["payload"]
    expected = (
        matrix
        if normalize is None
        else np.full((2, 2), 0.25 if normalize == "all" else 0.5)
    )
    np.testing.assert_allclose(payload["data"][0]["z"], expected)
    percent = "50.0%" if normalize in ("true", "pred") else "25.0%"
    assert all(
        a["text"].endswith("<br>" + percent) for a in payload["layout"]["annotations"]
    )
    if np.issubdtype(dtype, np.integer):
        assert all(
            a["text"].startswith(str(value) + "<br>")
            for a in payload["layout"]["annotations"]
        )
    np.testing.assert_array_equal(matrix, original)


@pytest.mark.parametrize("dtype", [np.float16, np.float32, np.float64, np.longdouble])
@pytest.mark.parametrize("method", ["roc_curve", "pr_curve"])
def test_curves_accept_extreme_finite_scores(capture_send, method, dtype):
    limit = np.finfo(dtype).max
    scores = np.array([-limit, -limit, limit, limit], dtype=dtype)
    original = scores.copy()
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        payload = capture_send(
            lambda client: getattr(client, method)(
                y_true=np.array([0, 0, 1, 1]), y_score=scores
            )
        )["payload"]
    curve = payload["data"][0]
    if method == "roc_curve":
        assert curve["x"] == [0.0, 0.0, 1.0]
        assert curve["y"] == [0.0, 1.0, 1.0]
    else:
        assert curve["x"] == [0.0, 1.0, 1.0]
        assert curve["y"] == [1.0, 1.0, 0.5]
    assert "AUC=1.0000" in payload["opts"]["title"]
    np.testing.assert_array_equal(scores, original)
