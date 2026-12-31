#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""
Utilities for the server architecture that don't really have
a more appropriate place.

At the moment, this just inherited all of the floating functions
in the previous server.py class.
"""

import asyncio
import contextlib
import functools
import hashlib
import hmac
import html
import json
import logging
import os
import errno
import secrets
import sys
import time
import weakref
from collections import OrderedDict

import tornado.escape
import tornado.ioloop
import tornado.web

MAX_ENV_NAME_LEN = 25
from collections.abc import Mapping, Sequence
from visdom.server.defaults import (
    DEFAULT_BASE_URL,
    DEFAULT_ENV_PATH,
    DEFAULT_HOSTNAME,
    DEFAULT_MAX_UNDO_HISTORY,
    DEFAULT_PORT,
)
from visdom.utils.shared_utils import (
    DEFAULT_HEATMAP_COLORMAP,
    warn_once,
    copy_json_data,
    get_rand_id,
    get_new_window_id,
    log_axis_range,
    NanSafeEncoder,
)

# ---- Vaguely server-security related functions ---- #


def check_auth(f):
    """
    Wrapper for server access methods to ensure that the access
    is authorized.

    The wrapped method's return value is handed back untouched, so an
    ``async def`` handler's coroutine reaches tornado to be awaited.
    """

    @functools.wraps(f)
    def _check_auth(handler, *args, **kwargs):
        if not handler.is_authorized():
            return None
        return f(handler, *args, **kwargs)

    return _check_auth


DEFAULT_READONLY_MESSAGE = "The server is running in readonly mode"


def reject_readonly(handler, message=DEFAULT_READONLY_MESSAGE):
    """Answer 403 for a write attempted against a readonly server.

    ``message`` names the capability that is disabled, since "uploads" and
    "experiment logging" are refused for the same reason but are not the same
    thing to the caller.
    """
    handler.set_status(403)
    handler.write({"success": False, "error": message})


def check_readonly(f):
    """
    Wrapper for handler methods that change server state, so a server
    started with ``-readonly`` refuses them instead of applying them.

    Sockets are already short-circuited wholesale in
    ``AnySocketHandlerOrWrapper.on_message``; this is the HTTP half of the
    same rule. Stack it under ``check_auth`` so an unauthenticated request
    still answers 401 rather than 403.

    Passes the wrapped method's return value through for the same reason
    ``check_auth`` does.
    """

    @functools.wraps(f)
    def _check_readonly(handler, *args, **kwargs):
        if handler.readonly:
            reject_readonly(handler)
            return None
        return f(handler, *args, **kwargs)

    return _check_readonly


def check_readonly_message(message):
    """``check_readonly`` for a handler that names the capability it refuses.

    The guarded method is never entered: the response is 403 with a JSON body
    explaining which capability is disabled.

    Written as a decorator, and applied under ``check_auth``, so that a handler
    declares "this writes" once at its entry point rather than restating the
    check in the body -- the omission that let readonly writes through before.

    Passes the wrapped method's return value through for the same reason
    ``check_auth`` does.
    """

    def _decorate(f):
        @functools.wraps(f)
        def _check_readonly(handler, *args, **kwargs):
            if getattr(handler, "readonly", False):
                reject_readonly(handler, message)
                return None
            return f(handler, *args, **kwargs)

        return _check_readonly

    return _decorate


def set_cookie(value=None):
    """Create cookie secret key for authentication"""
    if value is not None:
        cookie_secret = value
    else:
        cookie_secret = input("Please input your cookie secret key here: ")
    with open(DEFAULT_ENV_PATH + "COOKIE_SECRET", "w") as cookie_file:
        cookie_file.write(cookie_secret)


def session_token(cookie_secret, user_credential):
    """The login cookie's value for the current credential.

    PBKDF2 of the client hash, so it survives restarts but not a password
    change. Without ``client_hash`` a random seed is used instead.
    """
    username = user_credential["username"]
    seed = user_credential.get("client_hash") or secrets.token_hex(32)
    salt = "{0}\0{1}".format(cookie_secret, username).encode("utf-8")
    key = hashlib.pbkdf2_hmac("sha256", seed.encode("utf-8"), salt, 100000)
    return "{0}:{1}".format(username, key.hex())


def current_session_user(handler):
    """The login cookie, if it matches the current credential's token."""
    app = getattr(handler, "application", None)
    if not app or not app.settings.get("cookie_secret"):
        return None
    token = getattr(app, "session_token", None)
    cookie = handler.get_secure_cookie("user_password")
    if token is None or cookie is None:
        return None
    if not hmac.compare_digest(cookie, token.encode("utf-8")):
        return None
    return cookie


def hash_password(password, salt=None):
    """Hash password using PBKDF2-HMAC-SHA256 with a random salt."""
    if salt is None:
        salt = os.urandom(32)
    elif isinstance(salt, str):
        salt = bytes.fromhex(salt)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100000)
    return salt.hex() + "$" + dk.hex()


def hash_password_off_loop(password, salt):
    """Derive the key on a worker thread, returning a future.

    The derivation is deliberately expensive -- 100k iterations, tens of
    milliseconds of solid CPU -- which is the whole server stalled for the
    length of every login attempt. It goes to the default executor rather than
    the storage worker: a login has no reason to queue behind environment
    writes, and several may be in flight at once.
    """
    return tornado.ioloop.IOLoop.current().run_in_executor(
        None, hash_password, password, salt
    )


# ------- File management helpers ----- #


class AccessTrackingDict(dict):
    """The server's ``state`` mapping, remembering when each env was last used.

    Idle eviction has to tell an env nobody asks for from one that is merely
    not being written to, and a plain-dict env cannot say when it was read.
    Lookups and assignments through ``state[eid]`` / ``state.get(eid)`` stamp
    ``accessed``; iteration and ``items()`` do not, so a sweep does not keep
    what it is looking at alive. Building one from an existing mapping stamps
    nothing: an env nobody has touched since startup has no entry.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.accessed = {}

    def __getitem__(self, key):
        value = super().__getitem__(key)
        self.accessed[key] = time.monotonic()
        return value

    def get(self, key, default=None):
        if key in self:
            return self[key]
        return default

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.accessed[key] = time.monotonic()

    def setdefault(self, key, default=None):
        if key not in self:
            self[key] = default
        return self[key]

    # A removed env takes its stamp with it, so ``accessed`` never outgrows the
    # envs actually held -- whether or not idle eviction is turned on.
    def __delitem__(self, key):
        super().__delitem__(key)
        self.accessed.pop(key, None)

    def pop(self, key, *default):
        self.accessed.pop(key, None)
        return super().pop(key, *default)

    def popitem(self):
        key, value = super().popitem()
        self.accessed.pop(key, None)
        return key, value

    def clear(self):
        super().clear()
        self.accessed.clear()


class LazyEnvData(Mapping):
    def __init__(self, store, eid):
        self._store = store
        self._eid = eid
        self._raw_dict = None
        self.last_access = time.monotonic()

    @property
    def is_loaded(self):
        """Whether this environment has been materialized in memory."""
        return self._raw_dict is not None

    @property
    def resident_data(self):
        """Peek at materialized data for maintenance without recording a user read."""
        return self._raw_dict

    def unload(self):
        """Drop the in-memory copy; the next access reads it from disk again.

        Only safe once the on-disk copy is current -- the caller (see
        ``ServerState.evict_idle_envs``) checks that.
        """
        self._raw_dict = None

    def lazy_load_data(self):
        self.last_access = time.monotonic()
        if self._raw_dict is not None:
            return
        self.prime(self._store.load_env(self._eid))

    def prime(self, env_data):
        """Install an env that has already been read, skipping the disk hit.

        Priming an env that is already loaded leaves it alone.
        """
        if self._raw_dict is not None:
            return
        self.last_access = time.monotonic()

        if not env_is_valid(env_data):
            raise ValueError("Failed loading environment json: {}".format(self._eid))
        self._raw_dict = dict(env_data)

    def __getitem__(self, key):
        self.lazy_load_data()
        return self._raw_dict.__getitem__(key)

    def __setitem__(self, key, value):
        self.lazy_load_data()
        return self._raw_dict.__setitem__(key, value)

    def __delitem__(self, key):
        self.lazy_load_data()
        return self._raw_dict.__delitem__(key)

    def __iter__(self):
        self.lazy_load_data()
        return iter(self._raw_dict)

    def __len__(self):
        self.lazy_load_data()
        return len(self._raw_dict)


# ------- Off-loop storage helpers ----- #


def snapshot_env(env):
    """Deep-copy one env so a worker thread can serialize it safely.

    The copy is taken here, on the loop, because that is the only place the env
    is not being written to -- so it is paid every ``save_interval`` or every
    ``save_threshold`` updates, per environment, for the whole env however
    little of it changed. ``copy_json_data`` is what keeps that affordable:
    an env is JSON by construction, and copying it as JSON rather than as
    arbitrary Python objects is several times less work for an identical
    result (see :func:`~visdom.utils.shared_utils.copy_json_data`).

    Returns ``None`` for a lazy env that was never read: its on-disk copy is
    already current, so there is nothing to write.
    """
    if isinstance(env, LazyEnvData) and not env.is_loaded:
        return None
    return copy_json_data(dict(env))


# One lock per environment for the metadata writes, keyed by the state mapping
# the environment lives in (each workspace has its own) and the env id. Held
# weakly, so an environment nobody is writing to costs no entry here.
_METADATA_WRITE_LOCKS = weakref.WeakValueDictionary()


def metadata_write_lock(handler, eid):
    """The lock serialising ``eid``'s metadata writes, from fold to saved file.

    Without it, a second request can fold its change into the record while the
    first one's save is still off the loop. If the first save then fails there
    is no rollback that is right for both: restoring the first request's
    snapshot would erase the second request's answered change, and declining to
    restore would leave the first request's failed rule live, or its spent
    firing unrecoverable. Holding the lock across the save means the second
    request folds only once the first has either committed or been rolled back.
    The storage worker already writes one environment at a time, so the wait
    costs a request no more disk time than it was going to spend anyway.
    """
    key = (id(handler.state), eid)
    lock = _METADATA_WRITE_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _METADATA_WRITE_LOCKS[key] = lock
    return lock


def rewind_provisional(provisional, eid, copied, source=None):
    """Take an uncommitted metadata change of ``eid`` back out of ``copied``.

    ``provisional`` maps an env id to the rewind of a metadata write that is
    still waiting on its own save. Until that save succeeds the change may yet
    be rolled back, so a copy taken by any other save -- the autosave, a manual
    save, a full ``save_all`` -- must not carry it to disk: a failed write would
    otherwise still reach the file and come back after a restart.

    ``source`` is the env ``copied`` was taken from. The rewind is handed it so
    it can leave alone a different env filed under the same id meanwhile, such
    as one a fork put in its place.
    """
    rewind = provisional.get(eid) if provisional else None
    if rewind is not None and copied is not None:
        rewind(copied, source)
    return copied


def snapshot_envs(state, eids, provisional=None):
    """Deep-copy the named envs, dropping the unknown and the still-cold ones.

    Metadata changes listed in ``provisional`` are left out of the copies; see
    :func:`rewind_provisional`.
    """
    snapshot = {}
    for eid in eids:
        env = state.get(eid)
        copied = None if env is None else snapshot_env(env)
        if copied is not None:
            snapshot[eid] = rewind_provisional(provisional, eid, copied, env)
    return snapshot


def snapshot_state(state, provisional=None):
    """Deep-copy every materialised env, dropping the ones still cold."""
    return snapshot_envs(state, list(state), provisional)


def run_on_storage_executor(handler, func, *args):
    """Submit disk work to the app's storage executor, returning a future."""
    return tornado.ioloop.IOLoop.current().run_in_executor(
        getattr(handler, "storage_executor", None), func, *args
    )


