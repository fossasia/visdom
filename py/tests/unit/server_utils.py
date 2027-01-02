#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""
Unit tests for server utility functions.
No server needed — these test pure functions directly.
"""

from unittest import mock

import pytest
import tornado.web

try:
    import numpy as np
except ImportError:
    np = None

from visdom.data_model.json_store import JSONStore
from visdom.server.handlers.web_handlers import _resolve_win_key, _validate_win
from visdom.utils import server_utils, shared_utils
from visdom.utils.server_utils import (
    LazyEnvData,
    broadcast_envs,
    create_args_for_append,
    escape_eid,
    extract_eid,
    hash_password,
    send_to_sources,
    snapshot_env,
    snapshot_state,
    stringify,
    recursive_order,
)

from testutils import FakeHandler, FakeSocket

pytestmark = pytest.mark.unit


# ------------------------------------------------------------- escape_eid ----


@pytest.mark.parametrize(
    "raw, escaped",
    [
        ("a/b", "a_b"),
        ("a\\b", "a_b"),
        ("a\nb", "a-b"),
        ("a\rb", "a-b"),
        ("a/b\\c\nd\re", "a_b_c-d-e"),
        ("my_environment", "my_environment"),
        ("env_éàü", "env_éàü"),
        ("", ""),
        ("  main", "main"),
        ("main  ", "main"),
        ("  main  ", "main"),
        ("my env", "my env"),
    ],
    ids=[
        "forward_slash",
        "backslash",
        "newline",
        "carriage_return",
        "multiple_special_chars",
        "normal_string",
        "unicode",
        "empty",
        "leading_whitespace",
        "trailing_whitespace",
        "surrounding_whitespace",
        "internal_whitespace_preserved",
    ],
)
def test_escape_eid_sanitizes(raw, escaped):
    assert escape_eid(raw) == escaped


@pytest.mark.parametrize("padded", ["main ", " main"], ids=["trailing", "leading"])
def test_escape_eid_collapses_whitespace_only_differing_ids(padded):
    """'main' and 'main ' must normalise identically.

    JSONStore strips whitespace before deriving an on-disk filename, so if
    escape_eid did not also strip, these two eids would stay distinct in the
    in-memory state dict while silently colliding on disk.
    """
    assert escape_eid(padded) == escape_eid("main")


# ------------------------------------------------------------- extract_eid ----


@pytest.mark.parametrize(
    "args, eid",
    [
        ({}, "main"),
        ({"eid": None}, "main"),
        ({"eid": "test"}, "test"),
        ({"eid": "a/b"}, "a_b"),
        ({"eid": "main "}, "main"),
        ({"eid": 123}, "123"),
        ({"eid": 45.6}, "45.6"),
    ],
    ids=[
        "default",
        "none_value",
        "with_value",
        "escapes_value",
        "strips_whitespace",
        "coerces_int",
        "coerces_float",
    ],
)
def test_extract_eid(args, eid):
    assert extract_eid(args) == eid


@pytest.mark.parametrize(
    "invalid_eid",
    [
        True,
        False,
        [1, 2],
        {"nested": "dict"},
        float("nan"),
        float("inf"),
        float("-inf"),
    ],
    ids=[
        "bool_true",
        "bool_false",
        "list",
        "dict",
        "float_nan",
        "float_inf",
        "float_neg_inf",
    ],
)
def test_extract_eid_rejects_non_string_or_number(invalid_eid):
    with pytest.raises(tornado.web.HTTPError) as exc_info:
        extract_eid({"eid": invalid_eid})
    assert exc_info.value.status_code == 400
    assert "invalid required field: eid" in exc_info.value.reason


# ----------------------------------------------------------- hash_password ----


def test_hash_password_same_password_same_salt_matches():
    h1 = hash_password("secret")
    salt = h1.split("$")[0]
    assert hash_password("secret", salt=salt) == h1


def test_hash_password_same_password_different_salt_differs():
    assert hash_password("secret") != hash_password("secret")


def test_hash_password_different_passwords_same_salt_differs():
    h1 = hash_password("password1")
    salt = h1.split("$")[0]
    assert hash_password("password2", salt=salt) != h1


def test_hash_password_output_format():
    parts = hash_password("test").split("$")
    assert len(parts) == 2
    salt_hex, dk_hex = parts
    assert len(salt_hex) == 64
    assert len(dk_hex) == 64
    assert all(c in "0123456789abcdef" for c in salt_hex)
    assert all(c in "0123456789abcdef" for c in dk_hex)


def test_hash_password_full_login_flow():
    import hashlib as hl

    client_hash = hl.sha256("admin123".encode("utf-8")).hexdigest()
    stored = hash_password(client_hash)
    salt = stored.split("$")[0]
    assert hash_password(client_hash, salt=salt) == stored


# ------------------------------------------------- create_args_for_append ----


def test_layout_create_only_fills_in_the_empty_layout_an_append_sends():
    """``layout_create`` is a fallback: an explicit ``layout`` still wins, and
    the key stays present either way because ``window()`` indexes it."""
    empty = {"data": [], "layout": {}, "layout_create": {"title": "t"}}
    assert create_args_for_append(empty)["layout"] == {"title": "t"}

    both = {"layout": {"title": "explicit"}, "layout_create": {"title": "fallback"}}
    assert create_args_for_append(both)["layout"] == {"title": "explicit"}

    assert create_args_for_append({"data": []})["layout"] == {}


def test_a_created_heatmap_gets_the_default_for_a_null_colorscale_only():
    traces = [
        {"type": "heatmap", "colorscale": None},
        {"type": "heatmap", "colorscale": "Hot"},
        {"type": "heatmap"},
        {"type": "scatter", "colorscale": None},
    ]
    args = {"data": traces}
    assert create_args_for_append(args)["data"] == [
        {"type": "heatmap", "colorscale": "Viridis"},
        {"type": "heatmap", "colorscale": "Hot"},
        {"type": "heatmap"},
        {"type": "scatter", "colorscale": None},
    ]
    assert traces[0]["colorscale"] is None, "the request itself is left alone"


def test_append_takes_opts_create_under_the_opts_it_sends():
    args = {"data": [], "opts": {"xlabel": "epoch"}, "opts_create": {"title": "Loss"}}
    assert create_args_for_append(args)["opts"] == {"xlabel": "epoch", "title": "Loss"}

    empty = {"data": [], "opts": {"title": ""}, "opts_create": {"title": "Loss"}}
    assert create_args_for_append(empty)["opts"]["title"] == ""

    no_opts = {"data": [], "opts_create": {"title": "Loss"}}
    assert create_args_for_append(no_opts)["opts"] == {"title": "Loss"}


def test_append_doesnt_name_the_pane_after_the_layout():
    """As on a create: the layout's title isn't the pane's, which comes from opts."""
    args = {"data": [], "opts": {}, "layout_create": {"title": {"text": "Inner"}}}
    assert create_args_for_append(args)["opts"] == {}


