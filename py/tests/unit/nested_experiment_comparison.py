#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import json

import pytest

from visdom.experiments import Experiment, build_comparison

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "left,right",
    [
        ([True], [1]),
        ((1, True), (1, 1)),
        ({True}, {1}),
        ({(1, True)}, {(1, 1)}),
        ({"nested": ({False},)}, {"nested": ({0},)}),
        ({"enabled": False}, {"enabled": 0}),
        ({"layers": [{"enabled": True}]}, {"layers": [{"enabled": 1}]}),
        ([{"options": [False]}], [{"options": [0.0]}]),
    ],
)
def test_nested_boolean_settings_are_differing(left, right):
    runs = [Experiment("a"), Experiment("b"), Experiment("c")]
    for run, value in zip(runs, [left, right, left]):
        run.set_param("config", value)
    params = build_comparison(runs)["params"]
    assert params["differing"] == ["config"]
    assert params["shared"] == {}
    assert [group["env_ids"] for group in params["groups"]["config"]] == [
        ["a", "c"],
        ["b"],
    ]


@pytest.mark.parametrize(
    "left,right",
    [
        ({"layers": [1, 2.0], "enabled": True}, {"enabled": True, "layers": [1.0, 2]}),
        ([], []),
        ((1, 2.0), (1.0, 2)),
        ({1, 2.0}, {2, 1.0}),
        ({(1, True), (2, False)}, {(2.0, False), (1.0, True)}),
        ({"value": [float("nan")]}, {"value": [float("nan")]}),
    ],
)
def test_nested_equivalent_settings_are_shared(left, right):
    runs = [Experiment("a"), Experiment("b")]
    for run, value in zip(runs, [left, right]):
        run.set_param("config", value)
    params = build_comparison(runs)["params"]
    assert params["differing"] == []
    assert "config" in params["shared"]
    assert len(params["groups"]["config"]) == 1


@pytest.mark.parametrize(
    "left,right", [([1], [1, 2]), ({"a": 1}, {"b": 1}), ([1, 2], [2, 1]), ([], {})]
)
def test_nested_structure_differences_are_preserved(left, right):
    runs = [Experiment("a"), Experiment("b")]
    for run, value in zip(runs, [left, right]):
        run.set_param("config", value)
    assert build_comparison(runs)["params"]["differing"] == ["config"]


@pytest.mark.parametrize("right_leaf,differing", [(True, False), (1, True)])
def test_deep_json_settings_do_not_exhaust_comparison_stack(right_leaf, differing):
    left, right = True, right_leaf
    for depth in range(600):
        if depth % 2:
            left, right = {"value": left}, {"value": right}
        else:
            left, right = [left], [right]
    runs = [Experiment("a"), Experiment("b")]
    for run, value in zip(runs, [left, right]):
        run.set_param("config", json.loads(json.dumps(value)))
    params = build_comparison(runs)["params"]
    assert params["differing"] == (["config"] if differing else [])
    assert len(params["groups"]["config"]) == (2 if differing else 1)


@pytest.mark.parametrize("right_leaf,differing", [(True, False), (1, True)])
def test_deep_frozensets_do_not_exhaust_comparison_stack(right_leaf, differing):
    left, right = True, right_leaf
    for _ in range(1200):
        left, right = frozenset({left}), frozenset({right})

    runs = [Experiment("a"), Experiment("b")]
    for run, value in zip(runs, [left, right]):
        run.set_param("config", value)

    params = build_comparison(runs)["params"]
    assert params["differing"] == (["config"] if differing else [])
    assert len(params["groups"]["config"]) == (2 if differing else 1)


def test_comparison_does_not_traverse_shared_aliases():
    class SharedList(list):
        def __iter__(self):
            pytest.fail("comparison traversed an identical container")

        def __repr__(self):
            # Keep failure reporting from expanding every repeated reference.
            return "SharedList(...)"

    shared = [True]
    for _ in range(30):
        shared = SharedList([shared, shared])

    runs = [Experiment("a"), Experiment("b"), Experiment("c")]
    for run, leaf in zip(runs, [True, True, 1]):
        run.set_param("config", [shared, leaf])

    params = build_comparison(runs)["params"]
    assert params["differing"] == ["config"]
    assert [group["env_ids"] for group in params["groups"]["config"]] == [
        ["a", "b"],
        ["c"],
    ]
