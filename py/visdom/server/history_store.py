#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Append-only disk-backed history store for scalar plot metrics (issue #2177).

Provides the storage layer for keeping older scalar points on disk while live
plots retain only a bounded in-memory window (see ``max_points`` from #2171).
Each ``(eid, win_id)`` pair maps to a single JSONL file inside
``<root_dir>/history/<env_hash>/<win_hash>.jsonl``.
"""

import hashlib
import io
import json
import math
import os
import shutil
import threading
from collections import deque
from contextlib import contextmanager
from functools import lru_cache


def _to_scalar(value):
    """Preserve numeric coordinates and encode plot gaps as JSON null."""
    if value is None:
        return None
    if hasattr(value, "item") and not isinstance(value, (bytes, str)):
        value = value.item()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Scalar history only accepts numeric x and y values")
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _hash_key(value):
    """Return a bounded, collision-resistant, drive-independent hex key."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def _check_not_symlink(path, label):
    if os.path.islink(path):
        raise ValueError(f"Refusing to follow symlink for {label}")


@contextmanager
def _locked_archive(path):
    """Keep the writer lock through close and any rollback on the same inode."""
    with io.FileIO(path, "a+") as guard:
        if os.name == "nt":
            import msvcrt

            # Lock one byte beyond the data, leaving normal reads unaffected.
            guard.seek(1 << 40)
            msvcrt.locking(guard.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(guard, fcntl.LOCK_EX)
        # Closing the guard releases the lock, including on an exception.
        yield guard


def _stamp(handle):
    info = os.fstat(handle.fileno())
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class _PageIndex:
    """Sparse seek hints for one file. Offsets count valid, unfiltered records."""

    stride = 4096

    def __init__(self):
        self.stamp = None
        self.positions = deque(maxlen=1024)
        self.count = None

    def check(self, handle):
        stamp = _stamp(handle)
        if stamp != self.stamp:
            # A replacement, external edit or interrupted append invalidates
            # both the byte offsets and the number of valid records.
            self.positions.clear()
            self.count = 0 if stamp[2] == 0 else None
            self.stamp = stamp

    def start(self, offset):
        for point, position in reversed(self.positions):
            if point <= offset:
                return point, position
        return 0, 0

    def appended(self, handle, start, lines):
        handle.flush()
        self.stamp = _stamp(handle)
        if self.count is None:
            return  # An existing file is indexed as it is read.
        # json.dumps uses ASCII escapes, so each character takes one byte.
        for line in lines:
            if self.count % self.stride == 0:
                self.positions.append((self.count, start))
            self.count += 1
            start += len(line) + len(os.linesep)


class ScalarHistoryStore:
    """Append-only JSONL archive for scalar plot points.

    Appends lock the archive across writers. Share one instance per root for
    reads and deletes, or coordinate those operations externally.
    """

    def __init__(self, root_dir):
        self.root_dir = os.path.realpath(os.path.join(os.fspath(root_dir), "history"))
        self._lock = threading.RLock()
        self._index = lru_cache(maxsize=32)(lambda path: _PageIndex())

    def _env_dir(self, eid):
        if not isinstance(eid, str) or not eid:
            raise ValueError("eid must be a non-empty string")
        env_dir = os.path.join(self.root_dir, _hash_key(eid))
        _check_not_symlink(env_dir, f"environment {eid!r}")
        return env_dir

    def _window_path(self, eid, win_id):
        if not isinstance(win_id, str) or not win_id:
            raise ValueError("win_id must be a non-empty string")
        env_dir = self._env_dir(eid)
        path = os.path.join(env_dir, f"{_hash_key(win_id)}.jsonl")
        _check_not_symlink(path, f"window {win_id!r}")
        return path

    @staticmethod
    def _is_valid_record(record):
        """Require a string trace name and two coordinates, including explicit gaps."""
        if not isinstance(record, dict) or not isinstance(record.get("t"), str):
            return False
        for key in ("x", "y"):
            if key not in record:
                return False
            value = record[key]
            if value is None:
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or (isinstance(value, float) and not math.isfinite(value))
            ):
                return False
        return True

    @staticmethod
    def _decode_record(line):
        """Decode one UTF-8 line without replacing damaged trace names."""
        try:
            record = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            # ValueError covers invalid UTF-8, JSON syntax and integer digit
            # limits. Deeply nested input can also exceed the decoder stack.
            raise ValueError("Malformed record in history file") from exc
        if not ScalarHistoryStore._is_valid_record(record):
            raise ValueError("Invalid record in history file")
        return record

    def _iter_records(self, path, offset=0):
        """Seek near an unfiltered offset, counting only valid records."""
        with open(path, "rb") as handle:
            index = self._index(path)
            index.check(handle)
            point, position = index.start(offset)
            handle.seek(position)
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = ScalarHistoryStore._decode_record(stripped)
                except ValueError:
                    # A partial tail ends the iteration naturally. A damaged
                    # line in the middle must not hide later valid appends.
                    continue
                if point % index.stride == 0 and (
                    not index.positions or point > index.positions[-1][0]
                ):
                    index.positions.append((point, handle.tell() - len(line)))
                point += 1
                if point > offset:
                    yield record
            index.count = point

    def append(self, eid, win_id, trace_name, xs, ys):
        """Append scalar ``(x, y)`` pairs for *trace_name* and return the count written.

        Roll back a failed write before releasing the lock so a retry does
        not repeat the prefix of a batch. This does not cover process crashes.
        """
        if len(xs) != len(ys):
            raise ValueError("xs and ys must have the same length")
        if len(xs) == 0:
            return 0
        lines = []
        trace = "" if trace_name is None else str(trace_name)
        for x, y in zip(xs, ys):
            x_val = _to_scalar(x)
            y_val = _to_scalar(y)
            lines.append(
                json.dumps(
                    {"t": trace, "x": x_val, "y": y_val},
                    separators=(",", ":"),
                    allow_nan=False,
                )
            )
        with self._lock:
            path = self._window_path(eid, win_id)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with _locked_archive(path) as guard:
                original_size = None
                try:
                    with open(path, "a+b", buffering=0) as handle:
                        index = self._index(path)
                        index.check(handle)
                        if _stamp(guard)[:2] != index.stamp[:2]:
                            raise OSError(
                                "Archive replaced while acquiring writer lock"
                            )
                        # Don't join the next batch to a torn or unterminated line.
                        original_size = handle.seek(0, os.SEEK_END)
                        separator = b""
                        if original_size:
                            handle.seek(-1, os.SEEK_END)
                            if handle.read(1) != b"\n":
                                separator = b"\n"
                        batch = separator + (
                            os.linesep.join(lines) + os.linesep
                        ).encode("utf-8")
                        if handle.write(batch) != len(batch):
                            raise OSError("Incomplete scalar history write")
                        index.appended(handle, original_size + len(separator), lines)
                except OSError:
                    # The guard still owns the original file even if the
                    # path was replaced or closing the writer failed.
                    if original_size is not None:
                        guard.truncate(original_size)
                    raise
        return len(lines)

    def read(self, eid, win_id, trace_name=None, offset=0, limit=None):
        """Read archived points for ``(eid, win_id)``, optionally filtered and paged."""
        if offset < 0:
            raise ValueError("offset must be non-negative")
        if limit is not None and limit < 0:
            raise ValueError("limit must be non-negative")
        if limit == 0:
            return []
        target_trace = None if trace_name is None else str(trace_name)
        results = []
        matched = 0
        with self._lock:
            path = self._window_path(eid, win_id)
            if not os.path.exists(path):
                return []
            # A trace filter changes what the offset counts.
            start = offset if target_trace is None else 0
            for record in self._iter_records(path, start):
                if target_trace is not None:
                    if record["t"] != target_trace:
                        continue
                    if matched < offset:
                        matched += 1
                        continue
                results.append(
                    {
                        "trace": record["t"],
                        "x": record["x"],
                        "y": record["y"],
                    }
                )
                if limit is not None and len(results) >= limit:
                    break
        return results

    def read_page_step(self, eid, win_id, offset, limit, *, step=0):
        """Read one page, or return None after advancing a cold index.

        Resubmit between steps so a deep first read after a restart does
        not monopolize the storage worker. No file or lock stays open.
        """
        with self._lock:
            path = self._window_path(eid, win_id)
            if not os.path.exists(path):
                return []
            index = self._index(path)
            with open(path, "rb") as handle:
                index.check(handle)
            start, _ = index.start(offset)
            # If competing readers evicted the hints between steps, finish
            # in one pass instead of retrying the same prefix forever.
            if offset - start <= index.stride or start < step * index.stride:
                return self.read(eid, win_id, offset=offset, limit=limit)
            # Read through the next checkpoint. A very old page may have
            # fallen out of the bounded index. Rebuild from the beginning.
            if index.positions and offset < index.positions[0][0]:
                index.positions.clear()
            if next(self._iter_records(path, start + index.stride), None) is None:
                return []
            return None

    def count(self, eid, win_id, trace_name=None):
        """Return the number of archived points matching ``(eid, win_id, trace_name)``."""
        target_trace = None if trace_name is None else str(trace_name)
        total = 0
        with self._lock:
            path = self._window_path(eid, win_id)
            if not os.path.exists(path):
                return 0
            for record in self._iter_records(path):
                if target_trace is None or record["t"] == target_trace:
                    total += 1
        return total

    def delete_window(self, eid, win_id):
        """Delete the archived history file for ``(eid, win_id)`` if present."""
        with self._lock:
            path = self._window_path(eid, win_id)
            if os.path.exists(path):
                os.remove(path)
                return True
            return False

    def delete_env(self, eid):
        """Delete all archived history files for *eid* if present."""
        with self._lock:
            env_dir = self._env_dir(eid)
            if os.path.exists(env_dir):
                shutil.rmtree(env_dir)
                return True
            return False