# --------------------------------------------------------------- stringify ----


def test_stringify_orders_keys():
    result = stringify({"b": 1, "a": 2})
    assert result.index('"a"') < result.index('"b"')


def test_stringify_converts_integer_floats():
    result = stringify({"x": 1.0})
    assert ":1" in result
    assert "1.0" not in result


def test_stringify_preserves_non_integer_floats():
    assert "1.5" in stringify({"x": 1.5})


def test_stringify_nested_key_ordering():
    result = stringify({"z": {"b": 1, "a": 2}, "a": 3})
    assert result.index('"a":3') < result.index('"z"')


def test_stringify_uses_minimal_separators():
    result = stringify({"a": 1, "b": 2})
    assert ": " not in result
    assert ", " not in result


# --------------------------------------------------------- recursive_order ----


def test_recursive_order_orders_dict_keys():
    assert list(recursive_order({"c": 1, "a": 2, "b": 3}).keys()) == ["a", "b", "c"]


def test_recursive_order_traverses_a_list_without_sorting_it():
    assert recursive_order([3, 1, 2]) == [3, 1, 2]


def test_recursive_order_handles_nested_dicts():
    result = recursive_order({"b": {"d": 1, "c": 2}, "a": 3})
    assert list(result.keys()) == ["a", "b"]
    assert list(result["b"].keys()) == ["c", "d"]


@pytest.mark.parametrize(
    "value, expected, expected_type",
    [
        (3.0, 3, int),
        (3.5, 3.5, float),
        ("hello", "hello", str),
        (b"hello", b"hello", bytes),
    ],
    ids=["integer_float", "non_integer_float", "string", "bytes"],
)
def test_recursive_order_scalars(value, expected, expected_type):
    result = recursive_order(value)
    assert result == expected
    assert isinstance(result, expected_type)


# ------------------------------------------------- off-loop storage helpers ----


def env_dict(win="win_0"):
    return {"jsons": {win: {"id": win, "content": {}}}, "reload": {}}


