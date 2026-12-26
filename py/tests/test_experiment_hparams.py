#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Tests for the hyper-parameter endpoint.

Covers the two pieces the endpoint is built from: the ``flatten_experiments``
transform, and the ``/experiments/hparams`` endpoint end-to-end through a real
:class:`~visdom.server.app.Application` with Tornado's ``AsyncHTTPTestCase``.
The endpoint selects experiments (the strict query/env_ids/both modes the
client used to resolve itself), flattens them, and registers an ``hparams``
window; the tests inspect the created window in the app state. Experiments are
seeded through a real ``ExperimentStore`` over a temporary directory.
"""

import asyncio
import copy
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import pytest
import tornado.testing
import tornado.web

from visdom.data_model import JSONStore
from visdom.experiments import (
    METADATA_KEY,
    Experiment,
    ExperimentStore,
    flatten_experiments,
)
from visdom.server.app import Application
from visdom.server.handlers import experiments_handler
from visdom.server.handlers.experiments_handler import (
    MAX_PAGE_OFFSET,
    ExperimentHparamsHandler,
    _resident_experiments,
    _select_hparams,
)
from visdom.utils.server_utils import LazyEnvData

from testutils.fakes import FakeHandler, SpyStore
from testutils.payloads import env_payload

pytestmark = pytest.mark.integration


def seed_experiments(store):
    """Log three runs with heterogeneous params/tags and a metric time series."""
    store.log_experiment(
        "run-a",
        name="alpha",
        params={"lr": 0.1, "epochs": 10},
        tags={"dataset": "mnist"},
    )
    store.log_metric("run-a", "acc", 0.80)

    store.log_experiment(
        "run-b",
        name="beta",
        params={"lr": 0.001, "epochs": 20},
        tags={"dataset": "cifar10", "owner": "mira"},
    )
    store.log_metric("run-b", "acc", 0.55)
    store.log_metric("run-b", "acc", 0.95)
    store.log_metric("run-b", "loss", 0.1)

    store.log_experiment("run-c", name="gamma", params={"momentum": 0.9})


class TestFlattenTransform(unittest.TestCase):
    """flatten_experiments collapses experiment dicts into the records payload."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = ExperimentStore(JSONStore(self._tmp.name))
        seed_experiments(self.store)
        dicts = [experiment.to_dict() for experiment in self.store.search()]
        self.payload = flatten_experiments(dicts)

    def tearDown(self):
        self._tmp.cleanup()

    def _record(self, env_id):
        for record in self.payload["records"]:
            if record["env_id"] == env_id:
                return record
        self.fail("no record for {0!r}".format(env_id))

    def test_one_record_per_run(self):
        self.assertEqual(len(self.payload["records"]), 3)

    def test_key_unions_are_sorted(self):
        self.assertEqual(self.payload["param_keys"], ["epochs", "lr", "momentum"])
        self.assertEqual(self.payload["metric_keys"], ["acc", "loss"])
        self.assertEqual(self.payload["tag_keys"], ["dataset", "owner"])

    def test_latest_metric_value_is_kept(self):
        self.assertEqual(self._record("run-b")["metrics"]["acc"], 0.95)

    def test_params_and_tags_are_maps(self):
        record = self._record("run-a")
        self.assertEqual(record["params"], {"lr": 0.1, "epochs": 10})
        self.assertEqual(record["tags"], {"dataset": "mnist"})

    def test_missing_key_is_absent(self):
        self.assertNotIn("momentum", self._record("run-a")["params"])
        self.assertEqual(self._record("run-c")["tags"], {})

    def test_empty_input_is_empty_payload(self):
        payload = flatten_experiments([])
        self.assertEqual(payload["records"], [])
        self.assertEqual(payload["param_keys"], [])
        self.assertEqual(payload["metric_keys"], [])
        self.assertEqual(payload["tag_keys"], [])

    def test_non_dict_entries_are_skipped(self):
        payload = flatten_experiments([None, "oops", {"env_id": "x"}])
        self.assertEqual(len(payload["records"]), 1)
        self.assertEqual(payload["records"][0]["env_id"], "x")


