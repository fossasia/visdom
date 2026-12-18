#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for importing experiments into an ``ExperimentStore``.

Runs against a real ``JSONStore`` over a temporary directory, so what is
asserted is what a later session would read back.
"""

import copy
import json
import math
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
import time

import pytest

from visdom.data_model import JSONStore
from visdom.data_model.base import DataStore
from visdom.experiments import (
    ExperimentExistsError,
    ExperimentFinishedError,
    ExperimentImportError,
    ExperimentStore,
    parse_experiment,
    STATUS_FAILED,
    STATUS_FINISHED,
    STATUS_RUNNING,
    tags_to_mapping,
)
from visdom.experiments.store import (
    _IMPORT_LOCKS,
    _IMPORT_LOCKS_GUARD,
    _storage_identity,
)
from visdom.utils.server_utils import LazyEnvData

pytestmark = pytest.mark.unit

WINDOWS = {"win_0": {"id": "win_0", "title": "loss"}}


@pytest.fixture
def experiments(store):
    """ExperimentStore over the shared temp-directory JSONStore."""
    return ExperimentStore(store)


@pytest.fixture
def document():
    """A complete historical run, in the stored ``Experiment`` format."""
    return {
        "env_id": "run",
        "name": "Baseline",
        "description": "from 2020",
        "status": STATUS_FINISHED,
        "created_at": 1600000000.0,
        "finished_at": 1600000900.5,
        "params": [
            {"key": "lr", "value": 0.01, "dtype": "float"},
            {"key": "epochs", "value": 10, "dtype": "int"},
            {"key": "amp", "value": True, "dtype": "bool"},
            {"key": "model", "value": {"layers": [64, 32]}, "dtype": "str"},
        ],
        "metrics": [
            {"key": "loss", "value": 1.5, "step": 0, "timestamp": 1600000010.25},
            {"key": "loss", "value": 0.5, "step": 100, "timestamp": 1600000500.75},
            {"key": "acc", "value": 0.9, "step": None, "timestamp": 1600000800.0},
        ],
        "tags": [
            {"key": "dataset", "value": "mnist"},
            {"key": "stable", "value": ""},
        ],
    }


def _reopened(env_path, env_id="run"):
    """Read an experiment through a brand-new store over the directory."""
    return ExperimentStore(JSONStore(env_path)).get_experiment(env_id)


# -- Successful imports -------------------------------------------------------


def test_import_persists_every_field_unchanged(experiments, document, env_path):
    """Times, steps, params, tags and status all survive to disk as given."""
    returned = experiments.import_experiment(document)

    assert returned.to_dict() == document
    assert _reopened(env_path).to_dict() == document


def test_exported_experiment_imports_into_another_store(experiments, tmp_path):
    """What the logging methods stored on one server imports on another."""
    experiments.log_experiment("run", params={"lr": 0.1}, tags={"owner": "alice"})
    experiments.log_metric("run", "loss", 0.4, step=3)
    experiments.log_metric("run", "loss", math.nan, step=4)
    experiments.finish_experiment("run", STATUS_FAILED)
    exported = experiments.get_experiment("run").to_dict()
    other_path = str(tmp_path / "other")

    ExperimentStore(JSONStore(other_path)).import_experiment(exported)

    assert _reopened(other_path).to_dict() == exported


def test_minimal_document_gets_the_model_defaults(experiments):
    """Only identity, status and creation time are required."""
    exp = experiments.import_experiment(
        {"env_id": "run", "status": STATUS_FINISHED, "created_at": 5}
    )

    assert exp.name == "run"
    assert exp.description == ""
    assert exp.finished_at is None  # unknown, so not invented
    assert (exp.params, exp.metrics, exp.tags) == ([], [], [])


def test_metric_order_is_kept_and_decides_the_latest(experiments, document):
    """The document's order is the logged order, even if its clock ran back."""
    document["metrics"].reverse()

    experiments.import_experiment(document)

    exp = experiments.get_experiment("run")
    assert exp.to_dict()["metrics"] == document["metrics"]
    assert exp.latest_metric("loss").step == 0


def test_integral_float_step_is_stored_as_an_integer(experiments, document):
    """JSON does not distinguish 100.0 from 100, so neither does an import."""
    document["metrics"][0]["step"] = 100.0

    step = experiments.import_experiment(document).metrics[0].step

    assert step == 100 and isinstance(step, int)


