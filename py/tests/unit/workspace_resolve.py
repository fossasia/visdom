#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import asyncio
import threading
import types
from unittest import mock

import pytest
import requests

from visdom.server.workspace_manager import WorkspaceAuthError, WorkspaceManager

pytestmark = pytest.mark.unit


def answer(status, body):
    return types.SimpleNamespace(status_code=status, json=lambda: body)


@pytest.fixture
def gateway():
    with mock.patch("visdom.server.workspace_manager.requests.post") as post:
        yield post


def test_a_key_resolves_to_the_workspace_and_role(gateway):
    gateway.return_value = answer(200, {"workspace_id": "ws-a", "role": "member"})
    manager = WorkspaceManager(gateway_url="http://gateway:8085/")

    assert manager.resolve("key-a", "alpha") == ("ws-a", "member")

    url = gateway.call_args.args[0]
    assert url == "http://gateway:8085/api/v1/visdom/resolve"
    assert gateway.call_args.kwargs["headers"] == {"X-API-KEY": "key-a"}
    assert gateway.call_args.kwargs["json"] == {"workspace_slug": "alpha"}


def test_a_browser_session_resolves_through_its_own_endpoint(gateway):
    gateway.return_value = answer(200, {"workspace_id": "ws-a", "role": "viewer"})
    manager = WorkspaceManager(gateway_url="http://gateway:8085")

    assert manager.resolve_session("token", "alpha") == ("ws-a", "viewer")

    assert gateway.call_args.args[0].endswith("/api/v1/visdom/resolve-session")
    assert gateway.call_args.kwargs["headers"] == {"Authorization": "Bearer token"}


def test_a_resolved_caller_is_not_asked_about_again(gateway):
    gateway.return_value = answer(200, {"workspace_id": "ws-a", "role": "member"})
    manager = WorkspaceManager(gateway_url="http://gateway:8085")

    manager.resolve("key-a", "alpha")
    manager.resolve("key-a", "alpha")

    assert gateway.call_count == 1


def test_the_cache_is_per_key_and_workspace(gateway):
    gateway.return_value = answer(200, {"workspace_id": "ws-a", "role": "member"})
    manager = WorkspaceManager(gateway_url="http://gateway:8085")

    manager.resolve("key-a", "alpha")
    manager.resolve("key-a", "beta")
    manager.resolve("key-b", "alpha")

    assert gateway.call_count == 3


def test_a_full_workspace_is_remembered_until_the_gateway_says_otherwise(gateway):
    manager = WorkspaceManager(gateway_url="http://gateway:8085", cache_ttl=0)
    full = {"workspace_id": "ws-a", "role": "member", "storage_full": "out of room"}
    gateway.return_value = answer(200, full)

    manager.resolve("key-a", "alpha")
    assert manager.storage_refusal("ws-a") == "out of room"
    assert manager.storage_refusal("ws-b") is None

    gateway.return_value = answer(200, {"workspace_id": "ws-a", "role": "member"})
    manager.resolve_session("token", "alpha")
    assert manager.storage_refusal("ws-a") is None


def test_a_refusal_carries_the_gateways_status_and_reason(gateway):
    gateway.return_value = answer(403, {"detail": "Not a member of this workspace"})
    manager = WorkspaceManager(gateway_url="http://gateway:8085")

    with pytest.raises(WorkspaceAuthError) as refused:
        manager.resolve("key-a", "alpha")

    assert refused.value.status_code == 403
    assert refused.value.message == "Not a member of this workspace"


def test_a_refusal_is_remembered_for_a_short_while(gateway):
    gateway.return_value = answer(401, {"detail": "Invalid API key"})
    manager = WorkspaceManager(gateway_url="http://gateway:8085")

    for _ in range(3):
        with pytest.raises(WorkspaceAuthError):
            manager.resolve("bad", "alpha")

    assert gateway.call_count == 1