class TestHparamsEndpoint(tornado.testing.AsyncHTTPTestCase):
    """POST /experiments/hparams selects runs and registers the pane window."""

    def setUp(self):
        self._tmp_dir = tempfile.mkdtemp(prefix="visdom_exp_hparams_api_")
        super().setUp()
        seed_experiments(ExperimentStore(self._app.storage))

    def tearDown(self):
        super().tearDown()
        shutil.rmtree(self._tmp_dir, ignore_errors=True)

    def get_app(self):
        self._app = Application(port=self.get_http_port(), env_path=self._tmp_dir)
        return self._app

    def hparams(self, body):
        return self.fetch(
            "/experiments/hparams",
            method="POST",
            body=json.dumps(body),
            headers={"Content-Type": "application/json"},
        )

    def _window(self, resp):
        win_id = resp.body.decode()
        return self._app.state["main"]["jsons"][win_id]

    def _env_ids(self, resp):
        return [record["env_id"] for record in self._window(resp)["content"]["records"]]

    def page(self, **args):
        return self.fetch(
            "/experiments/hparams/page",
            method="POST",
            body=json.dumps({"win": "hp", **args}),
            headers={"Content-Type": "application/json"},
        )

    def test_query_pages_reach_the_last_match_without_rewriting_the_pane(self):
        query = "epochs > 0"
        store = ExperimentStore(self._app.storage)
        for index in range(5):
            store.log_experiment(f"extra-{index}", params={"epochs": 10})
        expected = [run.env_id for run in store.search(query=query)]
        response = self.hparams({"win": "hp", "query": query, "limit": 3})
        first = copy.deepcopy(self._window(response)["content"])
        assert first["page"] == {"offset": 0, "limit": 3, "total": 7}
        assert len(first["records"]) == 3
        seen = self._env_ids(response)
        self._app.server_state.readonly = True
        for offset in (3, 6, 9):
            reply = self.page(offset=offset)
            assert reply.code == 200
            data = json.loads(reply.body)
            assert data["page"] == {"offset": offset, "limit": 3, "total": 7}
            assert len(data["records"]) == len(expected[offset : offset + 3])
            seen.extend(row["env_id"] for row in data["records"])
        assert seen == expected
        assert not data["records"]
        assert not data["param_keys"]
        assert self._window(response)["content"] == first

    def test_page_offset_is_bounded_before_scanning(self):
        selection = {"query": "epochs > 0", "win": "hp"}
        assert self.hparams(selection).code == 200
        assert self.page(offset=MAX_PAGE_OFFSET).code == 200
        with mock.patch.object(ExperimentStore, "search_page") as scan:
            assert self.page(offset=MAX_PAGE_OFFSET + 1).code == 400
            assert self.hparams({**selection, "offset": 10**12}).code == 400
            update = self.fetch(
                "/experiments/hparams/update",
                method="POST",
                body=json.dumps({"win": "hp", "offset": MAX_PAGE_OFFSET + 1}),
            )
            assert update.code == 400
            scan.assert_not_called()

    def test_query_can_page_through_the_search_window_to_the_last_run(self):
        def runs():
            for index in range(10_004):
                yield Experiment(env_id=f"run-{index}", created_at=index)

        with mock.patch.object(ExperimentStore, "iter_experiments", side_effect=runs):
            response = self.hparams(
                {"win": "hp", "query": "created_at > 0", "offset": 9998, "limit": 3}
            )
            assert response.code == 200
            assert self._env_ids(response) == ["run-5", "run-4", "run-3"]
            last = json.loads(self.page(offset=10001).body)
            assert last["page"] == {"offset": 10001, "limit": 3, "total": 10003}
            assert [row["env_id"] for row in last["records"]] == ["run-2", "run-1"]
            assert not json.loads(self.page(offset=10004).body)["records"]

    def test_page_encodes_nonfinite_resident_metrics_as_null(self):
        assert self.hparams({"win": "hp", "env_ids": ["run-a", "run-b"]}).code == 200
        self._app.state["run-b"] = self._app.storage.load_env("run-b")
        store = ExperimentStore(self._app.storage, env_provider=self._app.state.get)
        store.log_metrics("run-b", {"loss": float("nan"), "error": float("inf")})
        reply = self.page(offset=1, limit=1)
        assert reply.code == 200
        metrics = json.loads(reply.body)["records"][0]["metrics"]
        assert metrics == {"acc": 0.95, "loss": None, "error": None}

    def test_sorted_pages_break_ties_in_scan_order(self):
        store = ExperimentStore(self._app.storage)
        store.log_experiment("run-d", params={"epochs": 10})
        self.hparams({"win": "hp", "query": "epochs > 0", "limit": 1})
        seen = []
        for offset in range(3):
            response = self.page(
                offset=offset, sort_by="param.epochs", descending=False
            )
            seen.append(json.loads(response.body)["records"][0]["env_id"])
        assert seen == ["run-a", "run-d", "run-b"]

    def test_named_selection_filters_and_deduplicates_before_paging(self):
        for query, expected in (
            (None, ["run-c", "run-b", "run-a"]),
            ("epochs > 0", ["run-b", "run-a"]),
        ):
            response = self.hparams(
                {
                    "win": "hp",
                    "query": query,
                    "env_ids": ["run-c", "run-b", "run-b", "run-a"],
                    "limit": 1,
                }
            )
            assert self._env_ids(response) == expected[:1]
            data = json.loads(self.page(offset=1, limit=2).body)
            assert data["page"]["total"] == len(expected)
            assert [row["env_id"] for row in data["records"]] == expected[1:]
        response = self.hparams({"env_ids": ["run-a", "unknown"], "limit": 1})
        assert response.code == 404

    def test_small_results_keep_the_original_content_shape(self):
        response = self.hparams({"win": "hp", "query": "epochs > 0"})
        assert set(self._window(response)["content"]) == {
            "records",
            "param_keys",
            "metric_keys",
            "tag_keys",
        }
        assert self.page(win="missing").code == 404
        for bad in (
            {"offset": -1},
            {"offset": True},
            {"limit": 0},
            {"limit": 1001},
            {"limit": 1.5},
        ):
            assert self.page(**bad).code == 400
            assert self.hparams({"query": "epochs > 0", **bad}).code == 400
        assert self.page(sort_by=[]).code == 400
        assert self.page(descending="false").code == 400

    def test_query_creates_hparams_window(self):
        """A query registers an hparams window holding the matching runs."""
        resp = self.hparams({"query": "lr < 0.01"})
        self.assertEqual(resp.code, 200)
        window = self._window(resp)
        self.assertEqual(window["type"], "hparams")
        self.assertEqual(self._env_ids(resp), ["run-b"])

    def test_content_carries_column_unions(self):
        """The window content is the flattened matrix with column-name unions."""
        resp = self.hparams({"query": "epochs > 0"})
        content = self._window(resp)["content"]
        self.assertEqual(content["param_keys"], ["epochs", "lr"])
        self.assertEqual(content["metric_keys"], ["acc", "loss"])

    def test_env_ids_selects_and_orders(self):
        """env_ids alone selects only the named runs, in the order given."""
        resp = self.hparams({"env_ids": ["run-c", "run-a"]})
        self.assertEqual(self._env_ids(resp), ["run-c", "run-a"])

    def test_unknown_env_id_is_404(self):
        """An env_id without an experiment is an error, not a quiet omission."""
        resp = self.hparams({"env_ids": ["run-a", "ghost"]})
        self.assertEqual(resp.code, 404)
        self.assertIn("ghost", resp.reason)

    def test_unknown_env_id_reason_is_ascii(self):
        """A non-latin-1 id is escaped into the reason rather than crashing it."""
        resp = self.hparams({"env_ids": ["ruñ-✓"]})
        self.assertEqual(resp.code, 404)
        resp.reason.encode("ascii")

    def test_both_intersects_ordered(self):
        """query + env_ids returns the intersection, ordered by env_ids."""
        resp = self.hparams({"query": "acc > 0.9", "env_ids": ["run-b", "run-a"]})
        self.assertEqual(self._env_ids(resp), ["run-b"])

    def test_both_rejects_unknown_env_id(self):
        """Under both, an id that names no experiment is still a 404."""
        resp = self.hparams({"query": "acc > 0.9", "env_ids": ["run-b", "ghost"]})
        self.assertEqual(resp.code, 404)

    def test_win_id_is_honoured(self):
        """A supplied win id is the window the pane is registered under."""
        resp = self.hparams({"query": "epochs > 0", "win": "hp1"})
        self.assertEqual(resp.body.decode(), "hp1")
        self.assertIn("hp1", self._app.state["main"]["jsons"])

    def test_window_carries_its_selection(self):
        """The resolved selection is stored on the window for later updates."""
        resp = self.hparams({"query": "lr < 0.01"})
        self.assertEqual(
            self._window(resp)["hparams"],
            {"query": "lr < 0.01", "env_ids": None, "mode": "query"},
        )

    def test_pane_is_on_disk_at_creation(self):
        """Creating the pane saves the env, so the pane survives a crash."""
        resp = self.hparams({"query": "lr < 0.01", "win": "hp1"})
        self.assertEqual(resp.code, 200)
        with open(os.path.join(self._tmp_dir, "main.json")) as fn:
            env = json.load(fn)
        window = env["jsons"]["hp1"]
        self.assertEqual(window["type"], "hparams")
        self.assertEqual(window["hparams"]["query"], "lr < 0.01")
        self.assertEqual(
            [record["env_id"] for record in window["content"]["records"]],
            ["run-b"],
        )

    def test_no_selection_is_400(self):
        """With neither query nor env_ids there is nothing to select."""
        self.assertEqual(self.hparams({}).code, 400)

    def test_mode_query_rejects_env_ids(self):
        resp = self.hparams(
            {"query": "acc > 0.9", "env_ids": ["run-a"], "mode": "query"}
        )
        self.assertEqual(resp.code, 400)

    def test_mode_env_ids_rejects_query(self):
        resp = self.hparams(
            {"query": "acc > 0.9", "env_ids": ["run-b"], "mode": "env_ids"}
        )
        self.assertEqual(resp.code, 400)

    def test_mode_both_requires_both(self):
        self.assertEqual(self.hparams({"query": "acc > 0.9", "mode": "both"}).code, 400)

    def test_bad_query_is_400(self):
        self.assertEqual(self.hparams({"query": "lr <<< 3"}).code, 400)

    def test_env_ids_must_be_a_list(self):
        self.assertEqual(self.hparams({"env_ids": "run-a"}).code, 400)

    def test_unknown_mode_is_400(self):
        self.assertEqual(
            self.hparams({"query": "acc > 0.9", "mode": "sideways"}).code, 400
        )


