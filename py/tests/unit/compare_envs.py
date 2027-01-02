#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Environment comparison -- ``server_utils.compare_envs``.

Comparing environments merges several envs into one synthetic env and pushes it
down a subscriber socket. The merge is driven entirely by pane ``title``: panes
sharing a title across envs are combined into a single pane, everything else is
dropped, and a legend maps each env to the label its traces were renamed with.
Text cannot be merged, so each env's text pane is shown on its own instead.

The function writes to a socket instead of returning, so every assertion here
reads ``FakeSocket.sent``. Two rules are easy to break and are pinned
deliberately: the base env is deep-copied before it is rewritten (a shallow
merge would corrupt live server state), and an image pane only enters the
comparison when the *first* env carries it.
"""

import base64
import copy
import io

import pytest
from PIL import Image

from visdom.data_model.json_store import JSONStore
from visdom.utils.server_utils import (
    LazyEnvData,
    MAX_ENV_NAME_LEN,
    compare_envs,
)

from testutils.payloads import env_payload

pytestmark = pytest.mark.unit


def _plot_pane(wid, title, names=("loss",), i=0):
    """Plot pane whose traces carry ``names`` (a ``None`` name means unnamed)."""
    data = []
    for name in names:
        trace = {"type": "scatter", "x": [1, 2], "y": [3, 4]}
        if name is not None:
            trace["name"] = name
        data.append(trace)
    return {
        "command": "window",
        "id": wid,
        "title": title,
        "type": "plot",
        "i": i,
        "content": {"data": data, "layout": {"title": title}},
    }


def _png_src(level):
    """Data URI of a 1x1 grayscale PNG, distinct for each ``level``."""
    buf = io.BytesIO()
    Image.new("L", (1, 1), level).save(buf, format="PNG")
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return "data:image/png;base64," + encoded


def _image_pane(wid, title, caption=None, i=0, src="data:image/png;base64,iVBOR"):
    return {
        "command": "window",
        "id": wid,
        "title": title,
        "type": "image",
        "i": i,
        "content": {"src": src, "caption": caption},
    }


def _text_pane(wid, title, i=0):
    return {
        "command": "window",
        "id": wid,
        "title": title,
        "type": "text",
        "i": i,
        "content": "hello",
    }


def _env(*panes):
    return env_payload(jsons={pane["id"]: pane for pane in panes})


def _windows(socket):
    """Pane messages only -- the reload/layout commands filtered out."""
    return [
        msg
        for msg in socket.sent
        if isinstance(msg, dict) and msg.get("command") == "window"
    ]


def _titles(socket):
    return [win.get("title") for win in _windows(socket)]


def _by_title(socket, title):
    for win in _windows(socket):
        if win.get("title") == title:
            return win
    return None


def _legend(socket):
    return _by_title(socket, "compare_legend")


def _trace_names(win):
    return [trace.get("name") for trace in win["content"]["data"]]


def test_named_trace_validation_scales_with_input_not_merged_output(
    fake_socket, store, monkeypatch
):
    from visdom.utils import server_utils

    env_count, trace_count = 50, 5
    names = tuple(f"metric-{i}" for i in range(trace_count))
    state = {
        f"env-{i}": _env(_plot_pane("w", "loss", names=names)) for i in range(env_count)
    }
    before = copy.deepcopy(state)
    original = server_utils._is_named_trace
    checks = 0

    def counted(trace):
        nonlocal checks
        checks += 1
        return original(trace)

    monkeypatch.setattr(server_utils, "_is_named_trace", counted)
    compare_envs(state, list(state), fake_socket, store)
    result = _by_title(fake_socket, "loss")
    assert _trace_names(result) == [f"{eid}_{name}" for eid in state for name in names]
    assert state == before
    assert checks <= 2 * env_count * trace_count


@pytest.mark.parametrize("missing_at", [0, 4])
def test_invalid_base_validation_is_not_repeated(
    fake_socket, store, monkeypatch, missing_at
):
    from visdom.utils import server_utils

    names = [f"metric-{i}" for i in range(5)]
    names[missing_at] = None
    state = {"base": _env(_plot_pane("w", "loss", names=names))}
    state.update({f"run-{i}": _env(_plot_pane("w", "loss")) for i in range(50)})
    original = server_utils._is_named_trace
    checks = 0

    def counted(trace):
        nonlocal checks
        checks += 1
        return original(trace)

    monkeypatch.setattr(server_utils, "_is_named_trace", counted)
    compare_envs(state, list(state), fake_socket, store)
    assert _by_title(fake_socket, "loss") is None
    assert checks <= len(names)


def test_validation_cache_is_per_plot_and_per_comparison(fake_socket, store):
    state = {
        "a": _env(
            _plot_pane("good", "loss"), _plot_pane("bad", "accuracy", names=(None,))
        ),
        "b": _env(_plot_pane("good", "loss"), _plot_pane("bad", "accuracy")),
    }
    compare_envs(state, list(state), fake_socket, store)
    assert _by_title(fake_socket, "loss") is not None
    assert _by_title(fake_socket, "accuracy") is None
    fake_socket.messages.clear()
    state["a"]["jsons"]["good"]["content"]["data"][0].pop("name")
    state["a"]["jsons"]["bad"]["content"]["data"][0]["name"] = "accuracy"
    compare_envs(state, list(state), fake_socket, store)
    assert _by_title(fake_socket, "loss") is None
    assert _trace_names(_by_title(fake_socket, "accuracy")) == ["a_accuracy", "b_loss"]


# -- Envs that cannot be compared --------------------------------------------


def test_no_known_env_sends_only_a_layout(fake_socket, store):
    """Nothing to compare is a layout refresh, not an error or a legend."""
    compare_envs({}, ["ghost-a", "ghost-b"], fake_socket, store)
    assert fake_socket.commands() == ["layout"]
    assert fake_socket.eid == ["ghost-a", "ghost-b"]


def test_unknown_envs_are_dropped_and_the_rest_compared(fake_socket, store):
    """A missing env is skipped; the envs that do exist still compare."""
    state = {
        "a": _env(_plot_pane("w1", "loss")),
        "b": _env(_plot_pane("w2", "loss")),
    }
    compare_envs(state, ["a", "ghost", "b"], fake_socket, store)
    assert _by_title(fake_socket, "loss") is not None


def test_repeated_environment_ids_contribute_each_trace_once(fake_socket, store):
    first, second = _png_src(10), _png_src(20)
    state = {
        "a": _env(
            _plot_pane("w1", "loss"),
            _image_pane("i1", "sample", caption="first", src=first),
        ),
        "b": _env(
            _plot_pane("w2", "loss"),
            _image_pane("i2", "sample", caption="second", src=second),
        ),
    }
    eids = ["a", "b", "a"]
    original_eids = eids.copy()

    compare_envs(state, eids, fake_socket, store)

    assert _trace_names(_by_title(fake_socket, "loss")) == ["a_loss", "b_loss"]
    images = _by_title(fake_socket, "sample")
    assert images["type"] == "image_compare"
    assert images["content"] == [
        {"src": first, "caption": "a_first"},
        {"src": second, "caption": "b_second"},
    ]
    assert eids == original_eids
    assert fake_socket.eid == original_eids


def test_repeating_only_one_environment_does_not_create_a_comparison(
    fake_socket, store
):
    state = {"a": _env(_plot_pane("w1", "loss"), _image_pane("i1", "sample"))}

    compare_envs(state, ["a", "a"], fake_socket, store)

    assert _by_title(fake_socket, "loss") is None
    assert _by_title(fake_socket, "sample") is None


def test_an_env_only_on_disk_is_loaded_and_cached(fake_socket, store):
    """A comparison reaches through the store, and keeps what it read."""
    store.save_env("saved", _env(_plot_pane("w1", "loss")))
    state = {"live": _env(_plot_pane("w2", "loss"))}
    compare_envs(state, ["live", "saved"], fake_socket, store)
    assert "saved" in state
    assert _trace_names(_by_title(fake_socket, "loss")) == ["live_loss", "saved_loss"]


def test_a_cold_base_env_is_parsed_once(fake_socket, store, monkeypatch):
    """The base env is materialised and then copied, not copied and then read.

    Deep-copying a cold ``LazyEnvData`` handed back a second cold env holding a
    store of its own, so the file was parsed twice: once when the copy was
    first read, and once by the merge loop reading the original. Copying the
    env's data instead reads it once, and that read is one the loop below was
    going to do anyway. ``load_env`` is counted on the class rather than on the
    instance precisely so the copy's own store is counted too.
    """
    store.save_env("base", _env(_plot_pane("w1", "loss")))
    reads = []
    load_env = JSONStore.load_env

    def counting_load_env(self, eid):
        reads.append(eid)
        return load_env(self, eid)

    monkeypatch.setattr(JSONStore, "load_env", counting_load_env)
    state = {
        "base": LazyEnvData(store, "base"),
        "other": _env(_plot_pane("w2", "loss")),
    }

    compare_envs(state, ["base", "other"], fake_socket, store)

    assert reads == ["base"]
    assert _trace_names(_by_title(fake_socket, "loss")) == ["base_loss", "other_loss"]


# -- Env numbering ------------------------------------------------------------


def test_short_env_ids_are_used_verbatim(fake_socket, store):
    state = {"alpha": _env(_plot_pane("w1", "loss"))}
    compare_envs(state, ["alpha"], fake_socket, store)
    assert "alpha" in _legend(fake_socket)["content"]


def test_an_id_at_the_length_limit_still_reads_as_a_name(fake_socket, store):
    """The switch is ``<=`` -- exactly ``MAX_ENV_NAME_LEN`` keeps the name."""
    eid = "e" * MAX_ENV_NAME_LEN
    state = {eid: _env(_plot_pane("w1", "loss")), "b": _env(_plot_pane("w2", "loss"))}
    compare_envs(state, [eid, "b"], fake_socket, store)
    assert _trace_names(_by_title(fake_socket, "loss")) == [
        "{}_loss".format(eid),
        "b_loss",
    ]


def test_one_long_id_switches_every_env_to_an_index(fake_socket, store):
    """Numbering is all-or-nothing: one long id renames every trace to an index."""
    long_eid = "e" * (MAX_ENV_NAME_LEN + 1)
    state = {
        long_eid: _env(_plot_pane("w1", "loss")),
        "b": _env(_plot_pane("w2", "loss")),
    }
    compare_envs(state, [long_eid, "b"], fake_socket, store)
    assert _trace_names(_by_title(fake_socket, "loss")) == ["0_loss", "1_loss"]


def test_indices_follow_the_requested_order_not_the_sorted_one(fake_socket, store):
    long_eid = "z" * (MAX_ENV_NAME_LEN + 1)
    state = {
        long_eid: _env(_plot_pane("w1", "loss")),
        "a": _env(_plot_pane("w2", "loss")),
    }
    compare_envs(state, ["a", long_eid], fake_socket, store)
    assert _trace_names(_by_title(fake_socket, "loss")) == ["0_loss", "1_loss"]


# -- The base env is not mutated ---------------------------------------------


def test_the_source_env_survives_the_comparison(fake_socket, store):
    """The merge rewrites a deep copy; live server state must be untouched."""
    state = {
        "a": _env(_plot_pane("w1", "loss")),
        "b": _env(_plot_pane("w2", "loss")),
    }
    before = copy.deepcopy(state)
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert state == before


def test_comparing_an_env_with_itself_does_not_alias_its_panes(fake_socket, store):
    state = {"a": _env(_plot_pane("w1", "loss"))}
    compare_envs(state, ["a", "a"], fake_socket, store)
    assert _trace_names(state["a"]["jsons"]["w1"]) == ["loss"]


# -- Plot merging -------------------------------------------------------------


def test_matching_titles_merge_into_one_pane(fake_socket, store):
    state = {
        "a": _env(_plot_pane("w1", "loss")),
        "b": _env(_plot_pane("w2", "loss")),
    }
    compare_envs(state, ["a", "b"], fake_socket, store)
    merged = _by_title(fake_socket, "loss")
    assert _trace_names(merged) == ["a_loss", "b_loss"]
    assert merged["has_compare"] is True
    assert merged["content"]["layout"]["showlegend"] is True


def test_the_merged_pane_keeps_its_id_and_gets_a_fresh_content_id(fake_socket, store):
    """The frontend redraws off ``contentID``, so the merge has to restamp it."""
    original = _plot_pane("w1", "loss")
    state = {"a": _env(original), "b": _env(_plot_pane("w1", "loss"))}
    compare_envs(state, ["a", "b"], fake_socket, store)
    merged = _by_title(fake_socket, "loss")
    assert merged["id"] == "w1"
    assert merged["contentID"] != original.get("contentID")


def test_every_trace_of_a_multi_trace_plot_is_renamed(fake_socket, store):
    state = {
        "a": _env(_plot_pane("w1", "loss", names=("train", "val"))),
        "b": _env(_plot_pane("w2", "loss", names=("train", "val"))),
    }
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _trace_names(_by_title(fake_socket, "loss")) == [
        "a_train",
        "a_val",
        "b_train",
        "b_val",
    ]


def test_a_pane_only_one_env_has_is_dropped(fake_socket, store):
    """``has_compare`` prunes anything that is not shared by two envs."""
    state = {
        "a": _env(_plot_pane("w1", "loss"), _plot_pane("w2", "solo")),
        "b": _env(_plot_pane("w3", "loss")),
    }
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "solo") is None
    assert _by_title(fake_socket, "loss") is not None


def test_a_title_only_a_later_env_has_is_dropped(fake_socket, store):
    """Titles are collected from the base env, so a newcomer has nothing to join."""
    state = {"a": _env(_plot_pane("w1", "loss")), "b": _env(_plot_pane("w2", "extra"))}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "extra") is None


def test_unnamed_traces_keep_a_plot_out_of_the_comparison(fake_socket, store):
    """Without a legend name there is nothing to prefix, so the pane is skipped."""
    state = {
        "a": _env(_plot_pane("w1", "loss", names=(None,))),
        "b": _env(_plot_pane("w2", "loss", names=(None,))),
    }
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "loss") is None


def test_a_later_env_with_an_unnamed_trace_clears_has_compare(fake_socket, store):
    """One malformed contributor withdraws the whole pane, rather than half-merging."""
    state = {
        "a": _env(_plot_pane("w1", "loss")),
        "b": _env(_plot_pane("w2", "loss", names=(None,))),
    }
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "loss") is None


def test_a_later_env_with_no_traces_clears_has_compare(fake_socket, store):
    """An empty contributor withdraws the pane instead of half-merging it."""
    state = {
        "a": _env(_plot_pane("w1", "loss")),
        "b": _env(_plot_pane("w2", "loss", names=())),
    }
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "loss") is None


def test_a_later_env_without_a_data_key_is_skipped(fake_socket, store):
    """A contributor whose content carries no data at all is not a crash."""
    pane = _plot_pane("w2", "loss")
    del pane["content"]["data"]
    state = {"a": _env(_plot_pane("w1", "loss")), "b": _env(pane)}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "loss") is None


def test_an_empty_contributor_does_not_undo_an_earlier_valid_one(fake_socket, store):
    """A comparison already established survives a later empty contributor."""
    state = {
        "a": _env(_plot_pane("w1", "loss")),
        "b": _env(_plot_pane("w2", "loss")),
        "c": _env(_plot_pane("w3", "loss", names=())),
    }
    compare_envs(state, ["a", "b", "c"], fake_socket, store)
    win = _by_title(fake_socket, "loss")
    assert win is not None
    assert _trace_names(win) == ["a_loss", "b_loss"]


def test_an_empty_contributor_does_not_block_a_later_valid_one(fake_socket, store):
    """A pane still compares when a good contributor follows an empty one."""
    state = {
        "a": _env(_plot_pane("w1", "loss")),
        "b": _env(_plot_pane("w2", "loss", names=())),
        "c": _env(_plot_pane("w3", "loss")),
    }
    compare_envs(state, ["a", "b", "c"], fake_socket, store)
    win = _by_title(fake_socket, "loss")
    assert win is not None
    assert _trace_names(win) == ["a_loss", "c_loss"]


def test_a_malformed_contributor_does_not_undo_an_earlier_valid_one(fake_socket, store):
    """An unnamed trace withdraws its own env, not comparisons already made."""
    state = {
        "a": _env(_plot_pane("w1", "loss")),
        "b": _env(_plot_pane("w2", "loss")),
        "c": _env(_plot_pane("w3", "loss", names=(None,))),
    }
    compare_envs(state, ["a", "b", "c"], fake_socket, store)
    win = _by_title(fake_socket, "loss")
    assert win is not None
    assert _trace_names(win) == ["a_loss", "b_loss"]


def test_a_partly_named_contributor_merges_none_of_its_traces(fake_socket, store):
    """A contributor is all-or-nothing: one unnamed trace drops the whole env."""
    state = {
        "a": _env(_plot_pane("w1", "loss")),
        "b": _env(_plot_pane("w2", "loss", names=("good", None))),
        "c": _env(_plot_pane("w3", "loss")),
    }
    compare_envs(state, ["a", "b", "c"], fake_socket, store)
    win = _by_title(fake_socket, "loss")
    assert win is not None
    assert _trace_names(win) == ["a_loss", "c_loss"]


def test_a_contributor_with_a_none_trace_is_skipped(fake_socket, store):
    """A trace list holding None is malformed input, not a crash."""
    pane = _plot_pane("w2", "loss")
    pane["content"]["data"] = [None]
    state = {"a": _env(_plot_pane("w1", "loss")), "b": _env(pane)}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "loss") is None


def test_a_base_pane_with_a_none_trace_is_skipped(fake_socket, store):
    """The same malformed trace list in the base env is also survivable."""
    pane = _plot_pane("w1", "loss")
    pane["content"]["data"] = [None]
    state = {"a": _env(pane), "b": _env(_plot_pane("w2", "loss"))}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "loss") is None


def test_a_contributor_whose_data_is_not_a_list_is_skipped(fake_socket, store):
    """Content that is not a trace list at all is skipped rather than iterated."""
    pane = _plot_pane("w2", "loss")
    pane["content"]["data"] = {"name": "loss"}
    state = {"a": _env(_plot_pane("w1", "loss")), "b": _env(pane)}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "loss") is None


def test_a_base_pane_with_a_none_trace_after_a_valid_one_is_skipped(fake_socket, store):
    """Validation covers every base trace, not just the first."""
    pane = _plot_pane("w1", "loss")
    pane["content"]["data"] = [{"type": "scatter", "name": "loss"}, None]
    state = {"a": _env(pane), "b": _env(_plot_pane("w2", "loss"))}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "loss") is None


def test_a_partly_named_base_pane_is_never_half_renamed(fake_socket, store):
    """A base pane with one unnamed trace withdraws instead of leaking it."""
    pane = _plot_pane("w1", "loss")
    pane["content"]["data"] = [
        {"type": "scatter", "name": "loss"},
        {"type": "scatter"},
    ]
    state = {"a": _env(pane), "b": _env(_plot_pane("w2", "loss"))}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "loss") is None


@pytest.mark.parametrize("content", [[{"name": "x"}], None, "loss"])
def test_a_contributor_whose_content_is_not_a_dict_is_skipped(
    content, fake_socket, store
):
    """Pane content of the wrong shape is skipped, not called .get() on."""
    pane = _plot_pane("w2", "loss")
    pane["content"] = content
    state = {"a": _env(_plot_pane("w1", "loss")), "b": _env(pane)}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "loss") is None


@pytest.mark.parametrize("content", [[{"name": "x"}], None, "loss"])
def test_a_base_pane_whose_content_is_not_a_dict_is_skipped(
    content, fake_socket, store
):
    """The same wrong-shaped content in the base env is also survivable."""
    pane = _plot_pane("w1", "loss")
    pane["content"] = content
    state = {"a": _env(pane), "b": _env(_plot_pane("w2", "loss"))}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "loss") is None


def test_an_image_base_pane_with_non_dict_content_is_skipped(fake_socket, store):
    """The image branch deep-copies base content and reads a caption from it."""
    pane = _image_pane("w1", "shot")
    pane["content"] = ["not", "a", "dict"]
    state = {"a": _env(pane), "b": _env(_image_pane("w2", "shot"))}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "shot") is None


def test_a_malformed_base_image_is_never_marked_initialised(fake_socket, store):
    """A base image we bail on must not look initialised to later envs."""
    pane = _image_pane("w1", "shot")
    pane["content"] = ["not", "a", "dict"]
    state = {
        "a": _env(pane),
        "b": _env(_image_pane("w2", "shot")),
        "c": _env(_image_pane("w3", "shot")),
    }
    compare_envs(state, ["a", "b", "c"], fake_socket, store)
    win = _by_title(fake_socket, "shot")
    assert win is None
    assert pane["content"] == ["not", "a", "dict"]


@pytest.mark.parametrize("layout", ["missing", None, [], "not a dict"])
def test_a_base_plot_without_a_usable_layout_still_compares(layout, fake_socket, store):
    """Layout is optional in Plotly; its absence must not sink the comparison."""
    pane = _plot_pane("w1", "loss")
    if layout == "missing":
        del pane["content"]["layout"]
    else:
        pane["content"]["layout"] = layout
    original = copy.deepcopy(pane)
    state = {"a": _env(pane), "b": _env(_plot_pane("w2", "loss"))}

    compare_envs(state, ["a", "b"], fake_socket, store)

    win = _by_title(fake_socket, "loss")
    assert win is not None
    assert win["content"]["layout"]["showlegend"] is True
    assert _trace_names(win) == ["a_loss", "b_loss"]
    # The merged pane gets a layout; the stored env it came from does not.
    assert pane == original


def test_an_empty_title_is_never_merged(fake_socket, store):
    state = {"a": _env(_plot_pane("w1", "")), "b": _env(_plot_pane("w2", ""))}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _titles(fake_socket) == ["compare_legend"]


def test_panes_without_a_title_are_never_merged(fake_socket, store):
    pane_a = _plot_pane("w1", "loss")
    pane_b = _plot_pane("w2", "loss")
    del pane_a["title"]
    del pane_b["title"]
    state = {"a": _env(pane_a), "b": _env(pane_b)}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _titles(fake_socket) == ["compare_legend"]


def test_a_shared_title_with_different_types_is_not_merged(fake_socket, store):
    """A plot and an image are not comparable even under one title."""
    state = {
        "a": _env(_plot_pane("w1", "shared")),
        "b": _env(_image_pane("w2", "shared")),
    }
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "shared") is None


def test_unsupported_pane_types_are_dropped(fake_socket, store):
    """Only plot, image and text compare; a table never gains ``has_compare``."""
    first, second = _text_pane("w1", "notes"), _text_pane("w2", "notes")
    first["type"] = second["type"] = "table"
    state = {"a": _env(first), "b": _env(second)}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _titles(fake_socket) == ["compare_legend"]


def test_a_contributing_pane_without_content_is_skipped(fake_socket, store):
    pane = _plot_pane("w2", "loss")
    del pane["content"]
    state = {"a": _env(_plot_pane("w1", "loss")), "b": _env(pane)}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "loss") is None


def test_a_base_pane_without_content_is_skipped(fake_socket, store):
    """A pane the merge writes *into* is checked too, not only the ones read.

    Panes built by ``window()`` always carry content, but an uploaded env file
    or a ``/win_data`` write can put anything in state, and reaching a
    content-less base pane used to raise ``KeyError`` inside the compare route.
    """
    pane = _plot_pane("w1", "loss")
    del pane["content"]
    state = {"a": _env(pane), "b": _env(_plot_pane("w2", "loss"))}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "loss") is None


def test_a_base_plot_with_no_traces_is_skipped(fake_socket, store):
    """Same shape of hazard: the first trace was indexed without a length check."""
    pane = _plot_pane("w1", "loss")
    pane["content"]["data"] = []
    state = {"a": _env(pane), "b": _env(_plot_pane("w2", "loss"))}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "loss") is None


def test_three_envs_stack_onto_one_pane(fake_socket, store):
    state = {
        "a": _env(_plot_pane("w1", "loss")),
        "b": _env(_plot_pane("w2", "loss")),
        "c": _env(_plot_pane("w3", "loss")),
    }
    compare_envs(state, ["a", "b", "c"], fake_socket, store)
    assert _trace_names(_by_title(fake_socket, "loss")) == [
        "a_loss",
        "b_loss",
        "c_loss",
    ]


@pytest.mark.parametrize("eids", [["a", "b"], ["b", "a"]])
def test_same_titled_plots_in_one_env_all_merge_once(eids, fake_socket, store):
    """Every pane sharing the title is merged, whichever env is listed first.

    The first env used to seed the merged pane once per same-titled pane,
    prefixing its traces again each time and leaving out the others.
    """
    state = {
        "a": _env(
            _plot_pane("w1", "loss", names=("train",)),
            _plot_pane("w2", "loss", names=("val",)),
        ),
        "b": _env(_plot_pane("w3", "loss", names=("train",))),
    }
    state["a"]["jsons"]["w2"]["content"]["data"][0]["y"] = [5, 6]
    state["b"]["jsons"]["w3"]["content"]["data"][0]["y"] = [7, 8]
    compare_envs(state, eids, fake_socket, store)
    merged = _by_title(fake_socket, "loss")
    assert sorted(_trace_names(merged)) == ["a_train", "a_val", "b_train"]
    assert {t["name"]: t["y"] for t in merged["content"]["data"]} == {
        "a_train": [3, 4],
        "a_val": [5, 6],
        "b_train": [7, 8],
    }


@pytest.mark.parametrize("eids", [["a", "b"], ["b", "a"]])
def test_three_same_titled_plots_in_one_env_keep_their_own_data(
    eids, fake_socket, store
):
    state = {
        "a": _env(
            *(_plot_pane("w%d" % i, "loss", names=("r%d" % i,)) for i in range(3))
        ),
        "b": _env(_plot_pane("x", "loss", names=("r0",))),
    }
    for i in range(3):
        state["a"]["jsons"]["w%d" % i]["content"]["data"][0]["y"] = [i, i + 10]
    state["b"]["jsons"]["x"]["content"]["data"][0]["y"] = [3, 13]
    compare_envs(state, eids, fake_socket, store)
    traces = _by_title(fake_socket, "loss")["content"]["data"]
    assert sorted((trace["name"], trace["y"]) for trace in traces) == [
        ("a_r0", [0, 10]),
        ("a_r1", [1, 11]),
        ("a_r2", [2, 12]),
        ("b_r0", [3, 13]),
    ]


# -- Image comparison ---------------------------------------------------------


def test_images_become_an_image_compare_strip(fake_socket, store):
    state = {
        "a": _env(_image_pane("w1", "sample")),
        "b": _env(_image_pane("w2", "sample")),
    }
    compare_envs(state, ["a", "b"], fake_socket, store)
    merged = _by_title(fake_socket, "sample")
    assert merged["type"] == "image_compare"
    assert len(merged["content"]) == 2


def test_image_captions_are_prefixed_with_the_env(fake_socket, store):
    state = {
        "a": _env(_image_pane("w1", "sample", caption="epoch1")),
        "b": _env(_image_pane("w2", "sample", caption="epoch2")),
    }
    compare_envs(state, ["a", "b"], fake_socket, store)
    captions = [img["caption"] for img in _by_title(fake_socket, "sample")["content"]]
    assert captions == ["a_epoch1", "b_epoch2"]


def test_a_missing_caption_falls_back_to_the_word_image(fake_socket, store):
    state = {
        "a": _env(_image_pane("w1", "sample")),
        "b": _env(_image_pane("w2", "sample")),
    }
    compare_envs(state, ["a", "b"], fake_socket, store)
    captions = [img["caption"] for img in _by_title(fake_socket, "sample")["content"]]
    assert captions == ["a_image", "b_image"]


def test_an_image_the_first_env_lacks_is_skipped_entirely(fake_socket, store):
    """The strip is only ever seeded at ``ix == 0``.

    The base env supplies the pane ids, so a title it does not carry as an image
    has no strip to append to. Later envs then find no initialised base and skip,
    rather than appending onto the untouched single-image pane.
    """
    state = {
        "a": _env(_plot_pane("w1", "shared"), _image_pane("w2", "pics")),
        "b": _env(_image_pane("w3", "shared"), _image_pane("w4", "pics")),
    }
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "shared") is None
    assert _by_title(fake_socket, "pics") is not None


def test_a_lone_image_is_pruned_like_a_lone_plot(fake_socket, store):
    """Seeding the strip sets ``has_compare`` False; only a second env flips it."""
    state = {"a": _env(_image_pane("w1", "sample")), "b": _env()}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "sample") is None


def test_three_envs_extend_the_same_strip(fake_socket, store):
    state = {
        "a": _env(_image_pane("w1", "sample")),
        "b": _env(_image_pane("w2", "sample")),
        "c": _env(_image_pane("w3", "sample")),
    }
    compare_envs(state, ["a", "b", "c"], fake_socket, store)
    assert len(_by_title(fake_socket, "sample")["content"]) == 3


def test_same_titled_images_in_one_env_are_not_a_comparison(fake_socket, store):
    """A second pane in the same env does not count as a second env."""
    state = {
        "a": _env(
            _image_pane("w1", "sample", caption="epoch1"),
            _image_pane("w2", "sample", caption="epoch2"),
        ),
        "b": _env(_text_pane("w3", "notes")),
    }
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _by_title(fake_socket, "sample") is None


@pytest.mark.parametrize("eids", [["a", "b"], ["b", "a"]])
def test_same_titled_images_in_one_env_each_join_the_strip(eids, fake_socket, store):
    """Each image joins once, and its caption stays with its own picture."""
    epoch1, epoch2, other = _png_src(10), _png_src(20), _png_src(30)
    state = {
        "a": _env(
            _image_pane("w1", "sample", caption="epoch1", src=epoch1),
            _image_pane("w2", "sample", caption="epoch2", src=epoch2),
        ),
        "b": _env(_image_pane("w3", "sample", caption="epoch1", src=other)),
    }
    compare_envs(state, eids, fake_socket, store)
    strip = _by_title(fake_socket, "sample")["content"]
    assert sorted((img["caption"], img["src"]) for img in strip) == [
        ("a_epoch1", epoch1),
        ("a_epoch2", epoch2),
        ("b_epoch1", other),
    ]


# -- Text ---------------------------------------------------------------------


def _texts(socket):
    """``(title, content)`` of the text panes, without the legend."""
    return [
        (win["title"], win["content"])
        for win in _windows(socket)
        if win["type"] == "text" and win["title"] != "compare_legend"
    ]


def test_matching_text_panes_are_shown_once_per_env(fake_socket, store):
    """Each env keeps its own text, labelled like the merged traces are."""
    first, second = _text_pane("w1", "config"), _text_pane("w2", "config")
    first["content"], second["content"] = "lr=0.1", "lr=0.01"
    state = {"a": _env(first), "b": _env(second)}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _texts(fake_socket) == [("[a] config", "lr=0.1"), ("[b] config", "lr=0.01")]
    assert all(win["has_compare"] is True for win in _windows(fake_socket))


@pytest.mark.parametrize(
    "first, second",
    [
        ([_text_pane("w1", "config")], [_text_pane("w2", "other")]),
        ([_text_pane("w1", ""), _text_pane("w2", "x")], [_text_pane("w1", "")]),
        ([_text_pane("w1", "x"), _text_pane("w2", "x")], []),
        ([_text_pane("w1", "loss")], [_plot_pane("w2", "loss")]),
    ],
    ids=["different titles", "empty title", "twice in one env", "different types"],
)
def test_text_that_two_envs_do_not_share_is_dropped(fake_socket, store, first, second):
    state = {"a": _env(*first), "b": _env(*second)}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _titles(fake_socket) == ["compare_legend"]


def test_text_only_later_envs_share_is_shown(fake_socket, store):
    """Unlike a plot, text needs no pane in the first env to merge into."""
    state = {
        "a": _env(),
        "b": _env(_text_pane("w1", "config")),
        "c": _env(_text_pane("w1", "config")),
    }
    compare_envs(state, ["a", "b", "c"], fake_socket, store)
    assert [title for title, _ in _texts(fake_socket)] == ["[b] config", "[c] config"]


def test_another_pane_type_with_the_shared_text_title_is_dropped(fake_socket, store):
    """Only the text panes are shown, not a table that has the same title."""
    table = _text_pane("w1", "config")
    table["type"] = "table"
    text = _text_pane("w1", "config")
    state = {"a": _env(text), "b": _env(text), "c": _env(table)}
    compare_envs(state, ["a", "b", "c"], fake_socket, store)
    assert _titles(fake_socket) == ["[a] config", "[b] config", "compare_legend"]


def test_matching_text_panes_sit_together_in_the_selected_order(fake_socket, store):
    """The panes of one title follow each other, wherever each env had its own."""
    state = {
        "a": _env(_text_pane("w1", "notes", i=1), _text_pane("w2", "config", i=9)),
        "b": _env(_text_pane("w1", "config", i=2), _text_pane("w2", "notes", i=5)),
    }
    compare_envs(state, ["b", "a"], fake_socket, store)
    assert [title for title, _ in _texts(fake_socket)] == [
        "[b] config",
        "[a] config",
        "[b] notes",
        "[a] notes",
    ]


@pytest.mark.parametrize("show_all", [False, True])
def test_text_titles_at_the_same_position_do_not_mix(fake_socket, store, show_all):
    """Each env counts its positions from 0, so two titles can share one."""
    state = {
        "a": _env(_text_pane("w1", "config", i=0)),
        "b": _env(
            _text_pane("w1", "notes", i=0),
            _plot_pane("w2", "loss", i=0),
            _text_pane("w3", "config", i=1),
        ),
        "c": _env(_text_pane("w1", "notes", i=0)),
    }
    compare_envs(state, ["a", "b", "c"], fake_socket, store, show_all=show_all)
    assert [title for title, _ in _texts(fake_socket)] == [
        "[a] config",
        "[b] config",
        "[b] notes",
        "[c] notes",
    ]
    # show_all adds the plot, which must not split the text panes either
    types = [win["type"] for win in _windows(fake_socket)]
    assert types == (["plot"] if show_all else []) + ["text"] * 5


@pytest.mark.parametrize(
    "pane, titles",
    [(_text_pane, ["[a] x", "[b] x"]), (_plot_pane, ["x"])],
    ids=["text", "plot"],
)
def test_panes_whose_first_position_is_null_go_last(fake_socket, store, pane, titles):
    """A null cannot be compared with a number, so it must not reach the sort."""
    state = {"a": _env(pane("w1", "x", i=None)), "b": _env(pane("w1", "x", i=2))}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _titles(fake_socket) == ["compare_legend"] + titles


def test_text_panes_whose_ids_would_clash_are_all_shown(fake_socket, store):
    """Env ``a`` + pane ``b_env_c`` and env ``a_env_b`` + pane ``c`` look alike."""
    state = {
        "a": _env(_text_pane("b_env_c", "config")),
        "a_env_b": _env(_text_pane("c", "config")),
    }
    compare_envs(state, ["a", "a_env_b"], fake_socket, store)
    assert len(_texts(fake_socket)) == 2
    assert len({win["id"] for win in _windows(fake_socket)}) == 3


@pytest.mark.parametrize("show_all", [False, True])
def test_a_text_pane_does_not_take_the_id_of_a_merged_plot(
    fake_socket, store, show_all
):
    """The page keeps one pane per id, so the text would replace the plot."""
    state = {
        "a": _env(_plot_pane("a_env_w1", "loss"), _text_pane("w1", "config")),
        "b": _env(_plot_pane("w2", "loss"), _text_pane("w1", "config")),
    }
    compare_envs(state, ["a", "b"], fake_socket, store, show_all=show_all)
    ids = [win["id"] for win in _windows(fake_socket)]
    assert len(ids) == (6 if show_all else 4)
    assert len(set(ids)) == len(ids)


@pytest.mark.parametrize("title", [5, 1.5, True])
def test_text_panes_can_share_a_title_that_is_not_a_string(fake_socket, store, title):
    state = {"a": _env(_text_pane("w1", title)), "b": _env(_text_pane("w1", title))}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert [shown for shown, _ in _texts(fake_socket)] == [
        "[a] {}".format(title),
        "[b] {}".format(title),
    ]


@pytest.mark.parametrize("title", [["x"], {"text": "x"}], ids=["list", "dict"])
@pytest.mark.parametrize("pane", [_text_pane, _plot_pane], ids=["text", "plot"])
@pytest.mark.parametrize("eids", [["a", "b"], ["b", "a"]], ids=["first", "last"])
def test_a_list_or_dict_title_does_not_stop_the_comparison(
    fake_socket, store, eids, pane, title
):
    """Only the pane with that title is left out; the others still match."""
    state = {
        "a": _env(pane("w1", title), _text_pane("w2", "config")),
        "b": _env(_text_pane("w1", "config")),
    }
    compare_envs(state, eids, fake_socket, store)
    assert sorted(_titles(fake_socket)) == [
        "[a] config",
        "[b] config",
        "compare_legend",
    ]


def test_show_all_does_not_repeat_the_matching_text(fake_socket, store):
    """``show_all`` shows these panes already, with the same ids."""
    state = {"a": _env(_text_pane("w1", "x")), "b": _env(_text_pane("w1", "x"))}
    compare_envs(state, ["a", "b"], fake_socket, store)
    compare_envs(state, ["a", "b"], fake_socket, store, show_all=True)
    panes = _windows(fake_socket)
    assert len(panes) == 6
    assert panes[:3] == panes[3:]


@pytest.mark.parametrize("show_all", [False, True])
def test_a_copied_pane_has_comments_disabled(fake_socket, store, show_all):
    """No env has a pane with the copy's id, so a comment on it was lost."""
    state = {
        "a": _env(_text_pane("w1", "notes"), _plot_pane("w2", "loss")),
        "b": _env(_text_pane("w1", "notes"), _plot_pane("w2", "loss")),
    }
    compare_envs(state, ["a", "b"], fake_socket, store, show_all=show_all)

    copies = [win for win in _windows(fake_socket) if "_env_" in win["id"]]
    assert len(copies) == (4 if show_all else 2)
    assert all(win["commentsDisabled"] is True for win in copies)
    # The merged plot keeps the id of the first env's pane, which can save one.
    assert "commentsDisabled" not in _by_title(fake_socket, "loss")


