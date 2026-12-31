#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Regression tests for learning_curve traces created with custom legend labels.

Creation names each trace after the matching entry of ``opts['legend']``, but the
named updates addressed the metric keys instead, so an append left a second set
of traces behind and a remove could not find the displayed one.
"""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

import pytest

from visdom.utils.shared_utils import _LEARNING_CURVE_METRIC

pytestmark = pytest.mark.unit


def messages(send):
    """Every message a patched ``_send`` received."""
    return [call[0][0] for call in send.call_args_list]


def updates(send):
    return [
        call[0][0]
        for call in send.call_args_list
        if call[1].get("endpoint", "events") == "update"
    ]


def test_learning_curve_append_targets_the_legend_named_traces(offline_client):
    opts = {"legend": ["Training loss", "Validation loss"]}
    with patch.object(offline_client, "_send", return_value="w1") as create:
        offline_client.learning_curve(
            {"train": [1.0], "val": [1.2]}, step=[0], opts=opts
        )

    created = messages(create)[0]["data"]
    assert [t["name"] for t in created] == ["Training loss", "Validation loss"]

    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"train": [0.8], "val": [0.9]},
            step=[1],
            win="w1",
            opts=opts,
            update="append",
        )

    assert [m["name"] for m in updates(send)] == ["Training loss", "Validation loss"]


def test_learning_curve_remove_deletes_the_legend_named_trace(offline_client):
    opts = {"legend": ["Training loss"]}
    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"train": [1.0]}, win="w1", opts=opts, update="remove"
        )

    (removal,) = updates(send)
    assert removal["name"] == "Training loss"
    assert removal[_LEARNING_CURVE_METRIC] == "train"
    assert removal["delete"] is True


def test_learning_curve_subset_append_resolves_the_full_legend(offline_client):
    opts = {"legend": ["Training loss", "Validation loss"]}
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve(
            {"train": [1.0], "val": [1.2]}, step=[0], opts=opts
        )

    # The legend is the one the creation call used, longer than the metric list
    # of this update: the label is looked up by the metric it was created for,
    # so the values go to the validation trace rather than to the first label.
    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"val": [0.9]}, step=[1], win="w1", opts=opts, update="append"
        )

    sent = {m["name"]: m["data"][0]["y"] for m in updates(send)}
    assert sent == {"Validation loss": [0.9]}

    # A label that disagrees with the one the trace was created under cannot
    # rename it, so the created name is still what the update addresses.
    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"val": [0.95]},
            step=[2],
            win="w1",
            opts={"legend": ["val loss"]},
            update="append",
        )

    assert [m["name"] for m in updates(send)] == ["Validation loss"]


def test_learning_curve_update_without_a_creation_keeps_the_metric_name(
    offline_client,
):
    """There is no stored label, so a list legend is not applied by position."""
    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"val": [0.9]},
            step=[1],
            win="w1",
            opts={"legend": ["Validation loss"]},
            update="append",
        )

    (message,) = updates(send)
    assert message["name"] == "Validation loss"
    assert message["data"][0]["name"] == "Validation loss"
    assert message["_visdom_learning_curve_metric"] == "val"


def test_learning_curve_update_without_a_creation_keeps_the_metric_key(
    offline_client,
):
    """A legend longer than the metric list names nothing this client can tell
    apart, so the metric key is used rather than a label that may belong to
    another metric's trace, and the call is not refused."""
    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"val": [0.9]},
            step=[1],
            win="w1",
            opts={"legend": ["Training loss", "Validation loss"]},
            update="append",
        )

    assert [m["name"] for m in updates(send)] == ["val"]


def test_learning_curve_append_that_creates_the_window_records_its_names(
    offline_client,
):
    """An append is what created the window here, so the names it was created
    under have to be kept for the updates that follow it."""
    opts = {"legend": ["Training loss", "Validation loss"]}
    with patch.object(offline_client, "_send", return_value="w1") as created:
        offline_client.learning_curve(
            {"train": [1.0], "val": [1.2]},
            step=[0],
            win="w1",
            opts=opts,
            update="append",
        )

    created_updates = updates(created)
    assert [m["name"] for m in created_updates] == ["train", "val"]
    assert [m["data"][0]["name"] for m in created_updates] == [
        "Training loss",
        "Validation loss",
    ]
    assert [m[_LEARNING_CURVE_METRIC] for m in created_updates] == ["train", "val"]

    # The legend is left out, so the names the window carries are the ones to
    # address: the metric keys would add a second set of traces.
    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"train": [0.7], "val": [0.9]}, step=[1], win="w1", update="append"
        )

    assert [m["name"] for m in updates(send)] == [
        "Training loss",
        "Validation loss",
    ]