class TestHparamsEndpointValidation(tornado.testing.AsyncHTTPTestCase):
    """POST /experiments/hparams answers 400 for a body it cannot read.

    The body used to be decoded with a bare ``json_decode`` and its ``eid``,
    ``win`` and ``opts`` used as given, so a body that was not JSON, was not an
    object, or carried one of those under the wrong type escaped as the
    exception it raised and a 500. These tests hold every one of those shapes
    to a 400 naming the field, and to the guarantee that comes with it: a
    refused request registers no pane and brings no env into being.
    """

    def setUp(self):
        self._tmp_dir = tempfile.mkdtemp(prefix="visdom_exp_hparams_valid_")
        super().setUp()
        seed_experiments(ExperimentStore(self._app.storage))

    def tearDown(self):
        super().tearDown()
        shutil.rmtree(self._tmp_dir, ignore_errors=True)

    def get_app(self):
        self._app = Application(port=self.get_http_port(), env_path=self._tmp_dir)
        return self._app

    def hparams_raw(self, body):
        """POST a body exactly as given, so a test can send JSON that is not."""
        return self.fetch(
            "/experiments/hparams",
            method="POST",
            body=body,
            headers={"Content-Type": "application/json"},
        )

    def hparams(self, body):
        return self.hparams_raw(json.dumps(body))

    def test_a_body_that_is_not_json_is_400(self):
        resp = self.hparams_raw("{not json")
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)

    def test_a_body_that_is_not_an_object_is_400(self):
        resp = self.hparams_raw("[1, 2, 3]")
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be an object", resp.reason)

    def test_a_blank_body_names_no_selection_so_it_is_400(self):
        """Decoded as an empty object, a blank body is a missing selection."""
        for body in (b"", b"   "):
            resp = self.hparams_raw(body)
            self.assertEqual(resp.code, 400)
            self.assertIn("a query, env_ids, or both is required", resp.reason)

    def test_a_non_string_eid_is_400(self):
        for eid in (5, ["main"], True):
            resp = self.hparams({"query": "lr < 0.01", "eid": eid})
            self.assertEqual(resp.code, 400)
            self.assertIn("'eid' must be a string", resp.reason)
        # the app brings a materialized ``main`` into being on its own; a
        # refused request brings nothing else in, and no pane into it.
        self.assertEqual(set(self._app.state), {"main"})
        self.assertEqual(self._app.state["main"]["jsons"], {})

    def test_a_win_that_is_not_a_non_empty_string_is_400(self):
        for win in (["hp1"], {}, "", True):
            resp = self.hparams({"query": "lr < 0.01", "win": win})
            self.assertEqual(resp.code, 400)
            self.assertIn("'win' must be a non-empty string or a number", resp.reason)
        self.assertEqual(set(self._app.state), {"main"})
        self.assertEqual(self._app.state["main"]["jsons"], {})

    def test_a_number_names_a_window_as_it_always_has(self):
        """``window()`` files a pane under ``str(win)``, and the client takes
        ``win`` here as it does for the plotting methods, where a number has
        always been accepted and stringified -- ``42`` registers ``"42"``."""
        resp = self.hparams({"query": "lr < 0.01", "win": 42})
        self.assertEqual(resp.code, 200)
        self.assertEqual(resp.body.decode(), "42")
        self.assertIn("42", self._app.state["main"]["jsons"])

    def test_data_that_is_not_an_object_is_400(self):
        """Neither hparams route reads ``data`` -- the pane's content is built
        from the selection -- but a body that sends one that is not an object
        still names the field rather than passing quietly. A ``null`` is
        supplied, not omitted, so it is refused like the rest."""
        for data in (5, "junk", [], None):
            resp = self.hparams({"query": "lr < 0.01", "data": data})
            self.assertEqual(resp.code, 400)
            self.assertIn("'data' must be an object", resp.reason)
        self.assertEqual(set(self._app.state), {"main"})
        self.assertEqual(self._app.state["main"]["jsons"], {})

    def test_a_body_nested_past_the_recursion_limit_is_400(self):
        """Unterminated, so the parse fails on every Python: where the
        recursion limit ends it early the failure is the depth, and where
        it does not, there is no closing bracket to find. Either way it is
        the decoder that refuses the body -- as unreadable as one that is
        not JSON at all, where the ``RecursionError`` it raises used to
        escape the shared decoder and reach the client as a 500."""
        resp = self.hparams_raw("[" * 100_000)
        self.assertEqual(resp.code, 400)
        self.assertIn("request body must be valid JSON", resp.reason)

    def test_a_deep_balanced_body_is_still_never_a_500(self):
        """A balanced body this deep decodes on Pythons whose parser reads
        past it, and the object rule then refuses the array -- on the
        others the decoder refuses the depth first. Which of the two rules
        fires depends on the Python, so only the code is asserted here. The
        object rule itself is asserted separately, on a body every Python
        decodes, by ``test_a_body_that_is_not_an_object_is_400`` above."""
        resp = self.hparams_raw("[" * 100_000 + "]" * 100_000)
        self.assertEqual(resp.code, 400)

    def test_opts_that_are_not_an_object_are_400(self):
        for opts in (5, "sweep", ["lr"]):
            resp = self.hparams({"query": "lr < 0.01", "opts": opts})
            self.assertEqual(resp.code, 400)
            self.assertIn("'opts' must be an object", resp.reason)
        self.assertEqual(set(self._app.state), {"main"})
        self.assertEqual(self._app.state["main"]["jsons"], {})

    def test_the_requests_the_client_sends_still_answer(self):
        """A named win with pane options still creates the titled pane."""
        resp = self.hparams(
            {"query": "lr < 0.01", "win": "hp9", "opts": {"title": "Sweep"}}
        )
        self.assertEqual(resp.code, 200)
        self.assertEqual(resp.body.decode(), "hp9")
        window = self._app.state["main"]["jsons"]["hp9"]
        self.assertEqual(window["title"], "Sweep")


