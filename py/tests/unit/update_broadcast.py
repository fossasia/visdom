#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Which message ``POST /update`` broadcasts, and what it costs to decide.

``UpdateHandler.wrap_func`` can announce a change two ways: ``window`` carries
the whole pane, ``window_update`` carries a JSON patch the frontend applies to
its own copy (``js/main.js``). Either leaves the browser in the same state, so
picking between them is a bandwidth heuristic -- and the cost of *deciding* must
not grow with the data already plotted, which is what issues #1805 and #695
describe from opposite ends.

The assertions here are on shape, never wall-clock: which messages go out, how
many encodes it took, and that an append's decision costs the same at 1,000
points as at 10. See ``example/benchmarks/README.md`` for why timing assertions
do not belong in CI.
"""

import copy
import json
import types

import jsonpatch
import pytest
from tornado.web import HTTPError

from visdom.server.handlers import web_handlers
from visdom.server.handlers.web_handlers import UpdateHandler
from visdom.utils.server_utils import window, NanSafeEncoder
from visdom.utils import shared_utils

from testutils.fakes import FakeHandler
from testutils.payloads import plot_data, window_args

pytestmark = pytest.mark.unit


def make_pane(handler, n_points, win="win_0", eid="main"):
    """Register a scatter pane holding ``n_points`` per trace, as /events would."""
    xs = [float(i) for i in range(n_points)]
    ys = [i * 1.5 + 0.25 for i in range(n_points)]
    args = window_args(data=[plot_data(x=xs, y=ys)], win=win)
    pane = window(args)
    handler.state.setdefault(eid, {"jsons": {}, "reload": {}})
    handler.state[eid]["jsons"][pane["id"]] = pane
    return pane


def append_args(win="win_0", eid="main", x=99.0, y=42.5):
    """The args a client posts to append one point to trace 0."""
    return {
        "win": win,
        "eid": eid,
        "data": [{"type": "scatter", "x": [x], "y": [y]}],
        "append": True,
    }


def counting_dumps(monkeypatch):
    """Replace ``web_handlers.json.dumps`` with a counting passthrough.

    Returns the list it records each encoded object into, so a test can assert
    how many times the update path serialised something and how big each one
    was.
    """
    real_dumps = json.dumps
    calls = []

    def spy(obj, *args, **kwargs):
        out = real_dumps(obj, *args, **kwargs)
        calls.append(out)
        return out

    monkeypatch.setattr(web_handlers.json, "dumps", spy)
    return calls


def test_append_broadcasts_a_patch():
    handler = FakeHandler()
    sub = handler.add_sub()
    make_pane(handler, 50)

    UpdateHandler.wrap_func(handler, append_args())

    msg = sub.last()
    assert msg["command"] == "window_update"
    assert msg["win"] == "win_0"
    assert msg["eid"] == "main"


def test_append_patch_carries_the_new_point():
    handler = FakeHandler()
    sub = handler.add_sub()
    make_pane(handler, 10)

    UpdateHandler.wrap_func(handler, append_args(x=99.0, y=42.5))

    ops = sub.last("window_update")["content"]
    added = [op for op in ops if op["op"] == "add"]
    assert {"path": "/content/data/0/x/10", "value": 99.0} in [
        {"path": op["path"], "value": op["value"]} for op in added
    ]
    assert {"path": "/content/data/0/y/10", "value": 42.5} in [
        {"path": op["path"], "value": op["value"]} for op in added
    ]


def test_append_broadcast_does_not_grow_with_the_plot():
    """A 100x larger plot produces a near-identical append broadcast.

    The patch is not byte-identical across sizes -- the JSON Pointer it carries
    gains a digit as the index does (``/x/10`` -> ``/x/1000``) -- so the
    invariant is that it tracks the index's digit count and not the data. A pane
    encode leaking back onto this path would show up here as a message growing
    in step with the pane, which is the #1805 regression in one assertion.
    """
    sizes = (10, 100, 1000)
    messages, panes = [], []
    for n_points in sizes:
        handler = FakeHandler()
        sub = handler.add_sub()
        pane = make_pane(handler, n_points)
        UpdateHandler.wrap_func(handler, append_args())
        assert sub.last()["command"] == "window_update"
        messages.append(len(sub.messages[-1]))
        panes.append(len(json.dumps(pane)))

    assert max(messages) - min(messages) <= 8, dict(zip(sizes, messages))
    # At the largest size the patch is shorter than the pane's lower bound, so
    # the pane encode was skipped outright rather than merely losing.
    assert messages[-1] < UpdateHandler.pane_min_bytes(pane)
    # The pane really did grow by two orders of magnitude over that range, so
    # the flat broadcast above is evidence rather than a small-input artefact.
    assert panes[-1] > 20 * panes[0]


def test_append_encodes_exactly_once(monkeypatch):
    """One append, one serialisation -- the pane is never encoded to measure it."""
    handler = FakeHandler()
    handler.add_sub()
    make_pane(handler, 1000)
    calls = counting_dumps(monkeypatch)

    UpdateHandler.wrap_func(handler, append_args())

    assert len(calls) == 1
    assert json.loads(calls[0])["command"] == "window_update"


def test_small_pane_beats_a_patch_that_is_small_in_absolute_terms(monkeypatch):
    """A compact pane wins even when the patch it beats is only a few hundred bytes.

    Rewriting every point of a short trace yields a patch that is longer than
    the whole pane while still looking cheap by any absolute byte count. A
    threshold on the patch's own size would ship the larger message here; the
    pane's lower bound is below the patch, so the comparison runs and the pane
    wins. Both encodes happen, and both are O(a handful of points).
    """
    handler = FakeHandler()
    sub = handler.add_sub()
    n_points = 20
    make_pane(handler, n_points)
    calls = counting_dumps(monkeypatch)

    xs = [float(i) + 0.5 for i in range(n_points)]
    ys = [i * 1.7 + 0.3 for i in range(n_points)]
    UpdateHandler.wrap_func(
        handler,
        {
            "win": "win_0",
            "eid": "main",
            "data": [{"type": "scatter", "x": xs, "y": ys}],
        },
    )

    assert sub.last()["command"] == "window"
    patch_msg, pane_msg = calls
    assert json.loads(patch_msg)["command"] == "window_update"
    assert len(pane_msg) < len(patch_msg) < 4096


def test_full_replacement_broadcasts_the_pane():
    """A patch larger than the pane still loses: the heuristic is intact."""
    handler = FakeHandler()
    sub = handler.add_sub()
    n_points = 1000
    make_pane(handler, n_points)

    # Every point changes, so jsonpatch emits a replace op per element and the
    # patch comes out several times the size of the pane it describes.
    xs = [float(i) + 0.5 for i in range(n_points)]
    ys = [i * 1.7 + 0.3 for i in range(n_points)]
    UpdateHandler.wrap_func(
        handler,
        {
            "win": "win_0",
            "eid": "main",
            "data": [{"type": "scatter", "x": xs, "y": ys}],
        },
    )

    msg = sub.last()
    assert msg["command"] == "window"
    assert msg["eid"] == "main"
    assert msg["content"]["data"][0]["y"][0] == pytest.approx(0.3)


@pytest.mark.parametrize(
    "trace",
    [
        pytest.param({"type": "scatter", "x": [], "y": []}, id="empty"),
        pytest.param({"type": "scatter", "x": [0.0], "y": [1.0]}, id="one-point"),
        pytest.param(
            {"type": "scatter", "x": [float(i) for i in range(500)], "y": [1.5] * 500},
            id="floats",
        ),
        pytest.param(
            {"type": "scatter", "x": [0] * 200, "y": [1] * 200}, id="one-char-ints"
        ),
        pytest.param(
            {"type": "scatter", "x": [None] * 50, "y": [None] * 50}, id="nulls"
        ),
        pytest.param({"type": "scatter", "x": [""] * 50, "y": [""] * 50}, id="strings"),
        pytest.param(
            {"type": "scatter", "x": [float("nan")] * 50, "y": [1.0] * 50}, id="nans"
        ),
        pytest.param(
            {"type": "surface", "z": [[0.0] * 3 for _ in range(50)]}, id="nested"
        ),
    ],
)
def test_pane_min_bytes_never_exceeds_the_real_encoding(trace):
    """The bound must understate, or a pane that would have won gets skipped.

    Everything the skip decision rests on is here: if any element type could
    encode to fewer characters than the bound allows for it, the broadcast
    could pick the larger message without ever comparing.
    """
    pane = window(window_args(data=[trace], win="win_0"))
    broadcast_msg = dict(pane)
    broadcast_msg["eid"] = "main"
    encoded = json.dumps(broadcast_msg, cls=NanSafeEncoder)

    assert UpdateHandler.pane_min_bytes(pane) <= len(encoded)


@pytest.mark.parametrize("k", [1, 2, 3, 10, 500])
def test_pane_min_bytes_is_tight_for_one_char_values(k):
    """``3k - 2`` is exact for one-character elements, never above them.

    This is the case the bound is tightest on, so it is the one that decides
    whether it is a lower bound at all: ``json.dumps`` separates array elements
    with ``", "`` by default, which is two characters, and an array of ``0``
    spends one character per element. Hand it ``separators=(",", ":")`` and the
    same array encodes to ``2k - 1`` instead -- the bound would then overstate,
    and ``wrap_func`` would skip encoding a pane that was genuinely smaller than
    the patch and broadcast the larger message. Asserting equality here means
    that change fails this test instead of quietly picking worse broadcasts.
    """
    values = [0] * k
    encoded_array = json.dumps(values, cls=NanSafeEncoder)

    assert len(encoded_array) - len("[]") == 3 * k - 2
    assert (
        UpdateHandler.pane_min_bytes(
            {"content": {"data": [{"type": "scatter", "x": values}]}}
        )
        == 3 * k - 2
    )


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("<h1>a text pane</h1>", id="text"),
        pytest.param(["not", "a", "trace", "dict"], id="list"),
        pytest.param(None, id="none"),
        pytest.param({"src": "data:image/png;base64,iVBOR"}, id="image"),
        pytest.param({"data": "not a list"}, id="data-not-a-list"),
        pytest.param({"data": ["not a trace dict"]}, id="trace-not-a-dict"),
    ],
)
def test_pane_min_bytes_handles_panes_without_traces(content):
    """Not every pane is a plot, and the bound is asked for before we know.

    Text, HTML and image panes reach the same broadcast decision, so a bound
    that assumed ``content`` was a dict of traces would turn every update to
    one of them into a 500.
    """
    assert UpdateHandler.pane_min_bytes({"content": content}) == 0


def test_window_update_message_matches_what_is_broadcast():
    """The extracted encoder produces exactly the bytes the broadcast sends."""
    handler = FakeHandler()
    sub = handler.add_sub()
    pane = make_pane(handler, 10)
    diff_packet = [{"op": "replace", "path": "/contentID", "value": "abc"}]
    args = {"win": pane["id"], "eid": "main"}

    UpdateHandler.broadcast_window_update(handler, args, "main", pane, diff_packet)

    assert sub.messages[-1] == UpdateHandler.window_update_message(
        args, "main", pane, diff_packet
    )


def test_update_still_reports_the_window_id_and_marks_dirty():
    handler = FakeHandler()
    handler.add_sub()
    pane = make_pane(handler, 10)

    UpdateHandler.wrap_func(handler, append_args())

    assert handler.body == pane["id"]
    assert handler.dirtied == ["main"]


# --------------------------------------------------------------------------
# Building the append patch directly (#1805)
# --------------------------------------------------------------------------

CAPS = (500, 50, 4, 4)
FIXED_ID = "<content-id>"


def diffed_update_packet(p, args):
    """``update_packet`` as it worked before the append patch was built directly.

    Every claim about the direct patch is checked against this rather than
    against a description of it, so the comparison is with the behaviour that
    actually shipped: deepcopy the pane, mutate it, bump the version, hand both
    copies to ``jsonpatch``. The bump sits where ``update_packet`` puts it --
    after the mutation and before the diff, so the patch carries the new value
    (#1775) -- because a mirror that skipped it would report every version
    difference as a disagreement about the data.
    """
    old_p = p.copy()
    if "content" in p:
        old_p["content"] = copy.deepcopy(p["content"])
    if "old_content" in p:
        old_p["old_content"] = copy.deepcopy(p["old_content"])
    p = UpdateHandler.update(p, args, *CAPS)
    UpdateHandler.bump_version(p)
    p["contentID"] = FIXED_ID
    return p, jsonpatch.make_patch(old_p, p).patch


def comparable(ops):
    """Ops as an order-independent set, with the random content id pinned.

    ``jsonpatch`` diffs dict keys through a ``set``, so the *order* it emits
    ops in moves with ``PYTHONHASHSEED``. Asserting the patches are
    byte-identical would therefore be flaky by construction; asserting they
    carry the same ops, and that applying either yields the same document, is
    deterministic and says more about the content.
    """
    pinned = [
        dict(op, value=FIXED_ID) if op["path"] == "/contentID" else op for op in ops
    ]
    return sorted(json.dumps(op, sort_keys=True) for op in pinned)


def plot_pane(
    trace_type="scatter",
    traces=1,
    marker=False,
    names=None,
    n_points=12,
    layout=None,
):
    """A stored plot pane, built the way ``/events`` builds one."""
    data = []
    for index in range(traces):
        trace = plot_data(
            trace_type=trace_type,
            x=[float(i) for i in range(n_points)],
            y=[i * 1.5 for i in range(n_points)],
            name=names[index] if names else None,
        )
        if trace_type == "scatter3d":
            trace["z"] = [i * 2.0 for i in range(n_points)]
        if marker:
            trace["marker"] = {"color": ["#%06x" % (i * 11) for i in range(n_points)]}
        data.append(trace)
    return window(window_args(data=data, win="win_0", layout=layout))


def heatmap_pane(rows=3, cols=2):
    """A stored heatmap pane. Its ``z`` is a grid, which no append can predict."""
    trace = {
        "type": "heatmap",
        "z": [[float(r * cols + c) for c in range(cols)] for r in range(rows)],
        "x": ["c%d" % c for c in range(cols)],
        "y": ["r%d" % r for r in range(rows)],
    }
    return window(window_args(data=[trace], win="win_0"))


def trace_append_args(
    trace_type="scatter", traces=1, marker=False, n_points=1, name=None, **extra
):
    """The args a client posts to append ``n_points`` to each of ``traces``."""
    data = []
    for _ in range(traces):
        entry = {
            "type": trace_type,
            "x": [100.0 + j for j in range(n_points)],
            "y": [200.0 + j for j in range(n_points)],
        }
        if trace_type == "scatter3d":
            entry["z"] = [300.0 + j for j in range(n_points)]
        if marker:
            entry["marker"] = {"color": ["#abcdef"] * n_points}
        data.append(entry)
    args = {"win": "win_0", "eid": "main", "data": data, "append": True, "name": name}
    args.update(extra)
    return args


def assert_patches_agree(pane, args):
    """The direct patch and the diffed patch describe the same change.

    Three assertions, because any one of them alone would let a real bug
    through: the mutated panes match, the ops match as sets, and applying
    either patch to the pane as it was reproduces the mutated pane. The last
    one is what the frontend actually does with the message.
    """
    before = copy.deepcopy(pane)
    direct_pane, direct_ops = UpdateHandler.update_packet(
        copy.deepcopy(pane), copy.deepcopy(args), *CAPS
    )
    direct_pane["contentID"] = FIXED_ID
    diffed_pane, diffed_ops = diffed_update_packet(
        copy.deepcopy(pane), copy.deepcopy(args)
    )

    assert direct_pane == diffed_pane
    assert comparable(direct_ops) == comparable(diffed_ops)
    applied_direct = jsonpatch.apply_patch(copy.deepcopy(before), direct_ops)
    applied_diffed = jsonpatch.apply_patch(copy.deepcopy(before), diffed_ops)
    applied_direct["contentID"] = FIXED_ID
    applied_diffed["contentID"] = FIXED_ID
    assert applied_direct == applied_diffed == direct_pane
    return direct_ops


@pytest.mark.parametrize("trace_type", ["scatter", "scatter3d", "scattergl", "custom"])
@pytest.mark.parametrize("traces", [1, 3])
@pytest.mark.parametrize("marker", [False, True], ids=["plain", "marker"])
@pytest.mark.parametrize("n_points", [1, 5])
def test_direct_patch_matches_the_diffed_patch(trace_type, traces, marker, n_points):
    """Across every appendable pane shape, the patch does not change.

    The frontend applies this patch to its own copy of the pane
    (``js/main.js``), so a direct patch that merely looks reasonable is not
    enough -- it has to be the patch the diff would have produced.
    """
    pane = plot_pane(trace_type, traces=traces, marker=marker)
    args = trace_append_args(
        trace_type, traces=traces, marker=marker, n_points=n_points
    )

    assert UpdateHandler.appendable(pane, args) is True
    ops = assert_patches_agree(pane, args)

    axes = 3 if trace_type == "scatter3d" else 2
    adds = axes * n_points + (n_points if marker else 0)
    assert len(ops) == traces * adds + 2


def test_direct_patch_uses_index_form_paths():
    """``add`` at the index the point lands on, which is what the diff emits.

    ``jsonpatch`` writes ``/content/data/0/x/12``, not the ``/-`` append form,
    and the frontend's patch library reads the index. Appending several points
    at once has to count up from the pre-append length.
    """
    pane = plot_pane(n_points=12)
    ops = assert_patches_agree(pane, trace_append_args(n_points=3))

    added = {op["path"]: op["value"] for op in ops if op["op"] == "add"}
    assert added["/content/data/0/x/12"] == 100.0
    assert added["/content/data/0/x/13"] == 101.0
    assert added["/content/data/0/x/14"] == 102.0
    assert added["/content/data/0/y/12"] == 200.0


def test_append_patch_carries_a_version_op():
    """``update_packet`` bumps the version on every accepted update.

    Leaving it out of a hand-built patch desyncs the frontend's copy of the
    pane from the server's, which no assertion about the data would catch.
    """
    pane = plot_pane()
    before = pane["version"]
    ops = assert_patches_agree(pane, trace_append_args())

    versions = [op for op in ops if op["path"] == "/version"]
    assert versions == [{"op": "replace", "path": "/version", "value": before + 1}]
    assert [op["path"] for op in ops].count("/contentID") == 1


def test_repeated_append_broadcasts_carry_consecutive_versions():
    """A run of appends has to move the counter once per broadcast.

    ``update_window`` does not touch ``version``; ``update_packet`` advances it
    (#1775). The fast path returns before the general path's bump, so it has to
    do its own -- and nothing in ``pane_versions.py`` would notice if it did
    not, because every plot case there is a replace rather than an append and
    so never reaches this branch.

    The frontend applies a patch only when it reads ``pane.version + 1``
    (``updateWindow`` in ``js/main.js``). A repeated version makes it discard
    the patch and re-request the whole environment, which is the #1805 cost
    back in full through the path meant to remove it -- and the broadcast would
    still look correct, since the data ops are all there.
    """
    handler = FakeHandler()
    sub = handler.add_sub()
    pane = make_pane(handler, 5)
    stored = handler.state["main"]["jsons"][pane["id"]]
    assert UpdateHandler.appendable(stored, append_args()) is True

    for _ in range(5):
        UpdateHandler.wrap_func(handler, append_args())

    broadcasts = [
        msg for msg in sub.sent if msg.get("command") in ("window", "window_update")
    ]
    assert [msg["version"] for msg in broadcasts] == [2, 3, 4, 5, 6]
    assert stored["version"] == 6


def test_append_calls_neither_a_deep_copy_nor_make_patch(monkeypatch):
    """The regression guard: an append must not pay for either of them.

    Both are O(points already plotted), so if one creeps back onto this path
    the per-append cost starts tracking the size of the plot again -- #1805
    exactly. Asserting on wall-clock would be flaky on CI's shared runners;
    asserting the calls never happen is not.

    The copy the general path takes is ``copy_json_data`` rather than
    ``copy.deepcopy`` now, which is faster but still O(points) -- the guard is
    that the append reaches neither.
    """
    handler = FakeHandler()
    handler.add_sub()
    make_pane(handler, 1000)

    def forbidden(*args, **kwargs):
        raise AssertionError("an append must not reach this")

    monkeypatch.setattr(web_handlers, "copy_json_data", forbidden)
    monkeypatch.setattr(web_handlers.jsonpatch, "make_patch", forbidden)

    UpdateHandler.wrap_func(handler, append_args())

    assert handler.dirtied == ["main"]


def test_append_extends_the_series_in_place():
    """The second O(n^2): ``series + new`` copied every point on every append.

    Concatenation reallocates the whole series each time, which is quadratic in
    the number of appends regardless of what the patch costs, so the list
    object has to survive the append. No patch assertion can see this.
    """
    pane = plot_pane(marker=True, n_points=20)
    xs = pane["content"]["data"][0]["x"]
    colors = pane["content"]["data"][0]["marker"]["color"]

    UpdateHandler.update_packet(pane, trace_append_args(marker=True), *CAPS)

    assert pane["content"]["data"][0]["x"] is xs
    assert pane["content"]["data"][0]["marker"]["color"] is colors
    assert xs[-1] == 100.0
    assert colors[-1] == "#abcdef"


def test_a_replacing_update_still_rebinds_the_series():
    """Only an append extends in place; a replace must not mutate the old list.

    ``old_content`` and the pre-update snapshot the diffed path takes both read
    the series, so extending it on a replace would corrupt the patch.
    """
    pane = plot_pane(n_points=5)
    xs = pane["content"]["data"][0]["x"]
    args = trace_append_args(n_points=3)
    args["append"] = False

    UpdateHandler.update_packet(pane, args, *CAPS)

    assert pane["content"]["data"][0]["x"] is not xs
    assert pane["content"]["data"][0]["x"] == [100.0, 101.0, 102.0]


def test_a_replacing_update_copies_the_pane_as_json(monkeypatch):
    """The diffed path still needs a copy, and a pane is JSON.

    An update that is not a pure append has to keep the pane as it was to diff
    against, so the copy cannot go away -- but it does not need
    ``copy.deepcopy``'s per-element generality to take it. The patch this
    produces is pinned against the deepcopy mirror by
    ``test_direct_patch_matches_the_diffed_patch``; what this adds is that the
    copy taken on the way there walks the pane as JSON.
    """

    def forbidden(*args, **kwargs):
        raise AssertionError("a JSON pane must not need copy.deepcopy")

    guarded_copy = types.SimpleNamespace(copy=copy.copy, deepcopy=forbidden)
    monkeypatch.setattr(shared_utils, "copy", guarded_copy)
    monkeypatch.setattr(web_handlers, "copy", guarded_copy, raising=False)
    pane = plot_pane(n_points=5)
    args = trace_append_args(n_points=3)
    args["append"] = False

    _, ops = UpdateHandler.update_packet(pane, args, *CAPS)

    assert any(op["path"].startswith("/content/data/0/x") for op in ops), ops


def test_named_append_patches_only_the_trace_it_names():
    pane = plot_pane(traces=3, names=["a", "b", "c"])
    ops = assert_patches_agree(pane, trace_append_args(name="b"))

    paths = [op["path"] for op in ops if op["op"] == "add"]
    assert all(path.startswith("/content/data/1/") for path in paths), paths


def test_a_name_matches_only_the_traces_carrying_it():
    """A trace stored without a ``name`` (plotlyplot, heatmap) never matches one."""
    pdata = [{"type": "scatter", "name": "a"}, {"type": "scatter"}]

    assert UpdateHandler.resolve_trace_idxs(pdata, "a") == [0]
    assert UpdateHandler.resolve_trace_idxs(pdata, "missing") == []


def test_append_with_fewer_entries_than_traces_patches_the_ones_it_reaches():
    """``update`` walks ``zip(idxs, data)``, so a short update is a short patch."""
    pane = plot_pane(traces=3)
    ops = assert_patches_agree(pane, trace_append_args(traces=1))

    paths = [op["path"] for op in ops if op["op"] == "add"]
    assert all(path.startswith("/content/data/0/") for path in paths), paths


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({"opts": {"title": "a new title"}}, id="opts-change"),
        pytest.param({"opts": {"legend": ["renamed"]}}, id="opts-legend"),
        pytest.param({"opts": {"caption": "new caption"}}, id="opts-caption"),
        pytest.param({"layout": {"showlegend": True}}, id="layout-change"),
    ],
)
def test_an_append_that_also_changes_the_pane_keeps_the_diffed_path(extra):
    """Those mutations are not knowable up front, so the general path takes them.

    ``update_window`` writes arbitrary keys onto the pane, writes into its
    layout and renames traces from ``legend``. A hand-built patch covering only
    the appended points would silently drop all of it.
    """
    pane = plot_pane()
    args = trace_append_args(**extra)

    assert UpdateHandler.appendable(pane, args) is False
    assert_patches_agree(pane, args)


def strip_marker(pane, prop=None):
    """Drop a trace's marker container, or just one property inside it."""
    trace = pane["content"]["data"][0]
    if prop is None:
        trace.pop("marker", None)
    else:
        trace["marker"].pop(prop, None)
    return pane


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(lambda: strip_marker(plot_pane(marker=True)), id="no-marker"),
        pytest.param(
            lambda: strip_marker(plot_pane(marker=True), "color"), id="no-color"
        ),
    ],
)
def test_an_append_that_must_create_a_marker_container_keeps_the_diffed_path(build):
    """Creating ``marker`` or ``marker.color`` is not something an index can say.

    ``update`` creates either when the append carries a marker the stored trace
    has not got. An ``add`` at ``/content/data/0/marker/color/0`` then has no
    parent to land on in the client's copy, and *the whole patch* fails to
    apply -- not just that op -- leaving the browser's pane stuck behind the
    server's. The diffed path emits the parent ``add`` carrying the container,
    so this case belongs to it.
    """
    pane = build()
    args = trace_append_args(marker=True)

    assert UpdateHandler.appendable(pane, args) is False
    ops = assert_patches_agree(pane, args)
    # The container arrives as its own value, not as an index into one that is
    # not there: ``/marker`` when the whole object is new, ``/marker/color``
    # when only the list is.
    containers = ("/content/data/0/marker", "/content/data/0/marker/color")
    assert any(op["op"] == "add" and op["path"] in containers for op in ops), ops


