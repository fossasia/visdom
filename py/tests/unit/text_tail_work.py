# Copyright 2017-present, The Visdom Authors
# All rights reserved.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy at http://www.apache.org/licenses/LICENSE-2.0

"""Text retention should not materialize every discarded log line."""

import pytest
from visdom.server.handlers.web_handlers import UpdateHandler

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "old,incoming",
    [
        ("initial", "<br>".join(f"line-{i}" for i in range(10000))),
        ("<br>".join(f"old-{i}" for i in range(10000)), "last"),
    ],
    ids=["large-incoming-batch", "retention-limit-reduced"],
)
def test_text_append_bounds_materialized_segments(old, incoming):
    segments = 0

    class CountedText(str):
        def __add__(self, other):
            return type(self)(super().__add__(other))

        def split(self, *args, **kwargs):
            nonlocal segments
            result = super().split(*args, **kwargs)
            segments += len(result)
            return result

        def rsplit(self, *args, **kwargs):
            nonlocal segments
            result = super().rsplit(*args, **kwargs)
            segments += len(result)
            return result

    pane = {"type": "text", "content": CountedText(old)}
    args = {"data": [{"content": incoming}]}
    UpdateHandler.update(pane, args, 5, 100, 100, 100)
    expected = "<br>".join((old + "<br>" + incoming).split("<br>")[-5:])
    assert pane["content"] == expected
    assert 0 < segments <= 6


@pytest.mark.parametrize("limit", [-2, 0, 1, 3, 100])
@pytest.mark.parametrize(
    "old,incoming",
    [("", ""), ("a", "b"), ("a<br>", "<br>b<br>"), ("α<br>β", "γ\nδ<br>終")],
)
def test_text_tail_preserves_legacy_retention(limit, old, incoming):
    combined = old + "<br>" + incoming
    lines = combined.split("<br>")
    expected = "<br>".join(lines[-limit:]) if len(lines) > limit else combined
    pane = {"type": "text", "content": old}
    args = {"data": [{"content": incoming}]}
    result = UpdateHandler.update(pane, args, limit, 100, 100, 100)
    assert result["content"] == expected
    assert args == {"data": [{"content": incoming}]}