def test_learning_curve_append_records_the_names_of_a_metric_it_adds(
    offline_client,
):
    """An append that adds a metric to a window this client already knows has to
    record the name that metric's trace was created under. Without it the update
    after it falls back to the metric key and adds a second trace."""
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve(
            {"train": [1.0]}, step=[0], win="w1", opts={"legend": ["Training loss"]}
        )

    with patch.object(offline_client, "_send", return_value="w1") as added:
        offline_client.learning_curve(
            {"val": [1.2]},
            step=[1],
            win="w1",
            opts={"legend": ["Validation loss"]},
            update="append",
        )

    assert [m["name"] for m in updates(added)] == ["Validation loss"]

    # No legend on either of these: the metric keys would be sent if the append
    # above had not been recorded, which is a second set of traces rather than
    # the ones already on the screen. The metric on record keeps its own name.
    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"val": [0.9], "train": [0.7]}, step=[2], win="w1", update="append"
        )

    sent = {m["name"]: m["data"][0]["y"] for m in updates(send)}
    assert sent == {"Validation loss": [0.9], "Training loss": [0.7]}


def test_learning_curve_subset_update_uses_the_label_it_is_given(offline_client):
    opts = {"legend": ["Training loss", "Validation loss"]}
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve(
            {"train": [1.0], "val": [1.2]}, step=[0], opts=opts
        )

    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"val": [0.9]},
            step=[1],
            win="w1",
            opts={"legend": ["Validation loss"]},
            update="append",
        )

    assert [m["name"] for m in updates(send)] == ["Validation loss"]


def test_learning_curve_append_maps_each_label_back_to_its_metric(offline_client):
    opts = {"legend": ["Training loss", "Validation loss"]}
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve(
            {"train": [1.0], "val": [1.2]}, step=[0], win="w1", opts=opts
        )

    # The labels are listed in the order of the creation call, the metrics are
    # not: reading the legend positionally would put val on the train trace.
    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"val": [0.9], "train": [0.7]},
            step=[1],
            win="w1",
            opts=opts,
            update="append",
        )

    sent = {m["name"]: m["data"][0]["y"] for m in updates(send)}
    assert sent == {"Training loss": [0.7], "Validation loss": [0.9]}


def test_learning_curve_append_without_a_legend_reuses_the_created_names(
    offline_client,
):
    opts = {"legend": ["Training loss", "Validation loss"]}
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve(
            {"train": [1.0], "val": [1.2]}, step=[0], win="w1", opts=opts
        )

    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"train": [0.7], "val": [0.9]}, step=[1], win="w1", update="append"
        )

    assert [m["name"] for m in updates(send)] == ["Training loss", "Validation loss"]


def test_learning_curve_remembers_no_names_when_the_creation_fails(offline_client):
    """A failed post answers False and no window was created to name."""
    opts = {"legend": ["Training loss", "Validation loss"]}
    with patch.object(offline_client, "_send", return_value=False):
        offline_client.learning_curve(
            {"train": [1.0], "val": [1.2]}, step=[0], win="w1", opts=opts
        )

    assert offline_client._learning_curve_names == {}


def test_closing_a_window_forgets_the_names_it_created(offline_client):
    opts = {"legend": ["Training loss", "Validation loss"]}
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve(
            {"train": [1.0], "val": [1.2]}, step=[0], win="w1", opts=opts
        )

    with patch.object(offline_client, "_send", return_value="w1") as closed:
        offline_client.close(win="w1")

    assert closed.call_args[1]["endpoint"] == "close"
    assert offline_client._learning_curve_names == {}

    # The window is gone, so an update that leaves the legend out reads the
    # metric keys again instead of names nothing can be sent to.
    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"train": [0.7], "val": [0.9]}, step=[1], win="w1", update="append"
        )

    assert [m["name"] for m in updates(send)] == ["train", "val"]


def test_closing_all_windows_forgets_the_names_of_that_env_only(offline_client):
    opts = {"legend": ["Training loss"]}
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve({"train": [1.0]}, step=[0], win="w1", opts=opts)
    with patch.object(offline_client, "_send", return_value="w2"):
        offline_client.learning_curve(
            {"train": [1.0]}, step=[0], win="w2", env="other", opts=opts
        )

    with patch.object(offline_client, "_send", return_value="1"):
        offline_client.close(win=None)

    assert list(offline_client._learning_curve_names) == [("other", "w2")]


