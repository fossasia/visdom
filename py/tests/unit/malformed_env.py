#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Environments that are not shaped like one.

Every reader of an environment assumes ``{"jsons": {win_id: pane}, "reload":
{...}}``. An env carrying ``{"jsons": [], "reload": {}}`` used to be stored,
persisted and then answer HTTP 500 on every attempt to open or compare it.
``env_is_valid`` is the one check; a file that fails it reads like an
unparseable one, so it never reaches ``state`` and is left as it is on disk.
"""

import json
import logging
import os

import pytest

from visdom.utils.server_utils import (
    LazyEnvData,
    compare_envs,
    env_is_valid,
    load_env,
    snapshot_env,
)

pytestmark = pytest.mark.unit

GOOD_PANE = {"id": "w1", "type": "text", "content": "hello"}

INVALID = [
    ("not_an_object", []),
    ("jsons_is_missing", {"reload": {}}),
    ("jsons_is_a_list", {"jsons": [], "reload": {}}),
    ("jsons_is_null", {"jsons": None, "reload": {}}),
    ("jsons_is_a_string", {"jsons": "panes", "reload": {}}),
    ("a_pane_is_a_string", {"jsons": {"w1": "not a pane"}, "reload": {}}),
    ("a_pane_is_a_list", {"jsons": {"w1": []}, "reload": {}}),
    ("reload_is_missing", {"jsons": {}}),
    ("reload_is_a_list", {"jsons": {}, "reload": []}),
    ("reload_is_null", {"jsons": {}, "reload": None}),
    ("reload_is_a_string", {"jsons": {}, "reload": "wide"}),
]
INVALID_IDS = [case[0] for case in INVALID]


def _write(env_path, name, payload):
    path = os.path.join(env_path, name + ".json")
    with open(path, "w") as fn:
        fn.write(json.dumps(payload))
    return path


@pytest.mark.parametrize(
    "env",
    [
        {"jsons": {}, "reload": {}},
        {"jsons": {"w1": GOOD_PANE}, "reload": {"w1": [0, 0, 4, 4]}},
        {"jsons": {}, "reload": {}, "experiment": {"name": "run-1"}},
    ],
    ids=["empty", "with_a_pane", "with_experiment"],
)
def test_an_env_of_the_expected_shape_is_valid(env):
    assert env_is_valid(env)


@pytest.mark.parametrize("name, payload", INVALID, ids=INVALID_IDS)
def test_an_env_of_any_other_shape_is_not_valid(name, payload):
    assert not env_is_valid(payload)


@pytest.mark.parametrize("name, payload", INVALID, ids=INVALID_IDS)
def test_the_store_reads_an_invalid_file_as_nothing(
    name, payload, store, env_path, caplog
):
    path = _write(env_path, "broken", payload)

    with caplog.at_level(logging.WARNING):
        assert store.load_env("broken") == {}
    assert path in caplog.text


def test_the_store_still_reads_a_valid_file(store, env_path):
    payload = {"jsons": {"w1": GOOD_PANE}, "reload": {"w1": [0, 0, 4, 4]}}
    _write(env_path, "good", payload)

    assert store.load_env("good") == payload


@pytest.mark.parametrize("name, payload", INVALID, ids=INVALID_IDS)
def test_a_lazy_env_over_an_invalid_file_is_a_value_error(
    name, payload, store, env_path
):
    _write(env_path, "broken", payload)

    with pytest.raises(ValueError, match="broken"):
        LazyEnvData(store, "broken")["jsons"]


@pytest.mark.parametrize("name, payload", INVALID, ids=INVALID_IDS)
def test_priming_a_lazy_env_with_an_invalid_env_is_a_value_error(name, payload, store):
    lazy = LazyEnvData(store, "broken")

    with pytest.raises(ValueError, match="broken"):
        lazy.prime(payload)
    assert not lazy.is_loaded


def test_an_invalid_file_is_left_as_it_is_on_disk(store, env_path):
    payload = {"jsons": {"w1": GOOD_PANE, "w2": "not a pane"}, "reload": {}}
    path = _write(env_path, "broken", payload)
    lazy = LazyEnvData(store, "broken")

    with pytest.raises(ValueError):
        lazy["jsons"]["w3"] = dict(GOOD_PANE, id="w3")

    assert snapshot_env(lazy) is None  # a save skips it
    with open(path) as fn:
        assert json.load(fn) == payload


@pytest.mark.parametrize("name, payload", INVALID, ids=INVALID_IDS)
def test_loading_an_invalid_env_is_a_value_error(name, payload, store, fake_socket):
    with pytest.raises(ValueError, match="broken"):
        load_env({"broken": payload}, "broken", fake_socket, store)
    assert fake_socket.sent == []


def test_loading_an_env_that_does_not_exist_is_not_an_error(store, fake_socket):
    load_env({}, "ghost", fake_socket, store)

    assert [m.get("command") for m in fake_socket.sent] == ["layout", "undo_state"]


@pytest.mark.parametrize("name, payload", INVALID, ids=INVALID_IDS)
def test_comparing_an_invalid_env_is_a_value_error(name, payload, store, fake_socket):
    state = {"main": {"jsons": {}, "reload": {}}, "broken": payload}

    with pytest.raises(ValueError, match="broken"):
        compare_envs(state, ["main", "broken"], fake_socket, store)
    assert fake_socket.sent == []
