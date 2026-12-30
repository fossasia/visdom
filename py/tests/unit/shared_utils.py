#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for ``visdom.utils.shared_utils``.

These helpers sit under every JSON response the server writes and every plot
payload the client builds, but nothing in the suite exercised them directly.
Two of them are subtle enough to be worth pinning down explicitly:

* ``_sanitize_nans`` changes *shape* as well as values — a tuple comes back as
  a list — because JSON has no tuple.
* ``warn_once`` dedupes against a module-level set, so a warning raised by one
  test silently suppresses the same warning in another. ``conftest.py`` carries
  an autouse fixture for that; the paired tests below are what prove it works.
"""

import copy
import io
import itertools
import json
import math
import os
import threading
import time
import uuid
import warnings
from fractions import Fraction

import numpy as np
import pytest

from visdom.utils import shared_utils
from visdom.utils.shared_utils import (
    NanSafeEncoder,
    _coerce_image_slider_index,
    _is_missing_value,
    _sanitize_nans,
    ensure_dir_exists,
    get_new_window_id,
    get_rand_id,
    get_visdom_path,
    warn_once,
)

pytestmark = pytest.mark.unit


# -- _sanitize_nans ----------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        np.float32("nan"),
        np.float64("inf"),
        np.float64("-inf"),
    ],
)
def test_sanitize_replaces_non_finite_floats(value):
    """NaN and both infinities become None, whatever float type carries them."""
    assert _sanitize_nans(value) is None


@pytest.mark.parametrize(
    "value",
    [0, -1, 3.5, np.float64(2.5), "text", "", None, True, False, b"bytes"],
)
def test_sanitize_leaves_everything_else_alone(value):
    """Finite numbers, strings, booleans and None pass through untouched."""
    assert _sanitize_nans(value) == value


def test_sanitize_recurses_through_nested_containers():
    """Non-finite values are replaced at any depth, inside dicts and lists."""
    payload = {
        "data": [{"y": [1.0, float("nan"), 3.0]}],
        "layout": {"yaxis": {"range": [float("-inf"), float("inf")]}},
        "title": "keep me",
    }
    assert _sanitize_nans(payload) == {
        "data": [{"y": [1.0, None, 3.0]}],
        "layout": {"yaxis": {"range": [None, None]}},
        "title": "keep me",
    }


def test_sanitize_coerces_tuples_to_lists():
    """Tuples come back as lists — JSON has no tuple, so the shape changes."""
    result = _sanitize_nans((1.0, float("nan")))
    assert result == [1.0, None]
    assert isinstance(result, list)


def test_sanitize_coerces_nested_tuples():
    """The tuple coercion applies at every level, including dict values."""
    result = _sanitize_nans({"pairs": [(1, 2), (3, 4)]})
    assert result == {"pairs": [[1, 2], [3, 4]]}


def test_sanitize_leaves_ndarrays_untouched():
    """An ndarray is not a list, so it is returned as-is for the encoder to reject."""
    array = np.array([1.0, np.nan])
    assert _sanitize_nans(array) is array


# -- NanSafeEncoder ----------------------------------------------------------


def test_encoder_writes_null_not_nan():
    """dumps() emits JSON null, never the non-standard NaN/Infinity tokens."""
    payload = {"y": [1.0, float("nan"), float("inf"), float("-inf")]}
    encoded = json.dumps(payload, cls=NanSafeEncoder)
    assert "NaN" not in encoded
    assert "Infinity" not in encoded
    assert json.loads(encoded) == {"y": [1.0, None, None, None]}


def test_encoder_covers_the_streaming_path():
    """dump() to a stream goes through iterencode, which is patched separately."""
    stream = io.StringIO()
    json.dump({"y": [float("nan")]}, stream, cls=NanSafeEncoder)
    assert json.loads(stream.getvalue()) == {"y": [None]}


def test_encoder_round_trips_ordinary_payloads():
    """A payload with nothing to sanitise survives unchanged."""
    payload = {"data": [{"x": [1, 2], "y": [3.5, 4.5], "type": "scatter"}]}
    assert json.loads(json.dumps(payload, cls=NanSafeEncoder)) == payload


def test_default_encoder_still_emits_nan():
    """The plain encoder does not do this, which is why NanSafeEncoder exists."""
    assert "NaN" in json.dumps({"y": [float("nan")]})


class LegacyNanSafeEncoder(json.JSONEncoder):
    """The pre-#1805 encoder, kept as the parity oracle for the tests below.

    It sanitised in both ``encode`` and ``iterencode``; because
    ``JSONEncoder.encode`` calls ``self.iterencode``, every payload was rebuilt
    in pure Python twice. That is what the current implementation removes, so
    its observable output -- byte for byte, under every encoder option -- is
    the contract the fast path has to keep.
    """

    def encode(self, o):
        return super().encode(shared_utils._sanitize_nans(o))

    def iterencode(self, o, _one_shot=False):
        return super().iterencode(shared_utils._sanitize_nans(o), _one_shot=_one_shot)


ENCODER_PAYLOADS = [
    pytest.param({"x": [1.0, 2.5], "n": 3, "s": "hello"}, id="clean"),
    pytest.param({"x": [1.0, float("nan"), 2.0]}, id="nan"),
    pytest.param({"x": [float("inf")]}, id="posinf"),
    pytest.param({"x": [float("-inf")]}, id="neginf"),
    pytest.param({"x": [np.float64("nan")]}, id="np-float64-nan"),
    pytest.param({"x": [np.float32("nan")]}, id="np-float32-nan"),
    pytest.param({"x": [np.float32(1.5)]}, id="np-float32"),
    pytest.param({"x": [np.int64(7)]}, id="np-int64"),
    pytest.param({"x": [np.bool_(True)]}, id="np-bool"),
    pytest.param({"a": {"b": [[float("nan")], {"c": np.int64(2)}]}}, id="nested"),
    pytest.param({"t": (1, float("nan"), 3)}, id="tuple"),
    pytest.param({1: float("nan")}, id="non-str-key"),
    # A non-finite *key* cannot become null -- JSON keys are strings -- so it
    # keeps the token the encoder wrote for it before allow_nan=False.
    pytest.param({float("nan"): 1}, id="nan-key"),
    pytest.param({float("inf"): 1, float("-inf"): 2}, id="inf-keys"),
    pytest.param({np.float32("nan"): 1}, id="np-float32-nan-key"),
    # sort_keys has to order these keys against each other. Swapping the
    # non-finite one for its "NaN" string up front would leave a str to
    # compare with an int, which raises TypeError; leaving it a float does not.
    pytest.param({float("nan"): 1, 2: 3}, id="nan-key-mixed-numeric"),
    pytest.param({float("inf"): 1, 2.5: 2, 3: 4}, id="inf-key-mixed-numeric"),
    pytest.param({}, id="empty"),
    pytest.param("just a string", id="top-level-str"),
    pytest.param(float("nan"), id="top-level-nan"),
    # The adversarial pair. Deciding whether to sanitise by searching the
    # encoded output for a "NaN" token would fire on these and pay for a
    # second full pass; raising on the float itself cannot.
    pytest.param({"x": ["this is NaN in a string"], "y": [1.0]}, id="str-nan-trap"),
    pytest.param({"k": "Infinity and beyond"}, id="str-inf-trap"),
]


def encode_outcome(payload, cls, **options):
    """What ``json.dumps`` did: the string it returned, or the error it raised.

    Some of the payloads above are meant to raise -- ``allow_nan=False`` and a
    non-finite *key* leave json nowhere to go, since a key cannot become null
    -- and raising the same way is as much a part of the parity contract as
    the bytes are.
    """
    try:
        return json.dumps(payload, cls=cls, **options)
    except Exception as error:
        return type(error), str(error)


@pytest.mark.parametrize("payload", ENCODER_PAYLOADS)
def test_encoder_output_matches_the_legacy_encoder(payload):
    """Skipping the sanitise pass must not change a single byte it emitted."""
    assert encode_outcome(payload, NanSafeEncoder) == encode_outcome(
        payload, LegacyNanSafeEncoder
    )


@pytest.mark.parametrize(
    "options",
    [
        pytest.param({}, id="defaults"),
        pytest.param({"sort_keys": True}, id="sort-keys"),
        pytest.param({"indent": 2}, id="indent"),
        pytest.param({"separators": (",", ":")}, id="separators"),
        pytest.param({"ensure_ascii": False}, id="ensure-ascii"),
        # The encoder forces allow_nan=False internally to make a non-finite
        # float raise. Callers who pass either value must still get null, which
        # is what both already did.
        pytest.param({"allow_nan": True}, id="allow-nan-true"),
        pytest.param({"allow_nan": False}, id="allow-nan-false"),
    ],
)
@pytest.mark.parametrize("payload", ENCODER_PAYLOADS)
def test_encoder_options_survive_the_fast_path(payload, options):
    """``indent`` and friends reach the C encoder unchanged on both paths."""
    assert encode_outcome(payload, NanSafeEncoder, **options) == encode_outcome(
        payload, LegacyNanSafeEncoder, **options
    )


def test_encoder_sanitises_at_most_once(monkeypatch):
    """The regression that motivated this: never rebuild the payload twice.

    Asserting call counts rather than wall-clock, because CI runs a two-version
    matrix on shared runners -- see ``example/benchmarks/README.md``. A clean
    payload must not be rebuilt at all, and a dirty one exactly once; the old
    ``encode``/``iterencode`` pair did it twice either way.
    """
    real = shared_utils._sanitize_nans
    passes = []
    depth = []

    def counting(obj):
        # _sanitize_nans recurses through this same module global, so only the
        # outermost call counts -- one entry per full rebuild of the payload.
        # Identity is not enough here: the legacy encoder's second pass ran on
        # the copy the first one returned, not on the payload itself.
        if not depth:
            passes.append(obj)
        depth.append(obj)
        try:
            return real(obj)
        finally:
            depth.pop()

    monkeypatch.setattr(shared_utils, "_sanitize_nans", counting)

    json.dumps({"y": [1.0, 2.0]}, cls=NanSafeEncoder)
    assert passes == []

    json.dumps({"y": [1.0, float("nan")]}, cls=NanSafeEncoder)
    assert len(passes) == 1


def test_encoder_still_rejects_what_it_cannot_serialise():
    """The fallback is for NaN and numpy scalars, not for swallowing errors."""
    with pytest.raises(TypeError):
        json.dumps({"o": object()}, cls=NanSafeEncoder)
    with pytest.raises(TypeError):
        json.dumps({"a": np.arange(3)}, cls=NanSafeEncoder)


def test_encoder_subclass_default_hook_is_still_reached():
    """``default()`` is how a subclass handles its own types -- keep it working."""

    class WithDefault(NanSafeEncoder):
        def default(self, o):
            return "custom"

    assert json.dumps({"o": object()}, cls=WithDefault) == '{"o": "custom"}'


def test_encoder_streams_numpy_scalars_too():
    """``json.dump`` takes the iterencode path, where the fallback now lives."""
    stream = io.StringIO()
    json.dump({"n": np.int64(7), "y": float("nan")}, stream, cls=NanSafeEncoder)
    assert json.loads(stream.getvalue()) == {"n": 7, "y": None}


@pytest.mark.parametrize(
    "key,token",
    [
        pytest.param(float("nan"), "NaN", id="nan"),
        pytest.param(float("inf"), "Infinity", id="posinf"),
        pytest.param(float("-inf"), "-Infinity", id="neginf"),
        pytest.param(np.float32("nan"), "NaN", id="np-float32-nan"),
        pytest.param(np.float64("-inf"), "-Infinity", id="np-float64-neginf"),
    ],
)
def test_non_finite_dict_keys_keep_the_token_json_wrote_for_them(key, token):
    """Sanitising values to null must not strip or rename the keys.

    ``allow_nan=False`` makes the encoder raise on a non-finite key as well as
    on a non-finite value, and the retry only helps if the rebuilt payload no
    longer trips it. A key is not allowed to be null, so the retry hands json
    back the ``allow_nan`` the caller actually asked for and lets it write the
    same token it wrote under that default before.
    """
    assert json.dumps({key: 1}, cls=NanSafeEncoder) == f'{{"{token}": 1}}'


@pytest.mark.parametrize(
    "key,token",
    [
        pytest.param(np.int64(3), "3", id="np-int64"),
        pytest.param(np.int32(0), "0", id="np-int32"),
        pytest.param(np.bool_(True), "true", id="np-bool"),
        pytest.param(np.float32(1.5), "1.5", id="np-float32"),
        pytest.param(np.str_("a"), "a", id="np-str"),
    ],
)
def test_numpy_scalar_dict_keys_are_coerced_to_native_types(key, token):
    """Index-keyed opts such as parallel_coordinates ranges may use np ints.

    json rejects np.int64/np.bool_ keys outright, so the sanitising retry
    has to unwrap them the way it already unwraps numpy scalar values.
    """
    assert json.dumps({key: 1}, cls=NanSafeEncoder) == f'{{"{token}": 1}}'


def test_duplicate_nan_keys_keep_stdlib_behaviour():
    """Two NaN keys encode as two "NaN" members, as they do on dev."""
    payload = {np.nan: 1, np.float32("nan"): 2}
    assert json.dumps(payload, cls=NanSafeEncoder) == '{"NaN": 1, "NaN": 2}'


def test_sort_keys_orders_a_non_finite_key_against_the_numeric_ones():
    """A rewritten key has to stay sortable against the keys beside it.

    ``sort_keys=True`` runs ``sorted()`` over the keys as they are: a float
    sorts against an int, a str raises TypeError. Leaving the key a float and
    letting json stringify it keeps the stdlib's own ordering.
    """
    payload = {float("inf"): 1, float("-inf"): 2, 0: 3}

    assert (
        json.dumps(payload, cls=NanSafeEncoder, sort_keys=True)
        == '{"-Infinity": 2, "0": 3, "Infinity": 1}'
    )


def test_a_caller_asking_for_allow_nan_false_still_gets_a_strict_encoder():
    """The forced allow_nan=False is this encoder's detector, not a setting.

    Restoring the caller's own value for the retry is what makes a non-finite
    key encodable at all. It also has to stay restored the other way: a caller
    who asked for strict JSON keeps getting the ValueError the plain encoder
    raises, since there is no null for a key to become.
    """
    assert json.dumps({"y": float("nan")}, cls=NanSafeEncoder, allow_nan=False) == (
        '{"y": null}'
    )

    with pytest.raises(ValueError, match="Out of range float"):
        json.dumps({float("nan"): 1}, cls=NanSafeEncoder, allow_nan=False)


def test_circular_payload_still_reports_a_circular_reference():
    """The retry is for non-finite floats only; it must not mask other errors.

    A circular payload makes json raise ValueError too. Sending it through
    ``_sanitize_nans`` would recurse until the interpreter gave up, turning a
    precise message into a RecursionError.
    """
    payload = {"name": "loop"}
    payload["self"] = payload

    with pytest.raises(ValueError, match="Circular reference"):
        json.dumps(payload, cls=NanSafeEncoder)


@pytest.mark.parametrize("error", [ValueError("boom"), TypeError("boom")])
def test_errors_raised_by_a_default_hook_propagate(error):
    """A hook's own failure is not a signal that the payload needs sanitising."""

    def hook(o):
        raise error

    with pytest.raises(type(error), match="boom"):
        json.dumps({"o": object()}, cls=NanSafeEncoder, default=hook)