def test_a_remembered_refusal_runs_out(gateway):
    gateway.return_value = answer(401, {"detail": "Invalid API key"})
    manager = WorkspaceManager(gateway_url="http://gateway:8085", error_cache_ttl=0)

    for _ in range(2):
        with pytest.raises(WorkspaceAuthError):
            manager.resolve("bad", "alpha")

    assert gateway.call_count == 2


def test_an_unreachable_gateway_is_a_503(gateway):
    gateway.side_effect = requests.ConnectionError(
        "HTTPConnectionPool(host='gateway', port=8085): refused"
    )
    manager = WorkspaceManager(gateway_url="http://gateway:8085")

    with pytest.raises(WorkspaceAuthError) as refused:
        manager.resolve("key-a", "alpha")

    assert refused.value.status_code == 503
    assert "gateway" not in refused.value.message
    assert "8085" not in refused.value.message


def unreadable():
    raise ValueError("not json")


@pytest.mark.parametrize(
    "reply",
    [
        types.SimpleNamespace(status_code=200, json=unreadable),
        answer(200, {"role": "member"}),
        answer(200, {"workspace_id": "ws-a"}),
        answer(200, ["ws-a", "member"]),
        answer(200, {"workspace_id": None, "role": "member"}),
        answer(200, {"workspace_id": ["ws-a"], "role": "member"}),
        answer(200, {"workspace_id": "ws-a", "role": None}),
        answer(200, {"workspace_id": "ws-a", "role": ["viewer"]}),
        answer(200, {"workspace_id": "", "role": "member"}),
        answer(200, {"workspace_id": 42, "role": "member"}),
    ],
)
def test_an_unreadable_answer_is_a_remembered_502(gateway, reply):
    gateway.return_value = reply
    manager = WorkspaceManager(gateway_url="http://gateway:8085")

    for _ in range(2):
        with pytest.raises(WorkspaceAuthError) as refused:
            manager.resolve("key-a", "alpha")

    assert refused.value.status_code == 502
    assert gateway.call_count == 1


@pytest.mark.parametrize("body", [["denied"], "denied", None, 7, {"detail": ["x"]}])
def test_a_refusal_with_an_odd_body_keeps_the_gateways_status(gateway, body):
    gateway.return_value = answer(403, body)
    manager = WorkspaceManager(gateway_url="http://gateway:8085")

    for _ in range(2):
        with pytest.raises(WorkspaceAuthError) as refused:
            manager.resolve("key-a", "alpha")

    assert refused.value.status_code == 403
    assert refused.value.message == "workspace resolution denied"
    assert gateway.call_count == 1


def test_the_caches_stay_within_their_limits(gateway, monkeypatch):
    monkeypatch.setattr("visdom.server.workspace_manager.MAX_CACHE_ENTRIES", 5)
    monkeypatch.setattr("visdom.server.workspace_manager.MAX_ERROR_ENTRIES", 5)
    manager = WorkspaceManager(gateway_url="http://gateway:8085")

    gateway.return_value = answer(200, {"workspace_id": "ws-a", "role": "member"})
    for number in range(20):
        manager.resolve("key-%d" % number, "alpha")
    gateway.return_value = answer(401, {"detail": "Invalid API key"})
    for number in range(20):
        with pytest.raises(WorkspaceAuthError):
            manager.resolve("bad-%d" % number, "alpha")

    assert len(manager._cache) <= 5
    assert len(manager._errors) <= 5
    assert any("key-19" in key for key in manager._cache)


def test_a_miss_is_resolved_off_the_calling_thread(gateway):
    seen = []

    def post(*args, **kwargs):
        seen.append(threading.current_thread())
        return answer(200, {"workspace_id": "ws-a", "role": "member"})

    gateway.side_effect = post
    manager = WorkspaceManager(gateway_url="http://gateway:8085")

    found = asyncio.run(manager.resolve_off_loop("resolve", "key-a", "alpha"))
    again = asyncio.run(manager.resolve_off_loop("resolve", "key-a", "alpha"))

    assert found == again == ("ws-a", "member")
    assert seen and seen[0] is not threading.current_thread()
    assert gateway.call_count == 1