def test_the_append_after_a_marker_container_exists_takes_the_fast_path():
    """Only the append that creates the container pays for the diff.

    The same shape as the first append after a plot is created: one update goes
    the general way, and every one after it is a plain extend.
    """
    pane = strip_marker(plot_pane(marker=True, n_points=2))
    args = trace_append_args(marker=True)

    pane, _ = UpdateHandler.update_packet(pane, copy.deepcopy(args), *CAPS)
    assert pane["content"]["data"][0]["marker"]["color"] == [
        "#1f77b4",
        "#1f77b4",
        "#abcdef",
    ]

    assert UpdateHandler.appendable(pane, args) is True
    ops = assert_patches_agree(pane, args)
    assert {
        "op": "add",
        "path": "/content/data/0/marker/color/3",
        "value": "#abcdef",
    } in ops


@pytest.mark.parametrize(
    "limit, xs, colors",
    [
        (None, [0, 1, 2], ["red", "#1f77b4", "#abcdef"]),
        (2, [1, 2], ["#1f77b4", "#abcdef"]),
        (1, [2], ["#abcdef"]),
    ],
)
def test_marker_colors_follow_points_across_an_uncolored_append(limit, xs, colors):
    pane = plot_pane(marker=True, n_points=1)
    pane["content"]["data"][0]["marker"]["color"] = ["red"]
    if limit is not None:
        pane["max_points"] = limit
    for x, colored in [(1, False), (2, True)]:
        args = trace_append_args(marker=colored)
        args["data"][0]["x"] = [x]
        assert UpdateHandler.appendable(pane, args)
        before = copy.deepcopy(pane)
        pane, ops = UpdateHandler.update_packet(pane, args, *CAPS)
        assert jsonpatch.apply_patch(before, ops) == pane

    trace = pane["content"]["data"][0]
    assert trace["x"] == xs
    assert trace["marker"]["color"] == colors