@contextlib.contextmanager
def hold_envs(handler, eids):
    """Keep ``eids`` resident for the body of the ``with``.

    Idle eviction skips a held env. For a request that names several envs and
    yields between reading them: without it, the sweep can drop an env it has
    already prepared, and the read that follows loads it from disk on the loop.
    """
    held = getattr(handler, "held_envs", None)
    eids = list(eids)
    if held is None:
        yield
        return
    for eid in eids:
        held[eid] += 1
    try:
        yield
    finally:
        for eid in eids:
            if held.get(eid, 0) > 1:
                held[eid] -= 1
            else:
                held.pop(eid, None)


def _hold_unsaved(handler, eids):
    """Hold ``eids`` resident while a direct write of them is in flight.

    A handler that replaces an env and saves it itself never marks it dirty, so
    until the write finishes the copy on disk is older than the one in memory.
    The hold stops idle eviction from reverting it meanwhile. It is not a dirty
    mark: if the write raises or is cancelled, the hold is dropped and the env
    is marked dirty properly, so the autosave retries it and settles that mark
    itself. A write the backend declines -- one with no ``env_path`` to write
    to -- is not marked, because no retry could ever clear it and the autosave
    would deep-copy the env on every tick for nothing.
    """
    from visdom.data_model.base import EnvSaveError

    held = getattr(handler, "held_envs", None)
    dirty = getattr(handler, "dirty_envs", None)
    if held is None or dirty is None:
        return lambda future: None
    eids = list(eids)
    for eid in eids:
        held[eid] += 1

    def release(future):
        error = None if future.cancelled() else future.exception()
        failed = future.cancelled() or error is not None
        written = set(error.written) if isinstance(error, EnvSaveError) else set()
        for eid in eids:
            if held.get(eid, 0) > 1:
                held[eid] -= 1
            else:
                held.pop(eid, None)
            if failed and eid not in written:
                dirty[eid] += 1

    return release


def _covered_dirty_counts(handler, eids):
    """Capture dirty counts alongside the snapshot, before submitting its write."""
    dirty = getattr(handler, "dirty_envs", {})
    return {eid: dirty[eid] for eid in eids if eid in dirty}


def _save_env_then(on_saved, save_env, eid, snapshot):
    """Write one env, then run ``on_saved`` before the worker's next task."""
    written = save_env(eid, snapshot)
    on_saved()
    return written


def save_env_off_loop(handler, eid, on_saved=None):
    """Persist one env off the loop, or ``None`` when there is nothing to write.

    ``on_saved`` runs on the storage worker once the write has succeeded, ahead
    of every write queued behind this one.
    """
    env = handler.state[eid]
    snapshot = snapshot_env(env)
    if snapshot is None:
        return None
    rewind_provisional(
        getattr(handler, "provisional_metadata", None), eid, snapshot, env
    )
    release = _hold_unsaved(handler, [eid])
    covered = _covered_dirty_counts(handler, [eid])
    write = handler.storage.save_env
    if on_saved is not None:
        write = functools.partial(_save_env_then, on_saved, write)
    future = run_on_storage_executor(handler, write, eid, snapshot)
    future.add_done_callback(release)
    if covered:
        handler.track_saved_changes(future, covered)
    return future


def save_envs_off_loop(handler, eids):
    """Persist the named envs off the loop; resolves to the ids written.

    The ids travel to the backend untouched, so it keeps the last word on what
    it accepted: an env that is unknown, or was never read off disk, has no
    snapshot to write and comes back unreported -- exactly as it did when the
    save ran inline.
    """
    eids = list(eids)
    snapshots = snapshot_envs(
        handler.state, eids, getattr(handler, "provisional_metadata", None)
    )
    release = _hold_unsaved(handler, list(snapshots))
    covered = _covered_dirty_counts(handler, snapshots)
    future = run_on_storage_executor(
        handler, handler.storage.save_envs, snapshots, eids
    )
    future.add_done_callback(release)
    if covered:
        handler.track_saved_changes(future, covered)
    return future


def save_all_off_loop(handler):
    """Persist every materialised env off the loop."""
    snapshots = snapshot_state(
        handler.state, getattr(handler, "provisional_metadata", None)
    )
    covered = _covered_dirty_counts(handler, snapshots)
    future = run_on_storage_executor(handler, handler.storage.save_all, snapshots)
    if covered:
        handler.track_saved_changes(future, covered)
    return future


def load_env_off_loop(handler, eid):
    """Read one env from disk off the loop."""
    return run_on_storage_executor(handler, handler.storage.load_env, eid)


def purge_env(store, eid):
    """Remove everything an env owns on disk: its undo stack, then the env.

    Both files go in the one visit to the worker, so nothing the loop schedules
    in between can land between them.
    """
    clear_deleted(store, eid)
    store.delete_env(eid)


class EnvDeleteWatch:
    """Records that ``eid`` was deleted while a request was off the loop.

    ``env_is_deleting`` answers for the instant it is asked, and a delete is
    only in flight until the worker is done with it. A request that reads for
    longer than the delete takes asks after it has settled and is told
    nothing: the counter has been dropped, and ``state`` holds no entry to
    have changed identity either when the env was never materialised. This
    outlives the delete instead -- once set, it stays set for as long as the
    holder keeps the watch.
    """

    __slots__ = ("deleted",)

    def __init__(self, deleted=False):
        self.deleted = deleted


@contextlib.contextmanager
def watch_env_deletes(handler, eid):
    """Hold a watch on ``eid`` for the body of the ``with``.

    The watch starts out already tripped when a delete is in flight as it is
    taken, so the holder does not have to ask separately: a delete running now
    and a delete that starts later both leave the env gone by the time the
    holder looks.
    """
    watch = EnvDeleteWatch(env_is_deleting(handler, eid))
    handler.env_delete_watches.setdefault(eid, []).append(watch)
    try:
        yield watch
    finally:
        watches = handler.env_delete_watches.get(eid)
        if watches is not None and watch in watches:
            watches.remove(watch)
            if not watches:
                handler.env_delete_watches.pop(eid, None)


def _note_env_deleting(handler, eid):
    """Record that a delete of ``eid`` is on its way to disk."""
    handler.deleting_envs[eid] = handler.deleting_envs.get(eid, 0) + 1
    # tell everyone holding this env off the loop, before the delete settles
    # and the record above is dropped again.
    for watch in handler.env_delete_watches.get(eid, ()):
        watch.deleted = True


def _note_env_deleted(handler, eid):
    """Drop that record once the delete has landed.

    A second delete of the same env keeps its own record: the env stays spoken
    for until the last of them is done with it.
    """
    remaining = handler.deleting_envs.get(eid, 0) - 1
    if remaining > 0:
        handler.deleting_envs[eid] = remaining
    else:
        handler.deleting_envs.pop(eid, None)


def env_is_deleting(handler, eid):
    """True while a delete of ``eid`` is queued or running.

    A read that started before the delete resolves after it, and filing what it
    read back under ``state`` would put the env the user just deleted back in
    the environment list. Readers that resume after yielding the loop ask this
    before storing anything.
    """
    return eid in handler.deleting_envs