def test_default_hook_sees_each_object_once_even_with_a_later_nan():
    """The retry re-encodes from the start, so a hook must not be on that path.

    The object is encoded before the NaN is reached, so a retry would hand it
    to the hook a second time -- twice the side effects, and a stateful hook
    could even emit a different value the second time.
    """
    seen = []

    def hook(o):
        seen.append(o)
        return f"custom-{len(seen)}"

    marker = object()
    encoded = json.dumps(
        {"a": marker, "b": float("nan")}, cls=NanSafeEncoder, default=hook
    )

    assert encoded == '{"a": "custom-1", "b": null}'
    assert seen == [marker]


def test_subclass_default_hook_sees_each_object_once_too():
    """Same guarantee when the hook arrives by subclassing rather than by kwarg."""

    class Counting(NanSafeEncoder):
        calls = 0

        def default(self, o):
            type(self).calls += 1
            return "custom"

    assert (
        json.dumps({"a": object(), "b": float("nan")}, cls=Counting)
        == '{"a": "custom", "b": null}'
    )
    assert Counting.calls == 1


def test_streaming_iterencode_does_not_buffer_the_whole_payload(monkeypatch):
    """``json.dump`` must keep its bounded memory: chunks stay lazy.

    Recording what the underlying encoder has been asked for is what makes the
    difference observable -- a materialised implementation drains it fully
    before handing back the first chunk, so the count after one ``next()``
    would be the whole payload rather than one.
    """
    pulled = []
    real_iterencode = json.JSONEncoder.iterencode

    def recording(self, o, _one_shot=False):
        for chunk in real_iterencode(self, o, _one_shot=_one_shot):
            pulled.append(chunk)
            yield chunk

    monkeypatch.setattr(json.JSONEncoder, "iterencode", recording)

    chunks = NanSafeEncoder().iterencode({"x": list(range(1000))})
    assert next(chunks) == "{"
    assert len(pulled) == 1