def test_snapshot_env_copies_a_plain_dict():
    live = env_dict()
    copied = snapshot_env(live)

    assert copied == live
    assert copied is not live
    assert copied["jsons"] is not live["jsons"]
    assert copied["jsons"]["win_0"] is not live["jsons"]["win_0"]


def test_snapshot_env_is_unaffected_by_later_mutation():
    """The whole point: the worker sees the env as it was at hand-off."""
    live = env_dict()
    copied = snapshot_env(live)

    live["jsons"]["win_late"] = {"id": "win_late"}
    live["jsons"]["win_0"]["content"] = {"changed": True}

    assert list(copied["jsons"]) == ["win_0"]
    assert copied["jsons"]["win_0"]["content"] == {}


def test_snapshot_env_skips_a_cold_lazy_env(tmp_path):
    """A never-read env is already current on disk, so there is nothing to write."""
    lazy = LazyEnvData(JSONStore(str(tmp_path)), "cold")

    assert snapshot_env(lazy) is None
    assert not lazy.is_loaded


def test_snapshot_env_copies_a_primed_lazy_env(tmp_path):
    lazy = LazyEnvData(JSONStore(str(tmp_path)), "warm")
    lazy.prime(env_dict())

    copied = snapshot_env(lazy)

    assert copied["jsons"]["win_0"]["id"] == "win_0"
    assert copied["jsons"] is not lazy["jsons"]


def test_snapshot_env_does_not_walk_the_env_with_copy_deepcopy(monkeypatch):
    """The shape of the saving: an env is JSON, so it is copied as JSON.

    ``copy.deepcopy`` reaches a dispatch table and a memo write for every
    element it visits, which for an env means for every plotted point, every
    save interval. Asserting the call never happens pins that down where a
    wall-clock assertion would only be flaky on CI.
    """

    def forbidden(*args, **kwargs):
        raise AssertionError("a JSON env must not need copy.deepcopy")

    monkeypatch.setattr(shared_utils.copy, "deepcopy", forbidden)

    copied = snapshot_env(env_dict())

    assert copied == env_dict()


def test_snapshot_env_shares_no_container_with_the_live_env():
    """Anything shared could be rewritten by the loop mid-serialization."""
    live = env_dict()
    live["jsons"]["win_0"]["content"] = {"data": [{"x": [1.0], "y": [2.0]}]}

    copied = snapshot_env(live)

    def containers(value):
        found = [value] if isinstance(value, (dict, list)) else []
        items = value.values() if isinstance(value, dict) else value
        if isinstance(value, (dict, list)):
            for item in items:
                found.extend(containers(item))
        return found

    live_ids = {id(c) for c in containers(live)}
    assert not live_ids & {id(c) for c in containers(copied)}


def test_snapshot_state_drops_cold_envs_and_copies_the_rest(tmp_path):
    store = JSONStore(str(tmp_path))
    warm = LazyEnvData(store, "warm")
    warm.prime(env_dict("win_warm"))
    state = {
        "plain": env_dict("win_plain"),
        "warm": warm,
        "cold": LazyEnvData(store, "cold"),
    }

    snapshot = snapshot_state(state)

    assert sorted(snapshot) == ["plain", "warm"]
    assert snapshot["plain"] is not state["plain"]
    assert list(snapshot["warm"]["jsons"]) == ["win_warm"]


# ------------------------------------------------------------- LazyEnvData ----


def test_lazy_env_is_not_loaded_until_read(tmp_path):
    lazy = LazyEnvData(JSONStore(str(tmp_path)), "cold")
    assert lazy.is_loaded is False


def test_prime_installs_the_env_without_touching_disk(tmp_path):
    """Priming is how the off-loop read hands its result back to the loop."""

    class ExplodingStore(JSONStore):
        def load_env(self, eid):
            raise AssertionError("prime must not read from disk")

    lazy = LazyEnvData(ExplodingStore(str(tmp_path)), "warm")
    lazy.prime(env_dict())

    assert lazy.is_loaded is True
    assert lazy["jsons"]["win_0"]["id"] == "win_0"


def test_prime_leaves_an_already_loaded_env_alone():
    """Two racing primes must not clobber whichever landed first."""
    lazy = LazyEnvData(None, "warm")
    lazy.prime(env_dict("first"))
    lazy.prime(env_dict("second"))

    assert list(lazy["jsons"]) == ["first"]


