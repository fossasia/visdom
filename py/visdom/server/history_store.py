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
import json
import math
import os
import shutil
import threading


def _to_scalar(value):
    """Convert numeric (including NumPy) scalar *value* to finite int/float.

    Raises ``ValueError`` for booleans, non-numeric values, or NaN/Infinity so
    written JSONL records remain strictly RFC 8259 compliant.
    """
    if hasattr(value, "item") and not isinstance(value, (bytes, str)):
        value = value.item()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Scalar history only accepts numeric x and y values")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Scalar history only accepts finite numeric x and y values")
    return value


def _hash_key(value):
    """Return a bounded, collision-resistant, drive-independent hex key."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def _check_not_symlink(path, label):
    if os.path.islink(path):
        raise ValueError(f"Refusing to follow symlink for {label}")


class ScalarHistoryStore:
    """Append-only JSONL archive for scalar plot points.

    The lock protects only this instance. Share one instance per root across
    threads, or serialize access externally across instances and processes.
    """

    def __init__(self, root_dir):
        self.root_dir = os.path.realpath(os.path.join(os.fspath(root_dir), "history"))
        self._lock = threading.RLock()

    def _env_dir(self, eid):
        if not isinstance(eid, str) or not eid:
            raise ValueError("eid must be a non-empty string")
        env_dir = os.path.join(self.root_dir, _hash_key(eid))
        _check_not_symlink(env_dir, f"environment {eid!r}")
        norm_dir = os.path.normpath(env_dir)
        if os.path.commonpath([self.root_dir, norm_dir]) != self.root_dir:
            raise ValueError(f"Invalid environment id: {eid!r}")
        if norm_dir == self.root_dir:
            raise ValueError(f"Invalid environment id: {eid!r}")
        return norm_dir

    def _window_path(self, eid, win_id):
        if not isinstance(win_id, str) or not win_id:
            raise ValueError("win_id must be a non-empty string")
        env_dir = self._env_dir(eid)
        path = os.path.join(env_dir, f"{_hash_key(win_id)}.jsonl")
        _check_not_symlink(path, f"window {win_id!r}")
        norm_path = os.path.normpath(path)
        if os.path.commonpath([env_dir, norm_path]) != env_dir:
            raise ValueError(f"Invalid window id: {win_id!r}")
        return norm_path

    @staticmethod
    def _is_valid_record(record):
        """Return True when *record* is a dict with finite numeric x and y."""
        if not isinstance(record, dict):
            return False
        for key in ("x", "y"):
            value = record.get(key)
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

    @staticmethod
    def _truncate_incomplete_tail(path, chunk_size=65536):
        """Repair a partial write or reject a malformed newline-terminated tail."""
        if not os.path.exists(path):
            return
        with open(path, "r+b") as handle:
            handle.seek(0, os.SEEK_END)
            end = handle.tell()
            if end == 0:
                return

            handle.seek(end - 1)
            ends_with_newline = handle.read(1) == b"\n"

            def find_prev_newline(before_pos):
                """Return index of last b'\\n' in [0, before_pos), or -1."""
                pos = before_pos
                while pos > 0:
                    read_start = max(0, pos - chunk_size)
                    handle.seek(read_start)
                    chunk = handle.read(pos - read_start)
                    idx = chunk.rfind(b"\n")
                    if idx != -1:
                        return read_start + idx
                    pos = read_start
                return -1

            if not ends_with_newline:
                # Preserve a valid final point even if its newline was lost.
                line_start = find_prev_newline(end) + 1
                handle.seek(line_start)
                stripped = handle.read(end - line_start).strip()
                if stripped:
                    try:
                        ScalarHistoryStore._decode_record(stripped)
                    except ValueError:
                        pass
                    else:
                        handle.seek(0, os.SEEK_END)
                        handle.write(b"\n")
                        return
                # Validate the preceding record before removing a partial
                # write or whitespace. A rejected append must change no bytes.
                end = line_start

            # Walk backward past blanks to the last newline-terminated point.
            line_end = end - 1
            while line_end >= 0:
                prev_nl = find_prev_newline(line_end)
                line_start = prev_nl + 1
                handle.seek(line_start)
                stripped = handle.read(line_end - line_start).strip()
                if stripped:
                    ScalarHistoryStore._decode_record(stripped)
                    break
                line_end = prev_nl
            if not ends_with_newline:
                handle.truncate(end)

    @staticmethod
    def _iter_records(path):
        """Yield valid points in file order, skipping malformed records."""
        with open(path, "rb") as handle:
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
                yield record

    def append(self, eid, win_id, trace_name, xs, ys):
        """Append scalar ``(x, y)`` pairs for *trace_name* and return count written."""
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
            self._truncate_incomplete_tail(path)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
                handle.flush()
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
            for record in self._iter_records(path):
                if target_trace is not None and record.get("t") != target_trace:
                    continue
                if matched < offset:
                    matched += 1
                    continue
                results.append(
                    {
                        "trace": record.get("t", ""),
                        "x": record["x"],
                        "y": record["y"],
                    }
                )
                matched += 1
                if limit is not None and len(results) >= limit:
                    break
        return results

    def count(self, eid, win_id, trace_name=None):
        """Return the number of archived points matching ``(eid, win_id, trace_name)``."""
        target_trace = None if trace_name is None else str(trace_name)
        total = 0
        with self._lock:
            path = self._window_path(eid, win_id)
            if not os.path.exists(path):
                return 0
            for record in self._iter_records(path):
                if target_trace is None or record.get("t") == target_trace:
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