# -- _is_missing_value -------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [None, float("nan"), float("inf"), float("-inf"), np.float32("nan")],
)
def test_missing_value_detects_gaps(value):
    """Clients mark a gap in a series with None, NaN or Inf."""
    assert _is_missing_value(value) is True


@pytest.mark.parametrize(
    "value",
    [0, 0.0, -1, "", "cat", "2026-01-01", [], {}, np.int64(3), np.float64(1.5), False],
)
def test_missing_value_treats_everything_else_as_present(value):
    """Categorical strings and falsy-but-real values are present, not gaps.

    Passing a string to ``math.isnan`` raises ``TypeError``; guarding on the
    numeric types instead is what keeps a categorical x-axis from 500ing.
    """
    assert _is_missing_value(value) is False


# -- warn_once ---------------------------------------------------------------


def _prime(message, warningtype=None):
    """Record ``message`` as already seen, without leaking it to the report."""
    with warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        warn_once(message, warningtype)


def test_warn_once_warns_the_first_time():
    """The first call with a given message raises the warning."""
    with pytest.warns(UserWarning, match="first sighting"):
        warn_once("first sighting")


def test_warn_once_is_silent_the_second_time():
    """A repeat of the same message is suppressed."""
    _prime("repeated message")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        warn_once("repeated message")
    assert caught == []