def test_deleting_the_main_env_keeps_its_window_names(offline_client):
    """The server refuses to drop `main`, so its windows keep their names."""
    opts = {"legend": ["Training loss"]}
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve({"train": [1.0]}, step=[0], win="w1", opts=opts)

    with patch.object(offline_client, "_send", return_value=None) as deleted:
        offline_client.delete_env("main")

    # `None` is what the server answers for the env it protects.
    assert deleted.call_args[1]["endpoint"] == "delete_env"
    assert list(offline_client._learning_curve_names) == [("main", "w1")]

    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"train": [0.7]}, step=[1], win="w1", update="append"
        )

    assert [m["name"] for m in updates(send)] == ["Training loss"]


def test_learning_curve_replace_targets_the_legend_named_traces(offline_client):
    opts = {"legend": ["Training loss", "Validation loss"]}
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve(
            {"train": [1.0], "val": [1.2]}, step=[0], win="w1", opts=opts
        )

    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"train": [0.8], "val": [0.9]},
            step=[1],
            win="w1",
            opts=opts,
            update="replace",
        )

    replaced = updates(send)
    assert [m["name"] for m in replaced] == ["Training loss", "Validation loss"]
    assert [m["append"] for m in replaced] == [False, False]


def test_learning_curve_subset_update_maps_each_label_back_to_its_metric(
    offline_client,
):
    opts = {"legend": ["Training loss", "Validation loss", "Test loss"]}
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve(
            {"train": [1.0], "val": [1.2], "test": [1.4]}, step=[0], win="w1", opts=opts
        )

    # Two of the three metrics, under their own labels, listed in the order of
    # the creation call: reading that legend positionally puts val on the train
    # trace, because the update's metric order is val first.
    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"val": [0.9], "train": [0.7]},
            step=[1],
            win="w1",
            opts={"legend": ["Training loss", "Validation loss"]},
            update="append",
        )

    sent = {m["name"]: m["data"][0]["y"] for m in updates(send)}
    assert sent == {"Training loss": [0.7], "Validation loss": [0.9]}


def test_learning_curve_reports_an_update_that_partly_failed(offline_client):
    opts = {"legend": ["Training loss", "Validation loss"]}
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve(
            {"train": [1.0], "val": [1.2]}, step=[0], win="w1", opts=opts
        )

    # The first metric's update is refused, the second goes through: the answer
    # has to say the call failed rather than carry the last success.
    seen = []

    def post(msg, endpoint="events", **kwargs):
        seen.append(endpoint)
        if endpoint == "update" and seen.count("update") == 1:
            return False
        return "w1"

    with patch.object(offline_client, "_send", side_effect=post) as send:
        result = offline_client.learning_curve(
            {"train": [0.7], "val": [0.9]},
            step=[1],
            win="w1",
            opts=opts,
            update="append",
        )

    assert len(updates(send)) == 2
    assert result is False


def test_deleting_an_env_forgets_its_window_names(offline_client):
    opts = {"legend": ["Training loss"]}
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve({"train": [1.0]}, step=[0], win="w1", opts=opts)
    with patch.object(offline_client, "_send", return_value="w2"):
        offline_client.learning_curve(
            {"train": [1.0]}, step=[0], win="w2", env="other", opts=opts
        )

    with patch.object(offline_client, "_send", return_value="1") as deleted:
        offline_client.delete_env("other")

    assert deleted.call_args[1]["endpoint"] == "delete_env"
    assert list(offline_client._learning_curve_names) == [("main", "w1")]


REFUSAL = '{"detail": "Invalid or expired API key"}'


class _AnsweringServer:
    """A server that answers every POST with one status and body."""

    def __init__(self, status, body):
        self.status_code = status
        self.text = body

    def post(self, url, data=None, timeout=None):
        return self

    def close(self):
        pass


def _answered_by(offline_client, status, body):
    """Point the client at a server that answers every POST with ``status``.

    The fixture's own ``_handle_post`` is a guard that raises, so it is dropped
    to let the real one reach this session and record what came back.
    """
    del offline_client._handle_post
    offline_client._session = _AnsweringServer(status, body)
    return offline_client


def test_closing_a_window_keeps_its_names_when_the_server_refuses(offline_client):
    """A refusal answers with a body, not False, and closes nothing."""
    opts = {"legend": ["Training loss"]}
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve({"train": [1.0]}, step=[0], win="w1", opts=opts)

    _answered_by(offline_client, 403, REFUSAL)

    assert offline_client.close(win="w1") == REFUSAL
    assert list(offline_client._learning_curve_names) == [("main", "w1")]