def test_a_remembered_refusal_is_raised_without_a_thread(gateway):
    gateway.return_value = answer(403, {"detail": "Not a member"})
    manager = WorkspaceManager(gateway_url="http://gateway:8085")
    with pytest.raises(WorkspaceAuthError):
        manager.resolve_session("token", "alpha")

    with pytest.raises(WorkspaceAuthError) as refused:
        asyncio.run(manager.resolve_off_loop("resolve_session", "token", "alpha"))

    assert refused.value.status_code == 403
    assert gateway.call_count == 1


def test_storage_refusal_matches_any_spelling_of_the_workspace_id(gateway):
    workspace_id = "12345678-1234-5678-9abc-def012345678"
    manager = WorkspaceManager(gateway_url="http://gateway:8085", cache_ttl=0)
    gateway.return_value = answer(
        200,
        {
            "workspace_id": workspace_id.upper(),
            "role": "member",
            "storage_full": "out of room",
        },
    )

    manager.resolve("key-a", "alpha")
    assert manager.storage_refusal(workspace_id) == "out of room"
    assert manager.storage_refusal(workspace_id.replace("-", "")) == "out of room"

    gateway.return_value = answer(
        200, {"workspace_id": workspace_id.replace("-", ""), "role": "member"}
    )
    manager.resolve_session("token", "alpha")
    assert manager.storage_refusal(workspace_id) is None
    assert manager.storage_refusal(workspace_id.upper()) is None


def test_forgetting_a_slug_clears_remembered_refusals_and_storage_state(gateway):
    manager = WorkspaceManager(gateway_url="http://gateway:8085")
    gateway.side_effect = [
        answer(200, {"workspace_id": "ws-a", "role": "member", "storage_full": "full"}),
        answer(403, {"detail": "Not a member"}),
        answer(200, {"workspace_id": "ws-b", "role": "member", "storage_full": "full"}),
        answer(403, {"detail": "Not a member"}),
        answer(200, {"workspace_id": "ws-a", "role": "member"}),
    ]

    manager.resolve("key-a", "alpha")
    with pytest.raises(WorkspaceAuthError):
        manager.resolve("key-denied", "alpha")
    manager.resolve("key-b", "beta")
    with pytest.raises(WorkspaceAuthError):
        manager.resolve("key-denied", "beta")

    manager.forget("alpha")

    assert manager.storage_refusal("ws-a") is None
    assert manager.storage_refusal("ws-b") == "full"
    assert manager.resolve("key-denied", "alpha") == ("ws-a", "member")
    with pytest.raises(WorkspaceAuthError):
        manager.resolve("key-denied", "beta")
    assert gateway.call_count == 5


def test_forgetting_a_slug_keeps_storage_state_when_another_slug_still_uses_it(gateway):
    manager = WorkspaceManager(gateway_url="http://gateway:8085")
    gateway.return_value = answer(
        200, {"workspace_id": "ws-a", "role": "member", "storage_full": "full"}
    )

    manager.resolve("key-a", "alpha")
    manager.resolve("key-a", "alias")
    manager.forget("alpha")

    assert manager.storage_refusal("ws-a") == "full"

    manager.forget("alias")
    assert manager.storage_refusal("ws-a") is None