def test_warn_once_still_warns_for_a_different_message():
    """Deduplication is per message, not global."""
    _prime("message A")
    with pytest.warns(UserWarning, match="message B"):
        warn_once("message B")


def test_warn_once_honours_the_warning_type():
    """The requested category reaches the warnings machinery."""
    with pytest.warns(DeprecationWarning, match="going away"):
        warn_once("going away", DeprecationWarning)


class _ParkedCheckSet(set):
    """A seen-set whose checks park, each in its own numbered slot.

    Every membership check records its answer *before* parking, and
    the caller cannot leave until the test releases its slot — so the
    test controls exactly when recorded answers turn into adds.
    ``itertools.count`` hands out slot numbers atomically, which is
    what lets two threads claim slots without their own lock.
    A wait that outlives its release is recorded in ``expired`` for
    the main thread to assert on: an assert raised here would run on
    a worker thread, and pytest would never see it fail.
    """

    def __init__(self):
        super().__init__()
        self._slots = itertools.count()
        self.parked = {}
        self.release = {}
        self.expired = []

    def __contains__(self, item):
        result = set.__contains__(self, item)
        slot = next(self._slots)
        parked, release = threading.Event(), threading.Event()
        self.parked[slot], self.release[slot] = parked, release
        parked.set()
        # Safety valve only: the test releases the slot, and a wait
        # that outlives it means the test itself is broken. The expiry
        # is recorded rather than asserted — this is a worker thread,
        # and its assert would not fail the test — so the main thread
        # can report it after the joins.
        if not release.wait(timeout=10):
            self.expired.append(slot)
        return result