if __name__ == "__main__":
    unittest.main()


def edit_tags_in_memory(env_path, env_id, tags):
    """Load ``env_id`` whole and retag it without writing the change to disk.

    Returns the env, which now answers with ``tags`` while its file still holds
    the old ones -- the state an env is in between an edit and the autosave.
    """
    env = JSONStore(env_path).load_env(env_id)
    ExperimentStore(
        JSONStore(env_path),
        env_provider=lambda eid: env if eid == env_id else None,
        persist=lambda eid, data: None,
    ).update_tags(env_id, tags)
    return env


class TestHparamsPaneStaysOffTheLoop(tornado.testing.AsyncHTTPTestCase):
    """Building a pane reads and writes disk, and none of it on the loop.

    A query selection reads the metadata of every environment the store knows,
    and an ``env_ids`` one a file per id -- each of them a whole environment
    file to parse. Done on the loop, that is every other request and socket
    stalled for as long as the reads take.
    """

    def setUp(self):
        self._tmp_dir = tempfile.mkdtemp(prefix="visdom_exp_hparams_loop_")
        # Seeded before the app is built, so the runs exist only on disk: the
        # server knows them by their files and has never materialised them.
        seed_experiments(ExperimentStore(JSONStore(self._tmp_dir)))
        super().setUp()
        # Booting lists the env directory to build the lazy state; only what a
        # request goes on to do counts here.
        self.spy.threads.clear()

    def tearDown(self):
        super().tearDown()
        shutil.rmtree(self._tmp_dir, ignore_errors=True)

    def get_app(self):
        # ``ServerState`` takes its own reference to the store at construction,
        # so the spy has to be the store the app builds for itself.
        with mock.patch("visdom.server.app.JSONStore", SpyStore):
            self._app = Application(port=self.get_http_port(), env_path=self._tmp_dir)
        self.spy = self._app.storage
        return self._app

    def hparams(self, body):
        return self.fetch(
            "/experiments/hparams",
            method="POST",
            body=json.dumps(body),
            headers={"Content-Type": "application/json"},
        )

    def records(self, resp):
        win = self._app.state["main"]["jsons"][resp.body.decode()]
        return {record["env_id"]: record for record in win["content"]["records"]}

    def assertReachedOffLoop(self, *methods):
        """Each of ``methods`` reached the store, and only on the storage worker."""
        for method in methods:
            ran = [name for called, name in self.spy.threads if called == method]
            self.assertTrue(ran, "{0} never reached the store".format(method))
            for name in ran:
                self.assertTrue(name.startswith("visdom-storage"), (method, name))

    def test_a_query_selection_reads_on_the_storage_worker(self):
        resp = self.hparams({"query": "lr < 0.01"})

        self.assertEqual(resp.code, 200)
        self.assertEqual(list(self.records(resp)), ["run-b"])
        self.assertReachedOffLoop("list_envs", "load_experiment")

    def test_an_env_ids_selection_reads_on_the_storage_worker(self):
        resp = self.hparams({"env_ids": ["run-c", "run-a"]})

        self.assertEqual(resp.code, 200)
        self.assertEqual(self.spy.calls["load_experiment"], ["run-c", "run-a"])
        self.assertReachedOffLoop("load_experiment")

    def _snapshot_taken_for(self, body):
        """Post ``body`` and return the resident ids the worker was handed."""
        taken = []
        select = experiments_handler._select_hparams

        def capture(store, spec, resident):
            taken.append(sorted(resident))
            return select(store, spec, resident)

        with mock.patch.object(experiments_handler, "_select_hparams", capture):
            resp = self.hparams(body)

        self.assertEqual(resp.code, 200)
        self.assertEqual(len(taken), 1)
        return taken[0]

    def _make_resident(self, *env_ids):
        for env_id in env_ids:
            self._app.state[env_id] = JSONStore(self._tmp_dir).load_env(env_id)

    def test_an_env_ids_selection_copies_only_the_named_envs(self):
        """The copy the loop takes is the ids asked for and nothing else.

        The blobs carry the runs' metric histories, so copying every resident
        env would charge a two-run pane -- and every live rebuild of it -- the
        whole of what the server is holding.
        """
        self._make_resident("run-a", "run-b", "run-c")

        self.assertEqual(self._snapshot_taken_for({"env_ids": ["run-a"]}), ["run-a"])

    def test_a_query_selection_still_copies_every_resident_env(self):
        """It reads every environment the store knows, so it needs them all."""
        self._make_resident("run-a", "run-b", "run-c")

        taken = self._snapshot_taken_for({"query": "epochs > 0"})

        self.assertEqual(
            [env_id for env_id in taken if env_id != "main"],
            ["run-a", "run-b", "run-c"],
        )

    def test_the_pane_is_saved_on_the_storage_worker(self):
        resp = self.hparams({"env_ids": ["run-a"]})

        self.assertEqual(resp.code, 200)
        self.assertIn("main", self.spy.calls["save_env"])
        self.assertReachedOffLoop("save_env")

    def test_no_store_call_the_request_makes_runs_on_the_loop(self):
        """Registering the window reads its env too; that read is not exempt.

        The pane goes into ``run-a``, which the server knows only by its file,
        so putting a window in it has to bring the env in off disk first.
        """
        resp = self.hparams({"query": "epochs > 0", "eid": "run-a", "win": "hp"})

        self.assertEqual(resp.code, 200)
        self.assertTrue(self.spy.threads)
        on_loop = [
            (method, name)
            for method, name in self.spy.threads
            if not name.startswith("visdom-storage")
        ]
        self.assertEqual(on_loop, [])

    def test_a_disk_only_env_keeps_the_windows_its_file_holds(self):
        """A pane lands in an env the server has never seen without losing it.

        The file is written after the app has booted, so ``state`` has no entry
        for it at all -- not even a cold one. Registering a window into an id
        ``state`` does not know creates an empty env, and saving that env is
        what puts an empty file over one full of windows, so the env has to be
        read back off disk before the pane goes into it.
        """
        JSONStore(self._tmp_dir).save_env("late", env_payload("plot_0"))

        resp = self.hparams({"env_ids": ["run-a"], "eid": "late"})

        self.assertEqual(resp.code, 200)
        self.assertIn("plot_0", self._app.state["late"]["jsons"])
        saved = JSONStore(self._tmp_dir).load_env("late")
        self.assertEqual(sorted(saved["jsons"]), sorted(["plot_0", resp.body.decode()]))
        self.assertReachedOffLoop("load_env")

    def test_an_env_held_in_memory_wins_over_its_file(self):
        """The worker reads files, but an env the server is holding answers
        from the copy the loop took of it, never from its stale file."""
        self._app.state["run-a"] = edit_tags_in_memory(
            self._tmp_dir, "run-a", {"dataset": "memory-only"}
        )
        self.spy.calls["load_experiment"].clear()

        resp = self.hparams({"env_ids": ["run-a", "run-b"]})

        self.assertEqual(resp.code, 200)
        self.assertEqual(
            self.records(resp)["run-a"]["tags"], {"dataset": "memory-only"}
        )
        self.assertEqual(self.spy.calls["load_experiment"], ["run-b"])


