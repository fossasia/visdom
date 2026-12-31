#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Plotly metadata is user data, not a collection of schema title attributes."""

from copy import deepcopy

import numpy as np
import pytest

from visdom import _normalize_title_strings

pytestmark = pytest.mark.unit


def test_plotlyplot_preserves_layout_meta(capture_send):
    go = pytest.importorskip("plotly.graph_objects")
    meta = {"title": "Experiment A", "label": "control"}
    figure = go.Figure(go.Scatter(x=[0, 1], y=[1, 2]))
    figure.update_layout(
        template=None,
        meta=meta,
        title_text="Experiment: %{meta.title}",
        xaxis_title="epoch",
    )
    before = deepcopy(figure.to_plotly_json())

    sent = capture_send(lambda client: client.plotlyplot(figure))["payload"]

    assert sent["layout"]["meta"] == meta
    assert sent["layout"]["title"]["text"] == "Experiment: %{meta.title}"
    assert sent["layout"]["xaxis"]["title"] == {"text": "epoch"}
    assert figure.to_plotly_json() == before


@pytest.mark.parametrize("field", ["meta", "customdata"])
def test_scatter_preserves_trace_metadata(capture_send, field):
    value = [{"title": "Experiment A"}, {"title": "Experiment B"}]
    trace = {field: value, "marker": {"colorbar": {"title": "Intensity"}}}
    opts = {"legend": ["run"], "traceopts": {"plotly": {"run": trace}}}

    sent = capture_send(
        lambda client: client.scatter(np.array([[0, 1], [1, 2]]), opts=opts)
    )["payload"]

    assert sent["data"][0][field] == value
    assert sent["data"][0]["marker"]["colorbar"]["title"] == {"text": "Intensity"}
    assert value == [{"title": "Experiment A"}, {"title": "Experiment B"}]


@pytest.mark.parametrize("in_template", [False, True])
def test_line_preserves_layout_metadata(capture_send, in_template):
    meta = {"title": "Experiment A", "nested": [{"title": "control"}]}
    layout = {"meta": meta, "title": "Loss", "xaxis": {"title": "epoch"}}
    plotly = {"template": {"layout": layout}} if in_template else layout
    opts = {"layoutopts": {"plotly": plotly}}
    before = deepcopy(opts)

    sent = capture_send(
        lambda client: client.line(X=np.array([0, 1]), Y=np.array([1, 2]), opts=opts)
    )["payload"]

    result = sent["layout"]["template"]["layout"] if in_template else sent["layout"]
    assert result["meta"] == meta
    assert result["title"] == {"text": "Loss"}
    assert result["xaxis"]["title"] == {"text": "epoch"}
    assert opts == before


@pytest.mark.parametrize(
    "field,value",
    [
        ("meta", {"title": "Experiment A", "nested": [{"title": "control"}]}),
        ("meta", [{"title": "Experiment A"}, {"title": "Experiment B"}]),
        ("meta", "title"),
        ("meta", 7),
        ("meta", None),
        ("customdata", [{"title": "Experiment A"}, {"title": "Experiment B"}]),
    ],
)
def test_title_normalization_preserves_opaque_metadata(field, value):
    trace = {field: value, "marker": {"colorbar": {"title": "Intensity"}}}
    layout = {"title": "Loss", "template": {"data": {"scatter": [trace]}}}
    before = deepcopy(layout)

    normalized = _normalize_title_strings(layout)

    result = normalized["template"]["data"]["scatter"][0]
    assert result[field] == value
    assert result["marker"]["colorbar"]["title"] == {"text": "Intensity"}
    assert normalized["title"] == {"text": "Loss"}
    assert layout == before