def _await_park(seen, slot, timeout=10):
    """Block until the slot's owner parks — its answer is then on record.

    The slot appears in ``parked`` only once its thread reaches the
    check, so waiting for the key (then the event, already set) is
    proof the thread got there; indexing the dict directly would race
    a thread that is still on its way.
    """
    deadline = time.monotonic() + timeout
    while slot not in seen.parked:
        assert time.monotonic() < deadline, "thread in slot {0} never parked".format(
            slot
        )
        time.sleep(0.001)
    assert seen.parked[slot].wait(timeout=timeout)


def test_warn_once_warns_once_when_threads_race_on_one_message(monkeypatch):
    """Concurrent first calls with the same message warn exactly once.

    The check-then-add on the module set used to be unlocked, so two
    threads could each decide the same message was new and both warn.
    Thread A is parked inside its membership check, answer recorded,
    before thread B runs at all; the test then proves where B is
    *before releasing anyone*, so no schedule can produce a false
    pass:

    * unlocked code: B parks in its own slot with its own answer on
      record, and only then is either thread released — both
      provably warn, and the assert fails.
    * locked code: B is queued on the lock A holds while parked, so
      B cannot even check until A has added; exactly one warning.
    """
    seen = _ParkedCheckSet()
    monkeypatch.setattr(shared_utils, "_seen_warnings", seen)

    def racer():
        warn_once("raced message")

    with warnings.catch_warnings(record=True) as recorder:
        warnings.simplefilter("always")
        first = threading.Thread(target=racer)
        first.start()
        # A is parked inside its check, the answer decided but unacted on.
        _await_park(seen, 0)

        second = threading.Thread(target=racer)
        second.start()

        # Which implementation is under test? A holds the lock across
        # its check if and only if the code takes one: probing it from
        # here cannot race B, which cannot pass A in either case.
        lock = shared_utils._seen_warnings_lock
        if lock.acquire(blocking=False):
            try:
                # Nothing holds the lock: the unlocked code. B is free
                # to park in its own check, and its answer is already
                # recorded by the time it does.
                _await_park(seen, 1)
            finally:
                lock.release()
            seen.release[0].set()
            seen.release[1].set()
        else:
            # Parked A holds the lock: B can only be queued on it, so
            # mutual exclusion already orders A's add before B's check.
            seen.release[0].set()
            # B gets the slot once A lets the lock go; park proof
            # before it is released, same as above.
            _await_park(seen, 1)
            seen.release[1].set()

        first.join(timeout=10)
        second.join(timeout=10)
        # A join with a timeout returns silently on expiry — the expired
        # slots only prove the checks were stuck, this proves the workers
        # themselves made it out.
        assert not first.is_alive(), "first racer never finished"
        assert not second.is_alive(), "second racer never finished"
        caught = list(recorder)

    assert not seen.expired, "a parked check outlived the test's release"
    assert len(caught) == 1


