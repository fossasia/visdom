#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Append-only disk-backed history store for scalar plot metrics (issue #2177).

Provides the storage layer for keeping older scalar points on disk while live
plots retain only a bounded in-memory window (see ``max_points`` from #2171).
Each ``(eid, win_id)`` pair maps to a single JSONL file inside
``<root_dir>/history/<safe_eid>/<safe_win_hash>.jsonl``.
"""

import hashlib
import json
import os
import shutil

from visdom.utils.server_utils import escape_eid


def _is_scalar(value):
    """Return True if *value* is a JSON-serializable scalar coordinate."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class ScalarHistoryStore:
    """Append-only JSONL archive for evicted scalar ``(x, y)`` plot points."""

    def __init__(self, root_dir):
        self.root_dir = os.path.realpath(os.path.join(os.fspath(root_dir), "history"))

    def _env_dir(self, eid):
        safe_eid = escape_eid(eid)
        env_dir = os.path.realpath(os.path.join(self.root_dir, safe_eid))
        if os.path.commonpath([self.root_dir, env_dir]) != self.root_dir:
            raise ValueError(f"Invalid environment id: {eid!r}")
        if env_dir == self.root_dir:
            raise ValueError(f"Invalid environment id: {eid!r}")
        return env_dir

    def _window_path(self, eid, win_id):
        if not isinstance(win_id, str) or not win_id:
            raise ValueError("win_id must be a non-empty string")
        env_dir = self._env_dir(eid)
        win_hash = hashlib.sha256(win_id.encode("utf-8")).hexdigest()[:24]
        path = os.path.realpath(os.path.join(env_dir, f"{win_hash}.jsonl"))
        if os.path.commonpath([env_dir, path]) != env_dir:
            raise ValueError(f"Invalid window id: {win_id!r}")
        return path

    def append(self, eid, win_id, trace_name, xs, ys):
        """Append scalar ``(x, y)`` pairs for *trace_name* and return count written."""
        if len(xs) != len(ys):
            raise ValueError("xs and ys must have the same length")
        if not xs:
            return 0
        lines = []
        trace = "" if trace_name is None else str(trace_name)
        for x, y in zip(xs, ys):
            if not (_is_scalar(x) and _is_scalar(y)):
                raise ValueError("Scalar history only accepts numeric x and y values")
            lines.append(
                json.dumps(
                    {"t": trace, "x": x, "y": y},
                    separators=(",", ":"),
                    allow_nan=True,
                )
            )
        path = self._window_path(eid, win_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
        return len(lines)

    def read(self, eid, win_id, trace_name=None, offset=0, limit=None):
        """Read archived points for ``(eid, win_id)``, optionally filtered and paged."""
        if offset < 0:
            raise ValueError("offset must be non-negative")
        if limit is not None and limit < 0:
            raise ValueError("limit must be non-negative")
        if limit == 0:
            return []
        path = self._window_path(eid, win_id)
        if not os.path.exists(path):
            return []
        target_trace = None if trace_name is None else str(trace_name)
        results = []
        matched = 0
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                record = json.loads(line)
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
        path = self._window_path(eid, win_id)
        if not os.path.exists(path):
            return 0
        target_trace = None if trace_name is None else str(trace_name)
        total = 0
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                if target_trace is None:
                    total += 1
                else:
                    record = json.loads(line)
                    if record.get("t") == target_trace:
                        total += 1
        return total

    def delete_window(self, eid, win_id):
        """Delete the archived history file for ``(eid, win_id)`` if present."""
        path = self._window_path(eid, win_id)
        if os.path.exists(path):
            os.remove(path)
            return True
        return False

    def delete_env(self, eid):
        """Delete all archived history files for *eid* if present."""
        env_dir = self._env_dir(eid)
        if os.path.exists(env_dir):
            shutil.rmtree(env_dir)
            return True
        return False