def test_prime_rejects_a_malformed_env():
    lazy = LazyEnvData(None, "broken")
    with pytest.raises(ValueError):
        lazy.prime({"jsons": {}})


# ------------------------------------------------------ broadcast fan-out ----
#
# Every recipient of one broadcast gets identical bytes, so the encode belongs
# above the ``for sub in ...`` loop, not inside it. These count ``json.dumps``
# calls rather than timing anything: the win is the shape, and a call count is
# what CI can assert on a shared runner.


def _counting_dumps():
    """``json.dumps`` wrapper that records how many times it was called."""
    calls = []
    real = server_utils.json.dumps

    def counted(*args, **kwargs):
        calls.append(args[0] if args else None)
        return real(*args, **kwargs)

    return counted, calls


def _subscribed_handler(count, state=None):
    """Handler with ``count`` subscriber sockets registered."""
    socks = [FakeSocket(sid=f"sid_{i}") for i in range(count)]
    handler = FakeHandler(state=state, subs={s.sid: s for s in socks})
    return handler, socks


def test_broadcast_envs_encodes_once_for_every_subscriber():
    """Three subscribers, one encode -- not one per subscriber."""
    handler, socks = _subscribed_handler(3, state={"main": {}, "other": {}})
    counted, calls = _counting_dumps()

    with mock.patch.object(server_utils.json, "dumps", counted):
        broadcast_envs(handler)

    assert len(calls) == 1
    assert all(len(s.messages) == 1 for s in socks)


def test_broadcast_envs_sends_every_subscriber_the_same_payload():
    """The shared string is safe to hand out, and still says what it said."""
    handler, socks = _subscribed_handler(3, state={"main": {}, "other": {}})

    broadcast_envs(handler)

    first = socks[0].messages[0]
    assert all(s.messages[0] == first for s in socks)
    assert socks[0].sent[0]["command"] == "env_update"
    assert sorted(socks[0].sent[0]["data"]) == ["main", "other"]


def test_broadcast_envs_to_an_explicit_subscriber_list_reaches_only_it():
    """``open`` hands in ``[self]``; that must stay a single-recipient send."""
    handler, socks = _subscribed_handler(3, state={"main": {}})

    broadcast_envs(handler, [socks[1]])

    assert socks[1].messages
    assert socks[0].messages == []
    assert socks[2].messages == []


def test_broadcast_envs_with_no_subscribers_does_not_encode():
    """Hoisting the encode must not start charging an empty room for it."""
    handler, _ = _subscribed_handler(0, state={"main": {}})
    counted, calls = _counting_dumps()

    with mock.patch.object(server_utils.json, "dumps", counted):
        broadcast_envs(handler)

    assert calls == []


def test_broadcast_envs_with_an_empty_generator_does_not_encode():
    """A generator is truthy even when it yields nothing, so it is drained first."""
    handler, _ = _subscribed_handler(0, state={"main": {}})
    counted, calls = _counting_dumps()

    with mock.patch.object(server_utils.json, "dumps", counted):
        broadcast_envs(handler, (s for s in []))

    assert calls == []


def test_broadcast_envs_to_a_generator_of_subscribers_still_sends():
    """Draining it for the emptiness check must not consume the recipients."""
    handler, socks = _subscribed_handler(3, state={"main": {}})
    counted, calls = _counting_dumps()

    with mock.patch.object(server_utils.json, "dumps", counted):
        broadcast_envs(handler, (s for s in socks[:2]))

    assert len(calls) == 1
    assert [len(s.messages) for s in socks] == [1, 1, 0]


def test_send_to_sources_encodes_once_for_every_source():
    """A pane close ships the whole pane through here, so once is the point."""
    sources = [FakeSocket(sid="src_0"), FakeSocket(sid="src_1")]
    handler = FakeHandler(sources={s.sid: s for s in sources})
    counted, calls = _counting_dumps()

    with mock.patch.object(server_utils.json, "dumps", counted):
        send_to_sources(handler, {"event_type": "close", "target": "win_0"})

    assert len(calls) == 1
    assert [s.sent[0]["event_type"] for s in sources] == ["close", "close"]
    assert sources[0].messages[0] == sources[1].messages[0]


def test_send_to_sources_with_no_sources_does_not_encode():
    """An unattended server must not pay the pane encode for nobody."""
    handler = FakeHandler()
    counted, calls = _counting_dumps()

    with mock.patch.object(server_utils.json, "dumps", counted):
        send_to_sources(handler, {"event_type": "close", "pane_data": list(range(100))})

    assert calls == []


