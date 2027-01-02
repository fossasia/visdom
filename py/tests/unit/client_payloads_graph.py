#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for the client's hierarchy, flow, network and distribution panes.

``sunburst``, ``sankey``, ``graph``, ``violin`` and ``parallel_coordinates``
each assemble a trace by hand rather than going through ``scatter``, so the
payload *is* the contract with the frontend — a renamed key is invisible to
Python and breaks only in the browser.

Two of them are unusual:

* ``graph`` needs ``networkx``, and rejects any edge list whose nodes are not
  numbered 0..n-1, because the frontend indexes nodes positionally.
* ``parallel_coordinates`` runs its trace and layout through ``_scrub_dict``,
  so keys whose value is ``None`` are **removed** rather than sent as null.

Everything here runs through ``capture_send`` against an ``offline_client``
client: no server, no I/O.
"""

from fractions import Fraction
import json
import os
import re
import subprocess
import sys
import types
import warnings
from unittest.mock import patch

import numpy as np
import pytest
import visdom

pytestmark = pytest.mark.unit

requires_assertions = pytest.mark.skipif(
    not __debug__, reason="assert-based validation is stripped under python -O"
)


def trace(sent, index=0):
    """The n-th trace of a captured payload."""
    return sent["payload"]["data"][index]


# -------------------------------------------------------------- sunburst ----


def test_sunburst_sends_labels_and_parents(capture_send):
    sent = capture_send(
        lambda v: v.sunburst(labels=np.array(["a", "b"]), parents=np.array(["", "a"]))
    )
    assert sent["endpoint"] == "events"
    assert trace(sent)["type"] == "sunburst"
    assert trace(sent)["labels"] == ["a", "b"]
    assert trace(sent)["parents"] == ["", "a"]


@pytest.mark.parametrize("make_ids", [list, tuple, np.array])
def test_sunburst_distinguishes_repeated_labels_with_ids(capture_send, make_ids):
    labels = ["Root", "Train", "Validation", "Loss", "Loss"]
    ids = ["root", "train", "val", "train/loss", "val/loss"]
    parents = ["", "root", "root", "train", "val"]
    sent = capture_send(
        lambda v: v.sunburst(labels, parents, [0, 0, 0, 3, 5], ids=make_ids(ids))
    )
    data = trace(sent)
    assert data["labels"] == labels
    assert data["ids"] == ids
    assert data["parents"] == parents
    assert data["values"] == [0, 0, 0, 3, 5]


def test_sunburst_ids_preserve_single_node_and_none_root(capture_send):
    sent = capture_send(lambda v: v.sunburst(["Root"], [None], ids=["root"]))
    assert trace(sent)["ids"] == ["root"]
    assert trace(sent)["parents"] == [""]
    assert "values" not in trace(sent)


def test_sunburst_legacy_positional_arguments_stay_unchanged(capture_send):
    sent = capture_send(
        lambda v: v.sunburst(["A"], [""], [1], "window", "env", {"title": "A"})
    )
    assert "ids" not in trace(sent)
    assert sent["payload"]["win"] == "window"
    assert sent["payload"]["eid"] == "env"
    assert sent["payload"]["opts"]["title"] == "A"


@pytest.mark.parametrize(
    "ids, parents, message",
    [
        (["root"], ["", "root"], "length of ids"),
        (["root", "root"], ["", "root"], "ids must be unique"),
        (["root", ""], ["", "root"], "non-empty strings"),
        (["root", None], ["", "root"], "non-empty strings"),
        (["root", 1], ["", "root"], "non-empty strings"),
        (["root", "child"], ["", "Root"], "parents must reference ids"),
        (np.array([["a", "b"], ["c", "d"]]), ["", "a"], "one-dimensional"),
        (np.ma.array(["root", "child"], mask=[False, True]), ["", "root"], "masked"),
    ],
)
def test_sunburst_rejects_invalid_ids(offline_client, ids, parents, message):
    with pytest.raises(ValueError, match=message):
        offline_client.sunburst(["Root", "Child"], parents, ids=ids)


def test_sunburst_omits_values_when_none_are_given(capture_send):
    """Plotly then sizes each sector by its number of leaves."""
    sent = capture_send(
        lambda v: v.sunburst(labels=np.array(["a"]), parents=np.array([""]))
    )
    assert "values" not in trace(sent)


def test_sunburst_sends_values_when_given(capture_send):
    sent = capture_send(
        lambda v: v.sunburst(
            labels=np.array(["a", "b"]),
            parents=np.array(["", "a"]),
            values=np.array([1, 2]),
        )
    )
    assert trace(sent)["values"] == [1, 2]


def test_sunburst_rejects_infinite_sector_value(offline_client):
    with pytest.raises(AssertionError, match="values must be finite"):
        offline_client.sunburst(
            labels=["root", "child"], parents=["", "root"], values=[1, np.inf]
        )


@pytest.mark.parametrize("dtype", [np.complex128, object])
def test_sunburst_rejects_complex_sector_values(offline_client, dtype):
    values = np.array([np.complex128(2 + 8j), np.complex128(1 + 9j)], dtype=dtype)

    with pytest.raises(AssertionError, match="values must be real numbers"):
        offline_client.sunburst(["root", "child"], ["", "root"], values)


def test_sunburst_preserves_real_weight_conversion_for_mixed_tuple(capture_send):
    values = (True, np.float16(0.3333), "2")

    sent = capture_send(
        lambda v: v.sunburst(["root", "a", "b"], ["", "root", "root"], values)
    )

    assert trace(sent)["values"] == [1.0, 0.333251953125, 2.0]


def test_sunburst_sends_validated_weight_snapshot(capture_send):
    weights = np.array([1.0, 2.0])
    real_any = np.any
    # Sunburst may check for a root first (assertions can be disabled), then
    # checks for NaN and positive infinity. Mutate after the final weight check.
    expected_checks = ["NaN", "infinity"]
    root_checked = False

    def mutate_after_finite_check(values, *args, **kwargs):
        nonlocal root_checked
        if values.tolist() == [True, False]:
            assert not root_checked and expected_checks == ["NaN", "infinity"]
            root_checked = True
            return real_any(values, *args, **kwargs)
        assert expected_checks, "unexpected call to np.any"
        check = expected_checks.pop(0)
        assert values.tolist() == [False, False], check
        result = real_any(values, *args, **kwargs)
        if check == "infinity":
            weights[1] = np.inf
        return result

    with patch.object(np, "any", side_effect=mutate_after_finite_check):
        sent = capture_send(
            lambda v: v.sunburst(["root", "child"], ["", "root"], weights)
        )
    assert not expected_checks, "a validation check was skipped"
    assert weights[1] == np.inf
    assert trace(sent)["values"] == [1.0, 2.0]


def test_sunburst_size_one_values_renders(capture_send):
    """Regression test for #1787: a single-value `values` array used to
    collapse to a 0-d array via an unconditional np.squeeze() and fail the
    ndim assert, even though labels/parents were already correctly guarded."""
    sent = capture_send(
        lambda v: v.sunburst(
            labels=np.array(["a"]), parents=np.array([""]), values=np.array([7])
        )
    )
    assert trace(sent)["values"] == [7]


def test_sunburst_reads_its_styling_from_opts(capture_send):
    """The four style opts are spelled differently in the trace than in opts."""
    sent = capture_send(
        lambda v: v.sunburst(
            labels=np.array(["a"]),
            parents=np.array([""]),
            opts=dict(size=9, font_color="red", opacity=0.4, marker_width=2),
        )
    )
    assert trace(sent)["outsidetextfont"] == {"size": 9, "color": "red"}
    assert trace(sent)["leaf"] == {"opacity": 0.4}
    assert trace(sent)["marker"] == {"line": {"width": 2}}


def test_sunburst_styling_keys_are_present_but_empty_by_default(capture_send):
    """They are sent as null rather than dropped, unlike parcoords."""
    sent = capture_send(
        lambda v: v.sunburst(labels=np.array(["a"]), parents=np.array([""]))
    )
    assert trace(sent)["outsidetextfont"] == {"size": None, "color": None}
    assert trace(sent)["leaf"] == {"opacity": None}


@requires_assertions
@pytest.mark.parametrize(
    "kwargs, message",
    [
        (
            dict(labels=np.array(["a", "b"]), parents=np.array([""])),
            "length of parents and labels should be equal",
        ),
        (
            dict(
                labels=np.array(["a"]),
                parents=np.array([""]),
                values=np.ones((2, 2)),
            ),
            "values should be one-dimensional",
        ),
        (
            dict(
                labels=np.array(["a"]),
                parents=np.array([""]),
                values=np.array([1, 2]),
            ),
            "length of values should be equal",
        ),
    ],
)
def test_sunburst_rejects_malformed_input(offline_client, kwargs, message):
    with pytest.raises(AssertionError, match=message):
        offline_client.sunburst(**kwargs)


# ---------------------------------------------------------------- sankey ----


def test_sankey_sends_links_as_parallel_index_arrays(capture_send):
    sent = capture_send(lambda v: v.sankey(source=[0, 1], target=[1, 2], value=[1, 2]))
    assert trace(sent)["type"] == "sankey"
    assert trace(sent)["link"] == {"source": [0, 1], "target": [1, 2], "value": [1, 2]}


@pytest.mark.parametrize("masked_field", ["source", "target", "value"])
def test_sankey_excludes_a_link_when_any_input_field_is_masked(
    capture_send, masked_field
):
    inputs = {
        "source": np.array([0, -99]),
        "target": np.array([1, -98]),
        "value": np.array([1.0, -999.0]),
    }
    inputs[masked_field] = np.ma.array(inputs[masked_field], mask=[False, True])
    original_data = {
        name: np.ma.getdata(values).copy() for name, values in inputs.items()
    }
    original_masks = {
        name: np.ma.getmaskarray(values).copy() for name, values in inputs.items()
    }

    sent = capture_send(lambda v: v.sankey(**inputs))

    assert trace(sent)["link"] == {"source": [0], "target": [1], "value": [1.0]}
    for name, values in inputs.items():
        np.testing.assert_array_equal(np.ma.getdata(values), original_data[name])
        np.testing.assert_array_equal(np.ma.getmaskarray(values), original_masks[name])


def test_sankey_combines_masks_and_preserves_valid_link_order(capture_send):
    sent = capture_send(
        lambda v: v.sankey(
            source=np.ma.array(
                [2, 90, 92, 93, 3], mask=[False, True, False, False, False]
            ),
            target=np.ma.array(
                [3, 91, 93, 94, 4], mask=[False, False, True, False, False]
            ),
            value=np.ma.array(
                [2.5, 900.0, 901.0, 902.0, 4.5],
                mask=[False, False, False, True, False],
            ),
        )
    )

    assert trace(sent)["link"] == {
        "source": [2, 3],
        "target": [3, 4],
        "value": [2.5, 4.5],
    }


def test_sankey_all_masked_links_produce_empty_arrays(capture_send):
    sent = capture_send(
        lambda v: v.sankey(
            source=np.ma.array([0, 1], mask=[True, True]),
            target=np.ma.array([1, 2], mask=[True, True]),
            value=np.ma.array([1.0, 2.0], mask=[True, True]),
        )
    )

    assert trace(sent)["link"] == {"source": [], "target": [], "value": []}


def test_sankey_filters_per_link_colors_with_masked_links(capture_send):
    linkcolor = ["red", "blue"]
    opts = {"linkcolor": linkcolor}
    sent = capture_send(
        lambda v: v.sankey(
            source=np.ma.array([0, 1], mask=[True, False]),
            target=[1, 2],
            value=[1.0, 2.0],
            opts=opts,
        )
    )

    assert trace(sent)["link"] == {
        "source": [1],
        "target": [2],
        "value": [2.0],
        "color": ["blue"],
    }
    assert opts["linkcolor"] is linkcolor
    assert linkcolor == ["red", "blue"]


def test_sankey_preserves_scalar_link_color_when_masking_links(capture_send):
    sent = capture_send(
        lambda v: v.sankey(
            source=np.ma.array([0, 1], mask=[True, False]),
            target=[1, 2],
            value=[1.0, 2.0],
            opts={"linkcolor": "blue"},
        )
    )

    assert trace(sent)["link"]["color"] == "blue"


@pytest.mark.parametrize("linkcolor", [np.array(["red", "blue"]), ("red", "blue")])
def test_sankey_filters_array_and_tuple_link_colors_with_masked_links(
    capture_send, linkcolor
):
    sent = capture_send(
        lambda v: v.sankey(
            source=np.ma.array([0, 1], mask=[True, False]),
            target=[1, 2],
            value=[1.0, 2.0],
            opts={"linkcolor": linkcolor},
        )
    )

    assert trace(sent)["link"]["color"] == ["blue"]


def test_sankey_all_masked_non_numeric_inputs_produce_empty_links(capture_send):
    sent = capture_send(
        lambda v: v.sankey(
            source=np.ma.array(["hidden-source"], mask=[True]),
            target=np.ma.array(["hidden-target"], mask=[True]),
            value=np.ma.array(["hidden-value"], mask=[True]),
            opts={"linkcolor": ["red"]},
        )
    )

    assert trace(sent)["link"] == {
        "source": [],
        "target": [],
        "value": [],
        "color": [],
    }


def test_sankey_validates_options_when_all_links_are_masked(offline_client):
    with pytest.raises(AssertionError, match="opts.pad must be a non-negative number"):
        offline_client.sankey(
            source=np.ma.array(["hidden"], mask=[True]),
            target=np.ma.array(["hidden"], mask=[True]),
            value=np.ma.array(["hidden"], mask=[True]),
            opts={"pad": -1},
        )


@pytest.mark.parametrize("dtype", [np.float32, np.float64, object])
def test_sankey_rejects_infinite_link_value(offline_client, dtype):
    values = np.array([1, np.inf], dtype=dtype)
    with pytest.raises(AssertionError, match="link values must be finite"):
        offline_client.sankey(source=[0, 1], target=[1, 2], value=values)


@pytest.mark.parametrize("dtype", [np.complex128, object])
def test_sankey_rejects_complex_link_values(offline_client, dtype):
    values = np.array([1, np.complex128(2 + 3j)], dtype=dtype)

    with pytest.raises(AssertionError, match="sankey link values must be real numbers"):
        offline_client.sankey(source=[0, 1], target=[1, 2], value=values)


def test_sankey_accepts_empty_complex_weight_array(capture_send):
    sent = capture_send(
        lambda v: v.sankey(
            source=[], target=[], value=np.array([], dtype=np.complex128)
        )
    )
    assert trace(sent)["link"]["value"] == []


def test_sankey_sends_validated_weight_snapshot(capture_send):
    weights = np.array([1.0, 2.0])
    real_any = np.any

    def mutate_after_finite_check(values, *args, **kwargs):
        result = real_any(values, *args, **kwargs)
        weights[1] = np.inf
        return result

    with patch.object(np, "any", side_effect=mutate_after_finite_check):
        sent = capture_send(lambda v: v.sankey([0, 1], [1, 2], weights))
    assert weights[1] == np.inf
    assert trace(sent)["link"]["value"] == [1.0, 2.0]


def test_sankey_accepts_finite_object_weights(capture_send):
    values = np.array([0, 1.5], dtype=object)
    sent = capture_send(lambda v: v.sankey(source=[0, 1], target=[1, 2], value=values))
    assert trace(sent)["link"]["value"] == [0, 1.5]


def test_infinite_chart_weights_rejected_with_python_optimization():
    script = """