@pytest.mark.parametrize(
    "old, new, expected",
    [
        (["red"], ["blue"], ["red", "#1f77b4", "blue"]),
        ("red", ["blue"], ["red", "red", "blue"]),
        (["red", "green"], "blue", ["red", "green", "blue"]),
    ],
)
def test_append_repairs_short_or_shared_marker_colors(old, new, expected):
    pane = plot_pane(n_points=2)
    pane["content"]["data"][0]["marker"] = {"color": old}
    args = trace_append_args()
    args["data"][0]["marker"] = {"color": new}
    assert not UpdateHandler.appendable(pane, args)
    assert_patches_agree(pane, args)
    pane, _ = UpdateHandler.update_packet(pane, args, *CAPS)
    assert pane["content"]["data"][0]["marker"]["color"] == expected


@pytest.mark.parametrize("trace_type", ["scatter", "scattergl", "scatter3d"])
@pytest.mark.parametrize("line_color", [None, "purple"])
def test_appending_marker_colors_keeps_the_original_line(trace_type, line_color):
    pane = plot_pane(trace_type=trace_type, n_points=2)
    pane["content"]["data"][0].update(
        mode="lines+markers", marker={"color": "red"}, line={"color": line_color}
    )
    for with_color in (True, False):
        args = trace_append_args(trace_type=trace_type, marker=with_color)
        before = copy.deepcopy(pane)
        pane, ops = UpdateHandler.update_packet(pane, args, *CAPS)
        assert jsonpatch.apply_patch(before, ops) == pane

    trace = pane["content"]["data"][0]
    assert trace["marker"]["color"] == ["red", "red", "#abcdef", line_color or "red"]
    assert trace["line"]["color"] == (line_color or "red")


@pytest.mark.parametrize(
    "layout, expected",
    [
        ({"colorway": ["pink", "purple"]}, "purple"),
        ({"template": {"layout": {"colorway": ["pink", "orange"]}}}, "orange"),
        (
            {
                "template": {
                    "data": {"scatter": [{}, {}, {"marker": {"color": "green"}}]}
                }
            },
            "green",
        ),
    ],
)
def test_first_explicit_color_respects_the_trace_palette(layout, expected):
    pane = plot_pane(
        traces=3, names=["hidden", "first", "second"], n_points=2, layout=layout
    )
    pane["content"]["data"][0]["visible"] = False
    args = trace_append_args(marker=True, name="second", n_points=2)
    args["data"][0]["marker"]["color"] = ["blue", None]
    before = copy.deepcopy(pane)
    pane, ops = UpdateHandler.update_packet(pane, args, *CAPS)
    assert jsonpatch.apply_patch(before, ops) == pane
    assert pane["content"]["data"][2]["marker"]["color"] == [
        expected,
        expected,
        "blue",
        expected,
    ]