def delete_env_off_loop(handler, eid, keep_undo=False):
    """Remove one env from disk off the loop, behind any write already queued.

    Deleting here on the loop is what let a deleted environment come back: an
    autosave hands the worker a snapshot taken while the env still existed, the
    delete then removes the file, and the write lands afterwards and recreates
    it. The worker runs one task at a time, so submitting the delete rather
    than running it orders it after every write queued before it, and a write
    queued after it cannot see the env at all -- the loop dropped it from
    ``state`` before this was called.

    The undo stack goes with it, on the worker rather than on the loop, for the
    same reason: a close or an undo already on its way to disk would otherwise
    save the stack back after a clear that ran here, leaving a deleted env's
    undo history behind for whoever next takes its name. ``keep_undo`` is for a
    caller that only withdraws a file, not an env somebody deleted.
    """
    _note_env_deleting(handler, eid)
    if keep_undo:
        future = run_on_storage_executor(handler, handler.storage.delete_env, eid)
    else:
        future = run_on_storage_executor(handler, purge_env, handler.storage, eid)

    def _settle(done):
        _note_env_deleted(handler, eid)
        _log_storage_failure(done)

    future.add_done_callback(_settle)
    return future


async def ensure_env_loaded(handler, eid):
    """Return the current env, warming it off-loop, or None if gone or replaced.

    A delete that lands while the read is on the worker takes the env out of
    ``state`` and its file off disk, so the read answers with nothing at all.
    Priming that would report a deleted env as a malformed one -- a 500 out of
    ``prime`` rather than whatever the caller means a missing env to be -- so
    the env is only primed if it is still the one this started reading. Every
    caller already decides for itself what an absent env means, and each of
    them is reached by returning here: the fork handlers answer 400, the
    experiment mirror treats it as a new env, and the window handlers recreate
    it.
    """
    env = handler.state.get(eid)
    if not isinstance(env, LazyEnvData) or env.is_loaded:
        return env
    with hold_envs(handler, [eid]):
        raw = await load_env_off_loop(handler, eid)
    if handler.state.get(eid) is not env:
        return
    env.prime(raw)
    return env


async def ensure_env_present(handler, eid):
    """Materialise an env the loop is about to read, cold or unknown alike.

    ``ensure_env_loaded`` serves the callers that only ever name an env the
    application already tracks. Comparison also names envs the store alone
    knows, and read those inline; this reads one off the loop and files it
    under ``state`` exactly as that inline read did. An env with nothing on
    disk stays absent, so the caller still decides what a missing env means.
    """
    if eid in handler.state:
        await ensure_env_loaded(handler, eid)
        return
    raw = await load_env_off_loop(handler, eid)
    if raw and not env_is_deleting(handler, eid):
        handler.state[eid] = raw


def _read_env_for_serving(store, eid, want_env):
    """Read what serving an env costs: the env itself and its undo depth."""
    return (store.load_env(eid) if want_env else None), len(store.load_undo(eid))


async def warm_env(handler, eid):
    """Bring an env into memory off the loop; return its undo depth.

    ``ensure_env_loaded`` serves the handlers that only ever address an env the
    application already knows about. Handing one to a browser is the wider
    case: it may be a cold ``LazyEnvData``, or absent from ``state`` altogether
    and known only by its file. Both reads that serving it needs -- the env and
    the undo stack behind the pane counter -- go to the worker as one task.

    A malformed env still raises ``ValueError`` here, as reading it through
    ``LazyEnvData`` did, so callers keep reporting it the way they always have.
    """
    env = handler.state.get(eid)
    cold = env is None or (isinstance(env, LazyEnvData) and not env.is_loaded)
    raw, undo_count = await run_on_storage_executor(
        handler, _read_env_for_serving, handler.storage, eid, cold
    )
    if not cold:
        return undo_count
    if env is None:
        if raw and not env_is_deleting(handler, eid):
            handler.state[eid] = raw
    else:
        env.prime(raw)
    return undo_count


def push_deleted_off_loop(handler, eid, win_id, p_data):
    """Record a closed pane off the loop; resolves to the new undo depth."""
    return run_on_storage_executor(
        handler, push_deleted, handler.storage, eid, win_id, p_data
    )


def push_deleted_many_off_loop(handler, eid, panes):
    """Record several closed panes off the loop; resolves to the new undo depth.

    The panes are already out of ``state`` -- the close popped them on the loop
    -- so the worker is the only owner of what it is handed and there is
    nothing left for the loop to mutate mid-write.
    """
    return run_on_storage_executor(
        handler, push_deleted_many, handler.storage, eid, panes
    )


def drop_deleted_many_off_loop(handler, eid, panes):
    """Take back the undo entries a close pushed; resolves to the new depth.

    Submitted rather than run here, so it lands on the worker behind the write
    it is taking back: the executor runs one task at a time, and a close that
    is rolled back after its push was submitted cannot otherwise tell whether
    the push has run yet. Cancelling the future the close awaited does not
    stop the worker, so very often it has not.
    """
    return run_on_storage_executor(
        handler, drop_deleted_many, handler.storage, eid, panes
    )


def forget_closed_panes(handler, eid, panes):
    """Queue the removal of a rolled-back close's undo entries, logging failure.

    The close that asks for this is on its way out with an exception of its
    own -- a failed write, or a client that went away -- so the removal is not
    awaited: the caller has nothing left to tell anyone, and awaiting disk work
    inside the cancellation it is unwinding would only park it again. Returned
    all the same, for callers that do want to wait.
    """
    future = drop_deleted_many_off_loop(handler, eid, panes)
    future.add_done_callback(_log_storage_failure)
    return future


def pop_deleted_off_loop(handler, eid):
    """Undo the newest close off the loop; resolves to ``(popped, depth)``."""
    return run_on_storage_executor(
        handler, pop_deleted_with_depth, handler.storage, eid
    )


def count_deleted_off_loop(handler, eid):
    """Read an env's undo depth off the loop."""
    return run_on_storage_executor(handler, count_deleted, handler.storage, eid)


def save_layouts_off_loop(handler):
    """Persist the app's layouts off the loop, snapshotting them first.

    The blob is read here, on the loop, and travels to the worker as an
    argument: a later edit then cannot overtake this write and leave the two
    saves landing in the order the disk happened to finish them.
    """
    state = handler.server_state
    return run_on_storage_executor(handler, state.save_layouts, state.get_layouts())


def _log_storage_failure(future):
    try:
        future.result()
    except Exception:
        logging.exception("Background storage write failed")


def fire_and_forget_save_all(handler):
    """Schedule a full save whose failure is logged rather than swallowed."""
    future = save_all_off_loop(handler)
    future.add_done_callback(_log_storage_failure)
    return future


# ------- Environment management helpers ----- #


def env_is_valid(env):
    """Whether ``env`` has the shape every reader of an environment assumes.

    That is ``{"jsons": {win_id: pane, ...}, "reload": {...}}``: ``jsons`` maps
    window ids to pane objects and ``reload`` is an object. Anything else
    decodes fine but fails later, on every open and compare of the env.
    """
    if not isinstance(env, Mapping):
        return False
    jsons = env.get("jsons")
    return (
        isinstance(jsons, Mapping)
        and all(isinstance(pane, Mapping) for pane in jsons.values())
        and isinstance(env.get("reload"), Mapping)
    )


def escape_eid(eid):
    """Replace forward slashes and other problematic characters
    with underscores and backslashes with hyphen, to avoid recognizing them as
    directories or breaking URLs and filenames.

    Also strips surrounding whitespace. As ``JSONStore`` independently
    strips whitespace before deriving an on-disk filename from an eid,
    so two in-memory eids that differ only by leading/trailing whitespace
    (e.g. ``"main"`` and ``"main "``) would otherwise stay distinct in ``self.state``
    while silently colliding on disk - whichever one is saved last clobbers the other.
    Stripping here, at the single choke point every eid passes through (HTTP handlers,
    websocket handlers, and the storage layer all call this), keeps the in-memory key
    and the on-disk filename in agreement.
    """
    return (
        eid.strip()
        .replace("/", "_")
        .replace("\\", "_")
        .replace("\n", "-")
        .replace("\r", "-")
    )


def extract_eid(args):
    """Extract eid from args. If eid does not exist in args,
    it returns 'main'."""
    eid = "main" if args.get("eid") is None else args.get("eid")
    return escape_eid(eid)


def trace_labels_ok(labels, data):
    """Whether ``labels`` gives one distinct label per entry of ``data``.

    A label is a label number (an int from 1) or a label value (a string).
    1 and "1" are the same label, as in ``pair_by_label``.
    """
    return (
        isinstance(labels, list)
        and isinstance(data, list)
        and len(labels) == len(data)
        and all(
            isinstance(label, str)
            or (isinstance(label, int) and not isinstance(label, bool) and label >= 1)
            for label in labels
        )
        and _labels_distinct(labels)
    )


def _labels_distinct(labels):
    keys = [str(label) for label in labels if label is not None]
    return len(keys) == len(set(keys))


def pane_labels(p):
    """The label of each trace of plot pane ``p``, or None.

    A scatter given labels sends the label of each trace, and the pane keeps
    them in ``trace_labels``; a trace added another way has None. A pane that
    doesn't hold one for each of its traces, or holds a label twice, has none.
    """
    content = p.get("content")
    pdata = content.get("data") if isinstance(content, dict) else None
    labels = p.get("trace_labels")
    if isinstance(labels, list) and isinstance(pdata, list):
        if len(labels) == len(pdata) and _labels_distinct(labels):
            return labels
    return None


