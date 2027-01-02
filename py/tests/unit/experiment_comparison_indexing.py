# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

import math

import pytest

from visdom.experiments import compare

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "values",
    [
        [True, 1, 1.0, False, -0.0, 0, None, "1"],
        [float("nan"), float("inf"), float("nan"), float("-inf")],
        [2**53, 2**53 + 1, float(2**53), 10**400, 10**400],
        [[True], [1], [1.0], {"x": [1]}, {"x": [True]}, {"x": [1.0]}],
        [None, [None], None, [None], ["x"], "x"],
    ],
)
def test_groups_keep_structural_equality_and_first_representative(values):
    present = {str(i): value for i, value in enumerate(values)}
    expected = compare._group_structural_values(present)
    actual = compare._group_values(present)
    assert [group["env_ids"] for group in actual] == [
        group["env_ids"] for group in expected
    ]
    assert all(got["value"] is want["value"] for got, want in zip(actual, expected))


def test_scalar_groups_keep_first_nan_and_signed_zero():
    first_nan = float("nan")
    groups = compare._group_values(
        {"a": first_nan, "b": -0.0, "c": 0, "d": float("nan")}
    )
    assert groups[0]["value"] is first_nan
    assert groups[0]["env_ids"] == ["a", "d"]
    assert math.copysign(1, groups[1]["value"]) == -1
    assert groups[1]["env_ids"] == ["b", "c"]


def test_sparse_section_preserves_order_and_missing_value_semantics():
    result = compare._compare_section(
        {
            "run-z": {"z": None, "b": True, "a": 1},
            "run-a": {"b": 1, "a": 1.0},
            "run-b": {"a": 1, "z": None},
        }
    )
    assert result["fields"] == list(result["values"]) == list(result["groups"])
    assert result["fields"] == ["a", "b", "z"]
    assert result["shared"] == {"a": 1}
    assert result["differing"] == ["b", "z"]
    assert list(result["values"]["z"]) == ["run-z", "run-b"]
    assert result["groups"]["z"] == [{"value": None, "env_ids": ["run-z", "run-b"]}]
    assert [group["env_ids"] for group in result["groups"]["b"]] == [
        ["run-z"],
        ["run-a"],
    ]


def test_sparse_scalar_section_avoids_cross_product_and_group_scans(monkeypatch):
    probes = 0
    comparisons = 0

    class Fields(dict):
        def __contains__(self, field):
            nonlocal probes
            probes += 1
            return super().__contains__(field)

    class Scalar(int):
        def __eq__(self, other):
            nonlocal comparisons
            comparisons += 1
            return super().__eq__(other)

        __hash__ = int.__hash__

    # Admit an instrumented scalar only in this test. Its distinct hashes
    # let the lookup group these values without a pairwise equality scan.
    monkeypatch.setattr(compare, "_SCALAR_TYPES", (*compare._SCALAR_TYPES, Scalar))
    runs = {
        f"run-{i}": Fields({"distinct": Scalar(i), f"optional-{i}": i})
        for i in range(128)
    }
    result = compare._compare_section(runs)
    assert not result["shared"]
    assert sum(map(len, result["values"].values())) == 256
    assert len(result["groups"]["distinct"]) == 128
    assert (probes, comparisons) == (0, 0)