def test_appending_colors_keeps_existing_per_point_colors_from_the_template():
    pane = plot_pane(
        n_points=2,
        layout={
            "template": {
                "data": {"scatter": [{"marker": {"color": ["red", "purple"]}}]}
            }
        },
    )
    args = trace_append_args(marker=True)
    before = copy.deepcopy(pane)
    pane, ops = UpdateHandler.update_packet(pane, args, *CAPS)
    assert jsonpatch.apply_patch(before, ops) == pane
    assert pane["content"]["data"][0]["marker"]["color"] == ["red", "purple", "#abcdef"]


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({"opts": {"title": ""}}, id="same-title"),
        pytest.param({"opts": {"title": None}}, id="title-is-none"),
        pytest.param({"layout": {"showlegend": False}}, id="same-showlegend"),
        pytest.param({"layout": {}}, id="empty-layout"),
    ],
)
def test_resent_opts_that_change_nothing_still_take_the_fast_path(extra):
    """The client resends the same ``opts`` on every append, so this is the norm.

    A guard that merely checked whether ``opts`` was *present* would send every
    real append down the slow path and the optimisation would never run in
    production.
    """
    pane = plot_pane(layout={"showlegend": False})
    args = trace_append_args(**extra)

    assert UpdateHandler.appendable(pane, args) is True
    assert_patches_agree(pane, args)


def legended_pane(names, traces=None):
    """A pane whose traces are named and whose ``legend`` opt is already stored.

    The shape every append after the first one lands on when the client passes
    ``opts["legend"]``: ``update_window`` wrote the list onto the pane and
    copied its entries onto the trace names on that first call.
    """
    pane = plot_pane(traces=len(names), names=names)
    pane["legend"] = list(names) if traces is None else list(traces)
    return pane


def test_a_resent_legend_that_renames_nothing_takes_the_fast_path():
    """A client passing ``legend`` must not be stuck on the slow path forever.

    It resends the same list on every append, and from the second one on it
    renames nothing -- which is the case #1805 is about, so it has to reach the
    fast path like any other resent opt.
    """
    pane = legended_pane(["first", "second"])
    args = trace_append_args(traces=2, opts={"legend": ["first", "second"]})

    assert UpdateHandler.appendable(pane, args) is True
    assert_patches_agree(pane, args)


@pytest.mark.parametrize(
    "pane,legend",
    [
        pytest.param(
            legended_pane(["first", "second"]),
            ["first", "renamed"],
            id="legend-differs-from-the-stored-one",
        ),
        pytest.param(
            legended_pane(["first", "stale"], traces=["first", "second"]),
            ["first", "second"],
            id="stored-legend-matches-but-a-name-does-not",
        ),
    ],
)
def test_a_legend_that_would_rename_a_trace_keeps_the_diffed_path(pane, legend):
    """Both halves of what ``legend`` does have to be noops, not just one.

    The opts loop stores the list on the pane and the pass after it copies the
    entries onto the trace names, so a pane can carry the list while a trace
    still holds the name it had before.
    """
    args = trace_append_args(traces=2, opts={"legend": legend})

    assert UpdateHandler.appendable(pane, args) is False
    assert_patches_agree(pane, args)


def test_a_named_resent_legend_that_renames_nothing_takes_the_fast_path():
    """The named form renames the traces called ``name`` to ``legend[0]``.

    Resending the name a trace already carries writes it straight back, so it
    is as much a noop as the unnamed form's is.
    """
    pane = legended_pane(["first"])
    args = trace_append_args(name="first", opts={"legend": ["first"]})

    assert UpdateHandler.appendable(pane, args) is True
    assert_patches_agree(pane, args)


def test_a_named_legend_that_renames_the_trace_keeps_the_diffed_path():
    pane = legended_pane(["first"], traces=["renamed"])
    args = trace_append_args(name="first", opts={"legend": ["renamed"]})

    assert UpdateHandler.appendable(pane, args) is False
    assert_patches_agree(pane, args)


def test_an_append_to_a_pane_without_a_version_adds_the_field():
    """``replace`` on a path the client's copy lacks fails the whole patch.

    ``bump_version`` deliberately creates ``version`` on panes persisted before
    panes carried one (``pane_versions.py``), and the browser's copy of such a
    pane has no ``/version`` either -- so the op that announces the new number
    has to be the ``add`` the diffed path emits, or the first append after the
    upgrade arrives as a patch that cannot be applied.
    """
    pane = plot_pane()
    del pane["version"]
    args = trace_append_args()

    assert UpdateHandler.appendable(pane, args) is True
    ops = assert_patches_agree(pane, args)

    assert {"op": "add", "path": "/version", "value": 2} in ops


def test_the_first_append_after_a_plot_is_created_falls_back_and_is_correct():
    """A fresh pane lacks the keys the client's ``opts`` carry, so they are adds.

    This is the one append per plot that cannot take the fast path, and the
    patch it produces has to carry those new keys as well as the new point.
    """
    pane = plot_pane()
    args = trace_append_args(opts={"markersize": 10, "mode": "lines"})

    assert UpdateHandler.appendable(pane, args) is False
    ops = assert_patches_agree(pane, args)

    assert {"op": "add", "path": "/markersize", "value": 10} in ops


@pytest.mark.parametrize(
    "pane,args",
    [
        pytest.param(
            heatmap_pane(),
            {
                "win": "win_0",
                "eid": "main",
                "data": [{"type": "heatmap", "z": [[7.0, 8.0]], "x": None, "y": ["d"]}],
                "name": None,
                "updateDir": "appendRow",
                "append": True,
            },
            id="heatmap",
        ),
        pytest.param(
            plot_pane(traces=2, names=["a", "b"]),
            trace_append_args(name="not-a-trace"),
            id="named-trace-missing",
        ),
        pytest.param(
            plot_pane(),
            dict(trace_append_args(), append=False),
            id="replace-not-append",
        ),
        pytest.param(
            plot_pane(),
            dict(trace_append_args(), data=[], delete=True),
            id="delete",
        ),
    ],
)
def test_updates_that_are_not_plain_appends_keep_the_diffed_path(pane, args):
    assert UpdateHandler.appendable(pane, args) is False
    assert_patches_agree(pane, args)


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("<h1>a text pane</h1>", id="text"),
        pytest.param(["a", "frame", "history"], id="list"),
        pytest.param(None, id="none"),
        pytest.param({"src": "data:image/png;base64,iVBOR"}, id="image"),
        pytest.param({"data": "not a list"}, id="data-not-a-list"),
        pytest.param({"data": []}, id="no-traces"),
    ],
)
def test_appendable_handles_panes_that_are_not_plots(content):
    """Asked before the pane's type has been checked, so it must not raise.

    A text pane's ``content`` is a ``str``: reaching into ``content["data"]``
    turns every update to one into a 500. The same class of bug as #1856, and
    the reason ``pane_min_bytes`` needed fixing.
    """
    pane = {"type": "text", "version": 1, "content": content}
    args = {"win": "win_0", "eid": "main", "append": True, "data": [{"x": [1.0]}]}

    assert UpdateHandler.appendable(pane, args) is False


@pytest.mark.parametrize(
    "x,y",
    [
        pytest.param([], [], id="empty-lists"),
        pytest.param([None, None], [None, None], id="all-missing"),
    ],
)
def test_an_empty_append_leaves_the_pane_exactly_as_it_was(x, y):
    """An append of no points is still an append, and still changes nothing.

    ``update`` skips a trace whose x values are all missing -- an empty list is
    vacuously all-missing -- so no point lands anywhere. ``appendable`` has no
    reason to turn the update down: it is a plain append onto existing traces.
    The fast path therefore has to notice that it recorded nothing, or it
    announces a revision the pane never had.
    """
    pane = plot_pane()
    before = copy.deepcopy(pane)
    args = dict(trace_append_args(), data=[{"type": "scatter", "x": x, "y": y}])

    assert UpdateHandler.appendable(pane, args) is True
    updated, ops = UpdateHandler.update_packet(pane, args, *CAPS)

    assert ops == []
    assert updated == before


@pytest.mark.parametrize(
    "axis_update,expected_axis",
    [
        ({"title": {"text": "epoch"}}, {"range": [0, 5], "title": {"text": "epoch"}}),
        ({}, {}),
        ({"title": {}}, {"range": [0, 5], "title": {}}),
        (
            {"title": {"font": {"size": None}}},
            {"range": [0, 5], "title": {"text": "step"}},
        ),
        (
            {"title": {"text": None, "font": {}}},
            {"range": [0, 5], "title": {"text": "step", "font": {}}},
        ),
    ],
)
def test_options_only_layout_patch_preserves_unmentioned_fields(
    axis_update, expected_axis
):
    pane = plot_pane()
    pane["content"]["layout"].update(
        showlegend=True,
        xaxis={"range": [0, 5], "title": {"text": "step"}},
        margin={"l": 5, "r": 10, "t": 15, "b": 20},
    )
    before = copy.deepcopy(pane)
    updated, ops = UpdateHandler.update_packet(
        pane, {"layout": {"xaxis": axis_update}}, *CAPS
    )
    assert jsonpatch.apply_patch(before, ops) == updated
    assert updated["content"]["layout"]["xaxis"] == expected_axis
    assert updated["content"]["layout"]["showlegend"] is True
    assert (
        updated["content"]["layout"]["margin"] == before["content"]["layout"]["margin"]
    )


def test_the_empty_append_fast_path_agrees_with_the_diffed_path(monkeypatch):
    """Both paths say nothing, which is the whole claim the fast path makes.

    The diffed path reaches ``p == old_p`` and hands back an empty patch; the
    direct one has to arrive at the same pane and the same patch, or taking it
    changes observable behaviour rather than just its cost.
    """
    pane = plot_pane()
    args = dict(trace_append_args(), data=[{"type": "scatter", "x": [], "y": []}])

    direct_pane, direct_ops = UpdateHandler.update_packet(
        copy.deepcopy(pane), copy.deepcopy(args), *CAPS
    )

    monkeypatch.setattr(UpdateHandler, "appendable", staticmethod(lambda p, a: False))
    general_pane, general_ops = UpdateHandler.update_packet(
        copy.deepcopy(pane), copy.deepcopy(args), *CAPS
    )

    assert direct_ops == general_ops == []
    assert direct_pane == general_pane