def test_forgetting_a_workspace_clears_storage_state_and_errors(gateway):
    workspace_id = "12345678-1234-5678-9abc-def012345678"
    other_id = "abcdef12-3456-7890-abcd-ef1234567890"
    manager = WorkspaceManager(gateway_url="http://gateway:8085")
    gateway.side_effect = [
        answer(
            200,
            {
                "workspace_id": workspace_id.upper(),
                "role": "member",
                "storage_full": "full",
            },
        ),
        answer(403, {"detail": "Not a member"}),
        answer(
            200, {"workspace_id": other_id, "role": "member", "storage_full": "full"}
        ),
        answer(403, {"detail": "Not a member"}),
        answer(404, {"detail": "Workspace not found"}),
    ]

    manager.resolve("key-a", "alpha")
    with pytest.raises(WorkspaceAuthError):
        manager.resolve("key-denied", "alpha")
    manager.resolve("key-b", "beta")
    with pytest.raises(WorkspaceAuthError):
        manager.resolve("key-denied", "beta")

    manager.forget_workspace(workspace_id)

    assert manager.storage_refusal(workspace_id) is None
    assert manager.storage_refusal(other_id) == "full"
    with pytest.raises(WorkspaceAuthError) as refused:
        manager.resolve("key-denied", "alpha")
    assert refused.value.status_code == 404
    with pytest.raises(WorkspaceAuthError) as beta_refused:
        manager.resolve("key-denied", "beta")
    assert beta_refused.value.status_code == 403
    assert gateway.call_count == 5


def test_forgetting_still_clears_state_after_cache_eviction(gateway, monkeypatch):
    monkeypatch.setattr("visdom.server.workspace_manager.MAX_CACHE_ENTRIES", 2)
    manager = WorkspaceManager(gateway_url="http://gateway:8085")
    gateway.side_effect = [
        answer(200, {"workspace_id": "ws-a", "role": "member", "storage_full": "full"}),
        answer(403, {"detail": "Not a member"}),
        answer(200, {"workspace_id": "ws-b", "role": "member"}),
        answer(200, {"workspace_id": "ws-c", "role": "member"}),
        answer(404, {"detail": "Workspace not found"}),
    ]

    manager.resolve("key-a", "alpha")
    with pytest.raises(WorkspaceAuthError):
        manager.resolve("key-denied", "alpha")
    manager.resolve("key-b", "beta")
    manager.resolve("key-c", "gamma")
    assert ("key", "key-a", "alpha") not in manager._cache

    manager.forget_workspace("ws-a")

    assert manager.storage_refusal("ws-a") is None
    with pytest.raises(WorkspaceAuthError) as refused:
        manager.resolve("key-denied", "alpha")
    assert refused.value.status_code == 404

    gateway.side_effect = [
        answer(200, {"workspace_id": "ws-d", "role": "member", "storage_full": "full"}),
        answer(200, {"workspace_id": "ws-e", "role": "member"}),
        answer(200, {"workspace_id": "ws-f", "role": "member"}),
    ]
    manager.resolve("key-d", "delta")
    manager.resolve("key-e", "epsilon")
    manager.resolve("key-f", "zeta")
    assert ("key", "key-d", "delta") not in manager._cache

    manager.forget("delta")
    assert manager.storage_refusal("ws-d") is None


