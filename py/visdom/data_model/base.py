#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import json

from abc import ABC, abstractmethod
from typing import NamedTuple

#: Returned by :func:`read_json_file` when a file cannot be read or parsed, so
#: that a document which legitimately parses to ``None`` is not mistaken for a
#: failure. Compared by identity, never by equality.
UNREADABLE_JSON = object()


class EnvReadResult(NamedTuple):
    """Result of a checked environment read.

    ``exists`` distinguishes an absent environment from one stored as an empty
    mapping; ``readable`` distinguishes a valid stored value from a failed or
    incomplete read.
    """

    env: object
    exists: bool
    readable: bool


def read_json_file(path, default=UNREADABLE_JSON):
    """Parse the JSON document at ``path``, or return ``default``.

    The single read point for a file-backed :class:`DataStore`: the encoding
    and the set of tolerated failures are decided here once instead of at
    every call site, so a store never opens a file itself. A missing,
    unopenable or unparseable file yields ``default`` -- which is
    :data:`UNREADABLE_JSON` unless the caller has a value of its own that
    cannot be confused with a successful parse. ``UnicodeDecodeError`` needs
    no separate clause; it is a :class:`ValueError`.
    """
    try:
        with open(path, "r", encoding="utf-8") as fn:
            return json.load(fn)
    except (OSError, ValueError):
        return default


class DataStore(ABC):
    """Interface for persisting Visdom environments.

    Defines what Visdom needs from storage without fixing how it is stored, so
    that a concrete backend (JSON files today, a database later) can be swapped
    in without changing any caller. An environment is the dict the server holds
    in memory, of the form ``{"jsons": {...}, "reload": {...}}``, keyed by its
    id (``eid``).
    """

    def load_env_checked(self, eid):
        """Return an :class:`EnvReadResult` for safe read-modify-write callers.

        This additive default preserves existing DataStore implementations,
        but it cannot guarantee corruption detection for every backend. The
        legacy ``load_env`` contract cannot distinguish a valid value from a
        fallback returned after a read failure. This default treats an
        existing value as readable when it is a dict with canonical ``jsons``
        and ``reload`` fields. In particular, it cannot detect a legacy
        backend that catches a read error and returns a canonical-shaped
        fallback such as ``{"jsons": {}, "reload": {}}``. Any backend that
        may return such a fallback MUST override this method and report read
        failures accurately. Backends that can distinguish a valid empty
        environment should also override it. Missing environments are
        readable absences.
        """
        env = self.load_env(eid)
        exists = self.env_exists(eid)
        readable = not exists or (
            isinstance(env, dict) and "jsons" in env and "reload" in env
        )
        return EnvReadResult(env, exists, readable)

    @abstractmethod
    def save_env(self, eid, env_data):
        """Persist a single environment identified by ``eid``."""
        raise NotImplementedError

    @abstractmethod
    def save_envs(self, state, eids):
        """Persist the named subset of environments from ``state``."""
        raise NotImplementedError

    @abstractmethod
    def save_all(self, state):
        """Persist every environment in ``state``."""
        raise NotImplementedError

    @abstractmethod
    def load_env(self, eid):
        """Read and return one environment's data by ``eid``."""
        raise NotImplementedError

    @abstractmethod
    def load_experiment(self, eid):
        """Read and return only ``eid``'s experiment metadata, without its env."""
        raise NotImplementedError

    @abstractmethod
    def list_envs(self):
        """Return the ids of all stored environments."""
        raise NotImplementedError

    @abstractmethod
    def delete_env(self, eid):
        """Remove one environment identified by ``eid``."""
        raise NotImplementedError

    @abstractmethod
    def env_exists(self, eid):
        """Return whether an environment with ``eid`` is stored."""
        raise NotImplementedError

    @abstractmethod
    def save_layouts(self, layouts):
        """Persist the saved-views layout blob (an opaque serialized string)."""
        raise NotImplementedError

    @abstractmethod
    def load_layouts(self):
        """Return the persisted saved-views layout string, or ``""`` if none."""
        raise NotImplementedError

    @abstractmethod
    def load_undo(self, eid):
        """Return ``eid``'s closed-pane undo stack (a list), or ``[]`` if none."""
        raise NotImplementedError

    @abstractmethod
    def save_undo(self, eid, stack):
        """Persist ``eid``'s closed-pane undo stack (a list)."""
        raise NotImplementedError

    @abstractmethod
    def clear_undo(self, eid):
        """Remove ``eid``'s persisted closed-pane undo history."""
        raise NotImplementedError
