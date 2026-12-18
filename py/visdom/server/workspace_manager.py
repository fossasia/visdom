#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""
Resolves a caller plus workspace slug to a workspace id and the caller's role by
calling the visdom-cloud gateway, with a short-lived in-process cache so repeated
requests from the same caller do not hit the gateway each time. Two callers: the
write path (programmatic API key) and the browser read path (session token).

The gateway call itself is synchronous. Handlers answer a cache hit on the event
loop and send a miss through ``resolve_off_loop``, which runs the call on a small
thread pool, so a slow or unreachable gateway delays only the requests waiting on
it. Failures are cached so an unreachable gateway is asked once per
error_cache_ttl rather than on every request.
"""

import asyncio
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from visdom.server.workspace_env_manager import canonical_id


class WorkspaceAuthError(Exception):
    """Raised when the gateway declines or cannot service a resolve request."""

    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


MAX_ERROR_ENTRIES = 1024
MAX_CACHE_ENTRIES = 4096
RESOLVE_THREADS = 4
UNAVAILABLE = "Workspace sign-in is unavailable right now. Try again shortly."

_KINDS = {"resolve": "key", "resolve_session": "session"}


class WorkspaceManager:
    def __init__(
        self, gateway_url=None, cache_ttl=45.0, timeout=1.0, error_cache_ttl=5.0
    ):
        self.gateway_url = (
            gateway_url or os.environ.get("VISDOM_GATEWAY_URL", "http://localhost:8085")
        ).rstrip("/")
        self.cache_ttl = cache_ttl
        self.timeout = timeout
        self.error_cache_ttl = error_cache_ttl
        self._cache = {}
        self._errors = {}
        self._full = {}
        self._full_seq = {}
        self._full_floor = 0
        self._slug_workspaces = {}
        self._pruned_workspaces = {}
        self._pruned_workspaces_overflow = False
        self._slug_forgotten = {}
        self._workspace_forgotten = {}
        self._seq = 0
        self._forget_floor = 0
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(
            max_workers=RESOLVE_THREADS, thread_name_prefix="workspace-resolve"
        )

    def resolve(self, api_key, workspace_slug):
        """Write path: resolve an API key + slug to (workspace_id, role)."""
        return self._resolve_cached(
            ("key", api_key, workspace_slug),
            "resolve",
            {"X-API-KEY": api_key},
            workspace_slug,
        )

    def resolve_session(self, session_token, workspace_slug):
        """Browser read path: resolve a session token + slug to (workspace_id, role)."""
        return self._resolve_cached(
            ("session", session_token, workspace_slug),
            "resolve-session",
            {"Authorization": f"Bearer {session_token}"},
            workspace_slug,
        )

    def forget(self, workspace_slug):
        with self._lock:
            self._seq += 1
            seq = self._seq
            self._record_forget(self._slug_forgotten, workspace_slug, seq)
            removed_ids = set()
            kept = {}
            for key, value in self._cache.items():
                if key[2] == workspace_slug:
                    removed_ids.add(canonical_id(value[0]))
                else:
                    kept[key] = value
            self._cache = kept
            known_id = self._slug_workspaces.pop(workspace_slug, None)
            if known_id is not None:
                removed_ids.add(known_id)
            self._errors = {
                key: value
                for key, value in self._errors.items()
                if key[2] != workspace_slug
            }
            still_cached = {canonical_id(value[0]) for value in self._cache.values()}
            for workspace_id in removed_ids - still_cached:
                self._full.pop(workspace_id, None)
                self._record_full_seq(workspace_id, seq)

    def forget_workspace(self, workspace_id):
        target = canonical_id(workspace_id)
        with self._lock:
            self._seq += 1
            seq = self._seq
            self._record_forget(self._workspace_forgotten, target, seq)
            removed_slugs = set()
            kept = {}
            for key, value in self._cache.items():
                if canonical_id(value[0]) == target:
                    removed_slugs.add(key[2])
                else:
                    kept[key] = value
            self._cache = kept
            for slug in [
                slug for slug, wid in self._slug_workspaces.items() if wid == target
            ]:
                removed_slugs.add(slug)
                self._slug_workspaces.pop(slug, None)
            still_cached_slugs = {key[2] for key in self._cache}
            evicted_slugs = removed_slugs - still_cached_slugs
            for slug in evicted_slugs:
                self._record_forget(self._slug_forgotten, slug, seq)
            pruned = bool(self._pruned_workspaces.pop(target, False))
            clear_unmapped = pruned or self._pruned_workspaces_overflow
            if evicted_slugs or clear_unmapped:
                self._errors = {
                    key: value
                    for key, value in self._errors.items()
                    if key[2] not in evicted_slugs
                    and not (clear_unmapped and key[2] not in self._slug_workspaces)
                }
            self._full.pop(target, None)
            self._record_full_seq(target, seq)

    async def resolve_off_loop(self, method, credential, workspace_slug):
        """Resolve as ``method`` would, without blocking the loop on a cache miss."""
        found = self._cached((_KINDS[method], credential, workspace_slug), time.time())
        if found is not None:
            return found
        return await asyncio.get_running_loop().run_in_executor(
            self._pool, getattr(self, method), credential, workspace_slug
        )

    def _cached(self, cache_key, now):
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None and cached[2] > now:
                return cached[0], cached[1]
            failure = self._errors.get(cache_key)
            if failure is not None and failure[2] > now:
                raise WorkspaceAuthError(failure[0], failure[1])
        return None

    def _resolve_cached(self, cache_key, endpoint, headers, workspace_slug):
        for attempt in range(2):
            now = time.time()
            found = self._cached(cache_key, now)
            if found is not None:
                return found

            with self._lock:
                self._seq += 1
                started = self._seq

            try:
                workspace_id, role, storage_full = self._fetch(
                    endpoint, headers, workspace_slug
                )
            except WorkspaceAuthError as exc:
                self._remember_failure(cache_key, workspace_slug, exc, now, started)
                raise

            canonical = canonical_id(workspace_id)
            with self._lock:
                if self._was_invalidated(
                    workspace_slug, canonical, started
                ) or not self._commit_storage(canonical, storage_full, started):
                    if attempt == 0:
                        continue
                    return workspace_id, role
                self._errors.pop(cache_key, None)
                self._cache = _make_room(self._cache, MAX_CACHE_ENTRIES, now)
                self._cache[cache_key] = (workspace_id, role, now + self.cache_ttl)
                self._slug_workspaces.pop(workspace_slug, None)
                self._slug_workspaces[workspace_slug] = canonical
                self._prune_slug_workspaces()
                return workspace_id, role

    def _remember_failure(self, cache_key, workspace_slug, exc, now, started):
        with self._lock:
            if self._was_invalidated(workspace_slug, None, started):
                return
            self._errors = _make_room(self._errors, MAX_ERROR_ENTRIES, now)
            self._errors[cache_key] = (
                exc.status_code,
                exc.message,
                now + self.error_cache_ttl,
            )

    def _record_forget(self, mapping, key, seq):
        mapping.pop(key, None)
        if len(mapping) >= MAX_CACHE_ENTRIES:
            oldest_key, oldest_seq = next(iter(mapping.items()))
            mapping.pop(oldest_key)
            if oldest_seq > self._forget_floor:
                self._forget_floor = oldest_seq
        mapping[key] = seq

    def _was_invalidated(self, workspace_slug, workspace_id, started):
        if started <= self._forget_floor:
            return True
        if self._slug_forgotten.get(workspace_slug, 0) > started:
            return True
        if (
            workspace_id is not None
            and self._workspace_forgotten.get(workspace_id, 0) > started
        ):
            return True
        return False

    def _record_pruned_workspace(self, workspace_id):
        self._pruned_workspaces.pop(workspace_id, None)
        if len(self._pruned_workspaces) >= MAX_CACHE_ENTRIES:
            oldest = next(iter(self._pruned_workspaces))
            self._pruned_workspaces.pop(oldest)
            self._pruned_workspaces_overflow = True
        self._pruned_workspaces[workspace_id] = True

    def _prune_slug_workspaces(self):
        if len(self._slug_workspaces) <= MAX_CACHE_ENTRIES:
            return
        active_slugs = {key[2] for key in self._cache} | {
            key[2] for key in self._errors
        }
        for slug in list(self._slug_workspaces):
            if len(self._slug_workspaces) <= MAX_CACHE_ENTRIES:
                break
            wid = self._slug_workspaces[slug]
            if slug not in active_slugs and wid not in self._full:
                self._slug_workspaces.pop(slug)
                self._record_pruned_workspace(wid)

    def storage_refusal(self, workspace_id):
        key = canonical_id(workspace_id)
        with self._lock:
            return self._full.get(key)

    def _record_full_seq(self, key, seq):
        self._full_seq.pop(key, None)
        if len(self._full_seq) >= MAX_CACHE_ENTRIES:
            for stale_key in list(self._full_seq):
                if stale_key not in self._full:
                    evicted_seq = self._full_seq.pop(stale_key)
                    if evicted_seq > self._full_floor:
                        self._full_floor = evicted_seq
                    if len(self._full_seq) < MAX_CACHE_ENTRIES:
                        break
            while len(self._full_seq) >= MAX_CACHE_ENTRIES:
                evicted_key, evicted_seq = next(iter(self._full_seq.items()))
                self._full_seq.pop(evicted_key)
                if evicted_seq > self._full_floor:
                    self._full_floor = evicted_seq
        self._full_seq[key] = seq

    def _commit_storage(self, key, refusal, seq):
        key_seq = self._full_seq.get(key, 0)
        if seq < key_seq:
            return True
        if seq < self._full_floor:
            return False
        self._record_full_seq(key, seq)
        if _filled(refusal):
            self._full[key] = refusal
        else:
            self._full.pop(key, None)
        return True

    def _fetch(self, endpoint, headers, workspace_slug):
        url = f"{self.gateway_url}/api/v1/visdom/{endpoint}"
        try:
            resp = requests.post(
                url,
                headers=headers,
                json={"workspace_slug": workspace_slug},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            logging.warning("workspace resolve unavailable: %s", exc)
            raise WorkspaceAuthError(503, UNAVAILABLE)

        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError:
                data = None
            if (
                isinstance(data, dict)
                and _filled(data.get("workspace_id"))
                and _filled(data.get("role"))
            ):
                return data["workspace_id"], data["role"], data.get("storage_full")
            raise WorkspaceAuthError(502, "workspace resolve gave an unreadable answer")

        detail = "workspace resolution denied"
        try:
            data = resp.json()
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("detail"), str):
            detail = data["detail"]
        raise WorkspaceAuthError(resp.status_code, detail)


def _filled(value):
    return isinstance(value, str) and value != ""


def _make_room(entries, limit, now):
    if len(entries) < limit:
        return entries
    entries = {key: value for key, value in entries.items() if value[2] > now}
    while len(entries) >= limit:
        entries.pop(next(iter(entries)))
    return entries