from unittest.mock import patch
from visdom import Visdom

with patch.object(Visdom, '_handle_post', return_value=True):
    with patch.object(Visdom, '_start_session_reaper'):
        client = Visdom(use_incoming_socket=False)
    calls = [
        lambda: client.sunburst(['root', 'child'], ['', 'root'], [1, float('inf')]),
        lambda: client.sankey([0, 1], [1, 2], [1, float('inf')]),
    ]
    for call in calls:
        try:
            call()
        except AssertionError as error:
            if 'must be finite' not in str(error):
                raise
        else:
            raise RuntimeError('infinite chart weight reached the transport')
"""
    env = dict(os.environ)
    package_root = os.path.dirname(os.path.dirname(os.path.abspath(visdom.__file__)))
    env["PYTHONPATH"] = os.pathsep.join(
        [package_root] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
    )
    result = subprocess.run(
        [sys.executable, "-O", "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    assert result.returncode == 0, result.stderr


def test_sankey_defaults_the_node_geometry(capture_send):
    sent = capture_send(lambda v: v.sankey(source=[0], target=[1], value=[1]))
    assert trace(sent)["node"] == {"pad": 15, "thickness": 20}
    assert trace(sent)["orientation"] == "h"


def test_sankey_takes_labels_from_the_argument(capture_send):
    sent = capture_send(
        lambda v: v.sankey(source=[0], target=[1], value=[1], labels=["a", "b"])
    )
    assert trace(sent)["node"]["label"] == ["a", "b"]


def test_sankey_takes_labels_from_opts(capture_send):
    """opts.labels is the documented alternative to the positional argument."""
    sent = capture_send(
        lambda v: v.sankey(
            source=[0], target=[1], value=[1], opts=dict(labels=["a", "b"])
        )
    )
    assert trace(sent)["node"]["label"] == ["a", "b"]


def test_sankey_applies_geometry_orientation_and_colors(capture_send):
    sent = capture_send(
        lambda v: v.sankey(
            source=[0],
            target=[1],
            value=[1],
            opts=dict(
                pad=1, thickness=2, orientation="v", nodecolor="red", linkcolor="blue"
            ),
        )
    )
    assert trace(sent)["orientation"] == "v"
    assert trace(sent)["node"]["pad"] == 1
    assert trace(sent)["node"]["thickness"] == 2
    assert trace(sent)["node"]["color"] == "red"
    assert trace(sent)["link"]["color"] == "blue"


def test_sankey_sends_ndarray_opts_as_lists(capture_send):
    """The opts travel with the payload, so an ndarray left there can't be encoded."""
    opts = dict(
        labels=np.array(["a", "b"]),
        nodecolor=np.array(["red", "green"]),
        linkcolor=np.array(["blue"]),
    )
    sent = capture_send(
        lambda v: v.sankey(source=[0], target=[1], value=[1], opts=opts)
    )
    assert trace(sent)["node"]["label"] == ["a", "b"]
    assert trace(sent)["node"]["color"] == ["red", "green"]
    assert trace(sent)["link"]["color"] == ["blue"]
    json.dumps(sent["payload"])
    assert all(isinstance(value, np.ndarray) for value in opts.values())