class TestHparamsCreateRaces(tornado.testing.AsyncHTTPTestCase):
    """The loop serves other requests while the selection is read.

    The pane's env is read before that selection and materialised once it is
    back, so a delete that lands in between is answered rather than undone.
    Each test parks one selection, changes the state from the loop, then lets
    the selection go; it is held with events rather than by yielding a few
    times, so the interleaving does not depend on how quickly the storage
    worker happens to answer.
    """

    def setUp(self):
        self._tmp_dir = tempfile.mkdtemp(prefix="visdom_exp_hparams_race_")
        super().setUp()
        seed_experiments(ExperimentStore(self._app.storage))
        self.held = []

    def tearDown(self):
        super().tearDown()
        shutil.rmtree(self._tmp_dir, ignore_errors=True)

    def get_app(self):
        self._app = Application(port=self.get_http_port(), env_path=self._tmp_dir)
        return self._app

    def post(self, body):
        return self.http_client.fetch(
            self.get_url("/experiments/hparams"),
            method="POST",
            body=json.dumps(body),
            headers={"Content-Type": "application/json"},
            raise_error=False,
        )

    def hold_selections(self):
        """Park every selection until the test releases it.

        Returns a patch whose selections announce themselves on ``self.held``
        as ``(started, release)`` event pairs, in the order they begin.
        """
        build = ExperimentHparamsHandler._build_content_off_loop

        async def held_build(handler, spec):
            started, release = asyncio.Event(), asyncio.Event()
            self.held.append((started, release))
            started.set()
            await release.wait()
            return await build(handler, spec)

        return mock.patch.object(
            ExperimentHparamsHandler,
            "_build_content_off_loop",
            staticmethod(held_build),
        )

    async def wait_held(self, count):
        """Wait until ``count`` selections are parked."""
        while len(self.held) < count:
            await asyncio.sleep(0.001)
        await self.held[count - 1][0].wait()

    @tornado.testing.gen_test
    async def test_an_env_deleted_during_the_read_is_not_brought_back(self):
        await self.post({"env_ids": ["run-a"], "win": "hp1", "eid": "dash"})

        with self.hold_selections():
            pending = self.post({"env_ids": ["run-a"], "win": "hp2", "eid": "dash"})
            await self.wait_held(1)
            # the shape a delete leaves behind while the worker still has it:
            # out of state, and marked on its way to disk. Without the mark the
            # env is only absent, and the file it still has is materialised
            # again rather than refused. The mark is set here rather than taken
            # from a real delete so that it stays put for the whole of the
            # read, which pins the in-flight branch on its own;
            # ``test_a_delete_that_finishes_first_still_refuses_the_pane``
            # drives the real handler to cover the delete that is over before
            # the check runs, which this marker would otherwise hide.
            del self._app.state["dash"]
            self._app.server_state.deleting_envs["dash"] = 1
            self.held[0][1].set()
            resp = await pending

        self.assertEqual(resp.code, 400)
        self.assertNotIn("dash", self._app.state)

    @tornado.testing.gen_test
    async def test_a_delete_that_finishes_first_still_refuses_the_pane(self):
        """The real delete path, run to completion before the pane is built.

        ``deleting_envs`` is cleared the moment the worker is done, so a delete
        that outruns the selection leaves no mark for the resumed request to
        find. With the env known only by its file there is no ``state`` entry
        to have changed identity either, which together is how a deleted env
        came back carrying a pane: the create passed both checks, registered
        the window into a fresh env and saved it behind the delete.
        """
        await self.post({"env_ids": ["run-a"], "win": "hp1", "eid": "dash"})
        env_file = os.path.join(self._tmp_dir, "dash.json")
        self.assertTrue(os.path.exists(env_file))
        # the server now knows the env only by its file, as it would after a
        # restart; this is what leaves the create nothing to compare against.
        del self._app.state["dash"]

        with self.hold_selections():
            pending = self.post({"env_ids": ["run-a"], "win": "hp2", "eid": "dash"})
            await self.wait_held(1)

            await self.http_client.fetch(
                self.get_url("/delete_env"),
                method="POST",
                body=json.dumps({"eid": "dash"}),
                headers={"Content-Type": "application/json"},
            )
            # the delete is settled: nothing is in flight for the create to
            # notice when it resumes.
            self.assertEqual(self._app.server_state.deleting_envs, {})
            self.assertFalse(os.path.exists(env_file))

            self.held[0][1].set()
            resp = await pending

        self.assertEqual(resp.code, 400)
        self.assertNotIn("dash", self._app.state)
        self.assertFalse(os.path.exists(env_file))

    @tornado.testing.gen_test
    async def test_an_env_replaced_during_the_read_is_rejected(self):
        """A deleted env recreated under the same name is not the target."""
        await self.post({"env_ids": ["run-a"], "win": "hp1", "eid": "dash"})

        with self.hold_selections():
            pending = self.post({"env_ids": ["run-a"], "win": "hp2", "eid": "dash"})
            await self.wait_held(1)
            self._app.state["dash"] = {"jsons": {}, "reload": {}}
            self.held[0][1].set()
            resp = await pending

        self.assertEqual(resp.code, 400)
        self.assertEqual(self._app.state["dash"]["jsons"], {})

    @tornado.testing.gen_test
    async def test_an_env_the_server_never_knew_is_still_created(self):
        """Only a target that was there and went away is refused."""
        with self.hold_selections():
            pending = self.post({"env_ids": ["run-a"], "win": "hp1", "eid": "fresh"})
            await self.wait_held(1)
            self.held[0][1].set()
            resp = await pending

        self.assertEqual(resp.code, 200)
        self.assertIn("hp1", self._app.state["fresh"]["jsons"])

    @tornado.testing.gen_test
    async def test_an_env_created_during_the_read_receives_the_pane(self):
        """An env that appeared while the selection ran is not a conflict."""
        with self.hold_selections():
            pending = self.post({"env_ids": ["run-a"], "win": "hp1", "eid": "fresh"})
            await self.wait_held(1)
            self._app.state["fresh"] = {
                "jsons": {"other": {"id": "other", "type": "text"}},
                "reload": {},
            }
            self.held[0][1].set()
            resp = await pending

        self.assertEqual(resp.code, 200)
        self.assertEqual(sorted(self._app.state["fresh"]["jsons"]), ["hp1", "other"])