@pytest.mark.parametrize("show_all", [False, True])
def test_show_all_still_shows_an_existing_comment(fake_socket, store, show_all):
    noted = dict(_text_pane("w1", "notes"), comment="best run")
    state = {"a": _env(noted), "b": _env(dict(_text_pane("w1", "notes"), comment=""))}
    compare_envs(state, ["a", "b"], fake_socket, store, show_all=show_all)

    assert _by_title(fake_socket, "[a] notes")["comment"] == "best run"
    assert _by_title(fake_socket, "[a] notes")["commentsDisabled"] is not show_all
    assert _by_title(fake_socket, "[b] notes")["commentsDisabled"] is True


def test_comparing_text_does_not_change_the_source_envs(fake_socket, store):
    state = {
        "a": _env(_text_pane("w1", "x", i=1)),
        "b": _env(_text_pane("w1", "x", i=7)),
    }
    before = copy.deepcopy(state)
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert state == before


# -- show_all -----------------------------------------------------------------


def test_show_all_keeps_the_panes_the_merge_dropped(fake_socket, store):
    state = {
        "a": _env(_plot_pane("w1", "loss"), _text_pane("w2", "notes")),
        "b": _env(_plot_pane("w3", "loss")),
    }
    compare_envs(state, ["a", "b"], fake_socket, store, show_all=True)
    assert "[a] notes" in _titles(fake_socket)