def labelled_update(p, args):
    """The pane's labels, if ``args`` is a labelled update to ``p``, else None.

    An unnamed update that sends ``trace_labels``, to a pane that has them, is
    matched by label. Anything else is matched by position.
    """
    if args.get("name") is None and trace_labels_ok(
        args.get("trace_labels"), args.get("data")
    ):
        return pane_labels(p)
    return None


def label_base(labels):
    """The label ``legend[0]`` names in a scatter first drawn with ``labels``.

    Label numbers are named from ``legend[k - 1]``, and class ids 0, 1, 2...
    from ``legend[k]``. None for other labels, such as strings or ids with
    gaps, which the legend names in the order of that first call.
    """
    keys = [str(label) for label in labels]
    if keys == [str(i) for i in range(len(keys))]:
        return 0
    if all(isinstance(label, int) for label in labels):
        return 1
    if keys == [str(i + 1) for i in range(len(keys))]:
        return 1
    return None


def _whole_number(label):
    """``label`` as a whole number, if it's an int or the digits of one.

    Digits past 18 are past the end of any legend, so they aren't read.
    """
    if isinstance(label, bool):
        return None
    if isinstance(label, int):
        return label
    if not isinstance(label, str) or not 0 < len(label) <= 18:
        return None
    if not (label.isascii() and label.isdigit()):
        return None
    if label.startswith("0") and label != "0":
        return None
    return int(label)


def label_places(p, labels):
    """The place of each of ``labels`` in the order of pane ``p``'s first call.

    That call's labels are kept in ``first_labels``. For label numbers and
    class ids the order holds for labels sent later too, so a batch without
    class 0, sent as label numbers, keeps its places. None for a label that
    has no place.
    """
    first = p.get("first_labels")
    if not isinstance(first, list):
        return [None] * len(labels)
    base = label_base(first)
    places = {str(label): i for i, label in enumerate(first)}
    found = []
    for label in labels:
        if label is None or isinstance(label, bool):
            index = None
        elif base is None:
            index = places.get(str(label))
        else:
            number = _whole_number(label)
            index = None if number is None or number < base else number - base
        found.append(index)
    return found


def legend_names(p, labels, legend):
    """The entry of ``legend`` that names each of ``labels`` in pane ``p``.

    None for a label the legend has no entry for.
    """
    if not is_legend(legend):
        return [None] * len(labels)
    return [
        legend[place] if place is not None and place < len(legend) else None
        for place in label_places(p, labels)
    ]


def later_labels(p, labels):
    """``p``'s ``later_labels`` with the new ones of ``labels`` added.

    These are the labels ``label_places`` has no place for, in the order they
    came, so each of them keeps its palette entry too.
    """
    later = p.get("later_labels")
    later = list(later) if isinstance(later, list) else []
    known = {str(label) for label in later}
    return later + [
        label
        for label, place in zip(labels, label_places(p, labels))
        if place is None and str(label) not in known
    ]


def palette_places(p, labels, kept, size):
    """Which of a palette's ``size`` entries styles each of ``labels``.

    Only the labels at the indexes in ``kept`` have points and are answered
    for, with None past the end of the palette. A palette follows the labels
    of the plot: those of its first call, then the ``later_labels``. One with
    an entry per label sent follows this update instead if it has fewer
    entries than the first call had labels, or if all the labels are new and
    it has no entries past the first call's.
    """
    if size == 1:
        return [0] * len(kept)
    first = p.get("first_labels")
    first = first if isinstance(first, list) else []
    used = [place for place in label_places(p, first) if place is not None]
    after = max(used, default=-1) + 1
    known = first + later_labels(p, []) + (pane_labels(p) or [])
    if size == len(labels) and (
        size < len(first)
        or (size <= after and {str(k) for k in known}.isdisjoint(map(str, labels)))
    ):
        return list(kept)
    sent = [labels[i] for i in kept]
    order = {str(k): i for i, k in enumerate(later_labels(p, sent), after)}
    places = [
        order[str(label)] if place is None else place
        for label, place in zip(sent, label_places(p, sent))
    ]
    return [place if place < size else None for place in places]


def marker_palette_ok(palette, data):
    """Whether ``palette`` holds colors, sizes or both for the traces of ``data``.

    A size of None is no size. ``skip`` holds the indexes of the traces that
    keep their own marker.
    """
    if (
        not isinstance(palette, dict)
        or not set(palette) <= {"color", "size", "skip"}
        or not all(isinstance(values, list) for values in palette.values())
    ):
        return False
    skip = palette.get("skip", [])
    traces = range(len(data) if isinstance(data, list) else 0)
    return (
        all(values for prop, values in palette.items() if prop != "skip")
        and all(isinstance(c, str) for c in palette.get("color", []))
        and all(
            s is None
            or isinstance(s, (int, float))
            and not isinstance(s, bool)
            and 0 < s <= sys.float_info.max
            for s in palette.get("size", [])
        )
        and all(type(i) is int and i in traces for i in skip)
        and len(set(skip)) == len(skip)
    )


def label_trace_name(label, entry, legend_name, sent_legend=False):
    """The name of a new trace for ``label``: ``legend_name`` if it has one.

    Otherwise its own value when the update sent a legend, since the client
    names each trace by its place in that call, not in the plot. Without a
    legend the trace keeps the name the client gave it.
    """
    if legend_name is not None:
        return legend_name
    if sent_legend:
        return str(label)
    return entry.get("name") if isinstance(entry, dict) else None


def pair_by_label(labels, entry_labels, names=None, new_names=None):
    """The trace each entry goes to, by label, with None for a new trace.

    A label number k and a label value "k" are the same label: a scatter names
    both traces "k", and a batch of 0-based class ids holding no 0 is sent as
    label numbers. An entry whose label has no trace yet joins a trace without
    a label (one added by name) that already has the name its new trace would
    get, given as ``names`` and ``new_names``, rather than adding a second
    trace of that name. Only string names are matched.
    """
    free, unlabelled = {}, {}
    for i, label in enumerate(labels):
        if label is not None:
            free.setdefault(str(label), []).append(i)
        elif names is not None and isinstance(names[i], str):
            unlabelled.setdefault(names[i], []).append(i)
    idxs = []
    for at, label in enumerate(entry_labels):
        new_name = new_names[at] if new_names is not None else None
        if free.get(str(label)):
            idxs.append(free[str(label)].pop(0))
        elif isinstance(new_name, str) and unlabelled.get(new_name):
            idxs.append(unlabelled[new_name].pop(0))
        else:
            idxs.append(None)
    return idxs


def is_legend(value):
    """Whether ``value`` is a legend ``update_window`` applies: a list of names.

    Anything else -- None, a string, a number, a dict -- is ignored rather than
    renaming traces, and is never stored on the pane.
    """
    return isinstance(value, (list, tuple))


def check_max_points(opts):
    limit = opts.get("max_points")
    if limit is not None and (type(limit) is not int or limit < 1):
        raise tornado.web.HTTPError(400, reason="max_points must be a positive integer")


# Per-point trace attributes that Plotly maps by sample index, as
# ``(path, ...)`` key paths relative to the trace.
POINT_ARRAY_PATHS = (
    ("text",),
    ("texttemplate",),
    ("textposition",),
    ("hovertext",),
    ("hovertemplate",),
    ("customdata",),
    ("ids",),
    ("error_x", "array"),
    ("error_x", "arrayminus"),
    ("error_y", "array"),
    ("error_y", "arrayminus"),
    ("error_z", "array"),
    ("error_z", "arrayminus"),
    ("textfont", "color"),
    ("textfont", "size"),
    ("textfont", "family"),
    ("marker", "color"),
    ("marker", "size"),
    ("marker", "symbol"),
    ("marker", "opacity"),
    ("marker", "angle"),
    ("marker", "line", "color"),
    ("marker", "line", "width"),
)


def _coordinate_rows(trace, axis):
    """Return ``(path, samples)`` rows for a coordinate axis.

    A multicategory axis is a list of category rows, each holding one entry
    per sample, so its samples are trimmed within every row.
    """
    values = trace.get(axis)
    if not isinstance(values, list):
        return []
    if values and all(isinstance(row, list) for row in values):
        return [(f"{axis}/{i}", row) for i, row in enumerate(values)]
    return [(axis, values)]


def _point_array(trace, path):
    node = trace
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node if isinstance(node, list) else None