class TestSelectHparams(unittest.TestCase):
    """The worker half of the endpoint, driven without a server."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        seed_experiments(ExperimentStore(JSONStore(self._tmp.name)))
        self.store = SpyStore(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def spec(self, env_ids):
        return ExperimentHparamsHandler._resolve_spec(None, env_ids, None)

    def test_a_resident_copy_is_served_without_reading_its_file(self):
        env = edit_tags_in_memory(self._tmp.name, "run-a", {"dataset": "memory-only"})
        resident = {"run-a": {METADATA_KEY: env[METADATA_KEY]}}

        content = _select_hparams(self.store, self.spec(["run-a"]), resident)

        self.assertEqual(content["records"][0]["tags"], {"dataset": "memory-only"})
        self.assertEqual(self.store.calls["load_experiment"], [])

    def test_an_id_with_no_experiment_is_still_a_404(self):
        with self.assertRaises(tornado.web.HTTPError) as caught:
            _select_hparams(self.store, self.spec(["run-a", "ghost"]), {})

        self.assertEqual(caught.exception.status_code, 404)


class TestResidentExperiments(unittest.TestCase):
    """What the loop hands the worker about the envs it is holding."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = SpyStore(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def env(self, env_id, **params):
        return {
            METADATA_KEY: {
                "env_id": env_id,
                "params": [{"key": k, "value": v} for k, v in params.items()],
            }
        }

    def test_a_blob_crosses_over_as_it_stands(self):
        """No deep copy: copying every resident experiment to hand the worker
        a selection puts all of the server's metadata through the loop first."""
        env = self.env("run-a", lr=0.1)

        resident = _resident_experiments({"run-a": env})

        self.assertIs(resident["run-a"][METADATA_KEY], env[METADATA_KEY])

    def test_a_blob_the_loop_replaces_leaves_the_handed_one_alone(self):
        """Which is what makes handing the object over safe: a write rebinds
        ``env["experiment"]`` rather than editing the dict the worker holds."""
        env = self.env("run-a", lr=0.1)
        resident = _resident_experiments({"run-a": env})

        ExperimentStore(
            self.store,
            env_provider=lambda eid: env if eid == "run-a" else None,
            persist=lambda eid, data: None,
        ).log_experiment("run-a", params={"lr": 0.2})

        self.assertEqual(resident["run-a"][METADATA_KEY]["params"][0]["value"], 0.1)

    def test_a_materialised_env_with_no_experiment_is_kept_as_an_empty_one(self):
        resident = _resident_experiments({"run-a": {"jsons": {}}})

        self.assertEqual(resident, {"run-a": {}})

    def test_an_env_never_read_off_disk_is_left_to_its_file(self):
        state = {"run-a": LazyEnvData(self.store, "run-a")}

        self.assertEqual(_resident_experiments(state), {})

    def test_named_ids_bound_the_walk(self):
        """An ``env_ids`` selection cannot reach past the ids it names, so the
        envs the server holds beyond them are never visited."""
        state = {"run-a": self.env("run-a"), "run-b": self.env("run-b")}

        resident = _resident_experiments(state, ["run-a", "run-a", "ghost"])

        self.assertEqual(list(resident), ["run-a"])