def test_show_all_labels_every_pane_with_its_env(fake_socket, store):
    state = {"a": _env(_text_pane("w1", "notes")), "b": _env(_text_pane("w2", "notes"))}
    compare_envs(state, ["a", "b"], fake_socket, store, show_all=True)
    assert sorted(_titles(fake_socket)) == ["[a] notes", "[b] notes", "compare_legend"]


def test_show_all_escapes_only_the_plotly_title(fake_socket, store):
    """Plotly reads its title as HTML; React shows the pane title as it is."""
    state = {"a": _env(_plot_pane("w1", "<b>loss"))}
    compare_envs(state, ["a"], fake_socket, store, show_all=True)
    pane = _by_title(fake_socket, "[a] <b>loss")
    assert pane["content"]["layout"]["title"] == {"text": "[a] &lt;b&gt;loss"}


@pytest.mark.parametrize("title", ["", None])
def test_show_all_labels_an_untitled_pane_with_the_env_alone(fake_socket, store, title):
    pane = _text_pane("w1", title)
    state = {"a": _env(pane)}
    compare_envs(state, ["a"], fake_socket, store, show_all=True)
    assert "[a]" in _titles(fake_socket)


@pytest.mark.parametrize("title", [5, ["x"], {"text": "x"}], ids=str)
def test_show_all_shows_a_title_that_is_not_a_string(fake_socket, store, title):
    state = {"a": _env(_plot_pane("w1", title))}
    compare_envs(state, ["a"], fake_socket, store, show_all=True)
    assert "[a] {}".format(title) in _titles(fake_socket)