def test_missing_dtype_is_inferred(experiments, document):
    """A param without a dtype gets the one logging it would have given it."""
    del document["params"][1]["dtype"]

    assert experiments.import_experiment(document).get_param("epochs").dtype == "int"


def test_explicit_dtype_is_preserved_even_when_value_suggests_another_type(
    experiments, document
):
    document["params"][1]["dtype"] = "str"
    assert experiments.import_experiment(document).get_param("epochs").dtype == "str"


def test_explicit_empty_dtype_is_rejected(document):
    document["params"][0]["dtype"] = ""
    with pytest.raises(ExperimentImportError, match="dtype"):
        parse_experiment(document)


@pytest.mark.parametrize("value", [{1: "numeric", "1": "text"}, {None: "null key"}])
def test_nested_parameter_keys_must_be_strings(document, value):
    document["params"] = [{"key": "config", "value": value}]
    with pytest.raises(ExperimentImportError, match="keys must be strings"):
        parse_experiment(document)


@pytest.mark.parametrize("cycle_kind", ["direct", "indirect"])
def test_cyclic_nested_parameter_values_are_rejected(document, cycle_kind):
    nested = {}
    if cycle_kind == "direct":
        nested["self"] = nested
    else:
        child = [nested]
        nested["child"] = child
    document["params"] = [{"key": "config", "value": nested}]

    with pytest.raises(ExperimentImportError, match="cyclic"):
        parse_experiment(document)


def test_string_subclass_keys_cannot_collide_during_json_serialization(document):
    class DistinctString(str):
        __hash__ = object.__hash__
        __eq__ = object.__eq__

    nested = {
        DistinctString("same"): "first",
        DistinctString("same"): "second",
    }
    document["params"] = [{"key": "config", "value": nested}]

    with pytest.raises(ExperimentImportError, match="plain strings"):
        parse_experiment(document)


def test_metric_history_has_a_documented_import_limit(document, monkeypatch):
    from visdom.experiments import importer

    monkeypatch.setattr(importer, "MAX_IMPORT_METRICS", 2)
    document["metrics"] *= 2
    with pytest.raises(ExperimentImportError, match="at most 2 observations"):
        parse_experiment(document)


@pytest.mark.parametrize("value", [math.nan, math.inf])
def test_nonfinite_param_keeps_the_float_dtype(experiments, document, value, env_path):
    """The dtype describes what was logged, not the null it is stored as."""
    document["params"] = [{"key": "lr", "value": value}]

    experiments.import_experiment(document)

    assert _reopened(env_path).to_dict()["params"] == [
        {"key": "lr", "value": None, "dtype": "float"}
    ]


def test_imported_experiment_is_searchable(experiments, document):
    """An import is an ordinary experiment to the query layer."""
    experiments.import_experiment(document)

    found = experiments.search("lr < 0.1 AND loss < 1 AND status = finished")

    assert [exp.env_id for exp in found] == ["run"]


def test_finished_import_refuses_logging(experiments, document):
    """A run imported as finished is as frozen as one that finished here."""
    experiments.import_experiment(document)

    with pytest.raises(ExperimentFinishedError):
        experiments.log_metric("run", "loss", 0.1)


def test_running_import_can_be_continued(experiments, document):
    """A run imported as running accepts further observations."""
    document.update(status=STATUS_RUNNING, finished_at=None)
    experiments.import_experiment(document)

    experiments.log_metric("run", "loss", 0.1, step=200)

    metrics = experiments.get_experiment("run").to_dict()["metrics"]
    assert metrics[:-1] == document["metrics"]
    assert metrics[-1]["step"] == 200


def test_import_does_not_share_structure_with_the_document(store, document):
    """Editing the document afterwards cannot reach the live environment."""
    live = {"run": {"jsons": {}, "reload": {}}}
    original = copy.deepcopy(document)
    ExperimentStore(store, env_provider=live.get).import_experiment(document)
    assert document == original

    document["params"][3]["value"]["layers"].append(16)
    document["metrics"][0]["value"] = 99

    assert live["run"]["experiment"] == original


# -- Duplicates and overwriting -----------------------------------------------