def test_an_empty_append_broadcasts_nothing_and_saves_nothing():
    """The regression in one assertion: no message, no version, no dirty env.

    ``vis.line(X=np.array([]), Y=np.array([]), win=w, update="append")`` gets
    past the client's checks, so a loop that occasionally logs an empty batch
    reaches here. Rerolling ``contentID`` for one makes the frontend re-render
    the pane on every such batch.
    """
    handler = FakeHandler()
    sub = handler.add_sub()
    pane = make_pane(handler, 10)
    version = pane["version"]
    content_id = pane["contentID"]

    UpdateHandler.wrap_func(
        handler, dict(append_args(), data=[{"type": "scatter", "x": [], "y": []}])
    )

    assert sub.messages == []
    assert handler.dirtied == []
    assert pane["version"] == version
    assert pane["contentID"] == content_id
    assert handler.body == pane["id"]


def test_a_non_empty_append_in_the_same_loop_still_broadcasts():
    """The guard must not swallow the appends that do carry points.

    An empty batch between two real ones is the shape the report describes, so
    the pane has to come out one version ahead per real append and no more.
    """
    handler = FakeHandler()
    sub = handler.add_sub()
    pane = make_pane(handler, 10)
    version = pane["version"]

    UpdateHandler.wrap_func(handler, append_args(x=1.0, y=2.0))
    UpdateHandler.wrap_func(
        handler, dict(append_args(), data=[{"type": "scatter", "x": [], "y": []}])
    )
    UpdateHandler.wrap_func(handler, append_args(x=3.0, y=4.0))

    assert sub.commands() == ["window_update", "window_update"]
    assert pane["version"] == version + 2
    assert pane["content"]["data"][0]["x"][-2:] == [1.0, 3.0]


def test_rolling_points_survive_creation_and_incremental_updates():
    trace = plot_data(x=[0, 1, 2], y=[0, 1, 2])
    pane = window(window_args(data=[trace], opts={"max_points": 2}))
    assert pane["content"]["data"][0]["x"] == [1, 2]
    before = copy.deepcopy(pane)
    pane, ops = UpdateHandler.update_packet(pane, append_args(x=3, y=3), 500, 50, 4, 4)
    assert pane["content"]["data"][0]["x"] == [2, 3]
    assert jsonpatch.apply_patch(before, ops) == pane


ERROR_BAR_TRACES = [
    ("scatter", "x"),
    ("scatter", "y"),
    ("scattergl", "x"),
    ("scattergl", "y"),
    ("scatter3d", "x"),
    ("scatter3d", "y"),
    ("scatter3d", "z"),
]


def _trace_with_error_bars(trace_type, axis):
    trace = plot_data(trace_type=trace_type, x=[0, 1, 2, 3], y=[10, 20, 30, 40])
    if trace_type == "scatter3d":
        trace["z"] = [100, 200, 300, 400]
    trace["error_" + axis] = {
        "type": "data",
        "symmetric": False,
        "array": [1, 2, 8, 12],
        "arrayminus": [0.5, 1, 4, 6],
        "visible": True,
        "color": "red",
        "thickness": 2,
    }
    return trace


@pytest.mark.parametrize(("trace_type", "axis"), ERROR_BAR_TRACES)
@pytest.mark.parametrize("lower_limit", [False, True])
def test_rolling_error_bars_stay_aligned_on_creation_and_limit_changes(
    trace_type, axis, lower_limit
):
    trace = _trace_with_error_bars(trace_type, axis)
    expected_errors = dict(trace["error_" + axis], array=[8, 12], arrayminus=[4, 6])
    pane = window(
        window_args(data=[trace], opts={"max_points": None if lower_limit else 2})
    )
    if lower_limit:
        before = copy.deepcopy(pane)
        pane, ops = UpdateHandler.update_packet(
            pane, {"opts": {"max_points": 2}}, 500, 50, 4, 4
        )
        assert jsonpatch.apply_patch(before, ops) == pane

    actual = pane["content"]["data"][0]
    assert actual["x"] == [2, 3]
    assert actual["y"] == [30, 40]
    if trace_type == "scatter3d":
        assert actual["z"] == [300, 400]
    assert actual["error_" + axis] == expected_errors


@pytest.mark.parametrize(("trace_type", "axis"), ERROR_BAR_TRACES)
def test_rolling_append_patch_expires_errors_with_their_points(trace_type, axis):
    pane = window(
        window_args(
            data=[_trace_with_error_bars(trace_type, axis)], opts={"max_points": 2}
        )
    )
    for point, expected_upper, expected_lower in [(4, [12], [6]), (5, [], [])]:
        before = copy.deepcopy(pane)
        new_trace = plot_data(trace_type=trace_type, x=[point], y=[point * 10])
        if trace_type == "scatter3d":
            new_trace["z"] = [point * 100]
        args = dict(append_args(), data=[new_trace])
        pane, ops = UpdateHandler.update_packet(pane, args, 500, 50, 4, 4)
        actual = pane["content"]["data"][0]
        assert actual["x"] == [point - 1, point]
        assert actual["error_" + axis]["array"] == expected_upper
        assert actual["error_" + axis]["arrayminus"] == expected_lower
        assert jsonpatch.apply_patch(before, ops) == pane


@pytest.mark.parametrize(("trace_type", "axis"), ERROR_BAR_TRACES)
@pytest.mark.parametrize("general_path", [False, True])
@pytest.mark.parametrize("limit", [None, 2])
def test_appended_error_values_match_stored_points_and_patch(
    trace_type, axis, general_path, limit
):
    error_key = "error_" + axis
    pane = window(
        window_args(
            data=[_trace_with_error_bars(trace_type, axis)], opts={"max_points": limit}
        )
    )
    for batch in ([4], [5, 6, 7]):
        before = copy.deepcopy(pane)
        previous = before["content"]["data"][0]
        new_trace = plot_data(
            trace_type=trace_type, x=batch[:], y=[p * 10 for p in batch]
        )
        if trace_type == "scatter3d":
            new_trace["z"] = [p * 100 for p in batch]
        new_trace[error_key] = {
            "array": [p * 2 + 1 for p in batch],
            "arrayminus": [p / 2 for p in batch],
        }
        args = dict(append_args(), data=[new_trace])
        if general_path:
            args["opts"] = {"title": "batch %d" % batch[0]}
        assert UpdateHandler.appendable(pane, args) is (not general_path)

        pane, ops = UpdateHandler.update_packet(pane, args, *CAPS)
        actual = pane["content"]["data"][0]
        for coordinate in ("x", "y", "z") if trace_type == "scatter3d" else ("x", "y"):
            expected = previous[coordinate] + new_trace[coordinate]
            assert actual[coordinate] == (expected[-limit:] if limit else expected)
        for prop in ("array", "arrayminus"):
            expected = previous[error_key][prop] + new_trace[error_key][prop]
            assert actual[error_key][prop] == (expected[-limit:] if limit else expected)
            assert len(actual[error_key][prop]) == len(actual["x"])
            if not general_path:
                for index, value in enumerate(
                    new_trace[error_key][prop], len(previous[error_key][prop])
                ):
                    assert {
                        "op": "add",
                        "path": f"/content/data/0/{error_key}/{prop}/{index}",
                        "value": value,
                    } in ops
        assert actual[error_key]["color"] == "red"
        assert jsonpatch.apply_patch(before, ops) == pane


@pytest.mark.parametrize("axis", ["x", "y", "z"])
@pytest.mark.parametrize("missing", ["container", "array", "arrayminus"])
def test_new_error_arrays_align_with_existing_points_and_patch(axis, missing):
    error_key = "error_" + axis
    trace = _trace_with_error_bars("scatter3d", axis)
    if missing == "container":
        del trace[error_key]
    else:
        del trace[error_key][missing]
    pane = window(window_args(data=[trace], opts={"max_points": 2}))
    before = copy.deepcopy(pane)
    new_trace = plot_data(trace_type="scatter3d", x=[4], y=[50])
    new_trace.update(
        z=[500], **{error_key: {"type": "data", "array": [20], "arrayminus": [10]}}
    )
    args = dict(append_args(), data=[new_trace])

    assert UpdateHandler.appendable(pane, args) is False
    pane, ops = UpdateHandler.update_packet(pane, args, *CAPS)
    actual = pane["content"]["data"][0]
    assert actual["x"] == [3, 4]
    assert actual[error_key]["array"] == [
        None if missing in ("container", "array") else 12,
        20,
    ]
    assert actual[error_key]["arrayminus"] == [
        None if missing in ("container", "arrayminus") else 6,
        10,
    ]
    assert actual[error_key]["type"] == "data"
    assert jsonpatch.apply_patch(before, ops) == pane
    assert UpdateHandler.appendable(pane, args) is True


@pytest.mark.parametrize(("trace_type", "axis"), ERROR_BAR_TRACES)
@pytest.mark.parametrize("prop", ["array", "arrayminus"])
@pytest.mark.parametrize("general_path", [False, True])
@pytest.mark.parametrize("limit", [None, 2])
def test_excess_incoming_errors_do_not_shift_later_appends(
    trace_type, axis, prop, general_path, limit
):
    error_key = "error_" + axis
    trace = plot_data(trace_type=trace_type, x=[0], y=[0])
    if trace_type == "scatter3d":
        trace["z"] = [0]
    trace[error_key] = {"type": "data", "symmetric": False, prop: [10]}
    pane = window(window_args(data=[trace], opts={"max_points": limit}))
    for batch, values, expected in (
        ([1], [20, 30], [10, 20]),
        ([2, 3], [40, 50, 60], [10, 20, 40, 50]),
        ([4], [70], [10, 20, 40, 50, 70]),
    ):
        before = copy.deepcopy(pane)
        incoming = plot_data(trace_type=trace_type, x=batch[:], y=batch[:])
        if trace_type == "scatter3d":
            incoming["z"] = batch[:]
        incoming[error_key] = {prop: values[:]}
        args = dict(append_args(), data=[incoming])
        if general_path:
            args["opts"] = {"title": "batch %d" % batch[0]}
        assert UpdateHandler.appendable(pane, args) is (not general_path)

        pane, ops = UpdateHandler.update_packet(pane, args, *CAPS)

        actual = pane["content"]["data"][0]
        points = list(range(batch[-1] + 1))
        assert actual["x"] == (points[-limit:] if limit else points)
        assert actual[error_key][prop] == (expected[-limit:] if limit else expected)
        assert incoming[error_key][prop] == values
        assert jsonpatch.apply_patch(before, ops) == pane