class TestHparamsPaneRejectsAStaleEnv(unittest.TestCase):
    """The env a pane targets has to be the same env when the pane is written.

    Selecting the runs and materialising the destination both yield the loop,
    and a delete or a fork landing in between leaves a different env -- or none
    at all -- under the id the request named. Registering the window regardless
    would put the pane in an env nobody asked for, or bring a just-deleted one
    back, and then save it there.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        seed_experiments(ExperimentStore(JSONStore(self._tmp.name)))
        self.store = SpyStore(self._tmp.name)
        self.handler = FakeHandler(state={}, storage=self.store)

    def tearDown(self):
        self._tmp.cleanup()

    def build_pane(self, eid, meanwhile=None):
        """Run the endpoint, letting ``meanwhile`` edit state mid-build.

        It stands in for whatever else the loop ran while the selection was on
        the storage worker: the selection itself has no bearing on the check,
        so it is replaced rather than raced against.
        """

        async def selection(handler, spec):
            if meanwhile is not None:
                meanwhile(handler)
            return flatten_experiments([])

        with mock.patch.object(
            ExperimentHparamsHandler,
            "_build_content_off_loop",
            staticmethod(selection),
        ):
            asyncio.run(
                ExperimentHparamsHandler.wrap_func(
                    self.handler, {"env_ids": ["run-a"], "eid": eid}
                )
            )

    def delete_env(self, handler):
        """Take an env out of state the way ``DeleteEnvHandler`` does."""
        handler.state.pop("main", None)
        handler.deleting_envs["main"] = 1

    def test_an_env_replaced_mid_build_is_rejected(self):
        self.handler.state["main"] = env_payload("plot_0")
        replacement = env_payload("other_0")

        def replace(handler):
            handler.state["main"] = replacement

        with self.assertRaises(tornado.web.HTTPError) as caught:
            self.build_pane("main", replace)

        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(list(replacement["jsons"]), ["other_0"])
        self.assertEqual(self.store.calls["save_env"], [])

    def test_an_env_deleted_mid_build_is_not_recreated(self):
        self.handler.state["main"] = env_payload("plot_0")

        with self.assertRaises(tornado.web.HTTPError) as caught:
            self.build_pane("main", self.delete_env)

        self.assertEqual(caught.exception.status_code, 400)
        self.assertNotIn("main", self.handler.state)
        self.assertEqual(self.store.calls["save_env"], [])

    def test_an_env_being_deleted_is_not_recreated_by_the_pane(self):
        """A destination the server knows only by its file, deleted mid-build.

        ``state`` held nothing under the id, so there is no entry to compare
        against and the delete on its way to disk is the only sign the
        destination is gone. Creating the env regardless would queue the pane's
        save behind that delete on the one storage worker, so the env the user
        deleted would come back holding nothing but the pane.
        """
        self.store.save_env("filed", env_payload("plot_0"))
        self.store.calls["save_env"].clear()

        def start_delete(handler):
            handler.deleting_envs["filed"] = 1

        with self.assertRaises(tornado.web.HTTPError) as caught:
            self.build_pane("filed", start_delete)

        self.assertEqual(caught.exception.status_code, 400)
        self.assertNotIn("filed", self.handler.state)
        self.assertEqual(self.store.calls["save_env"], [])

    def test_an_env_absent_from_the_start_is_created(self):
        """Nothing was there to go stale, so the pane creates the env."""
        self.build_pane("fresh")

        self.assertEqual(self.store.calls["save_env"], ["fresh"])
        window_id = self.handler.body
        self.assertEqual(
            self.handler.state["fresh"]["jsons"][window_id]["type"], "hparams"
        )

    def test_a_cold_env_primed_in_place_is_not_stale(self):
        """Priming a ``LazyEnvData`` edits the object state already holds.

        The identity the check compares is the entry's, not its contents', so
        the read every cold destination needs must not read as a replacement.
        """
        self.store.save_env("cold", env_payload("plot_0"))
        self.handler.state["cold"] = LazyEnvData(self.store, "cold")
        self.store.calls["save_env"].clear()

        self.build_pane("cold")

        self.assertEqual(self.store.calls["save_env"], ["cold"])
        self.assertIn("plot_0", self.handler.state["cold"]["jsons"])