def test_duplicate_is_refused_and_leaves_the_original(experiments, document):
    """Without overwrite, an existing experiment is never replaced."""
    experiments.import_experiment(document)

    with pytest.raises(ExperimentExistsError, match="'run'"):
        experiments.import_experiment({**document, "name": "Other"})

    assert experiments.get_experiment("run").to_dict() == document


def test_null_metadata_key_still_counts_as_existing(experiments, store, document):
    store.save_env("run", {"jsons": {}, "reload": {}, "experiment": None})
    before = store.load_env("run")

    with pytest.raises(ExperimentExistsError):
        experiments.import_experiment(document)

    assert store.load_env("run") == before


@pytest.mark.parametrize("partial", [{}, {"jsons": WINDOWS}, {"reload": {}}])
def test_duplicate_rejection_does_not_complete_live_env(store, document, partial):
    env = {**copy.deepcopy(partial), "experiment": None}
    live = {"run": env}

    with pytest.raises(ExperimentExistsError):
        ExperimentStore(store, env_provider=live.get).import_experiment(document)

    assert live["run"] is env
    assert env == {**partial, "experiment": None}


def test_duplicate_rejection_keeps_cold_lazy_env_cold(store, document):
    stored = {"jsons": WINDOWS, "reload": {}, "experiment": None}
    store.save_env("run", stored)
    lazy = LazyEnvData(store, "run")

    with pytest.raises(ExperimentExistsError):
        ExperimentStore(store, env_provider=lambda env_id: lazy).import_experiment(
            document
        )

    assert not lazy.is_loaded
    assert store.load_env("run") == stored


def test_concurrent_imports_for_one_environment_are_serialized(store, document):
    experiments = ExperimentStore(store)
    start = Barrier(2)

    def import_document(name):
        candidate = copy.deepcopy(document)
        candidate["name"] = name
        start.wait()
        try:
            experiments.import_experiment(candidate)
            return "imported"
        except ExperimentExistsError:
            return "duplicate"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(import_document, ("first", "second")))

    assert sorted(results) == ["duplicate", "imported"]
    assert store.load_env("run")["experiment"]["name"] in {"first", "second"}