@pytest.mark.parametrize("prop", ["array", "arrayminus"])
def test_appended_error_after_a_gap_keeps_its_point_index(prop):
    trace = plot_data(x=[1, 2], y=[10, 20])
    trace["error_y"] = {"type": "data", prop: [1]}
    pane = window(window_args(data=[trace], opts={"max_points": 2}))
    before = copy.deepcopy(pane)
    new_trace = plot_data(x=[3], y=[30])
    new_trace["error_y"] = {prop: [8]}
    pane, ops = UpdateHandler.update_packet(
        pane, dict(append_args(), data=[new_trace]), *CAPS
    )
    actual = pane["content"]["data"][0]
    assert actual["x"] == [2, 3]
    assert actual["error_y"] == {"type": "data", prop: [None, 8]}
    assert jsonpatch.apply_patch(before, ops) == pane


@pytest.mark.parametrize("general_path", [False, True])
def test_error_bar_append_broadcast_patch_matches_stored_trace(general_path):
    handler = FakeHandler()
    subscriber = handler.add_sub()
    pane = make_pane(handler, 300)
    pane["max_points"] = 300
    trace = pane["content"]["data"][0]
    trace["error_y"] = {
        "type": "data",
        "array": list(range(300)),
        "arrayminus": list(range(300)),
    }
    before = copy.deepcopy(pane)
    args = append_args(x=300, y=500)
    args["data"][0]["error_y"] = {"array": [8], "arrayminus": [4]}
    if general_path:
        args["opts"] = {"title": "updated title"}

    UpdateHandler.wrap_func(handler, args)

    actual = handler.state["main"]["jsons"]["win_0"]
    assert actual["content"]["data"][0]["x"] == before["content"]["data"][0]["x"][
        1:
    ] + [300]
    assert trace["error_y"]["array"] == list(range(1, 300)) + [8]
    assert trace["error_y"]["arrayminus"] == list(range(1, 300)) + [4]
    message = subscriber.last("window_update")
    assert jsonpatch.apply_patch(before, message["content"]) == actual


@pytest.mark.parametrize("limit", [None, 4, 5])
def test_error_bars_are_unchanged_without_expired_points(limit):
    trace = _trace_with_error_bars("scatter", "y")
    before = copy.deepcopy(trace)
    pane = window(window_args(data=[trace], opts={"max_points": limit}))
    assert pane["content"]["data"][0] == before


@pytest.mark.parametrize("error_type", ["constant", "percent", "sqrt"])
def test_rolling_points_preserve_scalar_error_settings(error_type):
    trace = plot_data(x=[0, 1, 2], y=[10, 20, 30])
    errors = {"type": error_type, "value": 5, "valueminus": 2, "symmetric": False}
    trace["error_y"] = copy.deepcopy(errors)
    pane = window(window_args(data=[trace], opts={"max_points": 1}))
    actual = pane["content"]["data"][0]
    assert actual["x"] == [2]
    assert actual["y"] == [30]
    assert actual["error_y"] == errors


@pytest.mark.parametrize("limit", [0, -1, True, 1.5, "3"])
def test_invalid_rolling_limit_rejected_before_mutation(limit):
    opts = {"max_points": limit}
    pane = window(window_args())
    before = copy.deepcopy(pane)
    with pytest.raises(HTTPError) as creation:
        window(window_args(opts=opts))
    with pytest.raises(HTTPError) as update:
        UpdateHandler.update_packet(pane, {"opts": opts}, 500, 50, 4, 4)
    assert creation.value.status_code == update.value.status_code == 400
    assert pane == before


def test_lowering_limit_trims_each_scatter_trace_and_point_attributes():
    large = dict(type="scatter3d", marker={"size": [1, 2, 3], "color": ["a", "b", "c"]})
    for axis in ("x", "y", "z", "text"):
        large[axis] = [1, 2, 3]
    small = dict(type="scattergl", x=[9], y=[8])
    other = dict(type="bar", x=[1, 2], y=[0, 1])
    pane = window(window_args(data=[large, small, other], opts={"max_points": None}))
    before = copy.deepcopy(pane)
    pane, ops = UpdateHandler.update_packet(
        pane, {"opts": {"max_points": 1}}, 500, 50, 4, 4
    )
    assert jsonpatch.apply_patch(before, ops) == pane
    assert all(large[key] == [3] for key in ("x", "y", "z", "text"))
    assert large["marker"] == {"size": [3], "color": ["c"]}
    assert pane["content"]["data"][1:] == before["content"]["data"][1:]


def test_rolling_limit_leaves_a_2d_mesh_whole():
    mesh = dict(plot_data(x=[0, 1, None], y=[0, 1, None]), meta="mesh")
    pane = window(window_args(data=[mesh], opts={"max_points": 1}))
    assert pane["content"]["data"][0]["x"] == [0, 1, None]
    assert pane["content"]["data"][0]["y"] == [0, 1, None]


def test_oversized_rolling_batch_then_empty_batch():
    pane = window(window_args(data=[plot_data(x=[0], y=[0])], opts={"max_points": 2}))
    for batch in ([1, 2, 3, 4, 5], []):
        before = copy.deepcopy(pane)
        args = dict(append_args(), data=[dict(type="scatter", x=batch[:], y=batch[:])])
        pane, ops = UpdateHandler.update_packet(pane, args, 500, 50, 4, 4)
        assert pane["content"]["data"][0]["x"] == [4, 5]
        assert jsonpatch.apply_patch(before, ops) == pane
        assert bool(ops) == bool(batch)


@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize("labels", [["a", "b", "c"], "shared"])
def test_rolling_implicit_axis_keeps_coordinates_and_hover_labels(axis, labels):
    values = "y" if axis == "x" else "x"
    trace = {
        "type": "scatter",
        values: [1, 2, 3],
        axis + "0": 10,
        "d" + axis: 2,
        "hovertext": copy.copy(labels),
    }
    pane = window(window_args(data=[trace]))
    before = copy.deepcopy(pane)
    pane, ops = UpdateHandler.update_packet(
        pane, {"opts": {"max_points": 2}}, 500, 50, 4, 4
    )
    assert trace[values] == [2, 3]
    assert trace[axis + "0"] == 12
    assert trace["hovertext"] == (["b", "c"] if isinstance(labels, list) else "shared")
    assert jsonpatch.apply_patch(before, ops) == pane


def test_rolling_limit_keeps_plotted_pairs_and_customdata():
    trace = plot_data(x=[0, 1, 2, 3], y=[10, 11, 12])
    trace["customdata"] = ["a", "b", "c"]
    pane = window(window_args(data=[trace], opts={"max_points": 2}))
    assert (trace["x"], trace["y"], trace["customdata"]) == (
        [1, 2],
        [11, 12],
        ["b", "c"],
    )
    before = copy.deepcopy(pane)
    pane, ops = UpdateHandler.update_packet(
        pane,
        dict(append_args(), data=[dict(type="scatter", x=[3, 4], y=[13])]),
        500,
        50,
        4,
        4,
    )
    assert (trace["x"], trace["y"], trace["customdata"]) == ([2, 3], [12, 13], ["c"])
    assert jsonpatch.apply_patch(before, ops) == pane


def test_rolling_implicit_zero_step_uses_plotly_unit_step():
    trace = dict(type="scatter", y=[1, 2, 3], x0=10, dx=0)
    window(window_args(data=[trace], opts={"max_points": 2}))
    assert trace == dict(type="scatter", y=[2, 3], x0=11, dx=0)


def test_rolling_limit_trims_multicategory_samples_within_rows():
    trace = plot_data(
        x=[["A", "A", "B", "B"], ["a", "b", "c", "d"]], y=[10, 11, 12, 13]
    )
    pane = window(window_args(data=[trace]))
    before = copy.deepcopy(pane)
    pane, ops = UpdateHandler.update_packet(
        pane, {"opts": {"max_points": 2}}, 500, 50, 4, 4
    )
    assert trace["x"] == [["B", "B"], ["c", "d"]]
    assert trace["y"] == [12, 13]
    assert jsonpatch.apply_patch(before, ops) == pane


@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize("general_path", [False, True])
@pytest.mark.parametrize("limit", [None, 3])
@pytest.mark.parametrize("sample_count", [2, 3])
def test_multicategory_append_keeps_levels_and_per_point_values(
    axis, general_path, limit, sample_count
):
    other_axis = "y" if axis == "x" else "x"
    trace = plot_data(x=[10, 11, 12], y=[10, 11, 12])
    trace[axis] = [["A", "A", "B"], ["a", "b", "c"]]
    trace["text"] = ["first", "second", "third"]
    trace["error_" + other_axis] = {"type": "data", "array": [1, 2, 3]}
    pane = window(window_args(data=[trace], opts={"max_points": limit}))
    before = copy.deepcopy(pane)
    values = [13, 14, 15][:sample_count]
    levels = [["B", "C", "C"][:sample_count], ["d", "e", "f"][:sample_count]]
    labels = ["fourth", "fifth", "sixth"][:sample_count]
    errors = [4, 5, 6][:sample_count]
    incoming = plot_data(x=values[:], y=values[:])
    incoming[axis] = levels
    incoming["text"] = labels
    incoming["error_" + other_axis] = {"array": errors}
    args = dict(append_args(), data=[incoming])
    if general_path:
        args["opts"] = {"title": "new title"}
    assert UpdateHandler.appendable(pane, args) is (not general_path)
    pane, ops = UpdateHandler.update_packet(pane, args, *CAPS)
    actual = pane["content"]["data"][0]
    expected = [["A", "A", "B"] + levels[0], ["a", "b", "c"] + levels[1]]
    expected_values = [10, 11, 12] + values
    expected_text = ["first", "second", "third"] + labels
    expected_errors = [1, 2, 3] + errors
    if limit:
        expected = [row[-limit:] for row in expected]
        expected_values = expected_values[-limit:]
        expected_text = expected_text[-limit:]
        expected_errors = expected_errors[-limit:]
    assert actual[axis] == expected
    assert actual[other_axis] == expected_values
    assert actual["text"] == expected_text
    assert actual["error_" + other_axis]["array"] == expected_errors
    assert jsonpatch.apply_patch(before, ops) == pane