def trim_plot_points(pane, ops=None):
    """Evict the same leading samples from coordinates and point attributes."""
    limit = pane.get("max_points")
    if type(limit) is not int or limit < 1 or pane.get("type") != "plot":
        return
    content = pane.get("content")
    data = content.get("data") if isinstance(content, dict) else None
    if not isinstance(data, list):
        return
    for idx, trace in enumerate(data):
        if not isinstance(trace, dict):
            continue
        if trace.get("type") not in ("scatter", "scattergl", "scatter3d"):
            continue
        # A 2D mesh is a shape, not a run of samples.
        if trace.get("meta") == "mesh":
            continue
        is_3d = trace["type"] == "scatter3d"
        coordinates = [
            row
            for axis in (("x", "y", "z") if is_3d else ("x", "y"))
            for row in _coordinate_rows(trace, axis)
        ]
        lengths = [len(values) for _, values in coordinates]
        if not lengths or max(lengths) <= limit:
            continue
        plotted = min(lengths)
        expired = max(0, plotted - limit)
        xs, ys = trace.get("x"), trace.get("y")
        # Plotly derives a missing axis from its origin and step. Preserve
        # the coordinates of the retained samples as the oldest ones expire.
        if not is_3d and (xs is None or ys is None):
            axis = "x" if xs is None else "y"
            origin_key = axis + "0"
            origin = trace.get(origin_key, 0)
            step = trace.get("d" + axis, 1)
            if not isinstance(origin, (int, float)) or not isinstance(
                step, (int, float)
            ):
                continue
            trace[origin_key] = origin + expired * (step or 1)
            if ops is not None:
                ops.append(
                    {
                        "op": "add",
                        "path": f"/content/data/{idx}/{origin_key}",
                        "value": trace[origin_key],
                    }
                )
        # ``selectedpoints`` holds sample indices rather than one entry per
        # sample: keep the retained ones and shift them to the new origin.
        selected = trace.get("selectedpoints")
        if isinstance(selected, list):
            rebased = [
                i - expired
                for i in selected
                if type(i) is int and expired <= i < plotted
            ]
            if rebased != selected:
                selected[:] = rebased
                if ops is not None:
                    ops.append(
                        {
                            "op": "replace",
                            "path": f"/content/data/{idx}/selectedpoints",
                            "value": rebased[:],
                        }
                    )
        arrays = coordinates + [
            ("/".join(path), _point_array(trace, path)) for path in POINT_ARRAY_PATHS
        ]
        for key, values in arrays:
            if values is None:
                continue
            path = f"/content/data/{idx}/{key}"
            if len(values) > plotted:
                # Drop the unplotted suffix as well as expired leading samples.
                values[:] = values[expired:plotted]
                if ops is not None:
                    ops.append({"op": "replace", "path": path, "value": values[:]})
                continue
            count = min(expired, len(values))
            del values[:count]
            if ops is not None and count:
                if count > len(values):
                    ops.append({"op": "replace", "path": path, "value": values[:]})
                else:
                    ops.extend(
                        {"op": "remove", "path": path + "/0"} for _ in range(count)
                    )


_TRACE_TYPES_3D = frozenset(
    ("scatter3d", "surface", "mesh3d", "cone", "streamtube", "volume", "isosurface")
)

_SCENE_AXES = ("xaxis", "yaxis", "zaxis")


def _scene_of(content):
    """The scene a ``scene`` update merges into, or ``None`` on a 2D window.

    A 3D window built with an empty layout (``plotlyplot`` allows that) has no
    scene yet; its traces still make it 3D, so it gets an empty one.
    """
    layout = content["layout"]
    current = layout.get("scene")
    if isinstance(current, dict):
        return current
    traces = content.get("data")
    if isinstance(traces, list) and any(
        isinstance(t, dict) and t.get("type") in _TRACE_TYPES_3D for t in traces
    ):
        return {}
    return None


def _generated_opts(opts, name):
    """``opts``, or nothing if ``layoutopts`` replaced the layout's ``name``."""
    opts = opts or {}
    layoutopts = opts.get("layoutopts")
    plotly = layoutopts.get("plotly") if isinstance(layoutopts, dict) else None
    return {} if isinstance(plotly, dict) and name in plotly else opts


def _convert_range(old_type, merged, val):
    """Keep ``merged``'s range in view when ``val`` changes only the axis type."""
    new_type = merged.get("type")
    if "type" not in val or "range" in val or new_type == old_type:
        return
    linear = (None, "-", "linear")
    if old_type in linear and new_type in linear:
        return
    limits = merged.pop("range", None)
    merged.pop("nticks", None)
    if not isinstance(limits, (list, tuple)) or len(limits) != 2:
        return
    converted = None
    if new_type == "log" and old_type in linear:
        converted = log_axis_range(limits)
    elif new_type == "linear" and old_type == "log":
        try:
            converted = [10.0**limit for limit in limits]
        except (TypeError, OverflowError):
            pass
    if converted is not None:
        merged["range"] = converted


def _fit_log_limits(axis, merged, val, opts, null_is_rejected=False):
    """Fit the tick limits in ``opts`` to ``merged``, if that is a log axis.

    ``val`` is the update of the axis. Without a ``type`` the client cannot tell
    that the axis is log, so it sends the limits as they are. With one, it
    leaves out a range it had to refuse. ``null_is_rejected`` tells a NaN or Inf
    limit, which arrives as null, from one that was not given.
    """
    names = [axis[0] + end for end in ("tickmin", "tickmax")]
    if merged.get("type") != "log" or any(name not in opts for name in names):
        return
    limits = [opts[name] for name in names]
    if None in limits and not null_is_rejected:
        return
    if "type" not in val and val.get("range") == limits:
        exponents = log_axis_range(limits)
        if exponents is not None:
            merged["range"] = exponents
            step = val.get("dtick")
            if "nticks" in val and isinstance(step, (int, float)) and step:
                merged["nticks"] = (exponents[1] - exponents[0]) / step
            return
    elif "range" in val:
        return
    merged.pop("range", None)
    merged.pop("nticks", None)


def _merged_scene_entry(current, key, val, opts):
    """The value ``key`` takes when ``val`` is merged into the scene ``current``."""
    old = current.get(key)
    if key in _SCENE_AXES and isinstance(old, dict) and isinstance(val, dict):
        merged = {**old, **val}
        # ``nticks`` is worked out from the step, so it goes when the step does.
        if "dtick" in val and "nticks" not in val:
            merged.pop("nticks", None)
        _convert_range(old.get("type"), merged, val)
        _fit_log_limits(key, merged, val, _generated_opts(opts, "scene"))
        return merged
    return val


def _merge_scene(content, scene, opts=None):
    """Merge a ``scene`` update into a 3D window one key at a time.

    ``update_window_opts`` cannot know whether its window is 3D, so it sends
    the axes it names under ``scene`` as well as at the top level. Replacing
    the whole scene would drop the axes the update left out, and replacing a
    whole axis would drop its title and range, so an axis is merged setting by
    setting and any other entry replaces its own key. The update is ignored on
    a 2D window.
    """
    current = _scene_of(content)
    if current is not None and isinstance(scene, dict):
        for key, val in scene.items():
            current[key] = _merged_scene_entry(current, key, val, opts)
        content["layout"]["scene"] = current


def scene_update_is_noop(content, scene, opts=None):
    """Whether ``_merge_scene(content, scene, opts)`` would leave ``content`` as it is."""
    current = _scene_of(content)
    if current is None or not isinstance(scene, dict):
        return True
    if "scene" not in content["layout"]:
        return False
    return all(
        key in current and current[key] == _merged_scene_entry(current, key, val, opts)
        for key, val in scene.items()
    )


def _merge_layout_options(layout, updates):
    """Ignore None-only dicts; an explicit empty dict resets that layout object."""
    for name, value in updates.items():
        if value is None:
            continue
        if isinstance(value, dict) and value:
            nested_layout = layout.get(name)
            if not isinstance(nested_layout, dict):
                nested_layout = {}
            if (
                name.rstrip("0123456789") in _SCENE_AXES
                and value.get("dtick") is not None
            ):
                # Stored custom ticks or tick mode would override the new step.
                for setting in ("tickvals", "ticktext", "tickmode", "nticks"):
                    nested_layout.pop(setting, None)
            _merge_layout_options(nested_layout, value)
            if nested_layout:
                layout[name] = nested_layout
        else:
            layout[name] = value


def _axis_types(layout, name):
    """The type of each axis in ``layout``'s entry ``name``, before an update."""
    entry = layout.get(name)
    axes = (entry or {}) if name == "scene" else {name: entry}
    return {
        axis: value.get("type")
        for axis, value in axes.items()
        if isinstance(value, dict)
    }


def _fit_merged_axes(layout, name, val, args, old_types):
    """Fit the axes an options-only update has just merged into ``layout``."""
    opts = _generated_opts(args.get("opts"), name)
    if name == "scene":
        layout, updates = layout.get("scene") or {}, val
    else:
        updates = {name: val}
    for axis, update in updates.items():
        merged = layout.get(axis)
        if (
            axis.rstrip("0123456789") not in _SCENE_AXES
            or not isinstance(merged, dict)
            or not isinstance(update, dict)
        ):
            continue
        _convert_range(old_types.get(axis), merged, update)
        if axis in _SCENE_AXES:
            # update_window_opts drops None, so a null here was NaN or Inf.
            _fit_log_limits(axis, merged, update, opts, null_is_rejected=True)