def test_show_all_relabels_the_nested_plot_layout_too(fake_socket, store):
    """The pane title and the plotly layout title are shown in different places."""
    state = {"a": _env(_plot_pane("w1", "loss"))}
    compare_envs(state, ["a"], fake_socket, store, show_all=True)
    duplicated = _by_title(fake_socket, "[a] loss")
    assert duplicated["content"]["layout"]["title"] == {"text": "[a] loss"}


def test_show_all_ids_are_namespaced_by_env(fake_socket, store):
    state = {"a": _env(_text_pane("w1", "notes")), "b": _env(_text_pane("w1", "notes"))}
    compare_envs(state, ["a", "b"], fake_socket, store, show_all=True)
    ids = {
        win["id"]
        for win in _windows(fake_socket)
        if win["id"] != "window_compare_legend"
    }
    assert ids == {"a_env_w1", "b_env_w1"}


def test_show_all_leaves_the_merged_panes_alone(fake_socket, store):
    state = {
        "a": _env(_plot_pane("w1", "loss")),
        "b": _env(_plot_pane("w2", "loss")),
    }
    compare_envs(state, ["a", "b"], fake_socket, store, show_all=True)
    assert _trace_names(_by_title(fake_socket, "loss")) == ["a_loss", "b_loss"]


def test_show_all_does_not_mutate_the_source_env(fake_socket, store):
    state = {"a": _env(_text_pane("w1", "notes"))}
    before = copy.deepcopy(state)
    compare_envs(state, ["a"], fake_socket, store, show_all=True)
    assert state == before