@pytest.mark.parametrize(
    "bad_axis",
    [
        ["single", "level"],
        [["one"], ["two"], ["three"]],
        [["one"], ["two", "extra"]],
        [["one", "extra"], ["two", "extra"]],
    ],
)
@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize("general_path", [False, True])
def test_multicategory_append_rejects_invalid_shape_before_mutating_traces(
    bad_axis, axis, general_path
):
    trace = plot_data(x=[1], y=[1])
    trace[axis] = [["A"], ["a"]]
    pane = window(window_args(data=[copy.deepcopy(trace), copy.deepcopy(trace)]))
    before = copy.deepcopy(pane)
    valid = plot_data(x=[2], y=[2])
    valid[axis] = [["B"], ["b"]]
    invalid = plot_data(x=[3], y=[3])
    invalid[axis] = bad_axis
    args = dict(append_args(), data=[valid, invalid])
    if general_path:
        args["opts"] = {"title": "new title"}
    with pytest.raises(HTTPError, match="multicategory"):
        UpdateHandler.update_packet(pane, args, *CAPS)
    assert pane == before


@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize("general_path", [False, True])
def test_append_rejects_mixed_coordinate_rows(axis, general_path):
    pane = window(window_args(data=[plot_data(x=[1], y=[1])]))
    before = copy.deepcopy(pane)
    incoming = plot_data(x=[2, 3], y=[2, 3])
    incoming[axis] = [["A"], "B"]
    args = dict(append_args(), data=[incoming])
    if general_path:
        args["opts"] = {"title": "changed"}
    with pytest.raises(HTTPError, match="multicategory"):
        UpdateHandler.update_packet(pane, args, *CAPS)
    assert pane == before


@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize("general_path", [False, True])
def test_all_missing_multicategory_append_adds_no_points(axis, general_path):
    trace = plot_data(x=[1], y=[1])
    trace[axis] = [["A"], ["a"]]
    pane = window(window_args(data=[trace]))
    before = copy.deepcopy(pane)
    incoming = plot_data(x=[2, 3], y=[2, 3])
    incoming[axis] = [[None, None], [None, None]]
    args = dict(append_args(), data=[incoming])
    if general_path:
        args["opts"] = {"title": "changed"}
    pane, ops = UpdateHandler.update_packet(pane, args, *CAPS)
    assert pane["content"]["data"] == before["content"]["data"]
    assert jsonpatch.apply_patch(before, ops) == pane
    if not general_path:
        assert ops == []
        assert pane == before


@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize("general_path", [False, True])
def test_empty_trace_can_acquire_multicategory_levels(axis, general_path):
    trace = plot_data(x=[], y=[])
    pane = window(window_args(data=[trace]))
    before = copy.deepcopy(pane)
    incoming = plot_data(x=[2, 3], y=[2, 3])
    incoming[axis] = [["A", "B"], ["a", "b"]]
    args = dict(append_args(), data=[incoming])
    if general_path:
        args["opts"] = {"title": "changed"}
    pane, ops = UpdateHandler.update_packet(pane, args, *CAPS)
    assert pane["content"]["data"][0][axis] == incoming[axis]
    assert jsonpatch.apply_patch(before, ops) == pane


@pytest.mark.parametrize("bad", [False, True])
@pytest.mark.parametrize("stored_null", [False, True])
@pytest.mark.parametrize("incoming_null", [False, True])
def test_implicit_x_multicategory_y_append(bad, stored_null, incoming_null):
    trace = plot_data(x=[1], y=[["A"], ["a"]])
    del trace["x"]
    if stored_null:
        trace["x"] = None
    trace.update(x0=10, dx=2)
    pane = window(window_args(data=[trace]))
    before = copy.deepcopy(pane)
    incoming = plot_data(x=[2], y=[["B"], ["b"]])
    del incoming["x"]
    if incoming_null:
        incoming["x"] = None
    if bad:
        incoming["y"] = [["B"], ["b", "extra"]]
    args = dict(append_args(), data=[incoming])
    if bad:
        with pytest.raises(HTTPError, match="multicategory"):
            UpdateHandler.update_packet(pane, args, *CAPS)
        assert pane == before
    else:
        pane, ops = UpdateHandler.update_packet(pane, args, *CAPS)
        actual = pane["content"]["data"][0]
        assert actual["y"] == [["A", "B"], ["a", "b"]]
        assert actual.get("x") is None
        assert ("x" in actual) is stored_null
        assert (actual["x0"], actual["dx"]) == (10, 2)
        assert jsonpatch.apply_patch(before, ops) == pane


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("explicit_null", [False, True])
def test_implicit_x_append_preserves_missing_y_positions(nested, explicit_null):
    trace = {
        "type": "scatter",
        "y": [["A"], ["a"]] if nested else [10],
        "x0": 10,
        "dx": 2,
    }
    if explicit_null:
        trace["x"] = None
    pane = window(window_args(data=[trace]))
    for values in ([[None], [None]], [["B"], ["b"]]) if nested else ([None], [30]):
        before = copy.deepcopy(pane)
        incoming = {"type": "scatter", "y": values}
        if explicit_null:
            incoming["x"] = None
        pane, ops = UpdateHandler.update_packet(
            pane, dict(append_args(), data=[incoming]), *CAPS
        )
        assert jsonpatch.apply_patch(before, ops) == pane
    actual = pane["content"]["data"][0]
    assert actual["y"] == (
        [["A", None, "B"], ["a", None, "b"]] if nested else [10, None, 30]
    )
    assert actual["x0"] == 10 and actual["dx"] == 2


@pytest.mark.parametrize(
    "trace",
    [
        plot_data(x=[["A"], "b"], y=[10]),
        plot_data(x=[["A"], ["a", "b"]], y=[10]),
        plot_data(x=[["A", "B"], ["a", "b"]], y=[10]),
        plot_data(x=[["A"], ["a"]], y=7),
        {"type": "scatter3d", "x": [["A"], ["a"]], "y": [10]},
    ],
)
def test_new_multicategory_trace_rejects_invalid_coordinates(trace):
    with pytest.raises(HTTPError, match="multicategory"):
        window(window_args(data=[trace]))
    pane = window(window_args(data=[plot_data(x=[1], y=[1])]))
    before = copy.deepcopy(pane)
    args = dict(append_args(), data=[trace], name="new-category-trace")
    with pytest.raises(HTTPError, match="multicategory"):
        UpdateHandler.update_packet(pane, args, *CAPS)
    assert pane == before
    handler = FakeHandler()
    with pytest.raises(HTTPError, match="multicategory"):
        UpdateHandler.wrap_func(handler, dict(append_args(eid="invalid"), data=[trace]))
    assert "invalid" not in handler.state


def test_rolling_limit_trims_every_per_point_attribute():
    trace = plot_data(x=[0, 1, 2], y=[0, 1, 2])
    trace.update(
        textposition=["top center", "bottom center", "middle right"],
        hovertemplate=["h0", "h1", "h2"],
        textfont={"size": [8, 9, 10], "family": "serif"},
        marker={
            "symbol": ["circle", "square", "x"],
            "opacity": 0.5,
            "line": {"width": [1, 2, 3]},
        },
    )
    pane = window(window_args(data=[trace]))
    before = copy.deepcopy(pane)
    pane, ops = UpdateHandler.update_packet(
        pane, {"opts": {"max_points": 2}}, 500, 50, 4, 4
    )
    assert trace["textposition"] == ["bottom center", "middle right"]
    assert trace["hovertemplate"] == ["h1", "h2"]
    assert trace["textfont"] == {"size": [9, 10], "family": "serif"}
    assert trace["marker"] == {
        "symbol": ["square", "x"],
        "opacity": 0.5,
        "line": {"width": [2, 3]},
    }
    assert jsonpatch.apply_patch(before, ops) == pane


def test_rolling_limit_rebases_selected_point_indices():
    trace = plot_data(x=[0, 1, 2, 3], y=[0, 1, 2, 3])
    trace["selectedpoints"] = [0, 1, 3]
    pane = window(window_args(data=[trace]))
    before = copy.deepcopy(pane)
    pane, ops = UpdateHandler.update_packet(
        pane, {"opts": {"max_points": 2}}, 500, 50, 4, 4
    )
    assert trace["x"] == [2, 3]
    assert trace["selectedpoints"] == [1]
    assert jsonpatch.apply_patch(before, ops) == pane


def labelled_pane(text=None, size=None, n_points=2):
    """A scatter pane with the given labels and marker sizes."""
    pane = plot_pane(n_points=n_points)
    trace = pane["content"]["data"][0]
    if text is not None:
        trace["text"] = text
    if size is not None:
        trace["marker"] = {"size": size}
    return pane


def labelled_args(text=None, size=None, **extra):
    """An update of two points with the given labels and marker sizes."""
    args = trace_append_args(n_points=2, **extra)
    if text is not None:
        args["data"][0]["text"] = text
    if size is not None:
        args["data"][0]["marker"] = {"size": size}
    return args


@pytest.mark.parametrize(
    "old, new, expected, fast",
    [
        (["a", "b"], ["c", "d"], ["a", "b", "c", "d"], True),
        (["a", "b"], "c", ["a", "b", "c", "c"], True),
        (["a", "b"], None, ["a", "b", "", ""], True),
        (["a", "b"], ["c"], ["a", "b", "c", ""], True),
        ("a", "c", "a", True),
        (None, ["c", "d"], ["", "", "c", "d"], False),
        ("a", ["c", "d"], ["a", "a", "c", "d"], False),
        (["a"], ["c", "d"], ["a", "", "c", "d"], False),
        (["a", "b", "extra"], ["c", "d"], ["a", "b", "c", "d"], False),
    ],
)
def test_append_keeps_text_labels_in_step_with_points(old, new, expected, fast):
    pane, args = labelled_pane(text=old), labelled_args(text=new)
    assert UpdateHandler.appendable(pane, args) is fast
    assert_patches_agree(pane, args)
    pane, _ = UpdateHandler.update_packet(pane, args, *CAPS)
    assert pane["content"]["data"][0]["text"] == expected