def test_distinct_json_stores_share_import_lock_and_cleanup_waiters(
    env_path, monkeypatch
):
    first_store = JSONStore(env_path)
    second_store = JSONStore(env_path)
    windows = {"win": {"id": "win"}}
    first_store.save_env("run", {"jsons": windows, "reload": {}})
    first_experiments = ExperimentStore(first_store)
    second_experiments = ExperimentStore(second_store)
    first_check = Event()
    release_first = Event()
    second_attempting = Event()
    second_check = Event()
    release_second = Event()
    original_load = JSONStore.load_env_checked

    def pause_checks(self, env_id):
        if self is first_store:
            first_check.set()
            assert release_first.wait(timeout=5)
        elif self is second_store:
            second_check.set()
            assert release_second.wait(timeout=5)
        return original_load(self, env_id)

    monkeypatch.setattr(JSONStore, "load_env_checked", pause_checks)
    document = {"env_id": "run", "status": STATUS_FINISHED, "created_at": 1}
    key = (_storage_identity(first_store), "run")

    def import_first():
        return first_experiments.import_experiment({**document, "name": "first"})

    def import_second():
        second_attempting.set()
        return second_experiments.import_experiment({**document, "name": "second"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(import_first)
        try:
            assert first_check.wait(timeout=5)
            second = pool.submit(import_second)
            assert second_attempting.wait(timeout=5)

            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with _IMPORT_LOCKS_GUARD:
                    entry = _IMPORT_LOCKS.get(key)
                    users = entry.users if entry is not None else 0
                if users == 2:
                    break
                Event().wait(0.001)
            assert users == 2  # first holds the lock; second is registered as a waiter
            assert not second_check.is_set()

            release_first.set()
            assert second_check.wait(timeout=5)
            assert first.result(timeout=5).name == "first"
            with _IMPORT_LOCKS_GUARD:
                assert _IMPORT_LOCKS[key].users == 1
            release_second.set()
            with pytest.raises(ExperimentExistsError):
                second.result(timeout=5)
        finally:
            release_first.set()
            release_second.set()

    with _IMPORT_LOCKS_GUARD:
        assert key not in _IMPORT_LOCKS
    expected = {
        **document,
        "name": "first",
        "description": "",
        "finished_at": None,
        "params": [],
        "metrics": [],
        "tags": [],
    }
    assert first_store.load_env("run") == {
        "jsons": windows,
        "reload": {},
        "experiment": expected,
    }
    assert not os.path.exists(os.path.join(env_path, "run.json.tmp"))


def test_unhashable_datastore_can_import(env_path, document):
    class UnhashableJSONStore(JSONStore):
        __hash__ = None

    store = UnhashableJSONStore(env_path)
    imported = ExperimentStore(store).import_experiment(document)
    assert imported.to_dict() == document


def test_valid_empty_stored_environment_can_be_imported(store, document):
    store.save_env("run", {})
    ExperimentStore(store).import_experiment(document)
    assert store.load_env("run")["experiment"] == document


def test_legacy_datastore_read_failure_is_not_treated_as_empty(env_path, document):
    class LegacyFailingStore(JSONStore):
        # Simulate an older backend whose load_env contract maps read errors to {}.
        load_env_checked = DataStore.load_env_checked

        def load_env(self, env_id):
            return {}

    store = LegacyFailingStore(env_path)
    path = os.path.join(env_path, "run.json")
    with open(path, "w") as target:
        target.write("corrupt stored bytes")

    with pytest.raises(ValueError, match="could not be read"):
        ExperimentStore(store).import_experiment(document, overwrite=True)

    with open(path) as source:
        assert source.read() == "corrupt stored bytes"


def test_legacy_canonical_fallback_requires_checked_read_override(env_path, document):
    class LegacyFallbackStore(JSONStore):
        def load_env(self, env_id):
            return {"jsons": {}, "reload": {}}

    store = LegacyFallbackStore(env_path)
    path = os.path.join(env_path, "run.json")
    with open(path, "w") as target:
        target.write("corrupt stored bytes")

    # The legacy default cannot distinguish this fallback from a valid env.
    result = DataStore.load_env_checked(store, "run")
    assert result.exists and result.readable

    class CheckedFallbackStore(LegacyFallbackStore):
        def load_env_checked(self, env_id):
            return type(DataStore.load_env_checked(self, env_id))(
                {"jsons": {}, "reload": {}}, True, False
            )

    checked = CheckedFallbackStore(env_path)
    with pytest.raises(ValueError, match="could not be read"):
        ExperimentStore(checked).import_experiment(document, overwrite=True)

    with open(path) as source:
        assert source.read() == "corrupt stored bytes"


@pytest.mark.parametrize("env_id", ["team/run", " team_run ", "team\\run"])
def test_duplicate_is_found_under_the_sanitised_id(store, document, env_id):
    """Ids the server treats as one env are one env to an import.

    The env is live only: on disk the backend would sanitise the id itself.
    """
    live = {"team_run": {"jsons": {}, "reload": {}}}
    experiments = ExperimentStore(
        store, env_provider=live.get, persist=lambda env_id, env: None
    )
    experiments.log_experiment("team_run")

    with pytest.raises(ExperimentExistsError):
        experiments.import_experiment({**document, "env_id": env_id})


@pytest.mark.parametrize(
    "env_id", ["bad:name", "CON", "nul.txt", "trailing.", "control\x01"]
)
def test_windows_invalid_filename_env_ids_are_rejected(document, env_id):
    with pytest.raises(ExperimentImportError, match="env_id"):
        parse_experiment({**document, "env_id": env_id})


def test_duplicate_is_found_in_a_live_env_not_yet_on_disk(store, document):
    """The environment being served decides, not its file."""
    live = {"run": {"jsons": {}, "reload": {}}}
    ExperimentStore(
        store, env_provider=live.get, persist=lambda env_id, env: None
    ).log_experiment("run")

    with pytest.raises(ExperimentExistsError):
        ExperimentStore(store, env_provider=live.get).import_experiment(document)


def test_overwrite_replaces_rather_than_merges(experiments, document, env_path):
    """Nothing of the replaced experiment survives, even a finished one."""
    experiments.log_experiment("run", params={"old": 1}, tags={"old": "x"})
    experiments.log_metric("run", "old", 1.0)
    experiments.finish_experiment("run")

    experiments.import_experiment(document, overwrite=True)

    assert _reopened(env_path).to_dict() == document


def test_overwrite_without_an_existing_experiment_imports(experiments, document):
    """overwrite permits a replacement; it does not require one."""
    experiments.import_experiment(document, overwrite=True)

    assert experiments.get_experiment("run").to_dict() == document


@pytest.mark.parametrize("overwrite", ["false", 1, None])
def test_overwrite_must_be_a_boolean(experiments, document, overwrite):
    """A truthy string must not destroy an experiment."""
    experiments.log_experiment("run", name="original")

    with pytest.raises(TypeError):
        experiments.import_experiment(document, overwrite=overwrite)

    assert experiments.get_experiment("run").name == "original"


# -- Existing environment windows ---------------------------------------------


@pytest.mark.parametrize("overwrite", [False, True])
def test_import_keeps_the_windows_on_disk(experiments, store, document, overwrite):
    """Only the metadata of an existing environment is written."""
    store.save_env("run", {"jsons": WINDOWS, "reload": {"foo": 1}})
    if overwrite:
        experiments.log_experiment("run")

    experiments.import_experiment(document, overwrite=overwrite)

    assert store.load_env("run") == {
        "jsons": WINDOWS,
        "reload": {"foo": 1},
        "experiment": document,
    }


def test_import_writes_the_live_windows_not_the_stale_file(store, document):
    """Windows opened in memory are kept and closed ones stay closed."""
    store.save_env("run", {"jsons": {"closed": {"id": "closed"}}, "reload": {}})
    live = {"run": {"jsons": dict(WINDOWS), "reload": {}}}

    ExperimentStore(store, env_provider=live.get).import_experiment(document)

    assert live["run"]["experiment"] == document
    assert store.load_env("run")["jsons"] == WINDOWS


def test_import_keeps_the_windows_of_a_lazy_env(store, document):
    """An environment not yet materialised is loaded, not replaced."""
    store.save_env("run", {"jsons": WINDOWS, "reload": {}})
    live = {"run": LazyEnvData(store, "run")}

    ExperimentStore(store, env_provider=live.get).import_experiment(document)

    env = store.load_env("run")
    assert env["jsons"] == WINDOWS
    assert env["experiment"] == document


# -- Environments that are stored but damaged ---------------------------------


@pytest.mark.parametrize("overwrite", [False, True])
@pytest.mark.parametrize("lazy", [False, True])
@pytest.mark.parametrize(
    "content",
    ['{"jsons": {"w": {"id": "w"}}, "reload": {}, "exp', '{"jsons": {"w": {}}}'],
    ids=["truncated", "no_reload"],
)
def test_unreadable_env_is_never_replaced(
    store, document, env_path, content, lazy, overwrite
):
    """An unreadable file is not an absent one, so its bytes are left alone."""
    path = os.path.join(env_path, "run.json")
    with open(path, "w") as fn:
        fn.write(content)
    live = {"run": LazyEnvData(store, "run")} if lazy else {}

    with pytest.raises(ValueError) as raised:
        ExperimentStore(store, env_provider=live.get).import_experiment(
            document, overwrite=overwrite
        )

    assert not isinstance(raised.value, ExperimentImportError)
    with open(path) as fn:
        assert fn.read() == content


@pytest.mark.parametrize("blob", [{"a": 1}, {"env_id": "run", "status": "x"}, [1]])
def test_malformed_experiment_is_a_duplicate_that_can_be_overwritten(
    experiments, store, document, env_path, blob
):
    """Metadata that will not parse still takes an explicit overwrite."""
    with open(os.path.join(env_path, "run.json"), "w") as fn:
        json.dump({"jsons": WINDOWS, "reload": {}, "experiment": blob}, fn)

    with pytest.raises(ExperimentExistsError):
        experiments.import_experiment(document)
    assert store.load_env("run")["experiment"] == blob

    experiments.import_experiment(document, overwrite=True)
    assert store.load_env("run") == {
        "jsons": WINDOWS,
        "reload": {},
        "experiment": document,
    }


# -- Failed imports leave nothing behind --------------------------------------

# Past the interpreter's limit for converting an int to text, so not encodable.
HUGE = 10**5000


@pytest.mark.parametrize("original", [None, {"name": "original"}], ids=["new", "over"])
@pytest.mark.parametrize(
    "change",
    [
        {"env_id": "ru\0n"},
        {"env_id": "ru\ud800n"},
        {"created_at": HUGE},
        {"params": [{"key": "seed", "value": HUGE}]},
        {"params": [{"key": "seed", "value": {"nested": [HUGE]}}]},
        {"metrics": [{"key": "n", "value": HUGE, "timestamp": 1}]},
        {"metrics": [{"key": "n", "value": 1, "step": HUGE, "timestamp": 1}]},
        {"metrics": [{"key": "n", "value": 1, "timestamp": HUGE}]},
    ],
    ids=[
        "null_byte",
        "invalid_unicode",
        "created_at",
        "param",
        "nested_param",
        "metric",
        "step",
        "timestamp",
    ],
)
def test_unstorable_import_is_refused_before_the_env_is_touched(
    store, document, change, original
):
    """What cannot be saved is an invalid document, not a failed save."""
    document.update(change)
    env = {"jsons": dict(WINDOWS), "reload": {}}
    if original is not None:
        env["experiment"] = original
    before = copy.deepcopy(env)

    # serves every id, so an id that got through would reach this env
    with pytest.raises(ExperimentImportError, match=next(iter(change))):
        ExperimentStore(store, env_provider=lambda env_id: env).import_experiment(
            document, overwrite=True
        )

    assert env == before
    assert store.list_envs() == []


@pytest.mark.parametrize("lazy", [False, True])
@pytest.mark.parametrize("replacing", [False, True])
def test_failed_save_is_undone_in_memory(store, document, monkeypatch, lazy, replacing):
    """An import that never reached disk must not look like one that did."""
    if replacing:
        ExperimentStore(store).log_experiment("run", name="original")
    else:
        store.save_env("run", {"jsons": WINDOWS, "reload": {}})
    before = store.load_env("run")
    live = {"run": LazyEnvData(store, "run") if lazy else store.load_env("run")}
    experiments = ExperimentStore(store, env_provider=live.get)

    def full_disk(path, payload):
        raise OSError("no space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(store, "_atomic_write", full_disk)
        with pytest.raises(OSError, match="no space"):
            experiments.import_experiment(document, overwrite=replacing)

    assert dict(live["run"]) == before
    assert store.load_env("run") == before

    experiments.import_experiment(document, overwrite=replacing)
    assert store.load_env("run")["experiment"] == document


@pytest.mark.parametrize(
    "initial",
    [{}, {"jsons": WINDOWS}, {"reload": {}}],
    ids=["empty", "jsons_only", "reload_only"],
)
def test_failed_save_restores_entire_partial_live_env(
    store, document, monkeypatch, initial
):
    """Default fields inserted while preparing an env are rolled back too."""
    env = copy.deepcopy(initial)
    before = copy.deepcopy(env)
    live = {"run": env}
    experiments = ExperimentStore(store, env_provider=live.get)

    def full_disk(path, payload):
        raise OSError("no space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(store, "_atomic_write", full_disk)
        with pytest.raises(OSError, match="no space"):
            experiments.import_experiment(document)

    assert live["run"] is env
    assert env == before
    assert store.list_envs() == []


# -- Invalid data -------------------------------------------------------------


@pytest.mark.parametrize("data", [None, [], "run", 1])
def test_document_must_be_an_object(data):
    with pytest.raises(ExperimentImportError):
        parse_experiment(data)


@pytest.mark.parametrize("field", ["env_id", "status", "created_at"])
def test_required_fields(document, field):
    del document[field]

    with pytest.raises(ExperimentImportError, match=field):
        parse_experiment(document)


@pytest.mark.parametrize(
    "field, value",
    [
        ("env_id", "  "),
        ("env_id", 7),
        ("name", None),
        ("description", 3),
        ("status", "done"),
        ("status", ["finished"]),
        ("created_at", None),
        ("created_at", "2020-09-13"),
        ("created_at", True),
        ("created_at", -1),
        ("created_at", math.nan),
        ("created_at", 10**400),
        ("finished_at", math.inf),
        ("finished_at", 1.0),  # before created_at
        ("params", {"lr": 0.1}),
        ("metrics", None),
        ("tags", {"dataset": "mnist"}),
        ("metrcs", []),
    ],
)
def test_invalid_experiment_field(document, field, value):
    document[field] = value

    with pytest.raises(ExperimentImportError, match=field):
        parse_experiment(document)


def test_running_experiment_cannot_have_finished(document):
    document["status"] = STATUS_RUNNING

    with pytest.raises(ExperimentImportError, match="finished_at"):
        parse_experiment(document)


@pytest.mark.parametrize(
    "section, change",
    [
        ("params", {"key": ""}),
        ("params", {"key": 1}),
        ("params", {"dtype": "complex"}),
        ("params", {"dtype": ["int"]}),
        ("params", {"value": object()}),
        ("params", {"extra": 1}),
        ("metrics", {"key": " "}),
        ("metrics", {"value": "0.5"}),
        ("metrics", {"value": True}),
        ("metrics", {"step": 1.5}),
        ("metrics", {"step": math.nan}),
        ("metrics", {"step": "1"}),
        ("metrics", {"step": True}),
        ("metrics", {"timestamp": None}),
        ("metrics", {"timestamp": -1}),
        ("metrics", {"timestamp": math.inf}),
        ("metrics", {"extra": 1}),
        ("tags", {"key": ""}),
        ("tags", {"key": "x" * 51}),
        ("tags", {"value": 1}),
        ("tags", {"extra": 1}),
    ],
)
def test_invalid_entry(document, section, change):
    document[section][0].update(change)

    with pytest.raises(ExperimentImportError):
        parse_experiment(document)


@pytest.mark.parametrize(
    "section, field",
    [
        ("params", "key"),
        ("params", "value"),
        ("metrics", "key"),
        ("metrics", "value"),
        ("metrics", "timestamp"),
        ("tags", "key"),
        ("tags", "value"),
    ],
)
def test_entry_is_missing_a_field(document, section, field):
    """A missing timestamp in particular is never filled with the present."""
    del document[section][0][field]

    with pytest.raises(ExperimentImportError, match=field):
        parse_experiment(document)


@pytest.mark.parametrize("section", ["params", "metrics", "tags"])
def test_entries_must_be_objects(document, section):
    document[section].append("nope")

    with pytest.raises(ExperimentImportError, match=section):
        parse_experiment(document)


@pytest.mark.parametrize("section", ["params", "tags"])
def test_repeated_names_are_refused(document, section):
    """Only metrics form a series; a second param or tag would be ambiguous."""
    document[section].append(dict(document[section][0]))

    with pytest.raises(ExperimentImportError, match="twice"):
        parse_experiment(document)


def test_tag_names_that_collide_after_trimming_are_refused(document):
    document["tags"].append({"key": " dataset ", "value": "cifar"})

    with pytest.raises(ExperimentImportError):
        parse_experiment(document)


def test_too_many_tags_are_refused(document):
    document["tags"] = [{"key": str(i), "value": ""} for i in range(21)]

    with pytest.raises(ExperimentImportError):
        parse_experiment(document)


def test_tags_round_trip_as_a_mapping(experiments, document):
    """Names are trimmed as the tagging API trims them; values are not."""
    document["tags"] = [{"key": " dataset ", "value": " mnist "}]

    exp = experiments.import_experiment(document)

    assert tags_to_mapping(exp.tags) == {"dataset": " mnist "}


def test_invalid_import_touches_nothing(spy_store, document):
    """A bad last entry leaves the environment as it was, overwrite or not."""
    spy_store.save_env("run", {"jsons": WINDOWS, "reload": {}})
    ExperimentStore(spy_store).log_experiment("run", name="original")
    before = spy_store.load_env("run")
    document["metrics"][-1]["timestamp"] = "yesterday"

    with pytest.raises(ExperimentImportError, match=r"metrics\[2\]"):
        ExperimentStore(spy_store).import_experiment(document, overwrite=True)

    assert spy_store.load_env("run") == before


def test_invalid_import_creates_no_environment(experiments, store, document):
    document["status"] = "done"

    with pytest.raises(ExperimentImportError):
        experiments.import_experiment(document)

    assert store.list_envs() == []