def test_in_flight_resolve_does_not_restore_forgotten_state(gateway):
    manager = WorkspaceManager(gateway_url="http://gateway:8085")
    calls = 0

    def post(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            manager.forget("alpha")
            return answer(
                200,
                {"workspace_id": "ws-a", "role": "member", "storage_full": "full"},
            )
        return answer(403, {"detail": "Workspace suspended"})

    gateway.side_effect = post

    with pytest.raises(WorkspaceAuthError) as refused:
        manager.resolve("key-a", "alpha")

    assert refused.value.status_code == 403
    assert manager.storage_refusal("ws-a") is None
    assert ("key", "key-a", "alpha") not in manager._cache
    assert calls == 2


def test_in_flight_resolve_does_not_restore_forgotten_workspace_or_error(gateway):
    workspace_id = "12345678-1234-5678-9abc-def012345678"
    manager = WorkspaceManager(gateway_url="http://gateway:8085")
    calls = 0

    def post(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            manager.forget_workspace(workspace_id)
            return answer(
                200,
                {
                    "workspace_id": workspace_id.upper(),
                    "role": "member",
                    "storage_full": "full",
                },
            )
        if calls == 2:
            return answer(
                200,
                {
                    "workspace_id": workspace_id,
                    "role": "member",
                    "storage_full": "still full",
                },
            )
        if calls == 3:
            manager.forget("beta")
            return answer(403, {"detail": "Stale refusal"})
        return answer(200, {"workspace_id": "ws-b", "role": "member"})

    gateway.side_effect = post

    assert manager.resolve("key-a", "alpha") == (workspace_id, "member")
    assert manager.storage_refusal(workspace_id) == "still full"

    with pytest.raises(WorkspaceAuthError) as refused:
        manager.resolve("key-b", "beta")
    assert refused.value.status_code == 403
    assert ("key", "key-b", "beta") not in manager._errors
    assert manager.resolve("key-b", "beta") == ("ws-b", "member")


def test_out_of_order_replies_do_not_restore_stale_storage_refusal(gateway):
    workspace_id = "12345678-1234-5678-9abc-def012345678"
    manager = WorkspaceManager(gateway_url="http://gateway:8085")
    first_started = threading.Event()
    second_done = threading.Event()
    old_calls = 0

    def post(*args, **kwargs):
        nonlocal old_calls
        key = kwargs["headers"]["X-API-KEY"]
        if key == "key-old":
            old_calls += 1
            if old_calls == 1:
                first_started.set()
                assert second_done.wait(timeout=5)
                return answer(
                    200,
                    {
                        "workspace_id": workspace_id.upper(),
                        "role": "member",
                        "storage_full": "stale full",
                    },
                )
            return answer(200, {"workspace_id": workspace_id.upper(), "role": "member"})
        return answer(200, {"workspace_id": workspace_id, "role": "member"})

    gateway.side_effect = post
    results = []

    def run_old():
        results.append(manager.resolve("key-old", "alpha"))

    worker = threading.Thread(target=run_old)
    worker.start()
    assert first_started.wait(timeout=5)

    assert manager.resolve("key-new", "alpha") == (workspace_id, "member")
    second_done.set()
    worker.join(timeout=5)

    assert results == [(workspace_id.upper(), "member")]
    assert manager.storage_refusal(workspace_id) is None


def test_forgetting_a_slug_fences_older_storage_replies_from_other_slugs(gateway):
    manager = WorkspaceManager(gateway_url="http://gateway:8085")
    beta_started = threading.Event()
    alpha_done = threading.Event()
    beta_calls = 0

    def post(*args, **kwargs):
        nonlocal beta_calls
        slug = kwargs["json"]["workspace_slug"]
        if slug == "beta":
            beta_calls += 1
            if beta_calls == 1:
                beta_started.set()
                assert alpha_done.wait(timeout=5)
                return answer(
                    200,
                    {"workspace_id": "ws-a", "role": "member", "storage_full": "stale"},
                )
            return answer(200, {"workspace_id": "ws-a", "role": "member"})
        return answer(200, {"workspace_id": "ws-a", "role": "member"})

    gateway.side_effect = post
    results = []
    worker = threading.Thread(
        target=lambda: results.append(manager.resolve("key-b", "beta"))
    )
    worker.start()
    assert beta_started.wait(timeout=5)

    manager.resolve("key-a", "alpha")
    manager.forget("alpha")
    alpha_done.set()
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert results == [("ws-a", "member")]
    assert manager.storage_refusal("ws-a") is None


def test_full_seq_eviction_still_blocks_older_replies(gateway, monkeypatch):
    monkeypatch.setattr("visdom.server.workspace_manager.MAX_CACHE_ENTRIES", 2)
    manager = WorkspaceManager(gateway_url="http://gateway:8085")
    old_started = threading.Event()
    newer_done = threading.Event()
    old_calls = 0

    def post(*args, **kwargs):
        nonlocal old_calls
        key = kwargs["headers"]["X-API-KEY"]
        if key == "key-old":
            old_calls += 1
            if old_calls == 1:
                old_started.set()
                assert newer_done.wait(timeout=5)
                return answer(200, {"workspace_id": "ws-a", "role": "member"})
            return answer(
                200, {"workspace_id": "ws-a", "role": "member", "storage_full": "full"}
            )
        if key == "key-new":
            return answer(
                200, {"workspace_id": "ws-a", "role": "member", "storage_full": "full"}
            )
        slug = kwargs["json"]["workspace_slug"]
        return answer(
            200,
            {"workspace_id": "ws-%s" % slug, "role": "member", "storage_full": "full"},
        )

    gateway.side_effect = post
    manager.resolve("key-init", "alpha")

    results = []
    worker = threading.Thread(
        target=lambda: results.append(manager.resolve("key-old", "alpha"))
    )
    worker.start()
    assert old_started.wait(timeout=5)

    manager.resolve("key-new", "alpha")
    manager.resolve("key-b", "beta")
    manager.resolve("key-c", "gamma")
    newer_done.set()
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert results == [("ws-a", "member")]
    assert old_calls == 2
    assert manager.storage_refusal("ws-a") == "full"


def test_full_floor_eviction_retries_instead_of_dropping_fresh_refusal(
    gateway, monkeypatch
):
    monkeypatch.setattr("visdom.server.workspace_manager.MAX_CACHE_ENTRIES", 2)
    manager = WorkspaceManager(gateway_url="http://gateway:8085")
    gamma_started = threading.Event()
    floor_advanced = threading.Event()
    gamma_calls = 0

    def post(*args, **kwargs):
        nonlocal gamma_calls
        slug = kwargs["json"]["workspace_slug"]
        if slug == "gamma":
            gamma_calls += 1
            if gamma_calls == 1:
                gamma_started.set()
                assert floor_advanced.wait(timeout=5)
            return answer(
                200, {"workspace_id": "ws-c", "role": "member", "storage_full": "full"}
            )
        if slug in ("alpha", "beta"):
            return answer(
                200,
                {
                    "workspace_id": "ws-%s" % slug,
                    "role": "member",
                    "storage_full": "full",
                },
            )
        return answer(200, {"workspace_id": "ws-%s" % slug, "role": "member"})

    gateway.side_effect = post
    manager.resolve("key-a", "alpha")
    manager.resolve("key-b", "beta")

    results = []
    worker = threading.Thread(
        target=lambda: results.append(manager.resolve("key-c", "gamma"))
    )
    worker.start()
    assert gamma_started.wait(timeout=5)

    manager.resolve("key-d", "delta")
    manager.resolve("key-e", "epsilon")
    floor_advanced.set()
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert results == [("ws-c", "member")]
    assert gamma_calls == 2
    assert manager.storage_refusal("ws-c") == "full"


def test_forgetting_a_workspace_clears_errors_for_pruned_slugs(gateway, monkeypatch):
    monkeypatch.setattr("visdom.server.workspace_manager.MAX_CACHE_ENTRIES", 2)
    manager = WorkspaceManager(gateway_url="http://gateway:8085")
    gateway.side_effect = [
        answer(200, {"workspace_id": "ws-a", "role": "member"}),
        answer(200, {"workspace_id": "ws-b", "role": "member"}),
        answer(200, {"workspace_id": "ws-c", "role": "member"}),
        answer(403, {"detail": "Not a member"}),
        answer(403, {"detail": "Not a member"}),
        answer(404, {"detail": "Workspace not found"}),
    ]

    manager.resolve("key-a", "alpha")
    manager.resolve("key-b", "beta")
    manager.resolve("key-c", "gamma")

    with pytest.raises(WorkspaceAuthError):
        manager.resolve("key-denied", "alpha")
    with pytest.raises(WorkspaceAuthError):
        manager.resolve("key-denied", "gamma")

    manager.forget_workspace("ws-a")

    with pytest.raises(WorkspaceAuthError) as alpha_refused:
        manager.resolve("key-denied", "alpha")
    assert alpha_refused.value.status_code == 404
    with pytest.raises(WorkspaceAuthError) as gamma_refused:
        manager.resolve("key-denied", "gamma")
    assert gamma_refused.value.status_code == 403


def test_forgetting_unpruned_workspace_keeps_unrelated_unmapped_errors(
    gateway, monkeypatch
):
    monkeypatch.setattr("visdom.server.workspace_manager.MAX_CACHE_ENTRIES", 2)
    manager = WorkspaceManager(gateway_url="http://gateway:8085")
    gateway.side_effect = [
        answer(200, {"workspace_id": "ws-a", "role": "member"}),
        answer(200, {"workspace_id": "ws-b", "role": "member"}),
        answer(200, {"workspace_id": "ws-c", "role": "member"}),
        answer(403, {"detail": "Not a member"}),
        answer(404, {"detail": "Workspace not found"}),
    ]

    manager.resolve("key-a", "alpha")
    manager.resolve("key-b", "beta")
    manager.resolve("key-c", "gamma")

    with pytest.raises(WorkspaceAuthError):
        manager.resolve("key-denied", "alpha")
    with pytest.raises(WorkspaceAuthError):
        manager.resolve("key-denied", "missing")

    manager.forget_workspace("ws-b")

    with pytest.raises(WorkspaceAuthError) as alpha_refused:
        manager.resolve("key-denied", "alpha")
    assert alpha_refused.value.status_code == 403
    with pytest.raises(WorkspaceAuthError) as missing_refused:
        manager.resolve("key-denied", "missing")
    assert missing_refused.value.status_code == 404
    assert gateway.call_count == 5


def test_repeated_invalidation_during_resolve_returns_valid_result_without_503(gateway):
    manager = WorkspaceManager(gateway_url="http://gateway:8085")
    calls = 0

    def post(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls <= 2:
            manager.forget("alpha")
        return answer(200, {"workspace_id": "ws-a", "role": "viewer"})

    gateway.side_effect = post

    assert manager.resolve_session("tok-a", "alpha") == ("ws-a", "viewer")
    assert calls == 2

    assert manager.resolve_session("tok-a", "alpha") == ("ws-a", "viewer")
    assert calls == 3


def test_forgetting_a_slug_during_other_slug_resolve_keeps_active_storage_refusal(
    gateway,
):
    manager = WorkspaceManager(gateway_url="http://gateway:8085")
    beta_started = threading.Event()
    alpha_forgotten = threading.Event()
    beta_calls = 0

    def post(*args, **kwargs):
        nonlocal beta_calls
        slug = kwargs["json"]["workspace_slug"]
        if slug == "beta":
            beta_calls += 1
            if beta_calls == 1:
                beta_started.set()
                assert alpha_forgotten.wait(timeout=5)
            return answer(
                200,
                {"workspace_id": "ws-a", "role": "member", "storage_full": "full"},
            )
        return answer(
            200,
            {"workspace_id": "ws-a", "role": "member", "storage_full": "full"},
        )

    gateway.side_effect = post
    manager.resolve("key-a", "alpha")

    results = []
    worker = threading.Thread(
        target=lambda: results.append(manager.resolve("key-b", "beta"))
    )
    worker.start()
    assert beta_started.wait(timeout=5)

    manager.forget("alpha")
    alpha_forgotten.set()
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert results == [("ws-a", "member")]
    assert beta_calls == 2
    assert manager.storage_refusal("ws-a") == "full"


def test_slug_pruning_batches_evictions_above_cache_limit(gateway, monkeypatch):
    monkeypatch.setattr("visdom.server.workspace_manager.MAX_CACHE_ENTRIES", 8)
    manager = WorkspaceManager(gateway_url="http://gateway:8085")
    gateway.side_effect = lambda *args, **kwargs: answer(
        200,
        {
            "workspace_id": "ws-%s" % kwargs["json"]["workspace_slug"],
            "role": "member",
        },
    )

    for i in range(10):
        manager.resolve(f"key-{i}", f"slug-{i}")
    # Within the 25% slack (8 + 2 = 10), no pruning pass has run yet.
    assert len(manager._slug_workspaces) == 10

    manager.resolve("key-10", "slug-10")
    # Crossing the slack prunes all inactive slugs in one pass back to active count.
    assert len(manager._slug_workspaces) == 8