@pytest.mark.parametrize(
    "old, new, expected, fast",
    [
        ([5, 10], [20, 30], [5, 10, 20, 30], True),
        ([5, 10], 20, [5, 10, 20, 20], True),
        ([5, 10], None, [5, 10, 6, 6], True),
        ([5, 10], [20], [5, 10, 20, 6], True),
        (10, 20, 10, True),
        (10, [20, 30], [10, 10, 20, 30], False),
        (None, [20, 30], [6, 6, 20, 30], False),
    ],
)
def test_append_keeps_marker_sizes_in_step_with_points(old, new, expected, fast):
    pane, args = labelled_pane(size=old), labelled_args(size=new)
    assert UpdateHandler.appendable(pane, args) is fast
    assert_patches_agree(pane, args)
    pane, _ = UpdateHandler.update_packet(pane, args, *CAPS)
    assert pane["content"]["data"][0]["marker"]["size"] == expected


def test_labels_realign_after_an_append_without_any():
    pane = labelled_pane(text=["a", "b"])
    pane, _ = UpdateHandler.update_packet(pane, labelled_args(), *CAPS)
    pane, _ = UpdateHandler.update_packet(pane, labelled_args(text=["e", "f"]), *CAPS)
    assert pane["content"]["data"][0]["text"] == ["a", "b", "", "", "e", "f"]


def test_replace_swaps_labels_and_sizes():
    pane = labelled_pane(text=["a", "b"], size=[5, 10])
    args = labelled_args(text=["c", "d"], size=[20, 30], append=False)
    assert_patches_agree(pane, args)
    pane, _ = UpdateHandler.update_packet(pane, args, *CAPS)
    trace = pane["content"]["data"][0]
    assert trace["text"] == ["c", "d"]
    assert trace["marker"]["size"] == [20, 30]


def test_replace_pads_short_labels_and_sizes():
    pane = labelled_pane()
    args = labelled_args(text=["c"], size=[20], append=False)
    pane, _ = UpdateHandler.update_packet(pane, args, *CAPS)
    trace = pane["content"]["data"][0]
    assert trace["text"] == ["c", ""]
    assert trace["marker"]["size"] == [20, 6]


def test_replace_of_the_same_points_keeps_labels_and_sizes_not_resent():
    pane = labelled_pane(text=["a", "b"], size=[5, 10])
    args = labelled_args(size=10, append=False)
    pane, _ = UpdateHandler.update_packet(pane, args, *CAPS)
    trace = pane["content"]["data"][0]
    assert trace["text"] == ["a", "b"]
    assert trace["marker"]["size"] == [5, 10]


@pytest.mark.parametrize("size, marker", [(10, {"size": 10}), (None, {})])
def test_replace_with_another_point_count_drops_old_labels_and_sizes(size, marker):
    pane = labelled_pane(text=["a", "b", "c"], size=[5, 10, 15], n_points=3)
    before = copy.deepcopy(pane)
    args = labelled_args(size=size, append=False)
    pane, ops = UpdateHandler.update_packet(pane, args, *CAPS)
    trace = pane["content"]["data"][0]
    assert "text" not in trace
    assert trace["marker"] == marker
    assert jsonpatch.apply_patch(before, ops) == pane


def test_replace_counts_multicategory_points_within_a_row():
    pane = labelled_pane(text=["a", "b"])
    args = labelled_args(text=["c", "d", "e"], append=False)
    args["data"][0].update(x=[["A", "A", "B"], ["p", "q", "r"]], y=[1, 2, 3])
    pane, _ = UpdateHandler.update_packet(pane, args, *CAPS)
    assert pane["content"]["data"][0]["text"] == ["c", "d", "e"]


@pytest.mark.parametrize(
    "append, bad",
    [
        (True, "missing-y"),
        (True, "null-y"),
        (True, "null-color"),
        (False, "missing-y"),
    ],
)
def test_a_failed_update_leaves_the_pane_untouched(append, bad):
    pane = plot_pane(traces=2, marker=True, n_points=2)
    for trace in pane["content"]["data"]:
        trace["text"] = ["a", "b"]
    args = trace_append_args(traces=2, marker=True, n_points=2, append=append)
    for trace in args["data"]:
        trace["text"] = ["c", "d"]
    last = args["data"][1]
    if bad == "missing-y":
        del last["y"]
    elif bad == "null-y":
        last["y"] = None
    else:
        last["marker"] = {"color": None}
    before = copy.deepcopy(pane)
    expected_error = HTTPError if bad == "null-color" else (KeyError, TypeError)
    with pytest.raises(expected_error) as error:
        UpdateHandler.update_packet(pane, args, *CAPS)
    if bad == "null-color":
        assert error.value.status_code == 400
    assert pane == before


def test_rolling_limit_keeps_appended_labels_and_sizes_aligned():
    pane = labelled_pane(text=["a", "b"], size=[5, 10])
    pane["max_points"] = 3
    before = copy.deepcopy(pane)
    args = labelled_args(text=["c", "d"], size=[20, 30])
    pane, ops = UpdateHandler.update_packet(pane, args, *CAPS)
    trace = pane["content"]["data"][0]
    assert trace["text"] == ["b", "c", "d"]
    assert trace["marker"]["size"] == [10, 20, 30]
    assert jsonpatch.apply_patch(before, ops) == pane


@pytest.mark.parametrize("append", [True, False])
@pytest.mark.parametrize(
    "current, sent, explicit, expected",
    [
        ("markers", "markers+text", [], "markers+text"),
        ("lines", "markers+text", [], "lines+text"),
        (None, "markers+text", [], "markers+text"),
        ("markers", "text", ["mode"], "text"),
        ("markers+text", "markers", [], "markers+text"),
        ("markers", "lines", [], "markers"),
    ],
)
def test_first_labels_update_the_display_mode(
    append, current, sent, explicit, expected
):
    pane = plot_pane(n_points=2)
    pane["content"]["data"][0]["mode"] = current
    args = labelled_args(text=["c", "d"], append=append, explicit_opts=explicit)
    args["data"][0]["mode"] = sent
    assert_patches_agree(pane, args)
    pane, _ = UpdateHandler.update_packet(pane, args, *CAPS)
    assert pane["content"]["data"][0]["mode"] == expected


def test_labels_hidden_by_the_mode_stay_hidden_on_a_later_append():
    pane = labelled_pane(text=["a", "b"])
    pane["content"]["data"][0]["mode"] = "markers"
    args = labelled_args(text=["c", "d"])
    args["data"][0]["mode"] = "markers+text"
    pane, _ = UpdateHandler.update_packet(pane, args, *CAPS)
    assert pane["content"]["data"][0]["mode"] == "markers"


@pytest.mark.parametrize(
    "append, old, new, expected",
    [
        (False, [5, 10], 30, 30),
        (False, [5, 10], 10, 10),
        (False, 10, 30, 30),
        (True, [5, 10], 30, [5, 10, 30, 30]),
        (True, 10, 30, [10, 10, 30, 30]),
        (True, 10, 10, 10),
    ],
)
def test_an_explicit_marker_size_is_applied(append, old, new, expected):
    pane = labelled_pane(size=old)
    args = labelled_args(size=new, append=append, explicit_opts=["markersize"])
    assert_patches_agree(pane, args)
    pane, _ = UpdateHandler.update_packet(pane, args, *CAPS)
    assert pane["content"]["data"][0]["marker"]["size"] == expected


def test_replace_counts_points_on_an_implicit_x_axis():
    pane = labelled_pane(text=["a", "b"], size=[5, 10])
    trace = pane["content"]["data"][0]
    del trace["x"]
    trace.update(x0=10, dx=2)
    pane, _ = UpdateHandler.update_packet(pane, labelled_args(append=False), *CAPS)
    trace = pane["content"]["data"][0]
    assert trace["text"] == ["a", "b"]
    assert trace["marker"]["size"] == [5, 10]


@pytest.mark.parametrize(
    "text, size, kept_text, kept_size",
    [
        (["a"], [5], ["a", ""], [5, 6]),
        (["a", "b", "extra"], [5, 10, 15], ["a", "b"], [5, 10]),
    ],
)
def test_replace_realigns_kept_labels_and_sizes(text, size, kept_text, kept_size):
    pane = labelled_pane(text=text, size=size)
    pane, _ = UpdateHandler.update_packet(pane, labelled_args(append=False), *CAPS)
    trace = pane["content"]["data"][0]
    assert trace["text"] == kept_text
    assert trace["marker"]["size"] == kept_size


@pytest.mark.parametrize("append", [True, False])
@pytest.mark.parametrize(
    "old, new, expected",
    [
        ({"color": "#0000ff"}, {"color": "#ff0000"}, {"color": "#ff0000"}),
        ({"dash": "solid"}, {"dash": "dot"}, {"dash": "dot"}),
        (None, {"color": "#ff0000"}, {"color": "#ff0000"}),
        (
            {"color": "#0000ff", "dash": "dash", "width": 3},
            {"color": "#ff0000"},
            {"color": "#ff0000", "dash": "dash", "width": 3},
        ),
    ],
)
def test_an_update_restyles_the_line(append, old, new, expected):
    pane = plot_pane(traces=2, names=["train", "val"])
    trace, other = pane["content"]["data"]
    if old is not None:
        trace["line"] = dict(old)
    other["line"] = {"color": "#00ff00"}
    args = trace_append_args(name="train", append=append)
    args["data"][0]["line"] = new
    assert not UpdateHandler.appendable(pane, args)
    assert_patches_agree(pane, args)
    pane, _ = UpdateHandler.update_packet(pane, args, *CAPS)
    trace, other = pane["content"]["data"]
    assert trace["line"] == expected
    assert other["line"] == {"color": "#00ff00"}


@pytest.mark.parametrize("line", [None, {}, {"color": "#0000ff", "dash": "dash"}])
def test_an_append_that_keeps_the_line_style_takes_the_fast_path(line):
    pane = plot_pane()
    pane["content"]["data"][0]["line"] = {"color": "#0000ff", "dash": "dash"}
    args = trace_append_args()
    if line is not None:
        args["data"][0]["line"] = line
    assert UpdateHandler.appendable(pane, args)
    assert_patches_agree(pane, args)
    pane, _ = UpdateHandler.update_packet(pane, args, *CAPS)
    assert pane["content"]["data"][0]["line"] == {"color": "#0000ff", "dash": "dash"}