def test_warn_once_after_fork_handler_replaces_a_held_lock():
    """A forked child must not inherit a lock held by a vanished thread.

    Simulate the fork moment: the lock is held (by this "vanishing"
    thread), then the ``after_in_child`` handler runs, then the child's
    first ``warn_once`` must go through on the rebound lock instead of
    blocking forever on the stale one. Every step is probed *before*
    ``warn_once`` is called, so a handler regression fails an assert
    here rather than deadlocking on the stale lock this very thread
    holds.
    """
    if not hasattr(os, "register_at_fork"):
        pytest.skip("no fork support on this platform (e.g. Windows)")
    stale = shared_utils._seen_warnings_lock
    assert stale.acquire(timeout=5), "another test left the lock held"
    try:
        shared_utils._reinit_warn_once_lock_after_fork()
        replacement = shared_utils._seen_warnings_lock
        assert replacement is not stale, "handler left the stale lock in place"
        assert replacement.acquire(
            timeout=5
        ), "handler installed a lock somebody else holds"
        replacement.release()
        with pytest.warns(UserWarning, match="fresh lock message"):
            warn_once("fresh lock message")
    finally:
        stale.release()


def test_reset_fixture_isolates_a_message_part_one():
    """Raise a warning that the next test raises again (see part two)."""
    with pytest.warns(UserWarning, match="shared between tests"):
        warn_once("shared between tests")


def test_reset_fixture_isolates_a_message_part_two():
    """The same message must warn again: reset_warn_once cleared the set.

    Without the autouse fixture in ``conftest.py`` this fails, and only when the
    two tests run in this order — the failure mode the fixture exists to stop.
    """
    with pytest.warns(UserWarning, match="shared between tests"):
        warn_once("shared between tests")


def test_reset_fixture_restores_preexisting_entries():
    """Messages seen before the suite started are put back after each test."""
    assert isinstance(shared_utils._seen_warnings, set)
    _prime("recorded in the module global")
    assert "recorded in the module global" in shared_utils._seen_warnings


# -- path helpers ------------------------------------------------------------


def test_visdom_path_is_the_package_directory():
    """With no argument the package's own directory is returned."""
    import visdom

    assert get_visdom_path() == os.path.dirname(visdom.__file__)


def test_visdom_path_joins_a_relative_asset():
    """A filename is joined onto the package directory."""
    assert get_visdom_path("static") == os.path.join(get_visdom_path(), "static")


def test_visdom_path_resolves_a_real_asset():
    """The join points at something that actually ships with the package."""
    assert os.path.isdir(get_visdom_path("static"))


def test_ensure_dir_creates_missing_parents(tmp_path):
    """Intermediate directories are created, not just the leaf."""
    target = tmp_path / "envs" / "view" / "nested"
    ensure_dir_exists(str(target))
    assert target.is_dir()


def test_ensure_dir_is_idempotent(tmp_path):
    """Calling it on an existing directory is a no-op, not an error."""
    ensure_dir_exists(str(tmp_path))
    ensure_dir_exists(str(tmp_path))
    assert tmp_path.is_dir()