def update_window(p, args):
    """Merge an update's ``layout``/``opts``/``legend`` into an existing window.

    Options-only updates merge nested layout fields. Content updates replace
    top-level layout values and use the existing 3D scene merge.

    Does not touch ``p["version"]``. That counter sequences the incremental
    ``window_update`` broadcast, and only some updates reach this helper --
    ``UpdateHandler.update()`` returns before it for text, image_history,
    plot_history and table panes -- so it is advanced once per accepted update
    by ``UpdateHandler.update_packet()`` instead.
    """
    content = p["content"]
    has_layout = isinstance(content, dict) and isinstance(content.get("layout"), dict)
    layout_update = args.get("layout", {})
    if has_layout:
        options_only = (
            not args.get("data") and not args.get("delete") and args.get("name") is None
        )
        for layout_name, layout_val in layout_update.items():
            if layout_val is None:
                continue
            if options_only:
                if layout_name == "scene" and (
                    not isinstance(layout_val, dict) or _scene_of(content) is None
                ):
                    continue
                layout = content["layout"]
                old_types = _axis_types(layout, layout_name)
                _merge_layout_options(layout, {layout_name: layout_val})
                _fit_merged_axes(layout, layout_name, layout_val, args, old_types)
            elif layout_name == "scene":
                _merge_scene(content, layout_val, args.get("opts"))
            else:
                content["layout"][layout_name] = layout_val
    opts = args.get("opts", {})
    for opt_name, opt_val in opts.items():
        if opt_val is not None:
            if opt_name == "legend" and not is_legend(opt_val):
                continue
            if opt_name == "caption":
                if isinstance(p.get("content"), dict):
                    p["content"]["caption"] = opt_val
            else:
                p[opt_name] = opt_val

    has_traces = (
        p.get("type") == "plot"
        and isinstance(content, dict)
        and isinstance(content.get("data"), list)
    )
    legend = opts.get("legend")
    if is_legend(legend) and has_traces:
        pdata = p["content"]["data"]
        name = args.get("name")
        labels = pane_labels(p)
        if name is not None:
            if len(legend) > 0:
                for d in pdata:
                    if d.get("name") == name:
                        d["name"] = legend[0]
        elif labels is not None:
            # Each label takes its own entry, wherever its trace is. A label
            # the legend can't place, or a trace added by name, keeps its name.
            for new_name, d in zip(legend_names(p, labels, legend), pdata):
                if new_name is not None:
                    d["name"] = new_name
        else:
            if len(legend) < len(pdata):
                logging.warning(
                    "update_window: legend has %d entries but pane has %d"
                    " traces; leaving trailing traces' names unchanged",
                    len(legend),
                    len(pdata),
                )
            for i, d in enumerate(pdata):
                if i < len(legend):
                    d["name"] = legend[i]
    return p


def create_args_for_append(args):
    """Args to build a window with, for an append to a window that isn't there.

    A client that appends deliberately sends an empty ``layout``: the layout is
    derived from ``opts`` only on the call that creates a window, because an
    append to an existing window must never restyle it. That leaves the
    create-on-append branch of ``/update`` with nothing to lay the new window
    out with, which is the whole reason a client has to ask ``/win_exists``
    before every append.

    ``layout_create`` closes that gap: a client sends the layout it *would*
    have used to create the window alongside the append, and it is read only
    here, on the branch that really does create one. An append that lands on an
    existing window never reaches this function, so the key changes nothing for
    it. Clients that don't send the key are unaffected -- the layout stays
    whatever ``layout`` held, defaulting to ``{}`` rather than raising when the
    request omits it entirely.

    ``opts_create`` does the same for opts: defaults such as a pane title,
    which must not change an existing window (``UpdateHandler`` drops them
    from ``opts`` when the window is there). ``opts`` wins over them, as on
    the call that creates a window.

    A heatmap append likewise sends a null ``colorscale`` when the caller named
    no colormap, so that an existing plot keeps its own. A new window has none
    to keep, so it gets the default one.
    """
    layout = args.get("layout")
    if not layout:
        layout = args.get("layout_create")
    created = dict(args, layout=layout if isinstance(layout, dict) else {})
    if isinstance(args.get("data"), list):
        created["data"] = [with_default_colorscale(t) for t in args["data"]]
    if isinstance(args.get("opts_create"), dict):
        created["opts"] = dict(args["opts_create"], **(args.get("opts") or {}))
    return created


def with_default_colorscale(trace):
    """Fill in the null ``colorscale`` of a heatmap trace.

    A trace without the key is left alone: that is a client that never set one,
    not one that deferred to the existing plot.
    """
    if (
        isinstance(trace, dict)
        and trace.get("type") == "heatmap"
        and "colorscale" in trace
        and trace["colorscale"] is None
    ):
        return dict(trace, colorscale=DEFAULT_HEATMAP_COLORMAP)
    return trace


def window(args):
    """Build a window dict structure for sending to client"""
    uid = args.get("win", get_new_window_id())
    version = args.get("version", 1)
    if uid is None:
        uid = get_new_window_id()
    opts = args.get("opts", {})

    ptype = args["data"][0]["type"]
    is_visdom_type = "content" in args["data"][0]

    p = {
        "command": "window",
        "version": version,
        "id": str(uid),
        "title": opts.get("title", ""),
        "inflate": opts.get("inflate", True),
        "width": opts.get("width"),
        "height": opts.get("height"),
        "contentID": get_rand_id(),  # to detected updated windows
        "comment": opts.get("comment", ""),
    }

    if ptype in ["image_history", "plot_history"] and is_visdom_type:
        p.update(
            {
                "content": [args["data"][0]["content"]],
                "selected": 0,
                "type": ptype,
                "show_slider": opts.get("show_slider", True),
            }
        )
    elif ptype in ["image", "text", "properties", "hparams"] and is_visdom_type:
        p.update({"content": args["data"][0]["content"], "type": ptype})
    elif ptype == "table" and is_visdom_type:
        p.update(
            {
                "content": args["data"][0]["content"],
                "type": ptype,
                "editable": opts.get("editable", True),
            }
        )
    elif ptype == "network" and is_visdom_type:
        p.update(
            {
                "content": args["data"][0]["content"],
                "type": ptype,
                "directed": opts.get("directed", False),
                "showEdgeLabels": opts.get("showEdgeLabels", "hover"),
                "showVertexLabels": opts.get("showVertexLabels", "hover"),
            }
        )
    elif ptype in ["embeddings"] and is_visdom_type:
        p.update(
            {
                "content": args["data"][0]["content"],
                "type": ptype,
                "old_content": [],  # Used to cache previous to prevent recompute
            }
        )
        p["content"]["has_previous"] = False
    else:
        p["content"] = {
            "data": args["data"],
            "layout": args["layout"],
            "caption": opts.get("caption"),
        }
        p["type"] = "plot"
        if trace_labels_ok(args.get("trace_labels"), args["data"]):
            p["trace_labels"] = list(args["trace_labels"])
            p["first_labels"] = list(args["trace_labels"])
            # Names the traces of labels the first call didn't have.
            if is_legend(opts.get("legend")):
                p["legend"] = list(opts["legend"])
        if opts.get("max_points") is not None:
            check_max_points(opts)
            p["max_points"] = opts["max_points"]
            trim_plot_points(p)

    return p


def _is_named_trace(trace):
    """True if ``trace`` is a mapping carrying a ``name``.

    Pane content is read back from stored env JSON, so a trace list can hold
    anything -- ``None`` and non-mapping entries included. Checking the shape
    before testing for ``"name"`` keeps a malformed env from raising out of a
    comparison.
    """
    return isinstance(trace, dict) and "name" in trace