# -- The legend pane ----------------------------------------------------------


def test_the_legend_maps_every_env_to_its_label(fake_socket, store):
    long_eid = "e" * (MAX_ENV_NAME_LEN + 1)
    state = {long_eid: _env(), "b": _env()}
    compare_envs(state, [long_eid, "b"], fake_socket, store)
    legend = _legend(fake_socket)["content"]
    assert "<td> {} </td> <td> 0 </td>".format(long_eid) in legend
    assert "<td> b </td> <td> 1 </td>" in legend


def test_the_legend_escapes_env_names(fake_socket, store):
    """Env ids reach the browser as HTML, so they are escaped, not interpolated."""
    state = {"<script>": _env()}
    compare_envs(state, ["<script>"], fake_socket, store)
    legend = _legend(fake_socket)["content"]
    assert "<script>" not in legend
    assert "&lt;script&gt;" in legend


def test_the_legend_is_a_text_pane_with_comments_disabled(fake_socket, store):
    state = {"a": _env()}
    compare_envs(state, ["a"], fake_socket, store)
    legend = _legend(fake_socket)
    assert legend["type"] == "text"
    assert legend["commentsDisabled"] is True
    assert legend["has_compare"] is True


def test_the_legend_survives_the_pruning_pass(fake_socket, store):
    """Even when nothing merged, the comparison still explains its numbering."""
    state = {"a": _env(_text_pane("w1", "notes"))}
    compare_envs(state, ["a"], fake_socket, store)
    assert _titles(fake_socket) == ["compare_legend"]