def test_ensure_dir_keeps_existing_contents(tmp_path):
    """An existing directory is left alone, contents included."""
    (tmp_path / "main.json").write_text("{}")
    ensure_dir_exists(str(tmp_path))
    assert (tmp_path / "main.json").read_text() == "{}"


# -- id helpers --------------------------------------------------------------


def test_rand_id_is_a_uuid():
    """get_rand_id returns a parseable UUID string."""
    uuid.UUID(get_rand_id())


def test_rand_ids_are_distinct():
    """Two calls never collide."""
    assert get_rand_id() != get_rand_id()


def test_new_window_id_is_prefixed():
    """Window ids carry the window_ prefix over a UUID."""
    win = get_new_window_id()
    assert win.startswith("window_")
    uuid.UUID(win[len("window_") :])


# -- _coerce_image_slider_index ----------------------------------------------


@pytest.mark.parametrize(
    "index,expected",
    [
        (3, 3),
        (0, 0),
        (-2, -2),
        (2.0, 2),
        (np.int32(4), 4),
        (np.float64(5.0), 5),
        (np.longdouble(2) ** 64, 2**64),
        (np.array([6]), 6),
    ],
)
def test_slider_index_normalises_to_int(index, expected):
    """Whole numbers of any numeric flavour become a plain int."""
    result = _coerce_image_slider_index(index)
    assert result == expected
    assert type(result) is int


@pytest.mark.parametrize("index", [True, False, "3", None, [3]])
def test_slider_index_rejects_non_numbers(index):
    """Booleans and non-numerics are a TypeError, not a silent int()."""
    with pytest.raises(TypeError):
        _coerce_image_slider_index(index)


@pytest.mark.parametrize(
    "index",
    [
        2.5,
        float("nan"),
        float("inf"),
        Fraction(2**54 - 1, 2**54),  # Rounds to 1.0 as a Python float.
        np.nextafter(np.longdouble(1), np.longdouble(0)),
    ],
)
def test_slider_index_rejects_unusable_floats(index):
    """A fractional or non-finite float cannot name a frame."""
    with pytest.raises(ValueError):
        _coerce_image_slider_index(index)


def test_slider_index_rejects_multi_element_arrays():
    """An array has to hold exactly one value to be an index."""
    with pytest.raises(TypeError):
        _coerce_image_slider_index(np.array([1, 2]))


def test_math_isnan_would_raise_on_a_string():
    """Documents why _is_missing_value guards on type before calling isnan."""
    with pytest.raises(TypeError):
        math.isnan("cat")


# -- copy_json_data ----------------------------------------------------------


def _env_document():
    """An env-shaped document holding every JSON type at several depths."""
    return {
        "jsons": {
            "win_0": {
                "id": "win_0",
                "title": "loss",
                "version": 3,
                "inflate": True,
                "width": None,
                "content": {
                    "data": [
                        {
                            "x": [0.0, 1.5, 2.0],
                            "y": [1, 2, 3],
                            "name": "train",
                            "marker": {"color": ["#fff", "#000"], "size": 10},
                        }
                    ],
                    "layout": {"title": {"text": "loss"}, "showlegend": False},
                },
            }
        },
        "reload": {"width": 1280, "height": None},
    }


def _containers(value, seen=None):
    """Every dict and list reachable from ``value``, by identity."""
    if seen is None:
        seen = {}
    if id(value) in seen:
        return seen
    if isinstance(value, dict):
        seen[id(value)] = value
        for key, item in value.items():
            _containers(key, seen)
            _containers(item, seen)
    elif isinstance(value, (list, tuple)):
        seen[id(value)] = value
        for item in value:
            _containers(item, seen)
    return seen


@pytest.mark.parametrize(
    "document",
    [
        _env_document(),
        {},
        [],
        {"empty_dict": {}, "empty_list": [], "zero": 0, "false": False},
        [[1, 2], [3, [4, {"five": 5}]]],
        {"mixed": [1, "two", 3.0, None, True, {"four": [4]}]},
        "a bare string",
        3.5,
        None,
    ],
    ids=[
        "env",
        "empty_dict",
        "empty_list",
        "empty_containers",
        "nested_lists",
        "mixed_list",
        "bare_string",
        "bare_float",
        "bare_none",
    ],
)
def test_copy_json_data_agrees_with_deepcopy(document):
    """The contract: an outcome indistinguishable from ``copy.deepcopy``."""
    assert shared_utils.copy_json_data(document) == copy.deepcopy(document)


