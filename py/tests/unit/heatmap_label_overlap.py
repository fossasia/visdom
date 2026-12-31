# Copyright 2017-present, The Visdom Authors
# All rights reserved.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy at http://www.apache.org/licenses/LICENSE-2.0

"""Directional heatmap label validation, including batch work bounds."""

import pytest

from visdom.server.handlers.web_handlers import UpdateHandler, _heatmap_labels_overlap

pytestmark = pytest.mark.unit


def apply_labels(existing, incoming, direction="appendRow"):
    rows = direction.endswith("Row")
    axis = "y" if rows else "x"
    plot = {
        "type": "heatmap",
        "z": [[0] for _ in existing] if rows else [[0] * len(existing)],
        "x": None,
        "y": None,
    }
    plot[axis] = list(existing)
    pane = {"type": "plot", "content": {"data": [plot], "layout": {}}}
    trace = {
        "type": "heatmap",
        "z": [[1] for _ in incoming] if rows else [[1] * len(incoming)],
        "x": None,
        "y": None,
    }
    trace[axis] = list(incoming)
    args = {"data": [trace], "append": True, "updateDir": direction}
    UpdateHandler.update(pane, args, 100, 100, 100, 100)
    return plot[axis]


def test_batch_label_validation_avoids_pairwise_scans():
    class CountedLabel(str):
        comparisons = 0
        __hash__ = str.__hash__

        def __eq__(self, other):
            type(self).comparisons += 1
            return str.__eq__(self, other)

    existing = [CountedLabel(f"old-{i}") for i in range(1000)]
    incoming = [CountedLabel(f"new-{i}") for i in range(100)]
    labels = apply_labels(existing, incoming)
    comparisons = CountedLabel.comparisons
    assert labels == existing + incoming
    assert comparisons <= 2 * (len(existing) + len(incoming))


@pytest.mark.parametrize(
    "direction", ["appendRow", "prependRow", "appendColumn", "prependColumn"]
)
@pytest.mark.parametrize("duplicate", [None, "first", "last"])
def test_directional_batches_preserve_labels_and_reject_overlap(direction, duplicate):
    existing = ["old-0", "old-1", "old-2"]
    incoming = ["new-0", "new-1", "new-2"]
    if duplicate is not None:
        incoming[0 if duplicate == "first" else -1] = "old-1"
    before = list(existing), list(incoming)
    labels = apply_labels(existing, incoming, direction)
    expected = (
        existing
        if duplicate
        else (
            incoming + existing
            if direction.startswith("prepend")
            else existing + incoming
        )
    )
    assert labels == expected
    assert (existing, incoming) == before


@pytest.mark.parametrize(
    "existing,incoming",
    [
        ([], []),
        (["a"], []),
        ([], ["a", "b"]),
        (["a", "b"], ["c"]),
        (["a", "b"], ["b"]),
        (["a", "b"], ["c", "b"]),
        ([1, 2], [3.0, 2.0]),
        ([True], [2, 1]),
        ([None], ["a", None]),
        (["a"], ["b", "b"]),
        ([[1]], [[2], [1]]),
        ([[1]], ["a", "b"]),
        (["a"], [[1], [2]]),
        ([{"k": 1}], [{"k": 2}, {"k": 1}]),
        (["a", [1]], ["b", [2]]),
    ],
)
def test_overlap_matches_legacy_equality(existing, incoming):
    import copy

    before = copy.deepcopy((existing, incoming))
    expected = any(label in existing for label in incoming)
    assert _heatmap_labels_overlap(existing, incoming) == expected
    assert (existing, incoming) == before