# -- What reaches the socket --------------------------------------------------


def test_the_reload_settings_are_sent_before_the_panes(fake_socket, store):
    state = {"a": env_payload(jsons={}, reload={"width": 200})}
    compare_envs(state, ["a"], fake_socket, store)
    assert fake_socket.commands()[0] == "reload"
    assert fake_socket.sent[0]["data"] == {"width": 200}


def test_a_layout_command_closes_the_stream(fake_socket, store):
    state = {"a": _env(_plot_pane("w1", "loss")), "b": _env(_plot_pane("w2", "loss"))}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert fake_socket.commands()[-1] == "layout"


def test_panes_are_ordered_by_their_grid_index(fake_socket, store):
    state = {
        "a": _env(_plot_pane("w1", "second", i=5), _plot_pane("w2", "first", i=1)),
        "b": _env(_plot_pane("w3", "second"), _plot_pane("w4", "first")),
    }
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _titles(fake_socket)[:2] == ["first", "compare_legend"]


def test_a_pane_without_an_index_sorts_last(fake_socket, store):
    pane = _plot_pane("w1", "unplaced")
    del pane["i"]
    state = {
        "a": _env(pane, _plot_pane("w2", "placed", i=3)),
        "b": _env(_plot_pane("w3", "unplaced"), _plot_pane("w4", "placed")),
    }
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert _titles(fake_socket)[-1] == "unplaced"


def test_the_socket_records_the_compared_ids(fake_socket, store):
    """The socket remembers the comparison, so later broadcasts can target it."""
    state = {"a": _env(), "b": _env()}
    compare_envs(state, ["a", "b"], fake_socket, store)
    assert fake_socket.eid == ["a", "b"]