def test_deleting_an_env_keeps_its_names_when_the_server_refuses(offline_client):
    opts = {"legend": ["Training loss"]}
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve({"train": [1.0]}, step=[0], win="w1", opts=opts)
    with patch.object(offline_client, "_send", return_value="w2"):
        offline_client.learning_curve(
            {"train": [1.0]}, step=[0], win="w2", env="other", opts=opts
        )

    _answered_by(offline_client, 401, REFUSAL)

    assert offline_client.delete_env("other") == REFUSAL
    assert list(offline_client._learning_curve_names) == [
        ("main", "w1"),
        ("other", "w2"),
    ]


def test_a_carried_out_close_forgets_the_names_whatever_the_body_says(offline_client):
    """The status decides, not the body: a 200 is a close even with a body."""
    opts = {"legend": ["Training loss"]}
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve({"train": [1.0]}, step=[0], win="w1", opts=opts)

    _answered_by(offline_client, 200, "w1")

    assert offline_client.close(win="w1") == "w1"
    assert offline_client._learning_curve_names == {}


def test_concurrent_closes_use_their_own_response_status(offline_client):
    """A successful close can finish while a refused one is still returning."""
    _answered_by(offline_client, 200, "close result")
    offline_client._learning_curve_names = {
        ("main", "w1"): [("train", "Training loss")],
        ("main", "w2"): [("val", "Validation loss")],
    }
    refusal_received = Event()
    success_finished = Event()
    note_refusal = offline_client._note_refusal

    def post(url, data, timeout):
        status = 403 if json.loads(data)["win"] == "w1" else 200
        return _AnsweringServer(status, "close result")

    def pause_refused_post(status, body):
        note_refusal(status, body)
        if status == 403:
            refusal_received.set()
            assert success_finished.wait(timeout=5)

    with (
        patch.object(offline_client._session, "post", side_effect=post),
        patch.object(offline_client, "_note_refusal", side_effect=pause_refused_post),
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        refused = executor.submit(offline_client.close, win="w1")
        try:
            assert refusal_received.wait(timeout=5)
            assert offline_client.close(win="w2") == "close result"
        finally:
            success_finished.set()
        assert refused.result(timeout=5) == "close result"

    assert list(offline_client._learning_curve_names) == [("main", "w1")]


def test_learning_curve_remembers_no_names_when_the_creation_is_refused(offline_client):
    _answered_by(offline_client, 401, REFUSAL)

    offline_client.learning_curve(
        {"train": [1.0], "val": [1.2]},
        step=[0],
        win="w1",
        opts={"legend": ["Training loss", "Validation loss"]},
    )

    assert offline_client._learning_curve_names == {}


def test_learning_curve_reports_an_update_the_server_refused(offline_client):
    opts = {"legend": ["Training loss", "Validation loss"]}
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve(
            {"train": [1.0], "val": [1.2]}, step=[0], win="w1", opts=opts
        )

    _answered_by(offline_client, 403, REFUSAL)

    result = offline_client.learning_curve(
        {"train": [0.7], "val": [0.9]}, step=[1], win="w1", opts=opts, update="append"
    )

    assert result is False


def test_reordered_list_legend_without_a_record_keeps_metrics_apart(offline_client):
    """A window this client did not create may have no metric keys.

    Matching ``["Training loss", "Validation loss"]`` to ``{"val", "train"}``
    by position would look up val under the training label. The lookup names
    stay the metric keys, so the two updates cannot land on each other's trace.
    """
    opts = {"legend": ["Training loss", "Validation loss"]}
    with patch.object(offline_client, "_send", return_value="w1"):
        offline_client.learning_curve(
            {"train": [1.0], "val": [1.2]}, step=[0], win="w1", opts=opts
        )
    offline_client._learning_curve_names.clear()

    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"val": [4], "train": [3]},
            step=[1],
            win="w1",
            opts=opts,
            update="append",
        )

    sent = {
        message[_LEARNING_CURVE_METRIC]: (message["name"], message["data"][0]["y"])
        for message in updates(send)
    }
    assert sent == {"val": ("val", [4]), "train": ("train", [3])}


def test_delete_env_none_does_not_raise_assertion(offline_client):
    """``delete_env`` still accepts the same arguments as on ``dev``."""
    with patch.object(offline_client, "_send", return_value="deleted") as send:
        assert offline_client.delete_env(None) == "deleted"
    assert send.call_args[1]["endpoint"] == "delete_env"