@pytest.mark.parametrize("wrap", [np.array, list], ids=["ndarray", "list"])
def test_sankey_decodes_byte_strings(capture_send, wrap):
    """JSON has no bytes type, so byte-string labels and colors are sent as text."""
    labels = wrap([b"a", b"b"])
    colors = dict(nodecolor=wrap([b"red", b"green"]), linkcolor=wrap([b"blue"]))
    for kwargs in (
        dict(labels=labels, opts=colors),
        dict(opts=dict(colors, labels=labels)),
    ):
        sent = capture_send(
            lambda v: v.sankey(source=[0], target=[1], value=[1], **kwargs)
        )
        assert trace(sent)["node"]["label"] == ["a", "b"]
        assert trace(sent)["node"]["color"] == ["red", "green"]
        assert trace(sent)["link"]["color"] == ["blue"]
        json.dumps(sent["payload"])


def test_sankey_casts_float_indices_to_integers(capture_send):
    """Plotly indexes nodes with ints; 1.0 from a float array would be invalid."""
    sent = capture_send(
        lambda v: v.sankey(
            source=np.array([0.0]), target=np.array([1.0]), value=np.array([2.5])
        )
    )
    assert trace(sent)["link"]["source"] == [0]
    assert all(isinstance(i, int) for i in trace(sent)["link"]["target"])
    assert trace(sent)["link"]["value"] == [2.5]


def test_sankey_skips_the_label_check_with_no_links(capture_send):
    """An empty diagram references no nodes, so one label is not too few."""
    sent = capture_send(
        lambda v: v.sankey(source=[], target=[], value=[], labels=["a"])
    )
    assert trace(sent)["link"]["source"] == []