# ------------------------------------------------------------- _validate_win ----


@pytest.mark.parametrize(
    "valid_win",
    [
        "w1",
        "42",
        "window_name",
        42,
        42.5,
        0,
        -1,
        10**400,
    ],
)
def test_validate_win_accepts_valid_identifiers(valid_win):
    """Strings and safe finite int/float numbers pass validation."""
    _validate_win(valid_win)


@pytest.mark.parametrize(
    "invalid_win",
    [
        None,
        True,
        False,
        "",
        "   ",
        "\t\n",
        float("nan"),
        float("inf"),
        float("-inf"),
        [1, 2],
        {"a": 1},
        1 + 2j,
    ],
)
def test_validate_win_rejects_invalid_identifiers(invalid_win):
    """Non-strings, booleans, empty/whitespace strings, and NaN/Inf raise 400."""
    with pytest.raises(tornado.web.HTTPError) as exc_info:
        _validate_win(invalid_win)
    assert exc_info.value.status_code == 400
    assert "invalid required field: win" in exc_info.value.reason


def test_validate_win_allows_empty_only_when_requested():
    _validate_win("", allow_empty=True)
    with pytest.raises(tornado.web.HTTPError) as exc_info:
        _validate_win("   ", allow_empty=True)
    assert exc_info.value.status_code == 400


# ---------------------------------------------------------- _resolve_win_key ----


def test_resolve_win_key_direct_and_none():
    assert _resolve_win_key({"w1": {}}, None) is None
    assert _resolve_win_key({"w1": {}}, "w1") == "w1"
    assert _resolve_win_key({"w1": {}}, "w2") == "w2"


def test_resolve_win_key_maps_only_numeric_wins_not_strings():
    env_jsons = {"42": "string_key", 100: "int_key"}
    assert _resolve_win_key(env_jsons, 42) == "42"
    assert _resolve_win_key(env_jsons, 42.0) == "42"
    assert _resolve_win_key(env_jsons, 100) == 100
    assert _resolve_win_key(env_jsons, 100.0) == 100
    for alias in ("042", " 42", "4.2e1", "42.0", "100", "100.0"):
        assert _resolve_win_key(env_jsons, alias) == alias


def test_resolve_win_key_avoids_float_precision_aliasing():
    env_jsons = {"9007199254740992": "even_pane", 9007199254740993: "odd_int_pane"}
    assert _resolve_win_key(env_jsons, 9007199254740993) == 9007199254740993
    assert _resolve_win_key(env_jsons, "9007199254740993") == "9007199254740993"
    assert _resolve_win_key(env_jsons, "9007199254740993.0") == "9007199254740993.0"
    assert _resolve_win_key(env_jsons, "1e10000000") == "1e10000000"


def test_resolve_win_key_fractional_and_integral_float_types():
    env_jsons = {"42.5": "frac", "42.0": "dotzero", 100: "int_key", "0": "zero"}
    assert _resolve_win_key(env_jsons, 42.5) == "42.5"
    assert _resolve_win_key(env_jsons, "42.5") == "42.5"
    assert _resolve_win_key(env_jsons, 42.0) == "42.0"
    assert _resolve_win_key(env_jsons, 42) == 42
    resolved_100 = _resolve_win_key(env_jsons, 100.0)
    assert resolved_100 == 100 and type(resolved_100) is int
    assert _resolve_win_key(env_jsons, -0.0) == "0"
    assert _resolve_win_key({"0": "zero", "-0.0": "negzero"}, -0.0) == "-0.0"


def test_extract_eid_validates_numeric_and_rejects_bad_types():
    from visdom.utils.server_utils import extract_eid

    assert extract_eid({}) == "main"
    assert extract_eid({"eid": 123}) == "123"
    assert extract_eid({"eid": 123.0}) == "123"
    assert extract_eid({"eid": -0.0}) == "0"
    assert extract_eid({"eid": "123.0"}) == "123.0"
    assert extract_eid({"eid": "042"}) == "042"
    assert extract_eid({"eid": "42"}) == "42"
    for bad_eid in (
        float("nan"),
        float("inf"),
        float("-inf"),
        float((1 << 53) + 2),
        True,
        False,
        [],
        {},
    ):
        with pytest.raises(tornado.web.HTTPError) as exc_info:
            extract_eid({"eid": bad_eid})
        assert exc_info.value.status_code == 400
        assert "invalid required field: eid" in exc_info.value.reason