def test_copy_json_data_shares_no_container_with_its_source():
    """What the copy is *for*: a worker can walk it while the loop writes."""
    live = _env_document()

    copied = shared_utils.copy_json_data(live)

    assert copied == live
    assert not set(_containers(copied)) & set(_containers(live))


def test_copy_json_data_leaves_the_source_alone_when_the_copy_is_rewritten():
    live = _env_document()
    trace = live["jsons"]["win_0"]["content"]["data"][0]

    copied = shared_utils.copy_json_data(live)
    copied["jsons"]["win_0"]["content"]["data"][0]["x"].append(9.0)
    copied["jsons"]["win_1"] = {"id": "win_1"}

    assert trace["x"] == [0.0, 1.5, 2.0]
    assert list(live["jsons"]) == ["win_0"]


def test_copy_json_data_copies_a_list_of_scalars_as_a_new_list():
    """The slice shortcut has to produce a list, not share the original."""
    live = {"x": [1.0, 2.0, 3.0]}

    copied = shared_utils.copy_json_data(live)
    copied["x"].append(4.0)

    assert live["x"] == [1.0, 2.0, 3.0]


def test_copy_json_data_keeps_a_shared_reference_shared():
    """Two panes built from one object stay one object, as under deepcopy."""
    trace = {"x": [1, 2]}
    live = {"first": trace, "second": trace}

    copied = shared_utils.copy_json_data(live)

    assert copied["first"] is copied["second"]
    assert copied["first"] is not trace


def test_copy_json_data_terminates_on_a_cycle():
    """A self-referential document is a RecursionError without the memo."""
    live = {"name": "root"}
    live["self"] = live
    live["also"] = [live]

    copied = shared_utils.copy_json_data(live)

    assert copied["self"] is copied
    assert copied["also"][0] is copied
    assert copied is not live


def test_copy_json_data_does_not_share_a_mutable_inside_a_tuple():
    """The trap the scalar check exists for.

    A list holding a tuple holds something ``copy.deepcopy`` would copy, so
    testing "no element is a dict or a list" and slicing would hand the copy
    the source's own list -- reachable, mutable, and shared.
    """
    inner = [1, 2]
    live = {"rows": [(inner,)]}

    copied = shared_utils.copy_json_data(live)
    copied["rows"][0][0].append(3)

    assert inner == [1, 2]


def test_copy_json_data_copies_a_value_json_cannot_represent():
    """Anything not JSON falls back to deepcopy rather than being shared."""
    live = {"array": np.array([1.0, 2.0])}

    copied = shared_utils.copy_json_data(live)
    copied["array"][0] = 99.0

    assert live["array"][0] == 1.0


def test_copy_json_data_copies_a_non_string_key():
    """JSON keys are strings, but nothing here may assume the caller's are."""
    inner = [1]
    live = {(1, 2): inner}

    copied = shared_utils.copy_json_data(live)
    copied[(1, 2)].append(2)

    assert inner == [1]


def test_copy_json_data_keeps_bool_and_int_apart():
    """``True`` is an ``int``; a copy that forgets writes ``1`` to disk."""
    copied = shared_utils.copy_json_data({"flags": [True, 1, False, 0]})

    assert [type(value) for value in copied["flags"]] == [bool, int, bool, int]


def test_copy_json_data_does_not_rebuild_an_immutable_scalar():
    """Strings and numbers are shared, which is what deepcopy does too."""
    text = "a title long enough not to be interned by accident"
    live = {"title": text, "points": [1.5]}

    copied = shared_utils.copy_json_data(live)

    assert copied["title"] is text
    assert copied["points"][0] is live["points"][0]


def test_copy_json_data_copies_a_scalar_subclass_rather_than_sharing_it():
    """A ``str`` subclass is only as immutable as its instance state.

    Sharing one would hand the copy an object whose attributes the live env
    can still rewrite -- the very thing the copy exists to prevent -- so a
    subclass takes the deepcopy fallback like any other non-JSON value, and
    only the exact built-in scalar types are handed back as they are.
    """

    class Tagged(str):
        pass

    tagged = Tagged("loss")
    tagged.history = [1]
    live = {"title": tagged, "panes": [tagged]}

    copied = shared_utils.copy_json_data(live)
    copied["title"].history.append(2)

    assert tagged.history == [1]
    assert copied["title"] == "loss"
    assert copied["panes"][0] is copied["title"]