@requires_assertions
@pytest.mark.parametrize(
    "kwargs, message",
    [
        (
            dict(source=np.ones((2, 2)), target=[0], value=[1]),
            "sankey source must be 1-D",
        ),
        (dict(source=[0, 1], target=[1], value=[1]), "must have the same length"),
        (
            dict(source=[-1], target=[0], value=[1]),
            "source indices must be non-negative",
        ),
        (
            dict(source=[0], target=[-1], value=[1]),
            "target indices must be non-negative",
        ),
        (dict(source=[0.5], target=[1], value=[1]), "source indices must be integers"),
        (dict(source=[0], target=[1.5], value=[1]), "target indices must be integers"),
        (dict(source=[0], target=[1], value=[-1]), "link values must be non-negative"),
        (
            dict(source=[0], target=[1], value=[1], labels=["only-one"]),
            "labels must cover every referenced node",
        ),
        (
            dict(source=[0], target=[1], value=[1], opts=dict(pad=-1)),
            "opts.pad must be a non-negative number",
        ),
        (
            dict(source=[0], target=[1], value=[1], opts=dict(pad=float("inf"))),
            "opts.pad must be a non-negative number",
        ),
        (
            dict(source=[0], target=[1], value=[1], opts=dict(pad=float("nan"))),
            "opts.pad must be a non-negative number",
        ),
        (
            dict(source=[0], target=[1], value=[1], opts=dict(pad=True)),
            "opts.pad must be a non-negative number",
        ),
        (
            dict(source=[0], target=[1], value=[1], opts=dict(pad=1 + 2j)),
            "opts.pad must be a non-negative number",
        ),
        (
            dict(source=[0], target=[1], value=[1], opts=dict(pad=-(10**400))),
            "opts.pad must be a non-negative number",
        ),
        (
            dict(
                source=[0],
                target=[1],
                value=[1],
                opts=dict(pad=-Fraction(10**400, 3)),
            ),
            "opts.pad must be a non-negative number",
        ),
        (
            dict(source=[0], target=[1], value=[1], opts=dict(thickness=0)),
            "opts.thickness must be a positive number",
        ),
        (
            dict(source=[0], target=[1], value=[1], opts=dict(thickness=float("inf"))),
            "opts.thickness must be a positive number",
        ),
        (
            dict(source=[0], target=[1], value=[1], opts=dict(thickness=float("nan"))),
            "opts.thickness must be a positive number",
        ),
        (
            dict(source=[0], target=[1], value=[1], opts=dict(thickness=True)),
            "opts.thickness must be a positive number",
        ),
        (
            dict(source=[0], target=[1], value=[1], opts=dict(thickness=1 + 2j)),
            "opts.thickness must be a positive number",
        ),
        (
            dict(source=[0], target=[1], value=[1], opts=dict(thickness=-(10**400))),
            "opts.thickness must be a positive number",
        ),
        (
            dict(
                source=[0],
                target=[1],
                value=[1],
                opts=dict(thickness=-Fraction(10**400, 3)),
            ),
            "opts.thickness must be a positive number",
        ),
        (
            dict(source=[0], target=[1], value=[1], opts=dict(orientation="x")),
            "opts.orientation must be",
        ),
    ],
)
def test_sankey_rejects_malformed_input(offline_client, kwargs, message):
    with pytest.raises(AssertionError, match=re.escape(message)):
        offline_client.sankey(**kwargs)


def test_sankey_accepts_large_finite_pad_and_thickness(capture_send):
    from visdom.utils.shared_utils import NanSafeEncoder

    big_int = 10**400
    sent_int = capture_send(
        lambda v: v.sankey(
            source=[0], target=[1], value=[1], opts=dict(pad=big_int, thickness=big_int)
        )
    )
    assert trace(sent_int)["node"]["pad"] == big_int
    assert trace(sent_int)["node"]["thickness"] == big_int
    payload = json.loads(json.dumps(sent_int["payload"], cls=NanSafeEncoder))
    assert payload["data"][0]["node"]["pad"] == big_int
    assert payload["data"][0]["node"]["thickness"] == big_int


