#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import json

from abc import ABC, abstractmethod

#: Returned by :func:`read_json_file` when a file cannot be read or parsed, so
#: that a document which legitimately parses to ``None`` is not mistaken for a
#: failure. Compared by identity, never by equality.
UNREADABLE_JSON = object()

#: Returned by :func:`read_json_file`, when asked for, if a file opened but did
#: not parse.
CORRUPT_JSON = object()


def read_json_file(path, default=UNREADABLE_JSON, corrupt=None):
    """Parse the JSON document at ``path``, or return ``default``.

    The single read point for a file-backed :class:`DataStore`: the encoding
    and the set of tolerated failures are decided here once instead of at
    every call site, so a store never opens a file itself. A missing,
    unopenable or unparseable file yields ``default`` -- which is
    :data:`UNREADABLE_JSON` unless the caller has a value of its own that
    cannot be confused with a successful parse. ``UnicodeDecodeError`` needs
    no separate clause; it is a :class:`ValueError`.

    ``corrupt``, if given, is returned instead when the file opened but did
    not parse.
    """
    try:
        with open(path, "r", encoding="utf-8") as fn:
            return json.load(fn)
    except (ValueError, RecursionError):
        return default if corrupt is None else corrupt
    except OSError:
        return default


class EnvSaveError(OSError):
    def __init__(self, written, failed):
        self.written = list(written)
        self.failed = dict(failed)
        super().__init__(
            "Could not save environments: %s"
            % "; ".join(
                "%r (%s: %s)" % (eid, type(error).__name__, error)
                for eid, error in self.failed.items()
            )
        )


class DataStore(ABC):
    """Interface for persisting Visdom environments.

    Defines what Visdom needs from storage without fixing how it is stored, so
    that a concrete backend (JSON files today, a database later) can be swapped
    in without changing any caller. An environment is the dict the server holds
    in memory, of the form ``{"jsons": {...}, "reload": {...}}``, keyed by its
    id (``eid``).
    """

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