def compare_envs(state, eids, socket, store, show_all=False, warmed=False):
    """Send a comparison of the named envs to one subscriber.

    ``warmed`` says the caller already read every env named here off the loop,
    so one still missing from ``state`` has nothing on disk -- or is on its way
    off it -- and reading it again here would only put the read, and an env the
    user just deleted, back on the loop.
    """
    logging.info("comparing envs")
    # Preserve the requested eids for socket subscriptions, but merge each env once.
    compare_eids = list(dict.fromkeys(eids))
    use_env_names = all(len(str(eid)) <= MAX_ENV_NAME_LEN for eid in compare_eids)
    eidNums = {e: e if use_env_names else str(i) for i, e in enumerate(compare_eids)}
    envs = {}
    for eid in compare_eids:
        if eid in state:
            envs[eid] = state.get(eid)
        elif not warmed:
            env = store.load_env(eid)
            if env:
                state[eid] = env
                envs[eid] = env

    for eid, env in envs.items():
        if not env_is_valid(env):
            raise ValueError("environment {!r} is not a valid environment".format(eid))

    valid_eids = [eid for eid in compare_eids if eid in envs]
    if not valid_eids:
        socket.write_message(json.dumps({"command": "layout"}, cls=NanSafeEncoder))
        socket.eid = eids
        return
    base_eid = valid_eids[0]
    # Every valid env is read below, this one included, so materialising the
    # base to copy it as JSON reads nothing that was not about to be read.
    res = copy_json_data(dict(envs[base_eid]))
    name2Wid = {
        res["jsons"][wid].get("title", None): wid + "_compare"
        for wid in res.get("jsons", {})
        if "title" in res["jsons"][wid]
    }
    for wid in list(res["jsons"].keys()):
        res["jsons"][wid + "_compare"] = res["jsons"][wid]
        res["jsons"][wid] = None
        res["jsons"].pop(wid)
    seen_dest_wids = set()
    named_plot_data = {}
    seed_wids = set(name2Wid.values())
    for ix, eid in enumerate(valid_eids):
        env = envs[eid]
        wids = list(env.get("jsons", {}).keys())
        if ix == 0:
            # A title can be on several panes of the first env, but only the
            # pane name2Wid picked for it seeds the merged pane. Visit those
            # first, so the env's other panes with the title merge into a pane
            # that is already seeded, as a later env's panes do.
            wids.sort(key=lambda w: w + "_compare" not in seed_wids)
        for wid in wids:
            win = env["jsons"][wid]
            ptype = win.get("type", None)
            if ptype not in ["plot", "image"]:
                continue
            if not isinstance(win.get("content"), dict):
                continue  # pane content is missing or not in the expected shape
            if "title" not in win:
                continue
            title = win["title"]
            if title not in name2Wid or title == "":
                continue

            destWid = name2Wid[title]
            is_seed = ix == 0 and destWid == wid + "_compare"
            destWidJson = res["jsons"][destWid]
            if "content" not in destWidJson:
                continue  # nothing in the base env to merge into
            base_ptype = destWidJson.get("type", None)
            if base_ptype == "image_compare":
                base_ptype = "image"
            if ptype != base_ptype:
                continue
            # Combine windows only when the shared title also maps to the same
            # supported window type across envs. For plots, if a data source is
            # labeled "name" in the legend, rename it to "envId_legend", where
            # envId is the enumeration of the selected environments (not the
            # long environment id string), to make combined plot lines readable.
            if ptype == "image":
                if is_seed and destWid not in seen_dest_wids:
                    if not isinstance(destWidJson["content"], dict):
                        # Bail before marking the pane initialised, so a later
                        # env cannot treat a base we never converted to a list
                        # as one that is ready to be appended to.
                        continue  # base image content is not in the expected shape

                    seen_dest_wids.add(destWid)
                    destWidJson["has_compare"] = False
                    destWidJson["contentID"] = get_rand_id()

                    first_img = copy_json_data(destWidJson["content"])
                    caption = first_img.get("caption")
                    first_img["caption"] = "{}_{}".format(
                        eidNums[eid], caption if caption is not None else "image"
                    )

                    destWidJson["content"] = [first_img]
                    destWidJson["type"] = "image_compare"
                else:
                    if destWid not in seen_dest_wids:
                        continue  # base image never initialised; skip
                    # Another pane of the first env is not a second env.
                    if ix > 0:
                        destWidJson["has_compare"] = True
                    next_img = copy_json_data(win["content"])
                    caption = next_img.get("caption")
                    next_img["caption"] = "{}_{}".format(
                        eidNums[eid], caption if caption is not None else "image"
                    )
                    destWidJson["content"].append(next_img)
            elif ptype == "plot":
                if not isinstance(destWidJson["content"], dict):
                    continue  # base plot content is not in the expected shape
                base_data = destWidJson["content"].get("data")
                if not isinstance(base_data, list) or not base_data:
                    continue  # Skip windows with no usable data
                if destWid not in named_plot_data:
                    # Only named incoming traces are appended below. Rechecking
                    # the growing merged list for every env is quadratic work.
                    named_plot_data[destWid] = all(
                        _is_named_trace(trace) for trace in base_data
                    )
                if not named_plot_data[destWid]:
                    continue  # Skip windows with unnamed data
                if is_seed:
                    destWidJson["has_compare"] = False
                    # Plotly treats layout as optional, so a stored plot can
                    # legitimately carry none. Give the merged pane one rather
                    # than failing the whole comparison over a missing key.
                    if not isinstance(destWidJson["content"].get("layout"), dict):
                        destWidJson["content"]["layout"] = {}
                    destWidJson["content"]["layout"]["showlegend"] = True
                    destWidJson["contentID"] = get_rand_id()
                    # Every base trace was validated above, so the rename
                    # cannot stop half way and leave the pane part renamed.
                    for dataIdx, data in enumerate(destWidJson["content"]["data"]):
                        destWidJson["content"]["data"][dataIdx]["name"] = (
                            "{}_{}".format(eidNums[eid], data["name"])
                        )
                else:
                    # has_compare will be set to True only if the window title is
                    # shared by at least 2 envs.
                    # A contributor is merged only if every one of its traces
                    # is named, so a malformed one cannot leave half its traces
                    # behind. has_compare is deliberately left untouched when we
                    # skip: if an earlier env already contributed, that
                    # comparison is still valid, and if none has, the flag is
                    # still False from the base env and the pane drops out below.
                    incoming_data = win["content"].get("data")
                    if not isinstance(incoming_data, list) or not incoming_data:
                        continue
                    if not all(_is_named_trace(trace) for trace in incoming_data):
                        continue  # not the right format for this plot
                    # Another pane of the first env is not a second env.
                    if ix > 0:
                        destWidJson["has_compare"] = True
                    for data in incoming_data:
                        data = copy_json_data(data)
                        data["name"] = "{}_{}".format(eidNums[eid], data["name"])
                        destWidJson["content"]["data"].append(data)

    # Make sure that only windows shared by at least two envs are shown.
    # Check the has_compare flag for plots, image comparisons, and similar windows.
    for destWid in list(res["jsons"].keys()):
        if ("has_compare" not in res["jsons"][destWid]) or (
            not res["jsons"][destWid]["has_compare"]
        ):
            del res["jsons"][destWid]

    if show_all:
        for eid in sorted(envs.keys()):
            eid_num = eidNums[eid]
            for wid, win in envs[eid].get("jsons", {}).items():
                win_title = win.get("title", "")
                new_wid = "{}_env_{}".format(eid, wid)
                if new_wid in res["jsons"]:
                    continue
                win_copy = copy_json_data(win)
                win_copy["id"] = new_wid
                label = (
                    "[{}] {}".format(eid_num, html.escape(win_title))
                    if win_title
                    else "[{}]".format(eid_num)
                )
                win_copy["title"] = label
                if isinstance(win_copy.get("layout"), dict):
                    win_copy["layout"]["title"] = {"text": label}
                if isinstance(win_copy.get("content"), dict) and isinstance(
                    win_copy["content"].get("layout"), dict
                ):
                    win_copy["content"]["layout"]["title"] = {"text": label}
                win_copy["has_compare"] = True
                res["jsons"][new_wid] = win_copy

    # create legend mapping environment names to environment numbers so one can
    # look it up for the new legend
    tableRows = [
        "<tr> <td> {} </td> <td> {} </td> </tr>".format(
            html.escape(str(v)), html.escape(str(eidNums[v]))
        )
        for v in sorted(eidNums)
    ]

    tbl = """<style>
    table, th, td {{
        border: 1px solid black;
    }}
    </style>
    <table> {} </table>""".format(
        " ".join(tableRows)
    )

    res["jsons"]["window_compare_legend"] = {
        "command": "window",
        "version": 1,
        "id": "window_compare_legend",
        "title": "compare_legend",
        "inflate": True,
        "width": None,
        "height": None,
        "contentID": "compare_legend",
        "content": tbl,
        "type": "text",
        "layout": {"title": {"text": "compare_legend"}},
        "i": 1,
        "has_compare": True,
        "commentsDisabled": True,
    }
    if "reload" in res:
        socket.write_message(
            json.dumps({"command": "reload", "data": res["reload"]}, cls=NanSafeEncoder)
        )

    jsons = list(res.get("jsons", {}).values())
    windows = sorted(jsons, key=lambda k: ("i" not in k, k.get("i", None)))
    for v in windows:
        socket.write_message(json.dumps(v, cls=NanSafeEncoder))

    socket.write_message(json.dumps({"command": "layout"}, cls=NanSafeEncoder))
    socket.eid = eids


# ------- Broadcasting functions ---------- #


def broadcast_envs(handler, target_subs=None):
    """Broadcast the environment list to browser clients.

    Every recipient gets the same bytes, so the list and its encoding are built
    once here rather than once per subscriber, the way ``broadcast_tags`` below
    already does it. Writing one shared string to every socket is safe: a
    ``str`` is immutable, and the polling transport's ``write_message`` only
    appends it to a deque.
    """
    if target_subs is None:
        target_subs = handler.subs.values()
    # Materialized first: a generator is truthy even when it yields nothing, so
    # an empty one would slip past the check below and pay for the encode.
    target_subs = list(target_subs)
    if not target_subs:
        # Nothing to send to, so do not pay for the encode. Without this the
        # hoist above would make an empty room cost more than the per-subscriber
        # loop it replaces, which never ran at all.
        return
    message = json.dumps(
        {"command": "env_update", "data": list(handler.state.keys())},
        cls=NanSafeEncoder,
    )
    for sub in target_subs:
        sub.write_message(message)


def broadcast_tags(handler, eid, tags, target_subs=None):
    """Broadcast one environment's key/value tags to browser clients."""
    if target_subs is None:
        target_subs = handler.subs.values()
    message = json.dumps(
        {"command": "tags_update", "data": {"eid": eid, "tags": tags}},
        cls=NanSafeEncoder,
    )
    for sub in list(target_subs):
        sub.write_message(message)


def send_to_sources(handler, msg):
    """Relay one event to every connected python client.

    The encode is hoisted out of the loop because ``msg`` can be large: a pane
    close sends the whole closed pane as ``pane_data``, so a plot with many
    points cost one full encode per connected client. The early return keeps an
    unattended server from paying that encode for nobody -- the loop it replaces
    did not run when there were no sources.
    """
    target_sources = list(handler.sources.values())
    if not target_sources:
        return
    message = json.dumps(msg, cls=NanSafeEncoder)
    for source in target_sources:
        source.write_message(message)