def test_sankey_rejects_invalid_pad_and_thickness_with_optimize():
    code = (
        "import visdom\n"
        "v = object.__new__(visdom.Visdom)\n"
        "v._send = lambda msg: msg\n"
        "for bad in (float('inf'), float('nan'), True, 1+2j, -(10**400)):\n"
        "    for key, expected in (\n"
        "        ('pad', 'opts.pad must be a non-negative number'),\n"
        "        ('thickness', 'opts.thickness must be a positive number'),\n"
        "    ):\n"
        "        try:\n"
        "            v.sankey(source=[0], target=[1], value=[1], opts={key: bad})\n"
        "        except AssertionError as exc:\n"
        "            if str(exc) != expected:\n"
        "                raise SystemExit(f'wrong msg for {key}={bad!r}: {exc!r}')\n"
        "        else:\n"
        "            raise SystemExit(f'did not reject {key}={bad!r}')\n"
    )
    env = dict(os.environ)
    package_root = os.path.dirname(os.path.dirname(os.path.abspath(visdom.__file__)))
    env["PYTHONPATH"] = os.pathsep.join(
        [package_root] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
    )
    proc = subprocess.run(
        [sys.executable, "-O", "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


# ----------------------------------------------------------------- graph ----


def test_graph_sends_a_network_pane(capture_send):
    sent = capture_send(lambda v: v.graph(edges=[(0, 1), (1, 2)]))
    assert sent["endpoint"] == "events"
    assert trace(sent)["type"] == "network"
    assert trace(sent)["content"]["nodes"] == [
        {"name": 0, "label": "0"},
        {"name": 1, "label": "1"},
        {"name": 2, "label": "2"},
    ]
    assert trace(sent)["content"]["edges"] == [
        {"source": 0, "target": 1, "label": "0-1"},
        {"source": 1, "target": 2, "label": "1-2"},
    ]


def test_graph_uses_custom_edge_and_node_labels(capture_send):
    sent = capture_send(
        lambda v: v.graph(
            edges=[(0, 1)], edgeLabels=["flows to"], nodeLabels=["start", "end"]
        )
    )
    assert trace(sent)["content"]["edges"][0]["label"] == "flows to"
    assert [n["label"] for n in trace(sent)["content"]["nodes"]] == ["start", "end"]


def test_graph_colors_nodes_separately_under_the_different_scheme(capture_send):
    """The club index is what the frontend colors on; "same" omits it."""
    sent = capture_send(
        lambda v: v.graph(edges=[(0, 1)], opts=dict(scheme="different"))
    )
    assert [n["club"] for n in trace(sent)["content"]["nodes"]] == [0, 1]


def test_graph_omits_the_club_index_under_the_default_scheme(capture_send):
    sent = capture_send(lambda v: v.graph(edges=[(0, 1)]))
    assert "club" not in trace(sent)["content"]["nodes"][0]


def test_graph_fills_in_its_display_defaults(capture_send):
    sent = capture_send(lambda v: v.graph(edges=[(0, 1)]))
    assert sent["payload"]["opts"] == {
        "directed": False,
        "showVertexLabels": False,
        "showEdgeLabels": False,
        "height": 500,
        "width": 500,
        "scheme": "same",
    }


def test_graph_keeps_the_display_options_it_is_given(capture_send):
    sent = capture_send(
        lambda v: v.graph(
            edges=[(0, 1)],
            opts=dict(directed=True, showVertexLabels=True, height=10, width=20),
        )
    )
    opts = sent["payload"]["opts"]
    assert (opts["directed"], opts["showVertexLabels"]) == (True, True)
    assert (opts["height"], opts["width"]) == (10, 20)


def test_graph_requires_nodes_numbered_from_zero(offline_client):
    """The frontend indexes nodes positionally, so a gap would mislabel them."""
    with pytest.raises(RuntimeError, match="numbered from 0 to n-1"):
        offline_client.graph(edges=[(1, 2)])


def test_graph_reports_a_missing_networkx_as_a_runtime_error(offline_client):
    """The import is deferred, so the failure has to be translated by hand."""
    with patch.dict(sys.modules, {"networkx": None}):
        with pytest.raises(RuntimeError, match="networkx must be installed"):
            offline_client.graph(edges=[(0, 1)])


@requires_assertions
@pytest.mark.parametrize(
    "kwargs, message",
    [
        (dict(edges=[(0, 1)], edgeLabels=["a", "b"]), "shape of edgeLabels"),
        (dict(edges=[(0, 1)], nodeLabels=["a"]), "length of nodeLabels"),
    ],
)
def test_graph_rejects_label_lists_of_the_wrong_length(offline_client, kwargs, message):
    with pytest.raises(AssertionError, match=message):
        offline_client.graph(**kwargs)


# ---------------------------------------------------------------- violin ----


def test_violin_sends_one_trace_per_column(capture_send):
    sent = capture_send(lambda v: v.violin(X=np.array([[1.0, 2.0], [3.0, 4.0]])))
    assert len(sent["payload"]["data"]) == 2
    assert [t["name"] for t in sent["payload"]["data"]] == ["column 0", "column 1"]
    assert trace(sent)["y"] == [1.0, 3.0]
    assert trace(sent, 1)["y"] == [2.0, 4.0]


@pytest.mark.filterwarnings("ignore:the matrix subclass:PendingDeprecationWarning")
@pytest.mark.parametrize("masked", [False, True])
def test_violin_matrix_columns_are_flat(capture_send, masked):
    values = np.matrix([[1.0, 2.0], [3.0, 4.0]])
    if masked:
        values = np.ma.array(values, mask=[[False, True], [True, False]])
    legend = np.array(["train", "val"])
    sent = capture_send(lambda v: v.violin(values, opts={"legend": legend}))

    traces = sent["payload"]["data"]
    assert [t["name"] for t in traces] == ["train", "val"]
    expected = [[1.0], [4.0]] if masked else [[1.0, 3.0], [2.0, 4.0]]
    assert [t["y"] for t in traces] == expected


def test_violin_treats_a_vector_as_a_single_violin(capture_send):
    sent = capture_send(lambda v: v.violin(X=np.array([1.0, 2.0, 3.0])))
    assert len(sent["payload"]["data"]) == 1
    assert trace(sent)["y"] == [1.0, 2.0, 3.0]


@pytest.mark.parametrize("orientation,axis", [("v", "y"), ("h", "x")])
@pytest.mark.parametrize("shape", [(3,), (3, 1), (1, 3, 1)])
def test_violin_excludes_masked_observations(capture_send, orientation, axis, shape):
    values = np.ma.array([1.0, 999.0, 3.0], mask=[False, True, False]).reshape(shape)
    original_data = values.data.copy()
    original_mask = values.mask.copy()

    sent = capture_send(lambda v: v.violin(values, opts={"orientation": orientation}))

    assert trace(sent)[axis] == [1.0, 3.0]
    np.testing.assert_array_equal(values.data, original_data)
    np.testing.assert_array_equal(values.mask, original_mask)


@pytest.mark.parametrize("orientation,axis", [("v", "y"), ("h", "x")])
def test_violin_preserves_columns_with_independent_masks(
    capture_send, orientation, axis
):
    values = np.ma.array(
        [[1.0, 10.0, 100.0], [2.0, 20.0, 200.0], [3.0, 30.0, 300.0]],
        mask=[[False, True, True], [True, False, True], [False, False, True]],
    )
    sent = capture_send(
        lambda v: v.violin(
            values, opts={"orientation": orientation, "legend": ["a", "b", "empty"]}
        )
    )

    assert [t[axis] for t in sent["payload"]["data"]] == [[1.0, 3.0], [20.0, 30.0], []]
    assert [t["name"] for t in sent["payload"]["data"]] == ["a", "b", "empty"]


def test_violin_squeezes_higher_dimensional_input(capture_send):
    sent = capture_send(lambda v: v.violin(X=np.ones((1, 2, 2))))
    assert len(sent["payload"]["data"]) == 2


@pytest.mark.parametrize(
    "values, expected",
    [
        (5.0, [5.0]),
        (np.array(5.0), [5.0]),
        (np.array([[[5.0]]]), [5.0]),
        (np.ma.array([[[5.0]]], mask=[[[True]]]), []),
    ],
)
def test_violin_handles_size_one_inputs(capture_send, values, expected):
    sent = capture_send(lambda v: v.violin(X=values))
    assert len(sent["payload"]["data"]) == 1
    assert trace(sent)["y"] == expected


def test_violin_defaults_to_a_boxed_vertical_violin(capture_send):
    sent = capture_send(lambda v: v.violin(X=np.array([1.0, 2.0])))
    assert trace(sent)["type"] == "violin"
    assert trace(sent)["box"] == {"visible": True}
    assert trace(sent)["meanline"] == {"visible": True}
    assert trace(sent)["points"] is False
    assert trace(sent)["side"] == "both"
    assert trace(sent)["jitter"] == 0.3
    assert "orientation" not in trace(sent)
    assert "bandwidth" not in trace(sent)


def test_violin_puts_the_data_on_x_when_horizontal(capture_send):
    """A horizontal violin swaps the axis the samples land on."""
    sent = capture_send(
        lambda v: v.violin(X=np.array([1.0, 2.0]), opts=dict(orientation="h"))
    )
    assert trace(sent)["x"] == [1.0, 2.0]
    assert "y" not in trace(sent)
    assert trace(sent)["orientation"] == "h"


def test_violin_names_the_traces_from_the_legend(capture_send):
    sent = capture_send(
        lambda v: v.violin(X=np.array([[1.0, 2.0]]), opts=dict(legend=["train", "val"]))
    )
    assert [t["name"] for t in sent["payload"]["data"]] == ["train", "val"]


def test_violin_applies_the_display_opts(capture_send):
    sent = capture_send(
        lambda v: v.violin(
            X=np.array([1.0, 2.0]),
            opts=dict(
                showbox=False,
                showmeanline=False,
                points="all",
                jitter=0.75,
                side="positive",
                bandwidth=0.5,
                opacity=0.3,
            ),
        )
    )
    assert trace(sent)["box"] == {"visible": False}
    assert trace(sent)["meanline"] == {"visible": False}
    assert trace(sent)["points"] == "all"
    assert trace(sent)["jitter"] == 0.75
    assert trace(sent)["side"] == "positive"
    assert trace(sent)["bandwidth"] == 0.5
    assert trace(sent)["opacity"] == 0.3


def test_violin_omits_jitter_when_it_is_none(capture_send):
    """None means "let Plotly decide", which is not the same as 0."""
    sent = capture_send(
        lambda v: v.violin(X=np.array([1.0, 2.0]), opts=dict(jitter=None))
    )
    assert "jitter" not in trace(sent)


@requires_assertions
@pytest.mark.parametrize(
    "kwargs, message",
    [
        (dict(X=np.ones((2, 2, 2))), "X should be one or two-dimensional"),
        (
            dict(X=np.array([[1.0, 2.0]]), opts=dict(legend=["only-one"])),
            "number of legend labels must match",
        ),
        (
            dict(X=np.array([1.0]), opts=dict(orientation="x")),
            "opts.orientation must be",
        ),
        (dict(X=np.array([1.0]), opts=dict(side="up")), "opts.side must be one of"),
        (
            dict(X=np.array([1.0]), opts=dict(points="some")),
            "opts.points must be one of",
        ),
        (dict(X=np.array([1.0]), opts=dict(jitter=2)), "opts.jitter must be a float"),
        (
            dict(X=np.array([1.0]), opts=dict(jitter=10**309)),
            "opts.jitter must be a float",
        ),
        (
            dict(X=np.array([1.0]), opts=dict(jitter=float("nan"))),
            "opts.jitter must be a float",
        ),
        (
            dict(X=np.array([1.0]), opts=dict(jitter=1 + 0j)),
            "opts.jitter must be a float",
        ),
        (
            dict(X=np.array([1.0]), opts=dict(bandwidth=0)),
            "opts.bandwidth must be a positive number",
        ),
        (
            dict(X=np.array([1.0]), opts=dict(bandwidth=-(10**309))),
            "opts.bandwidth must be a positive number",
        ),
        (
            dict(X=np.array([1.0]), opts=dict(bandwidth=float("inf"))),
            "opts.bandwidth must be a positive number",
        ),
        (
            dict(X=np.array([1.0]), opts=dict(bandwidth=float("nan"))),
            "opts.bandwidth must be a positive number",
        ),
        (
            dict(X=np.array([1.0]), opts=dict(bandwidth=1 + 0j)),
            "opts.bandwidth must be a positive number",
        ),
    ],
)
def test_violin_rejects_malformed_input(offline_client, kwargs, message):
    with pytest.raises(AssertionError, match=message):
        offline_client.violin(**kwargs)


def test_violin_accepts_large_finite_int_bandwidth(capture_send):
    big_bandwidth = 10**309
    sent = capture_send(
        lambda v: v.violin(np.array([1.0, 2.0]), opts=dict(bandwidth=big_bandwidth))
    )
    assert trace(sent)["bandwidth"] == big_bandwidth


def test_violin_accepts_pytorch_tensor_and_parameter(capture_send, monkeypatch):
    class _FakeTensor:
        def __init__(self, array):
            self._array = array

        def detach(self):
            return self

        def cpu(self):
            return self

        def numpy(self):
            return self._array

    class _FakeParameter(_FakeTensor):
        pass

    monkeypatch.setitem(
        sys.modules,
        "torch",
        types.SimpleNamespace(
            Tensor=_FakeTensor, nn=types.SimpleNamespace(Parameter=_FakeParameter)
        ),
    )

    tensor_data = _FakeTensor(np.array([[1.0, 2.0], [3.0, 4.0]]))
    sent_tensor = capture_send(lambda v: v.violin(tensor_data))
    assert [t["y"] for t in sent_tensor["payload"]["data"]] == [[1.0, 3.0], [2.0, 4.0]]

    param_data = _FakeParameter(np.array([5.0, 6.0, 7.0]))
    sent_param = capture_send(lambda v: v.violin(X=param_data))
    assert trace(sent_param)["y"] == [5.0, 6.0, 7.0]


# --------------------------------------------------- parallel_coordinates ----


def test_parallel_coordinates_sends_one_dimension_per_column(capture_send):
    sent = capture_send(
        lambda v: v.parallel_coordinates(X=np.array([[1.0, 2.0], [3.0, 4.0]]))
    )
    assert trace(sent)["type"] == "parcoords"
    dims = trace(sent)["dimensions"]
    assert [d["values"] for d in dims] == [[1.0, 3.0], [2.0, 4.0]]
    assert [d["label"] for d in dims] == ["Dim 1", "Dim 2"]


def test_parallel_coordinates_pads_each_axis_range_by_five_percent(capture_send):
    """Without the padding the extreme lines sit exactly on the axis ends."""
    sent = capture_send(
        lambda v: v.parallel_coordinates(X=np.array([[0.0, 0.0], [10.0, 1.0]]))
    )
    assert trace(sent)["dimensions"][0]["range"] == [-0.5, 10.5]


def test_parallel_coordinates_gives_a_constant_column_a_fixed_range(capture_send):
    """A zero-width range would collapse the axis, so it falls back to +-0.5."""
    sent = capture_send(
        lambda v: v.parallel_coordinates(X=np.array([[1.0, 1.0], [1.0, 2.0]]))
    )
    assert trace(sent)["dimensions"][0]["range"] == [0.5, 1.5]


def test_parallel_coordinates_uses_fallback_range_and_omits_color_bounds_when_all_non_finite(
    capture_send,
):
    """All-NaN or all-Inf columns fall back to [0.0, 1.0] without warnings; Y omits cmin/cmax."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        sent = capture_send(
            lambda v: v.parallel_coordinates(
                X=np.array([[np.nan, np.inf, 1.0], [np.nan, -np.inf, 3.0]]),
                Y=np.array([np.nan, np.nan]),
            )
        )
    assert not caught
    dims = trace(sent)["dimensions"]
    assert dims[0]["range"] == [0.0, 1.0]
    assert dims[1]["range"] == [0.0, 1.0]
    assert dims[2]["range"] == [0.9, 3.1]
    line = trace(sent)["line"]
    assert "cmin" not in line
    assert "cmax" not in line


def test_parallel_coordinates_uses_finite_bounds_when_mixed_with_infinities(
    capture_send,
):
    """Infinite entries must not blow out axis ranges or colorscale bounds."""
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.array([[0.0, 1.0], [10.0, np.inf], [-np.inf, np.nan]]),
            Y=np.array([0.2, np.inf, 0.8]),
        )
    )
    dims = trace(sent)["dimensions"]
    assert dims[0]["range"] == [-0.5, 10.5]
    assert dims[1]["range"] == [0.5, 1.5]
    line = trace(sent)["line"]
    assert line["cmin"] == 0.2
    assert line["cmax"] == 0.8


def test_parallel_coordinates_clamps_range_padding_on_extreme_floats(capture_send):
    """Padding extreme finite float64 bounds must not overflow the range to Inf."""
    sent = capture_send(
        lambda v: v.parallel_coordinates(X=np.array([[-1e308, 1.0], [1e308, 2.0]]))
    )
    assert trace(sent)["dimensions"][0]["range"] == [-1e308, 1e308]


def test_parallel_coordinates_skips_range_scan_when_explicit_range_given(capture_send):
    """Explicit opts.ranges on a column skips _finite_range and avoids All-NaN warnings."""
    with (
        warnings.catch_warnings(record=True) as caught,
        patch("visdom._finite_range", wraps=visdom._finite_range) as finite_range,
    ):
        warnings.simplefilter("always")
        sent = capture_send(
            lambda v: v.parallel_coordinates(
                X=np.array([[np.nan, 1.0], [np.nan, 2.0]]),
                opts=dict(ranges={0: [0.0, 1.0]}),
            )
        )
    assert not caught
    assert finite_range.call_count == 1
    assert np.array_equal(finite_range.call_args.args[0], np.array([1.0, 2.0]))
    assert trace(sent)["dimensions"][0]["range"] == [0.0, 1.0]


def test_parallel_coordinates_colors_the_lines_by_y(capture_send):
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.array([[1.0, 2.0], [3.0, 4.0]]), Y=np.array([0.5, 0.9])
        )
    )
    assert trace(sent)["line"] == {
        "color": [0.5, 0.9],
        "colorscale": "Electric",
        "showscale": True,
        "cmin": 0.5,
        "cmax": 0.9,
    }


def test_parallel_coordinates_drops_the_line_config_without_y(capture_send):
    """_scrub_dict removes the None rather than sending a null Plotly rejects."""
    sent = capture_send(
        lambda v: v.parallel_coordinates(X=np.array([[1.0, 2.0], [3.0, 4.0]]))
    )
    assert "line" not in trace(sent)


def test_parallel_coordinates_reverses_the_colorscale_on_request(capture_send):
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.array([[1.0, 2.0], [3.0, 4.0]]),
            Y=np.array([1.0, 2.0]),
            opts=dict(colormap="Jet", reversescale=True),
        )
    )
    assert trace(sent)["line"]["colorscale"] == "Jet"
    assert trace(sent)["line"]["reversescale"] is True


def test_parallel_coordinates_takes_labels_ranges_and_ticks_from_opts(capture_send):
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.array([[1.0, 2.0], [3.0, 4.0]]),
            opts=dict(
                dimensions=["lr", "acc"],
                ranges={0: [0, 10]},
                constraintranges={1: [2, 3]},
                tickvals={0: [1, 3]},
                ticktext={0: ["low", "high"]},
            ),
        )
    )
    first, second = trace(sent)["dimensions"]
    assert first["label"] == "lr"
    assert first["range"] == [0, 10]
    assert first["tickvals"] == [1, 3]
    assert first["ticktext"] == ["low", "high"]
    assert second["constraintrange"] == [2, 3]
    assert "constraintrange" not in first


def test_parallel_coordinates_keeps_the_top_experiments_by_y(capture_send):
    """max_experiments sorts by Y descending, so the worst rows are dropped."""
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.array([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]]),
            Y=np.array([0.1, 0.9, 0.5]),
            opts=dict(max_experiments=2),
        )
    )
    assert trace(sent)["dimensions"][0]["values"] == [3.0, 5.0]
    assert trace(sent)["line"]["color"] == [0.9, 0.5]


def test_parallel_coordinates_keeps_input_order_for_ties_at_the_cutoff(capture_send):
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.array([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]]),
            Y=np.array([0.5, 0.5, 0.5]),
            opts=dict(max_experiments=2),
        )
    )
    assert trace(sent)["dimensions"][0]["values"] == [1.0, 3.0]


def test_parallel_coordinates_drops_rows_with_masked_dimensions(capture_send):
    X = np.ma.array(
        [[1, 10], [999, 20], [3, 30], [4, 999]],
        mask=[[False, False], [True, False], [False, False], [False, True]],
    )
    sent = capture_send(lambda v: v.parallel_coordinates(X))
    # Check the values after the same serialization used to send them to Plotly.
    payload = json.loads(json.dumps(sent["payload"], cls=visdom.NanSafeEncoder))
    first, second = payload["data"][0]["dimensions"]
    assert first["values"] == [1.0, 3.0]
    assert first["range"] == pytest.approx([0.9, 3.1])
    assert second["values"] == [10.0, 30.0]
    assert second["range"] == pytest.approx([9.0, 31.0])


def test_parallel_coordinates_skips_masked_dimension_text(capture_send):
    X = np.ma.array(
        [["1", "10"], ["missing", "20"], ["3", "30"]],
        mask=[[False, False], [True, False], [False, False]],
    )
    original = X.copy()
    sent = capture_send(lambda v: v.parallel_coordinates(X))
    first, second = trace(sent)["dimensions"]
    assert first["values"] == [1.0, 3.0]
    assert first["range"] == pytest.approx([0.9, 3.1])
    assert second["values"] == [10.0, 30.0]
    np.testing.assert_array_equal(X.data, original.data)
    np.testing.assert_array_equal(X.mask, original.mask)


@pytest.mark.parametrize("with_scores", [False, True])
def test_parallel_coordinates_all_rows_masked_produces_empty_plot(
    capture_send, with_scores
):
    X = np.ma.array([[999, 10], [999, 20]], mask=[[True, False], [True, False]])
    Y = np.array([0.9, 0.8]) if with_scores else None
    opts = dict(max_experiments=1) if with_scores else None
    sent = capture_send(lambda v: v.parallel_coordinates(X, Y=Y, opts=opts))
    first, second = trace(sent)["dimensions"]
    assert first["values"] == second["values"] == []
    assert first["range"] == second["range"] == [0.0, 1.0]
    if with_scores:
        line = trace(sent)["line"]
        assert line["color"] == []
        assert "cmin" not in line
        assert "cmax" not in line
    else:
        assert "line" not in trace(sent)


def test_parallel_coordinates_masked_dimensions_keep_score_alignment(capture_send):
    X = np.ma.array(
        [[1, 10], [999, 20], [3, 30], [4, 40]],
        mask=[[False, False], [True, False], [False, False], [False, False]],
    )
    Y = np.ma.array([0.1, 0.9, 0.8, 999], mask=[False, False, False, True])
    sent = capture_send(
        lambda v: v.parallel_coordinates(X, Y=Y, opts=dict(max_experiments=2))
    )
    first, second = trace(sent)["dimensions"]
    assert first["values"] == [3.0, 1.0]
    assert first["range"] == pytest.approx([0.9, 3.1])
    assert second["values"] == [30.0, 10.0]
    assert trace(sent)["line"]["color"] == [0.8, 0.1]


def test_parallel_coordinates_unmasked_array_keeps_rows(capture_send):
    X = np.ma.array([[1, 10], [3, 30]], mask=False)
    sent = capture_send(lambda v: v.parallel_coordinates(X, Y=np.array([8, 9])))
    first, second = trace(sent)["dimensions"]
    assert first["values"] == [1.0, 3.0]
    assert second["values"] == [10.0, 30.0]
    assert trace(sent)["line"]["color"] == [8.0, 9.0]


@requires_assertions
def test_parallel_coordinates_checks_original_score_length_before_filtering(
    offline_client,
):
    X = np.ma.array([[999, 10], [2, 20]], mask=[[True, False], [False, False]])
    with pytest.raises(AssertionError, match="Length of Y"):
        offline_client.parallel_coordinates(X, Y=np.array([0.9]))


def test_parallel_coordinates_ranks_known_scores_ahead_of_nan(capture_send):
    """Missing (NaN) scores must not displace measured runs when capping."""
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.array([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0], [7.0, 8.0]]),
            Y=np.array([np.nan, 0.9, 0.8, 0.1]),
            opts=dict(max_experiments=2),
        )
    )
    assert trace(sent)["dimensions"][0]["values"] == [3.0, 5.0]
    assert trace(sent)["line"]["color"] == [0.9, 0.8]


def test_parallel_coordinates_ranks_known_scores_ahead_of_masked(capture_send):
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.array([[1, 10], [2, 20], [3, 30]]),
            Y=np.ma.array([0.82, 999, 0.91], mask=[False, True, False]),
            opts=dict(max_experiments=1),
        )
    )
    assert trace(sent)["dimensions"][0]["values"] == [3.0]
    assert trace(sent)["line"]["color"] == [0.91]


@pytest.mark.filterwarnings("ignore:the matrix subclass:PendingDeprecationWarning")
@pytest.mark.parametrize("as_matrix", [False, True])
def test_parallel_coordinates_skips_masked_text_before_conversion(
    capture_send, as_matrix
):
    scores = np.array(["8", "missing", "10"])
    if as_matrix:
        scores = np.matrix(scores)
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.array([[1, 10], [2, 20], [3, 30]]),
            Y=np.ma.array(scores, mask=[False, True, False]),
            opts=dict(max_experiments=2),
        )
    )
    assert trace(sent)["dimensions"][0]["values"] == [3.0, 1.0]
    assert trace(sent)["line"]["color"] == [10.0, 8.0]


def test_parallel_coordinates_excludes_masked_integer_scores_from_colors(capture_send):
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.array([[1, 10], [2, 20], [3, 30]]),
            Y=np.ma.array([8, 999, 9], mask=[False, True, False]),
        )
    )
    line = trace(sent)["line"]
    np.testing.assert_equal(line["color"], [8.0, np.nan, 9.0])
    assert (line["cmin"], line["cmax"]) == (8.0, 9.0)


@pytest.mark.filterwarnings("ignore:the matrix subclass:PendingDeprecationWarning")
def test_parallel_coordinates_accepts_row_matrix_scores(capture_send):
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.array([[1, 10], [2, 20]]), Y=np.matrix([[8, 9]])
        )
    )
    assert trace(sent)["line"]["color"] == [8.0, 9.0]


def test_parallel_coordinates_leaves_a_short_matrix_alone(capture_send):
    """A cap above the row count must not reorder the experiments."""
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.array([[1.0, 2.0], [3.0, 4.0]]),
            Y=np.array([0.1, 0.9]),
            opts=dict(max_experiments=5),
        )
    )
    assert trace(sent)["dimensions"][0]["values"] == [1.0, 3.0]


def test_parallel_coordinates_makes_room_for_a_title(capture_send):
    """The title needs the domain to shrink, or it overlaps the axis labels."""
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.array([[1.0, 2.0]]), opts=dict(title="sweep")
        )
    )
    assert trace(sent)["domain"] == {"y": [0, 0.85]}
    assert sent["payload"]["layout"]["title"] == {
        "text": "sweep",
        "x": 0.5,
        "xanchor": "center",
    }


def test_parallel_coordinates_has_no_domain_without_a_title(capture_send):
    sent = capture_send(lambda v: v.parallel_coordinates(X=np.array([[1.0, 2.0]])))
    assert "domain" not in trace(sent)
    assert "title" not in sent["payload"]["layout"]


def test_parallel_coordinates_forces_a_white_background(capture_send):
    """The default transparent background makes the axis text unreadable."""
    sent = capture_send(lambda v: v.parallel_coordinates(X=np.array([[1.0, 2.0]])))
    assert sent["payload"]["layout"]["paper_bgcolor"] == "white"
    assert sent["payload"]["layout"]["plot_bgcolor"] == "white"


def test_parallel_coordinates_widens_the_pane_with_the_dimension_count(capture_send):
    sent = capture_send(
        lambda v: v.parallel_coordinates(X=np.ones((1, 5)) * np.arange(5))
    )
    assert sent["payload"]["opts"]["width"] == 5 * 140
    assert sent["payload"]["opts"]["height"] == 450


def test_parallel_coordinates_reserves_extra_width_for_the_colorbar(capture_send):
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.ones((2, 5)) * np.arange(5), Y=np.array([1.0, 2.0])
        )
    )
    assert sent["payload"]["opts"]["width"] == 5 * 140 + 100


def test_parallel_coordinates_accepts_a_single_experiment_with_colors(capture_send):
    """Size-1 Y is preserved as a 1D vector and plots successfully."""
    sent = capture_send(
        lambda v: v.parallel_coordinates(X=np.array([[1.0, 2.0]]), Y=np.array([1.0]))
    )
    assert sent["payload"]["data"][0]["line"]["color"] == [1.0]


def test_parallel_coordinates_never_goes_below_a_readable_width(capture_send):
    sent = capture_send(lambda v: v.parallel_coordinates(X=np.array([[1.0, 2.0]])))
    assert sent["payload"]["opts"]["width"] == 600


def test_parallel_coordinates_keeps_an_explicit_size(capture_send):
    sent = capture_send(
        lambda v: v.parallel_coordinates(
            X=np.array([[1.0, 2.0]]), opts=dict(width=123, height=45)
        )
    )
    assert sent["payload"]["opts"]["width"] == 123
    assert sent["payload"]["opts"]["height"] == 45


def test_parallel_coordinates_leaves_caller_opts_alone(capture_send):
    opts = {"title": "experiments"}
    sent = capture_send(
        lambda v: v.parallel_coordinates(X=np.array([[1.0, 2.0]]), opts=opts)
    )
    assert sent["payload"]["opts"]["width"] == 600
    assert sent["payload"]["opts"]["height"] == 450
    assert opts == {"title": "experiments"}


def test_parallel_coordinates_reuses_opts_without_stale_dimensions_or_size(
    capture_send,
):
    opts = {"title": "experiments"}
    sent_small = capture_send(
        lambda v: v.parallel_coordinates(X=np.ones((2, 2)), opts=opts)
    )
    assert sent_small["payload"]["opts"]["width"] == 600

    sent_wide = capture_send(
        lambda v: v.parallel_coordinates(X=np.ones((2, 12)), opts=opts)
    )
    assert sent_wide["payload"]["opts"]["width"] == 12 * 140
    assert opts == {"title": "experiments"}


@requires_assertions
@pytest.mark.parametrize(
    "kwargs, message",
    [
        (dict(X=np.ones(3)), "X must be a 2D matrix"),
        (dict(X=np.ones((1, 1))), "at least 2 dimensions"),
        (dict(X=np.ones((2, 2)), Y=np.ones((2, 2))), "Y must be a 1D vector"),
        (dict(X=np.ones((2, 2)), Y=np.ones(3)), "must match number of rows in X"),
        (
            dict(X=np.ones((2, 2)), opts=dict(max_experiments=1)),
            "opts.max_experiments requires Y",
        ),
        (
            dict(X=np.ones((2, 2)), opts=dict(dimensions="ab")),
            "should be a list/tuple of length",
        ),
        (
            dict(X=np.ones((2, 2)), opts=dict(dimensions=["only-one"])),
            "must match number of columns in X",
        ),
        (
            dict(X=np.ones((2, 2)), opts=dict(ticktext={0: ["a"]})),
            r"opts.ticktext\[0\] requires matching opts.tickvals\[0\]",
        ),
        (
            dict(
                X=np.ones((2, 2)),
                opts=dict(tickvals={0: [1]}, ticktext={0: ["a", "b"]}),
            ),
            "must have the same length",
        ),
        (
            dict(
                X=np.ones((2, 2)),
                Y=np.array([0.1, 0.2]),
                opts=dict(max_experiments=0),
            ),
            "must be a positive integer",
        ),
        (
            dict(
                X=np.ones((2, 2)),
                Y=np.array([0.1, 0.2]),
                opts=dict(max_experiments=-1),
            ),
            "must be a positive integer",
        ),
        (
            dict(
                X=np.ones((2, 2)),
                Y=np.array([0.1, 0.2]),
                opts=dict(max_experiments=True),
            ),
            "must be a positive integer",
        ),
        (
            dict(
                X=np.ones((2, 2)),
                Y=np.array([0.1, 0.2]),
                opts=dict(max_experiments=1.5),
            ),
            "must be a positive integer",
        ),
    ],
)
def test_parallel_coordinates_rejects_malformed_input(offline_client, kwargs, message):
    with pytest.raises(AssertionError, match=message):
        offline_client.parallel_coordinates(**kwargs)
