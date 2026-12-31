# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Client payloads for paged scalar history."""

import json
from unittest.mock import patch

import numpy as np
import pytest

pytestmark = pytest.mark.unit


def test_archived_line_is_a_regular_plot(capture_send):
    sent = capture_send(
        lambda v: v.line(
            Y=np.array([3.0, 2.0, 1.0]),
            opts={"archive_history": True, "max_points": 2},
        )
    )
    assert sent["endpoint"] == "events"
    assert sent["payload"]["opts"]["archive_history"] is True
    assert sent["payload"]["opts"]["max_points"] == 2
    (trace,) = sent["payload"]["data"]
    assert trace["type"] == "scatter"
    assert trace["y"] == [3.0, 2.0, 1.0]


@pytest.mark.parametrize("limit", [None, 0, -1, True, 1.5])
def test_archived_line_requires_a_positive_cap(offline_client, limit):
    with pytest.raises(ValueError, match="max_points"):
        offline_client.line(
            Y=np.array([1.0]), opts={"archive_history": True, "max_points": limit}
        )


def test_archive_and_slider_are_incompatible(offline_client):
    with pytest.raises(ValueError, match="store_history"):
        offline_client.scatter(
            np.array([[1.0, 2.0]]),
            opts={"archive_history": True, "max_points": 2, "store_history": True},
        )


def test_get_window_history_passes_through_the_page(offline_client):
    page = '{"points":[],"offset":4,"has_more":false}'
    with patch.object(offline_client, "_handle_post", return_value=page) as post:
        assert (
            offline_client.get_window_history("loss", "run", offset=4, limit=2) == page
        )
    assert post.call_args.args[0].endswith("/win_data")
    assert json.loads(post.call_args.kwargs["data"]) == {
        "eid": "run",
        "win": "loss",
        "history": {"offset": 4, "limit": 2},
    }


def test_get_window_history_defaults(capture_send):
    sent = capture_send(lambda v: v.get_window_history("loss"))
    assert sent["payload"]["history"] == {"offset": 0, "limit": 1000}


def test_get_window_history_offline_returns_no_page(offline_client):
    offline_client.offline = True
    assert offline_client.get_window_history("loss") is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"offset": -1},
        {"offset": 0.5},
        {"offset": False},
        {"limit": True},
        {"limit": 0},
        {"limit": 10_001},
    ],
)
def test_get_window_history_rejects_invalid_pages(offline_client, kwargs):
    with pytest.raises(ValueError):
        offline_client.get_window_history("loss", **kwargs)