def load_env(state, eid, socket, store, undo_count=None, warmed=False):
    """load an environment to a client by socket

    A caller that already warmed the env off the loop passes its ``undo_count``
    in rather than have the undo stack read here, where the read would land on
    the loop, and says so with ``warmed``: the env is either in ``state`` by
    now or has nothing on disk to read, so the fallback below would only repeat
    that read on the loop -- and would file the result away past the guard that
    keeps an env being deleted from coming back.
    """
    env = {}
    if eid in state:
        env = state.get(eid)
    elif not warmed:
        loaded = store.load_env(eid)
        if loaded:
            env = loaded
            state[eid] = env

    # ``{}`` is an env with nothing to load, not a malformed one.
    if not env_is_valid(env) and env != {}:
        raise ValueError("environment {!r} is not a valid environment".format(eid))

    if "reload" in env:
        socket.write_message(
            json.dumps({"command": "reload", "data": env["reload"]}, cls=NanSafeEncoder)
        )

    jsons = list(env.get("jsons", {}).values())
    windows = sorted(jsons, key=lambda k: ("i" not in k, k.get("i", None)))
    for v in windows:
        msg = dict(v)
        msg["eid"] = eid
        socket.write_message(json.dumps(msg, cls=NanSafeEncoder))

    socket.write_message(json.dumps({"command": "layout"}, cls=NanSafeEncoder))
    socket.write_message(
        json.dumps(
            {
                "command": "undo_state",
                "eid": eid,
                "count": (
                    count_deleted(store, eid) if undo_count is None else undo_count
                ),
            },
            cls=NanSafeEncoder,
        )
    )
    socket.eid = eid


def broadcast(self, msg, eid):
    # A polling socket can close and unregister itself inside write_message.
    # Snapshot recipients before the first write, as broadcast_envs does.
    sent = 0
    for sub in list(self.subs.values()):
        if isinstance(sub.eid, (list, dict, set)):
            if eid not in sub.eid:
                continue
        elif sub.eid != eid:
            continue
        sub.write_message(msg)
        sent += 1
    if sent:
        record_workspace_broadcast(self, sent, msg)


def _sent_size(msg):
    if isinstance(msg, bytes):
        return len(msg)
    if isinstance(msg, dict):
        msg = tornado.escape.json_encode(msg)
    if isinstance(msg, str):
        return len(msg.encode("utf-8"))
    return 0


def record_workspace_broadcast(handler, sent, msg):
    """Attribute a push to the workspace whose state the handler is bound to.

    Guarded rather than assumed: this is called from the broadcast path, which
    also runs for a plain single-tenant server and under test doubles that carry
    no state at all. Counting is not worth failing a broadcast over, so anything
    unexpected here is simply not counted.
    """
    record = getattr(getattr(handler, "server_state", None), "record_broadcast", None)
    if record is None:
        return
    try:
        size = _sent_size(msg)
        record(sent, size * sent)
    except Exception:
        pass


def push_deleted(store, eid, win_id, p_data):
    """Append a closed pane to the environment's undo stack (LIFO), keeping at
    most DEFAULT_MAX_UNDO_HISTORY entries. Persistence is delegated to ``store``
    (a DataStore), which no-ops when running without an env_path.

    Returns the depth the stack was left at, so a caller that has to announce
    it does not pay for a second read of the file just written.
    """
    stack = store.load_undo(eid)
    stack.append([win_id, p_data])
    if len(stack) > DEFAULT_MAX_UNDO_HISTORY:
        stack = stack[-DEFAULT_MAX_UNDO_HISTORY:]
    store.save_undo(eid, stack)
    return len(stack)


def push_deleted_many(store, eid, panes):
    """Append several closed panes to the env's undo stack in one write.

    ``/close`` with no ``win`` closes every pane an environment has. Pushing
    them one at a time costs a read and a write of the stack per pane, and once
    the push is off the loop, a round trip to the storage worker per pane with
    the loop free to change the env in between. They travel together instead:
    the stack is read once and extended in the order the panes were closed, so
    what lands is the stack that pushing them in turn would have left --
    including the trim, which keeps the last ``DEFAULT_MAX_UNDO_HISTORY``
    either way.

    Returns the depth the stack was left at, as ``push_deleted`` does.
    """
    stack = store.load_undo(eid)
    stack.extend([win_id, p_data] for win_id, p_data in panes)
    if len(stack) > DEFAULT_MAX_UNDO_HISTORY:
        stack = stack[-DEFAULT_MAX_UNDO_HISTORY:]
    store.save_undo(eid, stack)
    return len(stack)


def _newest_undo_entry(stack, win_id, p_data):
    """Where ``stack`` holds the entry a close left for ``win_id``, or ``None``.

    Searched from the newest end, by value first: an id can appear more than
    once, and the entry wanted here is the one carrying the pane that was
    closed. The newest entry under the id answers when nothing matches by
    value, because the stack has been through JSON by then -- a NaN comes back
    as ``None`` and a tuple comes back as a list -- and the id still names the
    pane the close took.
    """
    by_id = None
    for index in range(len(stack) - 1, -1, -1):
        entry = stack[index]
        if not entry or entry[0] != win_id:
            continue
        if list(entry) == [win_id, p_data]:
            return index
        if by_id is None:
            by_id = index
    return by_id


def drop_deleted_many(store, eid, panes):
    """Remove the undo entries a rolled-back close pushed, keeping the rest.

    A close that puts its panes back has to take its undo entries back with
    them, or the panes end up in memory and recorded as closed both: an undo
    would then restore what was never gone, over whatever is in its place.

    One entry per pane, and only if it is there: the write the close awaited
    may never have landed, the trim may have dropped the entry, or a delete of
    the env may have taken the whole stack. Entries this close did not push --
    an older close's, or one from a close that landed behind it -- are left
    where they are, so what is on the stack afterwards is what the closes that
    still stand put there.

    Returns the depth the stack was left at, as ``push_deleted_many`` does.
    """
    stack = store.load_undo(eid)
    removed = 0
    for win_id, p_data in reversed(panes):
        index = _newest_undo_entry(stack, win_id, p_data)
        if index is not None:
            del stack[index]
            removed += 1
    if removed:
        if stack:
            store.save_undo(eid, stack)
        else:
            # Writing an empty stack back would leave an undo file saying the
            # env has nothing to undo, which is what having no file says.
            store.clear_undo(eid)
    return len(stack)


def pop_deleted_with_depth(store, eid):
    """Pop the newest closed pane and report what is left behind it.

    Returns ``(popped, depth)`` where ``popped`` is ``(win_id, p_data)`` or
    ``None``. Undoing is always followed by telling subscribers how many panes
    remain, and both numbers come off the one stack this already read.
    """
    stack = store.load_undo(eid)
    if not stack:
        return None, 0
    win_id, p_data = stack.pop()
    if stack:
        store.save_undo(eid, stack)
    else:
        store.clear_undo(eid)
    return (win_id, p_data), len(stack)


def pop_deleted(store, eid):
    """Pop and return the most recently closed pane as (win_id, p_data),
    or None if the environment has no undo history."""
    popped, _depth = pop_deleted_with_depth(store, eid)
    return popped


def clear_deleted(store, eid):
    """Remove an environment's undo history via the ``store`` backend."""
    store.clear_undo(eid)


def count_deleted(store, eid):
    """Return the number of closed panes available to undo for an env."""
    return len(store.load_undo(eid))


def broadcast_undo_state(handler, eid, store, count=None):
    """Tell subscribers of an env how many closed panes remain to undo.

    A caller that already knows the depth -- because the push or pop it just
    made off the loop reported it -- passes ``count`` in rather than have the
    stack read here, where the read would land on the loop.
    """
    msg = json.dumps(
        {
            "command": "undo_state",
            "eid": eid,
            "count": count_deleted(store, eid) if count is None else count,
        },
        cls=NanSafeEncoder,
    )
    broadcast(handler, msg, eid)


def notify(handler, message, type="info", duration=None, eid=None, target_subs=None):
    payload = {"message": message, "type": type}
    if duration is not None:
        payload["duration"] = duration

    msg = json.dumps({"command": "notification", "data": payload}, cls=NanSafeEncoder)

    if target_subs is None:
        if eid is not None:
            broadcast(handler, msg, eid)
            return
        target_subs = handler.subs.values()
    for sub in list(target_subs):
        sub.write_message(msg)


def register_window(self, p, eid):
    # in case env doesn't exist
    is_new_env = False
    if eid not in self.state:
        is_new_env = True
        self.state[eid] = {"jsons": {}, "reload": {}}

    env = self.state[eid]["jsons"]

    if p["id"] in env:
        p["i"] = env[p["id"]]["i"]
        p["comment"] = env[p["id"]].get("comment", p.get("comment", ""))
    else:
        # not len(env): closing any window but the last would hand the next
        # one an index that is still in use. Same rule as the undo path.
        p["i"] = max((w.get("i", -1) for w in env.values()), default=-1) + 1

    env[p["id"]] = p
    self.mark_dirty(eid)

    broadcast_msg = dict(p)
    broadcast_msg["eid"] = eid
    broadcast(self, json.dumps(broadcast_msg, cls=NanSafeEncoder), eid)
    if is_new_env:
        broadcast_envs(self)
    self.write(p["id"])


# ----- Json patch helpers ---------- #


def order_by_key(kv):
    key, val = kv
    return key


# Based on json-stable-stringify-python from @haochi with some usecase modifications
def recursive_order(node):
    if isinstance(node, Mapping):
        ordered_mapping = OrderedDict(sorted(node.items(), key=order_by_key))
        for key, value in ordered_mapping.items():
            ordered_mapping[key] = recursive_order(value)
        return ordered_mapping
    elif isinstance(node, Sequence):
        if isinstance(node, (bytes,)):
            return node
        elif isinstance(node, (str,)):
            return node
        else:
            return [recursive_order(item) for item in node]
    if isinstance(node, float) and node.is_integer():
        return int(node)
    return node


def stringify(node):
    return json.dumps(recursive_order(node), separators=(",", ":"))
