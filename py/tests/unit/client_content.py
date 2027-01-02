#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for the client's content panes and its env/window management.

Everything here runs against the ``offline_client`` fixture, so no server and
no sockets are involved. The methods split in two on how they treat what
``_send`` hands back, and the tests follow that split:

* **Payload builders** return ``_send``'s value untouched, so the
  ``capture_send`` fixture can intercept the message. ``text``, ``properties``,
  ``table``, ``html_table``, ``embeddings``, ``learning_curve``,
  ``update_window_opts`` and the window/env writes are asserted this way.
* **Reply parsers** feed the response through ``json.loads`` or compare it
  against a literal, so ``capture_send`` cannot be used — it would hand them a
  ``(msg, endpoint)`` tuple and ``json.loads`` would choke on it. ``win_exists``,
  ``get_env_list``, ``get_env_state`` and ``delete_envs`` patch ``_send`` with a
  canned reply instead.

Two behaviours pinned here are current, not desired:

* ``properties`` documents five property types and validates none of them. A
  malformed entry reaches the browser unchallenged.
* ``register_event_handler`` asserts on ``use_socket``, so ``embeddings`` raises
  on a client that has no incoming socket unless
  ``opts.register_embedding_events`` is False. The default is True, which makes
  the common offline case the failing one.
"""

import json
import math
import os
from contextlib import contextmanager
from unittest.mock import Mock, patch

import numpy as np
import pytest

import visdom
from visdom.server.handlers.web_handlers import UpdateHandler
from visdom.utils.server_utils import update_window, window
from visdom.utils.shared_utils import NanSafeEncoder

pytestmark = pytest.mark.unit

requires_assertions = pytest.mark.skipif(
    not __debug__, reason="assert-based validation is stripped under python -O"
)


def block(sent):
    """The single content block of a captured payload."""
    return sent["payload"]["data"][0]


def replies(client, value):
    """Patch ``_send`` to answer with ``value`` and record the calls."""
    return patch.object(client, "_send", return_value=value)


def echoes(client):
    """Patch ``_send`` to hand back the ``(msg, endpoint)`` it would have posted."""
    return patch.object(
        client, "_send", side_effect=lambda msg, endpoint="events", **_: (msg, endpoint)
    )


@contextmanager
def posted(client):
    """Yield the message the transport under ``_send`` actually received.

    Only ``_handle_post`` is replaced, so ``_send`` itself still runs and its own
    ``eid`` handling is exercised rather than mocked away.
    """
    captured = {}

    def capture(url, data=None):
        captured.update(json.loads(data))
        return True

    with patch.object(client, "_handle_post", side_effect=capture):
        yield captured


def sends_to(send, endpoint):
    """Messages a patched ``_send`` received for one endpoint.

    An update through ``line`` also probes ``win_exists``, so the raw call list
    holds more than the sends under test.
    """
    return [
        call[0][0]
        for call in send.call_args_list
        if call[1].get("endpoint", "events") == endpoint
    ]


# ------------------------------------------------------------------ text ----


def test_text_sends_a_text_block_to_events(capture_send):
    sent = capture_send(lambda v: v.text("hello"))
    assert sent["endpoint"] == "events"
    assert block(sent) == {"content": "hello", "type": "text"}


def test_text_append_switches_endpoint_to_update(capture_send):
    sent = capture_send(lambda v: v.text("more", win="w1", append=True))
    assert sent["endpoint"] == "update"
    assert sent["payload"]["win"] == "w1"


def test_text_routes_win_env_and_opts(capture_send):
    sent = capture_send(lambda v: v.text("hi", win="w1", env="e1", opts={"title": "T"}))
    assert sent["payload"]["win"] == "w1"
    assert sent["payload"]["eid"] == "e1"
    assert sent["payload"]["opts"] == {"title": "T"}


def test_text_defaults_opts_to_an_empty_dict(capture_send):
    sent = capture_send(lambda v: v.text("hi"))
    assert sent["payload"]["opts"] == {}
    assert sent["payload"]["win"] is None
    assert sent["payload"]["eid"] is None


def test_text_leaves_the_callers_opts_untouched(capture_send):
    """A numeric title is cast to a string; that must not rewrite the caller's dict."""
    opts = {"title": 5}
    sent = capture_send(lambda v: v.text("hi", opts=opts))
    assert opts == {"title": 5}
    assert sent["payload"]["opts"]["title"] == "5"


def test_text_passes_an_unrecognized_opt_through(capture_send):
    """``_assert_opts`` type-checks the opts it knows; it does not gate keys."""
    sent = capture_send(lambda v: v.text("hi", opts={"not_an_opt": 1}))
    assert sent["payload"]["opts"]["not_an_opt"] == 1


@requires_assertions
def test_text_rejects_a_mistyped_known_opt(capture_send):
    with pytest.raises(AssertionError):
        capture_send(lambda v: v.text("hi", opts={"colormap": 7}))


@pytest.mark.parametrize("wrap", [bytes, bytearray, memoryview])
def test_text_decodes_utf8_buffers_to_a_string(capture_send, wrap):
    """bytes, bytearray and memoryview all decode, none renders as its repr."""
    sent = capture_send(lambda v: v.text(wrap("café".encode("utf-8"))))
    assert block(sent) == {"content": "café", "type": "text"}


def test_text_decodes_a_strided_byte_memoryview(capture_send):
    """A non-contiguous one-dimensional byte view still decodes its content."""
    view = memoryview(np.frombuffer(b"h.i.", dtype=np.uint8))[::2]
    sent = capture_send(lambda v: v.text(view))
    assert block(sent)["content"] == "hi"


def test_text_decodes_a_memoryview_cast_to_bytes(capture_send):
    view = memoryview(np.array([104, 105], dtype=np.uint8)).cast("B")
    sent = capture_send(lambda v: v.text(view))
    assert block(sent)["content"] == "hi"


def test_text_decodes_a_memoryview_over_a_bytearray(capture_send):
    sent = capture_send(lambda v: v.text(memoryview(bytearray(b"hi"))))
    assert block(sent)["content"] == "hi"


@pytest.mark.parametrize(
    "make_view",
    [
        pytest.param(lambda: memoryview(np.arange(3)), id="int64"),
        pytest.param(lambda: memoryview(np.array([1.5])), id="float64"),
        pytest.param(lambda: memoryview(np.array([1, 2], dtype=np.int16)), id="int16"),
        pytest.param(lambda: memoryview(np.zeros((2, 3), np.uint8)), id="two_d_bytes"),
    ],
)
def test_text_rejects_a_memoryview_over_non_byte_data(offline_client, make_view):
    """Decoding raw memory would print control characters, so it is refused."""
    with pytest.raises(TypeError, match="memoryview"):
        offline_client.text(make_view())


def test_text_coerces_a_numpy_array_to_its_str_form(capture_send):
    sent = capture_send(lambda v: v.text(np.array([1, 2, 3])))
    assert block(sent)["content"] == "[1 2 3]"


@pytest.mark.parametrize(
    "value,expected",
    [
        pytest.param(42, "42", id="int"),
        pytest.param(3.5, "3.5", id="float"),
        pytest.param(True, "True", id="bool"),
        pytest.param(None, "None", id="none"),
        pytest.param([1, 2, 3], "[1, 2, 3]", id="list"),
    ],
)
def test_text_coerces_non_string_input_to_str(capture_send, value, expected):
    """Values that happen to JSON-serialize still go through str() for a
    stable content type on the wire."""
    sent = capture_send(lambda v: v.text(value))
    assert block(sent)["content"] == expected


# ------------------------------------------------------------ properties ----


def test_properties_wraps_the_rows_verbatim(capture_send):
    rows = [
        {"type": "text", "name": "Text input", "value": "initial"},
        {"type": "number", "name": "Number input", "value": "12"},
        {"type": "button", "name": "Button", "value": "Start"},
        {"type": "checkbox", "name": "Checkbox", "value": True},
        {"type": "select", "name": "Select", "value": 1, "values": ["R", "G", "B"]},
    ]
    sent = capture_send(lambda v: v.properties(rows))
    assert sent["endpoint"] == "events"
    assert block(sent)["type"] == "properties"
    assert block(sent)["content"] == rows


def test_properties_does_not_validate_the_rows(capture_send):
    """Pinned: no type checking, so a malformed row reaches the browser."""
    sent = capture_send(lambda v: v.properties([{"type": "bogus", "value": object}]))
    assert block(sent)["content"][0]["type"] == "bogus"


def test_properties_routes_win_and_env(capture_send):
    sent = capture_send(lambda v: v.properties([], win="w1", env="e1"))
    assert sent["payload"]["win"] == "w1"
    assert sent["payload"]["eid"] == "e1"


# ----------------------------------------------------------------- table ----


def test_table_sends_headers_and_rows_as_a_native_pane(capture_send):
    """The pane carries structured data, not a rendered HTML string."""
    sent = capture_send(lambda v: v.table([[1, 2], [3, 4]], headers=["a", "b"]))
    assert block(sent)["type"] == "table"
    assert block(sent)["content"] == {
        "headers": ["a", "b"],
        "rows": [[1, 2], [3, 4]],
    }


def test_table_passes_markup_through_as_data(capture_send):
    """Cells are data, so markup is carried verbatim rather than escaped.

    The old HTML table escaped on the way out because it built the markup
    itself. Escaping now belongs to the frontend that renders the pane, and
    doing it here as well would double-escape every angle bracket.
    """
    sent = capture_send(
        lambda v: v.table([["<script>x</script>"]], headers=["<b>h</b>"])
    )
    assert block(sent)["content"] == {
        "headers": ["<b>h</b>"],
        "rows": [["<script>x</script>"]],
    }


def test_table_accepts_an_empty_body(capture_send):
    """Headers alone build a table with no rows."""
    sent = capture_send(lambda v: v.table([], headers=["a"]))
    assert block(sent)["content"] == {"headers": ["a"], "rows": []}


def test_table_normalizes_tuple_rows_to_lists(capture_send):
    sent = capture_send(lambda v: v.table([("x", "y")], headers=["a", "b"]))
    assert block(sent)["content"]["rows"] == [["x", "y"]]


def test_table_derives_headers_from_dict_rows(capture_send):
    """A list of dicts needs no headers -- the first row's keys supply them."""
    sent = capture_send(lambda v: v.table([{"a": 1, "b": 2}, {"a": 3, "b": 4}]))
    assert block(sent)["content"] == {
        "headers": ["a", "b"],
        "rows": [[1, 2], [3, 4]],
    }


def test_table_headers_select_and_order_dict_columns(capture_send):
    """Explicit headers reorder the dict columns and drop the rest."""
    sent = capture_send(
        lambda v: v.table([{"a": 1, "b": 2, "c": 3}], headers=["c", "a"])
    )
    assert block(sent)["content"]["rows"] == [[3, 1]]


def test_table_fills_missing_dict_keys_with_blanks(capture_send):
    sent = capture_send(lambda v: v.table([{"a": 1}, {"b": 2}], headers=["a", "b"]))
    assert block(sent)["content"]["rows"] == [[1, ""], ["", 2]]


def test_table_coerces_numpy_cells_to_native_types(capture_send):
    """numpy scalars are not JSON-serializable, so they are unwrapped here."""
    sent = capture_send(
        lambda v: v.table([[np.int64(1), np.float32(2.5)]], headers=["a", "b"])
    )
    rows = block(sent)["content"]["rows"]
    assert rows == [[1, 2.5]]
    assert [type(cell) for cell in rows[0]] == [int, float]


def test_table_accepts_1d_numpy_rows(capture_send):
    """A list of 1-D arrays is the same data as the 2-D array it came from."""
    sent = capture_send(
        lambda v: v.table([np.array([1, 2]), np.array([3, 4])], headers=["a", "b"])
    )
    rows = block(sent)["content"]["rows"]
    assert rows == [[1, 2], [3, 4]]
    assert [type(cell) for cell in rows[0]] == [int, int]


def test_table_accepts_the_rows_of_a_2d_array(capture_send):
    """Iterating a 2-D array yields 1-D arrays; list(arr) must still work."""
    array = np.array([[1.5, 2.0], [3.0, 4.0]])
    as_array = capture_send(lambda v: v.table(array, headers=["a", "b"]))
    as_rows = capture_send(lambda v: v.table(list(array), headers=["a", "b"]))
    assert block(as_rows)["content"] == block(as_array)["content"]


def test_table_rejects_rows_that_are_not_one_dimensional(capture_send):
    """Only 1-D array rows are unwrapped; a nested array is still an error."""
    with pytest.raises(AssertionError, match="1-D numpy array"):
        capture_send(lambda v: v.table([np.array([[1, 2]])], headers=["a", "b"]))


def test_table_unwraps_zero_dim_numpy_cells(capture_send):
    sent = capture_send(
        lambda v: v.table(
            [
                [
                    np.array(0.5),
                    np.array(7),
                    np.array(True),
                    np.ma.masked,
                    np.longdouble(1.25),
                ]
            ],
            headers=[np.array("loss"), "step", "ok", "missing", "wide"],
        )
    )
    content = block(sent)["content"]
    assert content["headers"] == ["loss", "step", "ok", "missing", "wide"]
    assert content["rows"] == [[0.5, 7, True, None, 1.25]]
    assert [type(cell) for cell in content["rows"][0]] == [
        float,
        int,
        bool,
        type(None),
        float,
    ]
    json.dumps(sent["payload"])


def test_table_accepts_2d_torch_tensor_and_tensor_headers(capture_send):
    torch = pytest.importorskip("torch")
    weights = torch.tensor([[1.0, 2.5], [3.0, 4.5]], requires_grad=True)
    sent = capture_send(lambda v: v.table(weights, headers=torch.tensor([0, 1])))
    content = block(sent)["content"]
    assert content == {"headers": [0, 1], "rows": [[1.0, 2.5], [3.0, 4.5]]}
    json.dumps(sent["payload"])


def test_table_accepts_1d_torch_tensor_rows(capture_send):
    torch = pytest.importorskip("torch")
    matrix = torch.tensor([[1.5, 2.0], [3.0, 4.0]], dtype=torch.bfloat16)
    as_tensor = capture_send(lambda v: v.table(matrix, headers=["a", "b"]))
    as_rows = capture_send(lambda v: v.table(list(matrix), headers=["a", "b"]))
    assert block(as_rows)["content"] == block(as_tensor)["content"]
    assert block(as_rows)["content"]["rows"] == [[1.5, 2.0], [3.0, 4.0]]


def test_table_unwraps_scalar_torch_cells_in_lists_and_dicts(capture_send):
    torch = pytest.importorskip("torch")
    loss = (torch.ones(2, requires_grad=True) * 0.25).sum()
    row_sent = capture_send(
        lambda v: v.table(
            [["resnet", loss, torch.tensor(7), torch.tensor(True)]],
            headers=["model", "loss", "epoch", "best"],
        )
    )
    rows = block(row_sent)["content"]["rows"]
    assert rows == [["resnet", 0.5, 7, True]]
    assert [type(cell) for cell in rows[0]] == [str, float, int, bool]
    json.dumps(row_sent["payload"])

    dict_sent = capture_send(
        lambda v: v.table(
            [{"loss": loss, "lr": torch.tensor(0.25, dtype=torch.bfloat16)}]
        )
    )
    assert block(dict_sent)["content"] == {
        "headers": ["loss", "lr"],
        "rows": [[0.5, 0.25]],
    }
    json.dumps(dict_sent["payload"])


@requires_assertions
def test_table_rejects_bad_torch_tensor_dimensions(capture_send):
    torch = pytest.importorskip("torch")
    with pytest.raises(AssertionError, match="2-dimensional"):
        capture_send(lambda v: v.table(torch.tensor([1, 2]), headers=["a", "b"]))
    with pytest.raises(AssertionError, match="1-dimensional"):
        capture_send(lambda v: v.table([[1, 2]], headers=torch.tensor([[0, 1]])))
    with pytest.raises(AssertionError, match="1-D tensor"):
        capture_send(lambda v: v.table([torch.tensor([[1, 2]])], headers=["a", "b"]))


def test_table_accepts_sparse_torch_tensors(capture_send):
    torch = pytest.importorskip("torch")
    sparse_data = torch.tensor([[1.0, 0.0], [0.0, 2.0]]).to_sparse()
    sparse_headers = torch.tensor([0, 1]).to_sparse()
    sent = capture_send(lambda v: v.table(sparse_data, headers=sparse_headers))
    assert block(sent)["content"] == {
        "headers": [0, 1],
        "rows": [[1.0, 0.0], [0.0, 2.0]],
    }

    sparse_rows = [
        torch.tensor([1.0, 0.0]).to_sparse(),
        torch.tensor([0.0, 2.0]).to_sparse(),
    ]
    row_sent = capture_send(lambda v: v.table(sparse_rows, headers=["a", "b"]))
    assert block(row_sent)["content"]["rows"] == [[1.0, 0.0], [0.0, 2.0]]


@pytest.mark.skipif(
    np.finfo(np.longdouble).max <= np.finfo(np.float64).max,
    reason="longdouble is no wider than float64 on this platform",
)
def test_table_preserves_out_of_float_range_longdouble_as_string(capture_send):
    huge = np.longdouble("1e400")
    tiny = np.longdouble("1e-400")
    sent = capture_send(lambda v: v.table([[huge, tiny]], headers=["huge", "tiny"]))
    rows = block(sent)["content"]["rows"]
    assert rows == [[str(huge), str(tiny)]]
    assert all(type(cell) is str for cell in rows[0])
    json.dumps(sent["payload"])


@pytest.mark.parametrize("method", ["table", "html_table"])
def test_tables_preserve_numpy_datetime_and_timedelta_as_strings(capture_send, method):
    ts_ns = np.datetime64("2026-01-01T00:00:00.000000001", "ns")
    td_ns = np.timedelta64(123456789, "ns")

    scalar_sent = capture_send(
        lambda v: getattr(v, method)(
            [[ts_ns, np.array(ts_ns), td_ns, np.array(td_ns)]],
            headers=["ts", "ts0d", "td", "td0d"],
        )
    )
    array_sent = capture_send(
        lambda v: getattr(v, method)(
            np.array([[ts_ns]], dtype="datetime64[ns]"),
            headers=np.array([td_ns], dtype="timedelta64[ns]"),
        )
    )
    row_sent = capture_send(
        lambda v: getattr(v, method)(
            [np.array([ts_ns], dtype="datetime64[ns]")],
            headers=["ts"],
        )
    )

    expected_ts = str(ts_ns)
    expected_td = str(td_ns)
    if method == "table":
        rows = block(scalar_sent)["content"]["rows"]
        assert rows == [[expected_ts, expected_ts, expected_td, expected_td]]
        assert all(type(cell) is str for cell in rows[0])
        assert block(array_sent)["content"] == {
            "headers": [expected_td],
            "rows": [[expected_ts]],
        }
        assert block(row_sent)["content"]["rows"] == [[expected_ts]]
        json.dumps(scalar_sent["payload"])
        json.dumps(array_sent["payload"])
    else:
        scalar_html = block(scalar_sent)["content"]
        assert f"<td>{expected_ts}</td>" in scalar_html
        assert f"<td>{expected_td}</td>" in scalar_html
        array_html = block(array_sent)["content"]
        assert f"<th>{expected_td}</th>" in array_html
        assert f"<td>{expected_ts}</td>" in array_html
        assert f"<td>{expected_ts}</td>" in block(row_sent)["content"]


def test_table_preserves_dict_lookup_with_numpy_date_headers(capture_send):
    import datetime

    day = datetime.date(2026, 1, 1)
    sent = capture_send(
        lambda v: v.table(
            [{day: "kept"}],
            headers=np.array(["2026-01-01"], dtype="datetime64[D]"),
        )
    )
    assert block(sent)["content"] == {
        "headers": ["2026-01-01"],
        "rows": [["kept"]],
    }


@pytest.mark.parametrize("method", ["table", "html_table"])
@pytest.mark.parametrize(
    "headers",
    [
        np.array(["2026-01-01T00:00:00.000000001"], dtype="datetime64[ns]"),
        np.array([123456789], dtype="timedelta64[ns]"),
    ],
    ids=["datetime64_ns", "timedelta64_ns"],
)
def test_tables_preserve_dict_lookup_with_ns_temporal_headers(
    capture_send, method, headers
):
    sent = capture_send(
        lambda v: getattr(v, method)(
            [{headers.tolist()[0]: "kept"}],
            headers=headers,
        )
    )
    expected_header = str(headers[0])
    if method == "table":
        assert block(sent)["content"] == {
            "headers": [expected_header],
            "rows": [["kept"]],
        }
    else:
        html = block(sent)["content"]
        assert f"<th>{expected_header}</th>" in html
        assert "<td>kept</td>" in html


@pytest.mark.parametrize("method", ["table", "html_table"])
def test_tables_preserve_legacy_numpy_temporal_display(capture_send, method):
    nat_array = np.array([["NaT", "2026-01-01T12:30:00"]], dtype="datetime64[s]")
    nat_ns = np.array([["NaT"]], dtype="datetime64[ns]")
    td_s = np.array([[90]], dtype="timedelta64[s]")
    sent_s = capture_send(
        lambda v: getattr(v, method)(nat_array, headers=["missing", "stamp"])
    )
    sent_ns = capture_send(lambda v: getattr(v, method)(nat_ns, headers=["ns"]))
    sent_td = capture_send(lambda v: getattr(v, method)(td_s, headers=["elapsed"]))

    if method == "table":
        assert block(sent_s)["content"]["rows"] == [[None, "2026-01-01 12:30:00"]]
        assert block(sent_ns)["content"]["rows"] == [[None]]
        assert block(sent_td)["content"]["rows"] == [["0:01:30"]]
    else:
        html_s = block(sent_s)["content"]
        assert "<td>2026-01-01 12:30:00</td>" in html_s
        assert "<td>None</td>" in html_s
        assert "<td>None</td>" in block(sent_ns)["content"]
        assert "<td>0:01:30</td>" in block(sent_td)["content"]


def test_table_does_not_mutate_caller_opts(capture_send):
    caller_opts = {"title": "leaderboard"}
    sent = capture_send(
        lambda v: v.table([[1, 2]], headers=["a", "b"], opts=caller_opts)
    )
    assert sent["payload"]["opts"]["editable"] is True
    assert caller_opts == {"title": "leaderboard"}


# ------------------------------------------------------------ html_table ----


def test_html_table_renders_headers_and_rows_as_html(capture_send):
    sent = capture_send(lambda v: v.html_table([[1, 2], [3, 4]], ["a", "b"]))
    html = block(sent)["content"]
    assert block(sent)["type"] == "text"
    assert "<th>a</th><th>b</th>" in html
    assert "<tr><td>1</td><td>2</td></tr>" in html
    assert "<tr><td>3</td><td>4</td></tr>" in html
    assert "class='visdom-table'" in html


def test_html_table_escapes_markup_in_cells_and_headers(capture_send):
    """This one builds the markup itself, so it must escape on the way out."""
    sent = capture_send(lambda v: v.html_table([["<script>x</script>"]], ["<b>h</b>"]))
    html = block(sent)["content"]
    assert "&lt;b&gt;h&lt;/b&gt;" in html
    assert "<script>" not in html


def test_html_table_accepts_an_empty_body(capture_send):
    sent = capture_send(lambda v: v.html_table([], ["a"]))
    assert "<tbody></tbody>" in block(sent)["content"]


def test_html_table_accepts_1d_numpy_rows(capture_send):
    """html_table shares the normalisation, so it takes the same shapes."""
    sent = capture_send(
        lambda v: v.html_table([np.array([1, 2]), np.array([3, 4])], ["a", "b"])
    )
    html = block(sent)["content"]
    assert "<tr><td>1</td><td>2</td></tr>" in html
    assert "<tr><td>3</td><td>4</td></tr>" in html


def test_html_table_accepts_tuple_rows(capture_send):
    sent = capture_send(lambda v: v.html_table([("x", "y")], ["a", "b"]))
    assert "<td>x</td><td>y</td>" in block(sent)["content"]


def test_html_table_accepts_torch_tensors_and_scalar_cells(capture_send):
    torch = pytest.importorskip("torch")
    matrix_sent = capture_send(
        lambda v: v.html_table(torch.tensor([[1, 2], [3, 4]]), ["a", "b"])
    )
    html = block(matrix_sent)["content"]
    assert "<tr><td>1</td><td>2</td></tr>" in html
    assert "<tr><td>3</td><td>4</td></tr>" in html

    scalar_sent = capture_send(
        lambda v: v.html_table(
            [["epoch 1", torch.tensor(0.5, requires_grad=True)]],
            ["step", "loss"],
        )
    )
    scalar_html = block(scalar_sent)["content"]
    assert "<tr><td>epoch 1</td><td>0.5</td></tr>" in scalar_html
    assert "tensor(" not in scalar_html


@pytest.mark.parametrize("method", ["table", "html_table"])
def test_tables_accept_quantized_torch_tensors(capture_send, method):
    torch = pytest.importorskip("torch")
    quantized = torch.quantize_per_tensor(
        torch.tensor([[1.0, 2.0], [3.0, 4.0]]),
        scale=0.5,
        zero_point=0,
        dtype=torch.quint8,
    )
    q_headers = torch.quantize_per_tensor(
        torch.tensor([0.5, 1.5]),
        scale=0.5,
        zero_point=0,
        dtype=torch.quint8,
    )
    q_scalar = torch.quantize_per_tensor(
        torch.tensor(2.5),
        scale=0.5,
        zero_point=0,
        dtype=torch.quint8,
    )

    matrix_sent = capture_send(
        lambda v: getattr(v, method)(quantized, headers=q_headers)
    )
    rows_sent = capture_send(
        lambda v: getattr(v, method)(list(quantized), headers=["a", "b"])
    )
    scalar_sent = capture_send(
        lambda v: getattr(v, method)([["q", q_scalar]], headers=["k", "v"])
    )

    if method == "table":
        assert block(matrix_sent)["content"] == {
            "headers": [0.5, 1.5],
            "rows": [[1.0, 2.0], [3.0, 4.0]],
        }
        assert block(rows_sent)["content"]["rows"] == [[1.0, 2.0], [3.0, 4.0]]
        assert block(scalar_sent)["content"]["rows"] == [["q", 2.5]]
    else:
        matrix_html = block(matrix_sent)["content"]
        assert "<th>0.5</th><th>1.5</th>" in matrix_html
        assert "<tr><td>1.0</td><td>2.0</td></tr>" in matrix_html
        assert "<tr><td>3.0</td><td>4.0</td></tr>" in matrix_html
        assert "<tr><td>1.0</td><td>2.0</td></tr>" in block(rows_sent)["content"]
        assert "<tr><td>q</td><td>2.5</td></tr>" in block(scalar_sent)["content"]


@requires_assertions
@pytest.mark.parametrize(
    "data,headers",
    [
        ([["x"]], "a"),
        ("x", ["a"]),
        (["x"], ["a"]),
        ([["x"]], ["a", "b"]),
        ([["x"]], None),
        ([], None),
        ([{"a": 1}, ["b"]], None),
    ],
    ids=[
        "headers_not_list",
        "data_not_list",
        "row_not_sequence",
        "width_mismatch",
        "list_rows_without_headers",
        "neither_data_nor_headers",
        "mixed_dict_and_list_rows",
    ],
)
def test_table_rejects_malformed_input(capture_send, data, headers):
    with pytest.raises(AssertionError):
        capture_send(lambda v: v.table(data, headers=headers))


@pytest.mark.parametrize(
    "headers,data",
    [
        ("a", [["x"]]),
        (["a"], "x"),
        (["a"], ["x"]),
        (["a", "b"], [["x"]]),
    ],
    ids=["headers_not_list", "data_not_list", "row_not_sequence", "width_mismatch"],
)
def test_html_table_rejects_malformed_input(capture_send, headers, data):
    with pytest.raises(AssertionError):
        capture_send(lambda v: v.html_table(data, headers))


# -------------------------------------------------------- learning_curve ----


def test_learning_curve_stacks_metrics_into_one_plot(capture_send):
    sent = capture_send(
        lambda v: v.learning_curve({"train": [1.0, 0.8], "val": [1.1, 0.9]})
    )
    traces = sent["payload"]["data"]
    assert len(traces) == 2
    assert [t["name"] for t in traces] == ["train", "val"]
    assert traces[0]["y"] == [1.0, 0.8]
    assert traces[0]["x"] == [0, 1]


def test_learning_curve_defaults_its_labels(capture_send):
    sent = capture_send(lambda v: v.learning_curve({"loss": [1.0]}))
    layout = sent["payload"]["layout"]
    assert layout["title"] == {"text": "Learning Curve"}
    assert layout["xaxis"]["title"] == {"text": "step"}
    assert layout["yaxis"]["title"] == {"text": "metric"}


def test_learning_curve_honours_a_supplied_step(capture_send):
    sent = capture_send(lambda v: v.learning_curve({"loss": [1.0, 0.5]}, step=[10, 20]))
    assert sent["payload"]["data"][0]["x"] == [10, 20]


def test_learning_curve_promotes_scalars_to_one_point(capture_send):
    sent = capture_send(lambda v: v.learning_curve({"loss": 0.5}, step=3))
    assert sent["payload"]["data"][0]["y"] == [0.5]
    assert sent["payload"]["data"][0]["x"] == [3]


def test_learning_curve_masked_value_is_sent_as_a_gap(capture_send):
    loss = np.ma.array([1.0, 999.0, 0.5], mask=[False, True, False])
    sent = capture_send(
        lambda v: v.learning_curve({"train": loss, "val": [1.5, 1.2, 1.0]})
    )
    train, val = sent["payload"]["data"]
    assert train["y"] == [1.0, None, 0.5]
    assert val["y"] == [1.5, 1.2, 1.0]


def test_learning_curve_masked_step_is_sent_as_a_gap(capture_send):
    step = np.ma.array([1, 999, 3], mask=[False, True, False])
    sent = capture_send(lambda v: v.learning_curve({"loss": [1.0, 0.8, 0.5]}, step))
    assert sent["payload"]["data"][0]["x"] == [1, None, 3]


def test_learning_curve_append_keeps_a_masked_value_hidden(capture_send):
    loss = np.ma.array([1.0, 999.0], mask=[False, True])
    sent = capture_send(
        lambda v: v.learning_curve({"loss": loss}, [1, 2], win="w", update="append")
    )
    assert sent["endpoint"] == "update"
    assert sent["payload"]["append"] is True
    assert sent["payload"]["data"][0]["y"] == [1.0, None]


def test_learning_curve_legend_defaults_to_the_metric_names(capture_send):
    sent = capture_send(lambda v: v.learning_curve({"a": [1], "b": [2]}))
    assert [t["name"] for t in sent["payload"]["data"]] == ["a", "b"]


def test_learning_curve_sends_one_named_update_per_metric(offline_client):
    """An update fans out so mapping order cannot swap traces."""
    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"a": [1.0], "b": [2.0]}, step=[1], win="w1", update="append"
        )

    updates = sends_to(send, "update")
    assert len(updates) == 2
    assert [m["name"] for m in updates] == ["a", "b"]
    assert all(m["win"] == "w1" for m in updates)


@pytest.mark.parametrize("update", ["append", "replace"])
@pytest.mark.parametrize(
    "opts, key, expected",
    [
        (
            {"linecolor": np.array([[0, 0, 255], [255, 0, 0]])},
            "color",
            ["#0000ff", "#ff0000"],
        ),
        ({"dash": np.array(["solid", "dash"])}, "dash", ["solid", "dash"]),
    ],
    ids=["linecolor", "dash"],
)
def test_learning_curve_updates_keep_line_styles(
    offline_client, update, opts, key, expected
):
    metrics = {"train": 0.8, "val": 0.9}
    with patch.object(offline_client, "_send", return_value="loss") as send:
        offline_client.learning_curve(metrics, step=1, win="loss", opts=opts)
        offline_client.learning_curve(
            metrics, step=2, win="loss", opts=opts, update=update
        )

    (created,) = sends_to(send, "events")
    updates = sends_to(send, "update")
    assert [msg["name"] for msg in updates] == ["train", "val"]
    assert [trace["line"][key] for trace in created["data"]] == expected
    assert [msg["data"][0]["line"][key] for msg in updates] == expected


@pytest.mark.parametrize("update", ["append", "replace"])
def test_learning_curve_update_keeps_the_window_title_and_labels(
    offline_client, update
):
    """The defaults are for new windows; an update must not rename the pane."""
    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"a": [1.0], "b": [2.0]}, step=[2], win="w1", update=update
        )

    for msg in sends_to(send, "update"):
        # Defaults may go in opts for an older server, but only as create-only
        # keys, which a server drops when the window is already there.
        defaults = {"title", "xlabel", "ylabel"} & set(msg["opts"])
        assert defaults <= set(msg.get("opts_create", ()))
        assert msg["layout"] == {}


def test_learning_curve_append_to_a_missing_window_creates_it_with_defaults(
    offline_client,
):
    exists = patch.object(offline_client, "win_exists", side_effect=[False, True])
    with exists as win_exists:
        with patch.object(offline_client, "_send", return_value="w1") as send:
            offline_client.learning_curve(
                {"a": [1.0], "b": [2.0]}, step=[1], win="w1", update="append"
            )

    # One check per metric, as line() does; learning_curve adds none.
    assert win_exists.call_count == 2
    (created,) = sends_to(send, "events")
    assert created["win"] == "w1"
    assert created["opts"]["title"] == "Learning Curve"
    assert created["layout"]["xaxis"]["title"] == {"text": "step"}
    assert created["layout"]["yaxis"]["title"] == {"text": "metric"}
    (appended,) = sends_to(send, "update")
    assert appended["name"] == "b"
    assert "title" not in appended["opts"]


def test_learning_curve_append_to_an_existing_window_sends_no_defaults(
    offline_client,
):
    with patch.object(offline_client, "win_exists", return_value=True) as win_exists:
        with patch.object(offline_client, "_send", return_value="w1") as send:
            offline_client.learning_curve(
                {"a": [1.0]}, step=[2], win="w1", update="append"
            )

    assert win_exists.call_count == 1
    (msg,) = sends_to(send, "update")
    assert not {"title", "xlabel", "ylabel", "_create_defaults"} & set(msg["opts"])
    assert msg["layout"] == {}
    # Used only if the window is closed before the append lands.
    assert msg["opts_create"] == {
        "title": "Learning Curve",
        "xlabel": "step",
        "ylabel": "metric",
    }
    assert msg["layout_create"]["title"] == {"text": "Learning Curve"}


@pytest.mark.parametrize("exists", [None, True])
def test_learning_curve_append_says_how_to_create_the_window(offline_client, exists):
    """An unknown probe, or a window closed after it, can still be created."""
    with patch.object(offline_client, "win_exists", return_value=exists):
        with patch.object(offline_client, "_send", return_value="w1") as send:
            offline_client.learning_curve(
                {"a": [1.0]}, step=[2], win="w1", update="append"
            )

    (msg,) = sends_to(send, "update")
    assert msg["opts_create"]["title"] == "Learning Curve"
    assert msg["layout_create"]["xaxis"]["title"] == {"text": "step"}
    assert msg["layout_create"]["yaxis"]["title"] == {"text": "metric"}
    # Only a window known to exist keeps the defaults out of opts.
    assert ("title" in msg["opts"]) == (exists is None)


def test_line_append_after_an_unknown_probe_sends_layout_create(offline_client):
    with patch.object(offline_client, "win_exists", return_value=None):
        with patch.object(offline_client, "_send", return_value="w1") as send:
            offline_client.line(
                Y=[1.0], X=[1], win="w1", update="append", opts={"title": "t"}
            )

    (msg,) = sends_to(send, "update")
    assert msg["layout_create"]["title"] == {"text": "t"}
    assert "opts_create" not in msg


def test_line_append_to_an_existing_window_is_unchanged(offline_client):
    """Without learning-curve defaults, a confirmed append sends what dev did."""
    with patch.object(offline_client, "win_exists", return_value=True):
        with patch.object(offline_client, "_send", return_value="w1") as send:
            offline_client.line(
                Y=[1.0], X=[1], win="w1", update="append", opts={"title": "t"}
            )

    (msg,) = sends_to(send, "update")
    assert "layout_create" not in msg and "opts_create" not in msg


def test_learning_curve_with_every_default_given_still_sends_its_layout(
    offline_client,
):
    """Nothing to default, but the append may still have to create the window."""
    opts = {"title": "Loss", "xlabel": "epoch", "ylabel": "loss"}
    with patch.object(offline_client, "win_exists", return_value=True):
        with patch.object(offline_client, "_send", return_value="w1") as send:
            offline_client.learning_curve(
                {"a": [1.0]}, step=[2], win="w1", update="append", opts=opts
            )

    (msg,) = sends_to(send, "update")
    assert "opts_create" not in msg
    assert msg["layout_create"]["title"] == {"text": "Loss"}
    assert msg["layout_create"]["xaxis"]["title"] == {"text": "epoch"}


def test_learning_curve_in_offline_mode_logs_the_defaults(tmp_path):
    import visdom

    log = tmp_path / "offline.log"
    viz = visdom.Visdom(offline=True, log_to_filename=str(log))
    with patch.object(viz, "win_exists") as win_exists:
        viz.learning_curve({"a": [1.0]}, step=[1], win="w1")
        viz.learning_curve({"a": [0.5]}, step=[2], win="w2", update="append")

    win_exists.assert_not_called()
    (_, created), (_, appended) = [
        json.loads(line) for line in log.read_text().splitlines()
    ]
    assert created["opts"]["title"] == "Learning Curve"
    assert created["layout"]["xaxis"]["title"] == {"text": "step"}
    assert created["layout"]["yaxis"]["title"] == {"text": "metric"}
    # Replaying the append to a missing window still builds the full layout.
    assert appended["opts"]["title"] == "Learning Curve"
    assert appended["opts_create"]["title"] == "Learning Curve"
    assert appended["layout_create"]["title"] == {"text": "Learning Curve"}
    assert appended["layout_create"]["xaxis"]["title"] == {"text": "step"}
    assert appended["layout_create"]["yaxis"]["title"] == {"text": "metric"}


def test_learning_curve_append_without_preflight_marks_its_defaults_create_only(
    offline_client,
):
    """The server may create the window from this append; only then are they used.

    They go in opts as well, so a server that doesn't read opts_create still
    names the pane it creates.
    """
    offline_client.use_preflight_checks = False
    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"a": [1.0]}, step=[1], win="w1", update="append", opts={"xlabel": "epoch"}
        )

    (msg,) = sends_to(send, "update")
    assert "_create_defaults" not in msg["opts"]
    assert msg["opts"]["title"] == "Learning Curve"
    assert msg["opts"]["xlabel"] == "epoch"
    assert msg["opts"]["ylabel"] == "metric"
    assert msg["opts_create"] == {"title": "Learning Curve", "ylabel": "metric"}
    assert msg["layout"] == {}
    assert msg["layout_create"]["title"] == {"text": "Learning Curve"}
    assert msg["layout_create"]["xaxis"]["title"] == {"text": "epoch"}
    assert msg["layout_create"]["yaxis"]["title"] == {"text": "metric"}


def test_learning_curve_update_sends_opts_the_caller_passed(offline_client):
    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve(
            {"a": [1.0]}, step=[2], win="w1", update="append", opts={"title": "Loss"}
        )

    (msg,) = sends_to(send, "update")
    assert msg["opts"]["title"] == "Loss"


def test_learning_curve_remove_deletes_the_named_trace(offline_client):
    with patch.object(offline_client, "_send", return_value="w1") as send:
        offline_client.learning_curve({"a": [1.0]}, win="w1", update="remove")

    (removal,) = sends_to(send, "update")
    assert removal["name"] == "a"
    assert removal["delete"] is True
    assert removal["data"] == []


@requires_assertions
@pytest.mark.parametrize(
    "kwargs",
    [
        {"metrics": {}},
        {"metrics": {"a": []}},
        {"metrics": {"a": [1, 2], "b": [1]}},
        {"metrics": {"a": [1, 2]}, "step": [1]},
        {"metrics": {"a": [1]}, "update": "append"},
        {"metrics": {"a": [1]}, "opts": {"legend": "notalist"}},
    ],
    ids=[
        "empty",
        "empty_series",
        "ragged",
        "step_mismatch",
        "append_no_step",
        "legend",
    ],
)
def test_learning_curve_rejects_malformed_input(capture_send, kwargs):
    with pytest.raises(AssertionError):
        capture_send(lambda v: v.learning_curve(**kwargs))


# ----------------------------------------------------- update_window_opts ----


def test_update_window_opts_sends_layout_without_content(capture_send):
    sent = capture_send(
        lambda v: v.update_window_opts("w1", {"title": "T", "xlabel": "x"})
    )
    assert sent["endpoint"] == "update"
    assert "data" not in sent["payload"]
    assert sent["payload"]["win"] == "w1"
    assert sent["payload"]["opts"]["title"] == "T"
    assert sent["payload"]["layout"]["title"] == {"text": "T"}
    assert sent["payload"]["layout"]["xaxis"]["title"] == {"text": "x"}


def test_update_window_opts_sends_3d_axes_under_scene(capture_send):
    """A 3D window keeps its axes in ``scene``, so they are sent there too."""
    sent = capture_send(
        lambda v: v.update_window_opts("w1", {"xtick": False, "zlabel": "depth"})
    )
    scene = sent["payload"]["layout"]["scene"]
    assert scene["xaxis"]["showticklabels"] is False
    assert scene["zaxis"]["title"] == {"text": "depth"}
    assert "yaxis" not in scene


def test_update_window_opts_omits_scene_without_axis_opts(capture_send):
    """An empty scene would carry nothing, so none is sent."""
    sent = capture_send(lambda v: v.update_window_opts("w1", {"title": "T"}))
    assert "scene" not in sent["payload"]["layout"]


def test_update_window_opts_accepts_a_zero_tick_step(capture_send):
    """A zero step means automatic ticks, so it must not divide into nticks."""
    opts = {"xtickmin": 0, "xtickmax": 10, "xtickstep": 0}
    sent = capture_send(lambda v: v.update_window_opts("w1", opts))
    layout = sent["payload"]["layout"]
    assert layout["xaxis"]["dtick"] == 0
    assert layout["scene"]["xaxis"]["dtick"] == 0
    assert "nticks" not in layout["scene"]["xaxis"]


def test_update_window_opts_lets_layoutopts_remove_the_scene(capture_send):
    opts = {"title": "T", "layoutopts": {"plotly": {"scene": None}}}
    sent = capture_send(lambda v: v.update_window_opts("w1", opts))
    assert sent["payload"]["layout"]["title"] == {"text": "T"}
    assert "scene" not in sent["payload"]["layout"]


def test_update_window_opts_accepts_date_bounds(capture_send):
    """Date bounds are strings, so there is no span to divide into nticks."""
    opts = {
        "xtickmin": "2020-01-01",
        "xtickmax": "2020-12-31",
        "xtickstep": 86400000,
    }
    sent = capture_send(lambda v: v.update_window_opts("w1", opts))
    layout = sent["payload"]["layout"]
    for axis in (layout["xaxis"], layout["scene"]["xaxis"]):
        assert axis["range"] == ["2020-01-01", "2020-12-31"]
        assert axis["dtick"] == 86400000
        assert "nticks" not in axis


def test_update_window_opts_routes_env(capture_send):
    sent = capture_send(lambda v: v.update_window_opts("w1", {}, env="e1"))
    assert sent["payload"]["eid"] == "e1"


@pytest.mark.parametrize(
    "opts,expected",
    [
        ({}, {}),
        ({"legend": None}, {}),
        ({"tight_layout": None}, {}),
        ({"legend": None, "showlegend": False}, {"showlegend": False}),
        ({"tight_layout": None, "marginleft": 5}, {"margin": {"l": 5}}),
        ({"title": "Loss"}, {"title": {"text": "Loss"}}),
        (
            {"xlabel": "epoch"},
            {
                "xaxis": {"title": {"text": "epoch"}},
                "scene": {"xaxis": {"title": {"text": "epoch"}}},
            },
        ),
        ({"marginleft": 5}, {"margin": {"l": 5}}),
        ({"showlegend": False}, {"showlegend": False}),
        ({"legend": ["train", "val"]}, {"showlegend": True}),
        (
            {"tight_layout": True, "marginleft": 5},
            {
                "margin": {"l": 5, "r": 0, "t": 30, "b": 0},
                "xaxis": {"automargin": True},
                "yaxis": {"automargin": True},
            },
        ),
        (
            {"tight_layout": False},
            {
                "margin": {"l": 60, "r": 60, "t": 60, "b": 60},
                "xaxis": {"automargin": False},
                "yaxis": {"automargin": False},
            },
        ),
        (
            {"tight_layout": False, "xlabel": "epoch"},
            {
                "margin": {"l": 60, "r": 60, "t": 60, "b": 60},
                "xaxis": {"title": {"text": "epoch"}, "automargin": False},
                "yaxis": {"automargin": False},
                "scene": {"xaxis": {"title": {"text": "epoch"}}},
            },
        ),
        ({"layoutopts": {"plotly": {"xaxis": {}}}}, {"xaxis": {}}),
        ({"layoutopts": {"plotly": {"xaxis": {"range": None}}}}, {}),
        ({"xtickmin": 3}, {}),
        (
            {"layoutopts": {"plotly": {"showlegend": True, "margin": {"r": 7}}}},
            {"showlegend": True, "margin": {"r": 7}},
        ),
    ],
)
def test_update_window_opts_only_sends_requested_layout(capture_send, opts, expected):
    sent = capture_send(lambda v: v.update_window_opts("w1", opts))
    assert sent["payload"]["layout"] == expected


@pytest.mark.parametrize(
    "override",
    [{}, {"automargin": True}, {"automargin": "left+right"}],
)
def test_tight_layout_keeps_explicit_plotly_axis_settings(capture_send, override):
    opts = {"tight_layout": False, "layoutopts": {"plotly": {"xaxis": override}}}
    sent = capture_send(lambda v: v.update_window_opts("w1", opts))
    assert sent["payload"]["layout"]["xaxis"] == override
    assert sent["payload"]["layout"]["yaxis"] == {"automargin": False}


# ------------------------------------------------------------ embeddings ----

FEATURES = np.array([[0.0, 1.0], [1.0, 0.0], [0.5, 0.5]])
LABELS = [1, 2, 1]
TSNE_XY = np.array([[0.1, 0.2], [0.3, 0.4], [0.5, 0.6]])


def test_embeddings_sends_a_loading_pane_then_the_points(offline_client):
    calls = []
    with patch("visdom.do_tsne", return_value=TSNE_XY), patch.object(
        offline_client, "_send", side_effect=lambda m, **k: calls.append((m, k)) or "w"
    ):
        offline_client.embeddings(
            FEATURES, LABELS, opts={"register_embedding_events": False}
        )

    assert len(calls) == 2
    loading, points = calls[0][0], calls[1][0]
    assert loading["data"][0] == {"content": {"isLoading": True}, "type": "embeddings"}
    assert points["data"][0]["type"] == "embeddings"
    assert len(points["data"][0]["content"]["data"]) == 3


def test_embeddings_point_carries_group_label_and_index(offline_client):
    calls = []
    with patch("visdom.do_tsne", return_value=TSNE_XY), patch.object(
        offline_client, "_send", side_effect=lambda m, **k: calls.append(m) or "w"
    ):
        offline_client.embeddings(
            FEATURES, LABELS, opts={"register_embedding_events": False}
        )

    first = calls[1]["data"][0]["content"]["data"][0]
    assert first["idx"] == 0
    assert first["label"] == 1
    assert first["name"] == "Entity 0"
    assert first["group"] == 0


class _SeriesLike:
    """Looks items up by index, like a pandas Series, which CI does not install."""

    def __init__(self, values, index):
        self._values = values
        self._by_index = dict(zip(index, values))

    def __getitem__(self, key):
        return self._by_index[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __array__(self, dtype=None, copy=None):
        return np.array(self._values, dtype=dtype)


@pytest.mark.parametrize(
    "index",
    [
        pytest.param([2, 0, 1], id="shuffled"),
        pytest.param([7, 3, 5], id="split"),
    ],
)
def test_embeddings_reads_labels_by_position(offline_client, index):
    """Labels follow the row order, in the first plot and after a lasso."""
    offline_client.use_socket = True
    labels = _SeriesLike(["zebra", "ant", "cat"], index)
    with patch("visdom.do_tsne", return_value=TSNE_XY), patch.object(
        offline_client, "_send", return_value="w"
    ) as send:
        offline_client.embeddings(FEATURES, labels, env="e")
    points = send.call_args.args[0]["data"][0]["content"]["data"]
    assert [point["label"] for point in points] == ["zebra", "ant", "cat"]
    assert offline_client.win_data["w"]["labels"] is labels

    handler = offline_client.event_handlers[("e", "w")][0]
    with patch("visdom.do_tsne", return_value=TSNE_XY[:2]), patch.object(
        offline_client, "_send"
    ) as send:
        handler({"target": "w", "event_type": "RegionSelected", "selectedIdxs": [2, 1]})
    selected = send.call_args.args[0]["data"]["points"]
    assert [point["label"] for point in selected] == ["cat", "ant"]


def test_embeddings_lasso_uses_labels_edited_after_plotting(offline_client):
    """The lasso reads the caller's labels when it happens, not when plotted."""
    offline_client.use_socket = True
    labels = [1, 2, 1]
    with patch("visdom.do_tsne", return_value=TSNE_XY), patch.object(
        offline_client, "_send", return_value="w"
    ):
        offline_client.embeddings(FEATURES, labels, env="e")
    labels[0] = 2

    handler = offline_client.event_handlers[("e", "w")][0]
    with patch("visdom.do_tsne", return_value=TSNE_XY[:2]), patch.object(
        offline_client, "_send"
    ) as send:
        handler({"target": "w", "event_type": "RegionSelected", "selectedIdxs": [0, 2]})
    selected = send.call_args.args[0]["data"]["points"]
    assert [point["label"] for point in selected] == [2, 1]


def test_embeddings_reuses_the_win_id_from_the_loading_send(offline_client):
    with patch("visdom.do_tsne", return_value=TSNE_XY), patch.object(
        offline_client, "_send", return_value="assigned"
    ) as send:
        result = offline_client.embeddings(
            FEATURES, LABELS, opts={"register_embedding_events": False}
        )

    assert result == "assigned"
    assert send.call_args_list[1][0][0]["win"] == "assigned"


@requires_assertions
def test_embeddings_registers_events_by_default_and_needs_a_socket(offline_client):
    """Pinned: the default opt makes the offline case the failing one."""
    with patch("visdom.do_tsne", return_value=TSNE_XY), patch.object(
        offline_client, "_send", return_value="w"
    ) as send:
        with pytest.raises(AssertionError):
            offline_client.embeddings(FEATURES, LABELS)
    assert "data" in send.call_args.args[0]["data"][0]["content"]


@pytest.mark.parametrize("enabled", [True, False])
def test_refresh_embedding_replaces_only_its_builtin_callback(offline_client, enabled):
    offline_client.use_socket = True
    old, latest, user = Mock(), Mock(return_value="new preview"), Mock()
    options = dict(win="features", data_type="html")
    event = dict(
        target="features",
        eid=offline_client.env,
        event_type="EntitySelected",
        idx=1,
        entityId=1,
    )
    with patch("visdom.do_tsne", return_value=TSNE_XY), replies(
        offline_client, "features"
    ) as send:
        offline_client.embeddings(FEATURES, LABELS, data_getter=old, **options)
        offline_client.register_event_handler(user, "features")
        offline_client.embeddings(
            FEATURES,
            LABELS,
            env=offline_client.env,
            data_getter=latest,
            opts={"register_embedding_events": enabled},
            **options,
        )
        send.reset_mock()
        offline_client._handle_incoming_message(json.dumps(event))
        user.assert_called_once_with(event)
        old.assert_not_called()
        if enabled:
            latest.assert_called_once_with(1)
            send.assert_called_once()
            assert send.call_args.args[0]["data"]["selected"]["html"] == "new preview"
        else:
            latest.assert_not_called()
            send.assert_not_called()
            assert "features" not in offline_client.win_data


def test_embedding_handles_hover_before_publish_returns_and_cleans_up_on_failure(
    offline_client,
):
    offline_client.use_socket = True
    getter = Mock(return_value="preview")
    event = dict(
        target="w",
        eid=offline_client.env,
        event_type="EntitySelected",
        idx=0,
        entityId=0,
    )

    def send(message, endpoint):
        if endpoint == "events" and "data" in message["data"][0]["content"]:
            offline_client._handle_incoming_message(json.dumps(event))
            getter.assert_called_once_with(0)
            raise ConnectionError("publication response failed")
        return "w"

    with patch("visdom.do_tsne", return_value=TSNE_XY), replies(offline_client, "w"):
        offline_client.embeddings(FEATURES, LABELS, win="w")
    with patch("visdom.do_tsne", return_value=TSNE_XY), patch.object(
        offline_client, "_send", side_effect=send
    ):
        with pytest.raises(ConnectionError):
            offline_client.embeddings(
                FEATURES, LABELS, win="w", data_getter=getter, data_type="html"
            )
        offline_client._handle_incoming_message(json.dumps(event))
    getter.assert_called_once_with(0)
    assert "w" not in offline_client.win_data


def test_register_embeddings_stores_the_window_state(offline_client):
    offline_client.use_socket = True
    offline_client._register_embeddings(
        FEATURES, LABELS, [], None, None, "w1", "e1", {}
    )

    state = offline_client.win_data["w1"]
    assert state["labels"] == LABELS
    assert state["env"] == "e1"
    assert offline_client.event_handlers[("e1", "w1")]


def test_register_embeddings_entity_selected_serves_the_preview(offline_client):
    offline_client.use_socket = True
    offline_client._register_embeddings(
        FEATURES, LABELS, [], lambda i: "<p>%d</p>" % i, "html", "w1", "e1", {}
    )
    handler = offline_client.event_handlers[("e1", "w1")][0]

    with patch.object(offline_client, "_send") as send:
        handler(
            {
                "target": "w1",
                "event_type": "EntitySelected",
                "entityId": "e7",
                "idx": 2,
            }
        )

    msg = send.call_args[0][0]
    assert send.call_args[1]["endpoint"] == "update"
    assert msg["data"]["update_type"] == "EntitySelected"
    assert msg["data"]["selected"] == {"html": "<p>2</p>", "entityId": "e7"}


def test_register_embeddings_entity_selected_without_a_getter(offline_client):
    offline_client.use_socket = True
    offline_client._register_embeddings(
        FEATURES, LABELS, [], None, None, "w1", None, {}
    )
    handler = offline_client.event_handlers[(None, "w1")][0]

    with patch.object(offline_client, "_send") as send:
        handler(
            {"target": "w1", "event_type": "EntitySelected", "entityId": "e", "idx": 0}
        )

    assert send.call_args[0][0]["data"]["selected"]["html"] == (
        "<div>No preview available</div>"
    )


def test_register_embeddings_region_selected_reruns_tsne_on_the_subset(offline_client):
    offline_client.use_socket = True
    offline_client._register_embeddings(
        FEATURES,
        LABELS,
        [{"group": group} for group in [0, 1, 0]],
        None,
        None,
        "w1",
        None,
        {},
    )
    handler = offline_client.event_handlers[(None, "w1")][0]

    with patch("visdom.do_tsne", return_value=TSNE_XY[:2]) as tsne, patch.object(
        offline_client, "_send"
    ) as send:
        handler(
            {"target": "w1", "event_type": "RegionSelected", "selectedIdxs": [0, 2]}
        )

    assert tsne.call_args[0][0].shape == (2, 2)
    points = send.call_args[0][0]["data"]["points"]
    assert [p["idx"] for p in points] == [0, 2]


def test_register_embeddings_ignores_an_unsupported_event(offline_client):
    offline_client.use_socket = True
    offline_client._register_embeddings(
        FEATURES, LABELS, [], None, None, "w1", None, {}
    )
    handler = offline_client.event_handlers[(None, "w1")][0]

    with patch.object(offline_client, "_send") as send:
        handler({"target": "w1", "event_type": "Whatever"})

    send.assert_not_called()


# ----------------------------------------------- window and env management ----


@pytest.mark.parametrize(
    "call,endpoint,expected",
    [
        (lambda v: v.close(win="w1", env="e1"), "close", {"win": "w1", "eid": "e1"}),
        (lambda v: v.close(), "close", {"win": None, "eid": None}),
        (lambda v: v.delete_env("e1"), "delete_env", {"eid": "e1"}),
        (
            lambda v: v.get_window_data(win="w1", env="e1"),
            "win_data",
            {"win": "w1", "eid": "e1"},
        ),
        (lambda v: v.save(["a", "b"]), "save", {"data": ["a", "b"]}),
        (
            lambda v: v.fork_env("old", "new"),
            "fork_env",
            {"prev_eid": "old", "eid": "new"},
        ),
    ],
    ids=["close_one", "close_all", "delete_env", "win_data", "save", "fork_env"],
)
def test_management_routes(capture_send, call, endpoint, expected):
    sent = capture_send(call)
    assert sent["endpoint"] == endpoint
    assert sent["payload"] == expected


def test_set_window_data_carries_the_payload(capture_send):
    sent = capture_send(lambda v: v.set_window_data({"jsons": {}}, win="w1", env="e1"))
    assert sent["endpoint"] == "win_data"
    assert sent["payload"]["data"] == {"jsons": {}}


def test_save_accepts_an_empty_list(capture_send):
    sent = capture_send(lambda v: v.save([]))
    assert sent["payload"]["data"] == []


@requires_assertions
@pytest.mark.parametrize(
    "call",
    [
        lambda v: v.save("main"),
        lambda v: v.save([1]),
        lambda v: v.fork_env(1, "new"),
        lambda v: v.fork_env("old", 1),
    ],
    ids=["save_not_list", "save_not_str", "fork_prev_not_str", "fork_eid_not_str"],
)
def test_management_rejects_malformed_input(capture_send, call):
    with pytest.raises(AssertionError):
        capture_send(call)


# ------------------------------------------------------- reply parsers ----


@pytest.mark.parametrize(
    "reply,expected",
    [("true", True), ("false", False), ("", None), ("garbage", None)],
)
def test_win_exists_maps_the_reply(offline_client, reply, expected):
    with patch.object(offline_client, "_win_exists_wrap", return_value=reply):
        assert offline_client.win_exists("w1") is expected


def test_win_exists_survives_a_dead_server(offline_client):
    with patch.object(offline_client, "_win_exists_wrap", side_effect=ConnectionError):
        assert offline_client.win_exists("w1") is None


def test_get_env_list_parses_the_server_reply(offline_client):
    with replies(offline_client, json.dumps(["main", "other"])):
        assert offline_client.get_env_list() == ["main", "other"]


def test_get_env_list_asks_for_every_env_not_just_this_one(offline_client):
    """Regression: ``/env_state`` returns one env's windows when given an eid.

    ``_send`` defaults a missing ``eid`` to the client's env, so before
    ``default_eid=False`` this method asked for ``self.env`` and got that env's
    pane dict back where the caller expects a list of env names.
    """
    with patch.object(
        offline_client, "_send", return_value=json.dumps(["main", "other"])
    ) as send:
        offline_client.get_env_list()

    msg, kwargs = send.call_args[0][0], send.call_args[1]
    assert kwargs["endpoint"] == "env_state"
    assert kwargs["default_eid"] is False
    assert "eid" not in msg


def test_send_defaults_the_eid_to_the_client_env(offline_client):
    offline_client.env = "myenv"
    with posted(offline_client) as msg:
        offline_client._send({"data": []})
    assert msg["eid"] == "myenv"


def test_send_leaves_the_eid_out_when_asked(offline_client):
    offline_client.env = "myenv"
    with posted(offline_client) as msg:
        offline_client._send({"data": []}, default_eid=False)
    assert "eid" not in msg


def test_get_env_list_reads_local_state_when_offline(offline_client):
    offline_client.offline = True
    offline_client.env_list = {"cached"}
    assert offline_client.get_env_list() == ["cached"]


@pytest.mark.parametrize(
    "reply",
    [
        False,
        None,
        "",
        "<html>Login</html>",
        json.dumps({"error": "failed"}),
        json.dumps("main"),
        json.dumps(["main", 123]),
        json.dumps([None]),
    ],
)
def test_get_env_list_returns_none_on_failed_or_invalid_reply(offline_client, reply):
    with replies(offline_client, reply):
        assert offline_client.get_env_list() is None


def test_get_env_state_returns_the_parsed_env(offline_client):
    with replies(offline_client, json.dumps({"jsons": {"w1": {}}})):
        assert offline_client.get_env_state("e1") == {"jsons": {"w1": {}}}


@pytest.mark.parametrize("reply", [False, json.dumps({"error": "no such env"})])
def test_get_env_state_returns_none_when_the_env_is_missing(offline_client, reply):
    with replies(offline_client, reply):
        assert offline_client.get_env_state("ghost") is None


@pytest.mark.parametrize(
    "reply",
    [
        None,
        "",
        "<html>Login</html>",
        json.dumps(["main"]),
        json.dumps(None),
    ],
)
def test_get_env_state_returns_none_on_invalid_reply(offline_client, reply):
    with replies(offline_client, reply):
        assert offline_client.get_env_state("e1") is None


def test_get_env_state_returns_none_when_offline(offline_client):
    offline_client.offline = True
    assert offline_client.get_env_state("e1") is None


@pytest.mark.parametrize(
    "reply, exc",
    [
        ("<html>Login</html>", json.JSONDecodeError),
        (False, TypeError),
        (json.dumps("main"), ValueError),
    ],
)
def test_env_queries_raise_on_invalid_reply_when_raise_exceptions_is_true(
    offline_client, reply, exc
):
    offline_client.raise_exceptions = True
    with replies(offline_client, reply):
        with pytest.raises(exc):
            offline_client.get_env_list()
        with pytest.raises(exc):
            offline_client.get_env_state("e1")


@pytest.mark.parametrize(
    "reply",
    [
        json.dumps({"error": "x"}),
        json.dumps(["main", 123]),
        json.dumps([None]),
    ],
)
def test_get_env_list_raises_on_wrong_shape_when_raise_exceptions_is_true(
    offline_client, reply
):
    offline_client.raise_exceptions = True
    with replies(offline_client, reply), pytest.raises(ValueError):
        offline_client.get_env_list()


@pytest.mark.parametrize(
    "reply",
    [
        json.dumps(["main"]),
        json.dumps(None),
    ],
)
def test_get_env_state_raises_on_wrong_shape_when_raise_exceptions_is_true(
    offline_client, reply
):
    offline_client.raise_exceptions = True
    with replies(offline_client, reply), pytest.raises(ValueError):
        offline_client.get_env_state("e1")


@pytest.mark.parametrize(
    "query",
    [
        pytest.param(lambda c: c.get_env_list(), id="get_env_list"),
        pytest.param(lambda c: c.get_env_state("e1"), id="get_env_state"),
    ],
)
def test_env_queries_handle_json_recursion_error(offline_client, query):
    with replies(offline_client, "{}"), patch(
        "visdom.json.loads",
        side_effect=RecursionError("maximum recursion depth exceeded"),
    ):
        assert query(offline_client) is None

        offline_client.raise_exceptions = False
        assert query(offline_client) is None

        offline_client.raise_exceptions = True
        with pytest.raises(RecursionError):
            query(offline_client)


def test_get_env_state_returns_none_for_missing_env_when_raise_exceptions_is_true(
    offline_client,
):
    offline_client.raise_exceptions = True
    with replies(offline_client, json.dumps({"error": "no such env"})):
        assert offline_client.get_env_state("ghost") is None


def test_delete_envs_fans_out_one_call_per_env(offline_client):
    with patch.object(offline_client, "delete_env", return_value="ok") as delete:
        assert offline_client.delete_envs(["a", "b"]) == ["ok", "ok"]
    assert [c[0][0] for c in delete.call_args_list] == ["a", "b"]


@pytest.mark.parametrize("bad", ["main", {"a": 1}, None])
def test_delete_envs_rejects_a_non_list(offline_client, bad):
    with pytest.raises(TypeError):
        offline_client.delete_envs(bad)


@pytest.mark.parametrize("bad", [7, None, {}])
@pytest.mark.parametrize("prefix", [["keep"], ["first", "second"]])
def test_delete_envs_rejects_a_non_string_entry(offline_client, bad, prefix):
    with patch.object(offline_client, "delete_env") as delete:
        with pytest.raises(TypeError):
            offline_client.delete_envs(prefix + [bad])
        delete.assert_not_called()


def test_delete_envs_uses_validated_ids_when_caller_mutates_list(offline_client):
    ids = ["first", "second"]

    def delete_and_mutate(env):
        if env == "first":
            ids[1] = None
            ids.append("third")
        return "ok"

    with patch.object(
        offline_client, "delete_env", side_effect=delete_and_mutate
    ) as delete:
        assert offline_client.delete_envs(ids) == ["ok", "ok"]
    assert [call.args[0] for call in delete.call_args_list] == ["first", "second"]


# -------------------------------------------------- experiment messages ----


def test_experiment_message(offline_client):
    offline_client.env = "expenv"
    with echoes(offline_client):
        msg, endpoint = offline_client.experiment(
            name="r1", params={"lr": 0.01}, tags={"ds": "mnist"}, description="d"
        )
    assert endpoint == "experiments/log"
    assert msg["action"] == "log"
    assert msg["eid"] == "expenv"
    assert msg["params"] == {"lr": 0.01}
    assert msg["tags"] == {"ds": "mnist"}
    assert msg["description"] == "d"


def test_experiment_env_override(offline_client):
    offline_client.env = "expenv"
    with echoes(offline_client):
        msg, _ = offline_client.experiment(params={"lr": 0.01}, env="other")
    assert msg["eid"] == "other"


def test_log_metrics_message(offline_client):
    with echoes(offline_client):
        msg, endpoint = offline_client.log_metrics({"acc": 0.9}, step=5)
    assert endpoint == "experiments/log"
    assert msg["action"] == "metrics"
    assert msg["metrics"] == {"acc": 0.9}
    assert msg["step"] == 5


def test_finish_experiment_message(offline_client):
    with echoes(offline_client):
        msg, _ = offline_client.finish_experiment(status="failed")
    assert msg["action"] == "finish"
    assert msg["status"] == "failed"


def test_finish_experiment_defaults_to_finished(offline_client):
    with echoes(offline_client):
        msg, _ = offline_client.finish_experiment()
    assert msg["status"] == "finished"


def _answering(client, *answers):
    """Let the real ``_handle_post`` reach a session that gives ``answers``.

    Each answer is ``(status, reason, text)``; the last one repeats.
    """
    responses = [Mock(status_code=s, reason=r, text=t) for s, r, t in answers]

    def post(*args, **kwargs):
        return responses.pop(0) if len(responses) > 1 else responses[0]

    client._session = Mock(post=Mock(side_effect=post))
    client._pid = os.getpid()
    client.__dict__.pop("_handle_post", None)


NOT_FOUND = '{"error": "env \'gone\' not found"}'
# nested past the recursion limit, so json.loads raises RecursionError
TOO_DEEP = "[" * 100000 + "]" * 100000
SUGGEST_STUB = '{"status": "not_implemented", "detail": "later", "suggestion": null}'


def test_handle_post_raises_for_an_error_status(offline_client):
    offline_client.raise_exceptions = True
    _answering(offline_client, (409, "experiment 'a' is finished", "<html>"))
    with pytest.raises(visdom.ServerError) as caught:
        offline_client._handle_post("http://localhost:8097/x")
    assert caught.value.status == 409
    assert caught.value.reason == "experiment 'a' is finished"
    assert caught.value.body == "<html>"


@pytest.mark.parametrize("reason", [None, ""], ids=["none", "empty"])
def test_a_server_error_without_a_reason_has_an_empty_one(offline_client, reason):
    """requests can report None, and callers read e.reason as text."""
    offline_client.raise_exceptions = True
    _answering(offline_client, (500, reason, "<html>"))
    with pytest.raises(visdom.ServerError) as caught:
        offline_client._handle_post("http://localhost:8097/x")
    assert caught.value.reason == ""
    assert str(caught.value) == "500"


def test_server_error_defaults_a_none_reason_to_empty():
    error = visdom.ServerError(502, None, "<html>")
    assert (error.reason, str(error), error.body) == ("", "502", "<html>")


def test_handle_post_returns_the_body_for_a_success_status(offline_client):
    offline_client.raise_exceptions = True
    _answering(offline_client, (200, "OK", '{"env_id": "a"}'))
    body = offline_client._handle_post("http://localhost:8097/x")
    assert body == '{"env_id": "a"}'


def test_a_server_error_raises_with_raise_exceptions(offline_client):
    """Not as a ConnectionError: the server was reached, it said no."""
    offline_client.raise_exceptions = True
    _answering(offline_client, (409, "experiment 'a' is finished", "<html>"))
    with pytest.raises(visdom.ServerError, match="409 experiment 'a' is finished"):
        offline_client.log_metrics({"acc": 0.1}, step=2)


@pytest.mark.parametrize("raise_exceptions", [False, None])
def test_a_server_error_still_returns_the_page_without_raise_exceptions(
    offline_client, raise_exceptions
):
    offline_client.raise_exceptions = raise_exceptions
    _answering(offline_client, (409, "finished", "<html>"))
    assert offline_client.log_metrics({"acc": 0.1}, step=2) == "<html>"


@pytest.mark.parametrize("status", visdom.REFUSED_STATUSES)
def test_a_refusal_warns_and_never_raises(offline_client, status):
    """The refusal contract: a warning, whatever ``raise_exceptions`` says."""
    offline_client.raise_exceptions = True
    _answering(offline_client, (status, "Forbidden", '{"detail": "read-only key"}'))
    with patch.object(visdom.logger, "warning") as warning:
        assert offline_client.text("hi", win="w") == '{"detail": "read-only key"}'
    warning.assert_called_once()
    assert "read-only key" in warning.call_args[0][0]


@pytest.mark.parametrize("raise_exceptions", [True, False, None])
def test_only_unrefused_error_statuses_raise(offline_client, raise_exceptions):
    offline_client.raise_exceptions = raise_exceptions
    for status in range(200, 600):
        _answering(offline_client, (status, "why", "page"))
        raises = bool(raise_exceptions) and status >= 400
        raises = raises and status not in visdom.REFUSED_STATUSES
        with patch.object(visdom.logger, "warning"):
            if raises:
                with pytest.raises(visdom.ServerError):
                    offline_client.text("hi", win="w")
            else:
                assert offline_client.text("hi", win="w") == "page", status


@pytest.mark.parametrize("status", [400, 401, 403, 404, 500, 502, 503])
def test_check_connection_is_false_rather_than_raising(offline_client, status):
    offline_client.raise_exceptions = True
    _answering(offline_client, (status, "Bad Gateway", "<html>"))
    with patch.object(visdom.logger, "warning"):
        assert offline_client.check_connection() is False


def _construct(answer, **kwargs):
    """Create an online client whose server answers its first POST with ``answer``.

    ``answer`` is ``(status, reason, text)``, as for ``_answering``.
    """
    status, reason, text = answer
    response = Mock(status_code=status, reason=reason, text=text)
    with (
        patch("requests.Session.post", return_value=response),
        patch.object(visdom.Visdom, "_start_session_reaper"),
        patch.object(visdom.logger, "warning"),
    ):
        return visdom.Visdom(use_incoming_socket=False, **kwargs)


@pytest.mark.parametrize(
    "status, reason, answered",
    [(404, "Not Found", "404 Not Found"), (500, None, "500"), (502, "Bad", "502 Bad")],
    ids=["404", "500_without_reason", "502"],
)
def test_the_constructor_raises_connection_error_for_an_error_status(
    status, reason, answered
):
    """So ``except ConnectionError`` around ``Visdom()`` still catches it."""
    with pytest.raises(ConnectionError) as caught:
        _construct((status, reason, "<html>"), raise_exceptions=True)
    assert str(caught.value) == (
        "Could not connect to server at http://localhost:8097: "
        "it answered {}.".format(answered)
    )
    assert isinstance(caught.value.__cause__, visdom.ServerError)
    assert caught.value.__cause__.status == status


@pytest.mark.parametrize(
    "raise_exceptions, status",
    [(True, s) for s in visdom.REFUSED_STATUSES] + [(False, 502), (None, 502)],
    ids=["refused_%d" % s for s in visdom.REFUSED_STATUSES] + ["false", "none"],
)
def test_the_constructor_still_builds_otherwise(raise_exceptions, status):
    client = _construct((status, "why", "<html>"), raise_exceptions=raise_exceptions)
    assert client.raise_exceptions is raise_exceptions


def test_the_constructor_error_leaves_out_a_password_in_the_url():
    with pytest.raises(ConnectionError) as caught:
        _construct(
            (502, "Bad Gateway", "<html>"),
            raise_exceptions=True,
            server="http://user:secret@localhost",
        )
    assert str(caught.value) == (
        "Could not connect to server at http://localhost:8097: "
        "it answered 502 Bad Gateway."
    )


def test_the_status_is_kept_when_a_server_error_is_raised(offline_client):
    offline_client.raise_exceptions = True
    _answering(offline_client, (500, "why", "<html>"))
    with pytest.raises(visdom.ServerError):
        offline_client._handle_post("http://localhost:8097/x")
    assert offline_client._last_post_status == 500


def _answering_by_env(client, failing):
    """Answer each POST by its eid: ``failing`` maps an eid to its error status.

    Returns the list the eids are recorded in, in the order they were sent.
    """
    sent = []

    def post(url, data=None, **kwargs):
        eid = json.loads(data).get("eid")
        sent.append(eid)
        if eid in failing:
            return Mock(status_code=failing[eid], reason="why", text="<%s>" % eid)
        return Mock(status_code=200, reason="OK", text=eid)

    client._session = Mock(post=Mock(side_effect=post))
    client._pid = os.getpid()
    client.__dict__.pop("_handle_post", None)
    return sent


def test_delete_envs_sends_every_delete_before_raising(offline_client):
    offline_client.raise_exceptions = True
    sent = _answering_by_env(offline_client, {"b": 500, "c": 404})
    with patch.object(visdom.logger, "warning") as warning:
        with pytest.raises(visdom.ServerError) as caught:
            offline_client.delete_envs(["a", "b", "c", "d"])
    assert sent == ["a", "b", "c", "d"]
    assert (caught.value.status, caught.value.body) == (500, "<b>")
    assert "2 environment deletes failed" in warning.call_args[0][0] % (
        warning.call_args[0][1:]
    )


@pytest.mark.parametrize("raise_exceptions", [False, None])
def test_delete_envs_returns_the_error_pages_otherwise(
    offline_client, raise_exceptions
):
    offline_client.raise_exceptions = raise_exceptions
    sent = _answering_by_env(offline_client, {"b": 500})
    assert offline_client.delete_envs(["a", "b", "c"]) == ["a", "<b>", "c"]
    assert sent == ["a", "b", "c"]


def _write_log(tmp_path, eids):
    path = tmp_path / "replay.log"
    path.write_text(
        "".join(json.dumps(["events", {"eid": e, "win": "w"}]) + "\n" for e in eids)
    )
    return str(path)


def test_replay_log_sends_every_line_before_raising(offline_client, tmp_path):
    offline_client.raise_exceptions = True
    sent = _answering_by_env(offline_client, {"b": 409, "d": 500})
    log = _write_log(tmp_path, ["a", "b", "c", "d", "e"])
    with patch.object(visdom.logger, "warning"):
        with pytest.raises(visdom.ServerError) as caught:
            offline_client.replay_log(log)
    assert sent == ["a", "b", "c", "d", "e"]
    assert caught.value.status == 409


def test_replay_log_with_one_failure_raises_it_without_a_count(
    offline_client, tmp_path
):
    offline_client.raise_exceptions = True
    _answering_by_env(offline_client, {"c": 500})
    with patch.object(visdom.logger, "warning") as warning:
        with pytest.raises(visdom.ServerError):
            offline_client.replay_log(_write_log(tmp_path, ["a", "c"]))
    warning.assert_not_called()


@pytest.mark.parametrize("raise_exceptions", [True, False, None])
def test_replay_log_without_failures_raises_nothing(
    offline_client, tmp_path, raise_exceptions
):
    offline_client.raise_exceptions = raise_exceptions
    sent = _answering_by_env(offline_client, {} if raise_exceptions else {"b": 500})
    assert offline_client.replay_log(_write_log(tmp_path, ["a", "b"])) is None
    assert sent == ["a", "b"]


@pytest.mark.parametrize("status", [400, 404, 500, 502])
def test_win_exists_raises_for_an_error_status(offline_client, status):
    """Only check_connection() turns a server error into an answer."""
    offline_client.raise_exceptions = True
    _answering(offline_client, (status, "why", "<html>"))
    with pytest.raises(visdom.ServerError):
        offline_client.win_exists("w")


@pytest.mark.parametrize(
    "raise_exceptions, status", [(False, 500), (None, 500), (True, 401), (True, 403)]
)
def test_win_exists_is_none_for_an_error_page_otherwise(
    offline_client, raise_exceptions, status
):
    offline_client.raise_exceptions = raise_exceptions
    _answering(offline_client, (status, "why", "<html>"))
    with patch.object(visdom.logger, "warning"):
        assert offline_client.win_exists("w") is None


@pytest.mark.parametrize(
    "call",
    [
        lambda v: v.image(np.zeros((3, 4, 4)), win="w", opts={"store_history": True}),
        lambda v: v.scatter(np.ones((3, 2)), win="w", opts={"store_history": True}),
        lambda v: v.scatter(np.ones((3, 2)), win="w", update="append"),
    ],
    ids=["image_history", "scatter_history", "scatter_append"],
)
def test_a_failed_preflight_raises_instead_of_replacing_the_window(
    offline_client, call
):
    """A 500 on win_exists must not turn an append into a new window."""
    offline_client.raise_exceptions = True
    offline_client.use_preflight_checks = True
    _answering(offline_client, (500, "Internal Server Error", "<html>"))
    with pytest.raises(visdom.ServerError):
        call(offline_client)
    urls = [c.args[0] for c in offline_client._session.post.call_args_list]
    assert [u.rsplit("/", 1)[1] for u in urls] == ["win_exists"]


def test_check_connection_waits_out_error_statuses(offline_client):
    """A proxy answering 502 while the server starts is still waited for."""
    offline_client.raise_exceptions = True
    _answering(offline_client, (502, "Bad Gateway", "<html>"), (200, "OK", "false"))
    with patch("time.sleep"), patch("builtins.print"):
        assert offline_client.check_connection(timeout_seconds=1) is True


@pytest.mark.parametrize("raise_exceptions", [True, False, None])
def test_get_env_state_of_a_missing_env_is_none(offline_client, raise_exceptions):
    offline_client.raise_exceptions = raise_exceptions
    _answering(offline_client, (404, "Not Found", NOT_FOUND))
    assert offline_client.get_env_state("gone") is None


def test_get_env_state_matches_the_id_as_the_server_keys_it(offline_client):
    offline_client.raise_exceptions = True
    reply = json.dumps({"error": "env 'a_b-c' not found"})
    _answering(offline_client, (404, "Not Found", reply))
    assert offline_client.get_env_state(" a/b\nc ") is None


@pytest.mark.parametrize(
    "status, text",
    [
        (404, "<html>no such route</html>"),
        (404, TOO_DEEP),
        (404, '{"error": "Workspace missing"}'),
        (404, json.dumps({"error": "env 'other' not found"})),
        (500, NOT_FOUND),
    ],
    ids=["html", "too_deep", "workspace", "other_env", "500"],
)
def test_get_env_state_raises_for_other_errors(offline_client, status, text):
    offline_client.raise_exceptions = True
    _answering(offline_client, (status, "why", text))
    with pytest.raises(visdom.ServerError):
        offline_client.get_env_state("gone")


@pytest.mark.parametrize("raise_exceptions", [True, False, None])
def test_suggest_experiment_still_returns_the_stub(offline_client, raise_exceptions):
    offline_client.raise_exceptions = raise_exceptions
    _answering(offline_client, (501, "Not Implemented", SUGGEST_STUB))
    assert offline_client.suggest_experiment() == json.loads(SUGGEST_STUB)


@pytest.mark.parametrize(
    "body",
    [
        '{"error": "method not supported"}',
        '{"status": "error"}',
        '{"status": null}',
        '{"status": ["not_implemented"]}',
        '{"detail": "not_implemented"}',
        "{}",
        "[]",
        '"not_implemented"',
        "<html>not_implemented</html>",
        "",
        TOO_DEEP,
    ],
    ids=[
        "no_status",
        "other_status",
        "null_status",
        "list_status",
        "in_detail_only",
        "empty_object",
        "list",
        "string",
        "html",
        "empty",
        "too_deep",
    ],
)
def test_suggest_experiment_raises_for_a_501_that_is_not_the_stub(offline_client, body):
    """A gateway's own 501 is not a suggestion reply."""
    offline_client.raise_exceptions = True
    _answering(offline_client, (501, "Not Implemented", body))
    with pytest.raises(visdom.ServerError) as caught:
        offline_client.suggest_experiment()
    assert caught.value.status == 501 and caught.value.body == body


def test_suggest_experiment_raises_for_the_stub_body_on_another_status(offline_client):
    offline_client.raise_exceptions = True
    _answering(offline_client, (500, "Internal Server Error", SUGGEST_STUB))
    with pytest.raises(visdom.ServerError, match="500"):
        offline_client.suggest_experiment()


def test_suggest_experiment_raises_for_other_errors(offline_client):
    offline_client.raise_exceptions = True
    _answering(offline_client, (400, "params must be an object", "<html>"))
    with pytest.raises(visdom.ServerError, match="400 params must be an object"):
        offline_client.suggest_experiment()


@pytest.mark.parametrize(
    "call",
    [
        lambda v: v.experiment(params=[1, 2, 3]),
        lambda v: v.experiment(tags=[1, 2, 3]),
        lambda v: v.log_metrics({}),
        lambda v: v.log_metrics("acc"),
    ],
    ids=["params", "tags", "empty_metrics", "metrics_not_dict"],
)
def test_experiment_methods_reject_malformed_input(offline_client, call):
    with pytest.raises(TypeError):
        call(offline_client)


def test_log_metrics_accepts_torch_tensors(offline_client):
    """A loss tensor is what a PyTorch loop has at hand; send it as a number."""
    torch = pytest.importorskip("torch")
    weight = torch.ones(2, requires_grad=True)
    loss = (weight * 0.25).sum()
    with echoes(offline_client):
        msg, _ = offline_client.log_metrics(
            {
                "loss": loss,
                "correct": torch.tensor(7),
                "lr": torch.tensor(0.5, dtype=torch.bfloat16),
            },
            step=torch.tensor(3),
        )
    assert msg["metrics"] == {"loss": 0.5, "correct": 7, "lr": 0.5}
    assert type(msg["metrics"]["correct"]) is int
    assert msg["step"] == 3 and type(msg["step"]) is int
    json.dumps(msg)


def test_log_metrics_accepts_numpy_values(offline_client):
    with echoes(offline_client):
        msg, _ = offline_client.log_metrics(
            {"acc": np.array(0.75), "top1": np.array([0.5]), "n": np.int64(4)},
            step=np.int64(2),
        )
    assert msg["metrics"] == {"acc": 0.75, "top1": 0.5, "n": 4}
    assert msg["step"] == 2
    json.dumps(msg)


def test_log_metrics_sends_a_longdouble_as_a_float(offline_client):
    """np.longdouble(...).item() is still a numpy scalar."""
    with echoes(offline_client):
        msg, _ = offline_client.log_metrics(
            {"loss": np.longdouble(0.5), "acc": np.array([0.25], dtype=np.longdouble)}
        )
    assert msg["metrics"] == {"loss": 0.5, "acc": 0.25}
    assert all(type(v) is float for v in msg["metrics"].values())
    json.dumps(msg)


@pytest.mark.parametrize(
    "masked",
    [
        np.ma.masked_array([3.5], mask=[True]),
        np.ma.masked_array(2.0, mask=True),
        np.ma.masked,
    ],
    ids=["one_element", "zero_dim", "constant"],
)
def test_a_masked_value_is_sent_as_missing(offline_client, masked):
    """Masking means no value; its hidden fill must not be logged."""
    with echoes(offline_client):
        msg, _ = offline_client.log_metrics({"loss": masked})
        params, _ = offline_client.experiment(params={"lr": masked})
    assert msg["metrics"] == {"loss": None}
    assert params["params"] == {"lr": None}


def test_an_unmasked_value_is_kept(offline_client):
    with echoes(offline_client):
        msg, _ = offline_client.log_metrics(
            {"loss": np.ma.masked_array([3.5], mask=[False])}
        )
    assert msg["metrics"] == {"loss": 3.5}


@pytest.mark.skipif(
    np.finfo(np.longdouble).max <= np.finfo(np.float64).max,
    reason="longdouble is no wider than float64 on this platform",
)
def test_a_longdouble_too_large_for_a_float_is_refused(offline_client):
    """It would become inf and then be sent as null, losing the value."""
    with pytest.raises(ValueError, match=r"'loss' is too large to send: 1e\+400$"):
        offline_client.log_metrics({"loss": np.longdouble("1e400")})


@pytest.mark.skipif(
    np.finfo(np.longdouble).tiny >= np.finfo(np.float64).tiny,
    reason="longdouble is no wider than float64 on this platform",
)
@pytest.mark.parametrize("text", ["1e-400", "-1e-400"], ids=["positive", "negative"])
def test_a_longdouble_too_small_for_a_float_is_refused(offline_client, text):
    """It would become 0 and be sent as a different value."""
    with pytest.raises(
        ValueError, match="'loss' is too small to send: {}$".format(text)
    ):
        offline_client.log_metrics({"loss": np.longdouble(text)})


def test_a_zero_or_tiny_longdouble_a_float_can_hold_is_sent(offline_client):
    with echoes(offline_client):
        msg, _ = offline_client.log_metrics(
            {
                "zero": np.longdouble(0),
                "neg_zero": np.longdouble("-0.0"),
                "tiny": np.longdouble("1e-310"),
            }
        )
    assert msg["metrics"] == {"zero": 0.0, "neg_zero": 0.0, "tiny": 1e-310}
    assert math.copysign(1, msg["metrics"]["neg_zero"]) == -1


@pytest.mark.parametrize(
    "value",
    [
        np.complex128(1 + 2j),
        np.array([1j]),
        np.array(0j),
        np.clongdouble(1j),
        complex(1, 0),
    ],
    ids=["numpy", "one_element", "zero_dim", "clongdouble", "python"],
)
@pytest.mark.parametrize(
    "call",
    [
        lambda v, x: v.log_metrics({"loss": x}),
        lambda v, x: v.log_metrics({"loss": 0.1}, step=x),
        lambda v, x: v.experiment(params={"lr": x}),
        lambda v, x: v.experiment(tags={"seed": x}),
    ],
    ids=["metric", "step", "param", "tag"],
)
def test_a_complex_value_is_refused_before_sending(offline_client, call, value):
    """JSON has no complex numbers; say so instead of failing to encode."""
    with replies(offline_client, "{}") as sent:
        with pytest.raises(TypeError, match="must be a real number"):
            call(offline_client, value)
    sent.assert_not_called()


def test_a_complex_tensor_is_refused(offline_client):
    torch = pytest.importorskip("torch")
    with pytest.raises(TypeError, match="metric 'loss' must be a real number"):
        offline_client.log_metrics({"loss": torch.tensor(1 + 2j)})


def test_an_infinite_longdouble_is_not_mistaken_for_an_overflow(offline_client):
    with echoes(offline_client):
        msg, _ = offline_client.log_metrics({"loss": np.longdouble("inf")})
    assert msg["metrics"] == {"loss": float("inf")}


def test_experiment_accepts_tensor_params(offline_client):
    torch = pytest.importorskip("torch")
    with echoes(offline_client):
        msg, _ = offline_client.experiment(
            params={"lr": torch.tensor(0.25), "seed": np.int64(1), "opt": "adam"}
        )
    assert msg["params"] == {"lr": 0.25, "seed": 1, "opt": "adam"}
    json.dumps(msg)


def test_experiment_accepts_tensor_and_numpy_tags(offline_client):
    """Tags get the same scalar conversion as params."""
    torch = pytest.importorskip("torch")
    with echoes(offline_client):
        msg, _ = offline_client.experiment(
            tags={
                "seed": torch.tensor(3),
                "lr": np.float32(0.5),
                "epochs": np.array(10),
                "ds": "mnist",
            }
        )
    assert msg["tags"] == {"seed": 3, "lr": 0.5, "epochs": 10, "ds": "mnist"}
    assert type(msg["tags"]["seed"]) is int and type(msg["tags"]["lr"]) is float
    json.dumps(msg)


@pytest.mark.parametrize(
    "call",
    [
        lambda v: v.log_metrics({"loss": np.array([0.1, 0.2])}),
        lambda v: v.log_metrics({"loss": 0.1}, step=np.arange(3)),
        lambda v: v.experiment(params={"lr": np.zeros((2, 2))}),
        lambda v: v.experiment(tags={"seed": np.arange(3)}),
    ],
    ids=["metric", "step", "param", "tag"],
)
def test_experiment_methods_reject_multi_value_arrays(offline_client, call):
    """Several values are not one observation; say so instead of a JSON error."""
    with pytest.raises(TypeError, match="must be a single value"):
        call(offline_client)


def test_experiment_decodes_a_json_reply(offline_client):
    with replies(offline_client, json.dumps({"name": "r1", "status": "running"})):
        assert offline_client.experiment(name="r1") == {
            "name": "r1",
            "status": "running",
        }


def test_experiment_passes_through_a_non_json_reply(offline_client):
    with replies(offline_client, "server exploded"):
        assert offline_client.experiment(name="r1") == "server exploded"


@pytest.mark.parametrize(
    "labels, groups",
    [
        ([1, 3, 1], [0, 1, 0]),
        ([10**9, 1, 10**9], [1, 0, 1]),
        ([2.5, -1.5, 2.5], [1, 0, 1]),
        (["zebra", "ant", "zebra"], [1, 0, 1]),
        ([1, 2, 1], [0, 1, 0]),
        ([0, 0, 0], [0, 0, 0]),
    ],
)
def test_embedding_lasso_preserves_original_groups(offline_client, labels, groups):
    offline_client.use_socket = True
    calls = []
    with patch("visdom.do_tsne", return_value=TSNE_XY), patch.object(
        offline_client,
        "_send",
        side_effect=lambda message, **kwargs: calls.append(message) or "w",
    ):
        offline_client.embeddings(FEATURES, labels, env="e")
    original = calls[1]["data"][0]["content"]["data"]
    assert [point["group"] for point in original] == groups
    assert offline_client.win_data["w"]["points"] == original
    handler = offline_client.event_handlers[("e", "w")][0]
    for selection in ([2, 1], [1, 0]):
        with patch("visdom.do_tsne", return_value=TSNE_XY[:2]) as tsne, patch.object(
            offline_client, "_send"
        ) as send, patch(
            "visdom._normalize_labels", side_effect=AssertionError("mapping recomputed")
        ):
            handler(
                {
                    "target": "w",
                    "event_type": "RegionSelected",
                    "selectedIdxs": selection,
                }
            )
        np.testing.assert_array_equal(tsne.call_args.args[0], FEATURES[selection])
        selected = send.call_args.args[0]["data"]["points"]
        assert [point["group"] for point in selected] == [
            original[i]["group"] for i in selection
        ]
        assert [point["label"] for point in selected] == [labels[i] for i in selection]
        assert [point["idx"] for point in selected] == selection
        np.testing.assert_array_equal(
            [point["position"] for point in selected], TSNE_XY[:2]
        )


@pytest.mark.parametrize(
    "points", [[], None, [{"group": 9}], [{"group": 2}, {"group": 1}, {"group": 0}]]
)
def test_register_embeddings_lasso_groups_do_not_depend_on_points(
    offline_client, points
):
    offline_client.use_socket = True
    labels = ["zebra", "ant", "zebra"]
    offline_client._register_embeddings(
        FEATURES, labels, points, None, None, "w1", "e1", {}
    )
    assert offline_client.win_data["w1"]["points"] is points
    handler = offline_client.event_handlers[("e1", "w1")][0]

    for selection in ([2, 1], [1, 0]):
        with patch("visdom.do_tsne", return_value=TSNE_XY[:2]) as tsne, patch.object(
            offline_client, "_send"
        ) as send, patch(
            "visdom._normalize_labels", side_effect=AssertionError("mapping recomputed")
        ):
            handler(
                {
                    "target": "w1",
                    "event_type": "RegionSelected",
                    "selectedIdxs": selection,
                }
            )
        np.testing.assert_array_equal(tsne.call_args.args[0], FEATURES[selection])
        selected = send.call_args.args[0]["data"]["points"]
        assert [point["group"] for point in selected] == [
            [1, 0, 1][i] for i in selection
        ]
        assert [point["label"] for point in selected] == [labels[i] for i in selection]
        assert [point["idx"] for point in selected] == selection


@pytest.mark.parametrize(
    "labels", [[1, 3, 1], [2.5, -1.5, 2.5], ["zebra", "ant", "zebra"]]
)
def test_embeddings_reuses_groups_when_registering_events(offline_client, labels):
    from visdom import _normalize_labels

    offline_client.use_socket = True
    with patch("visdom._normalize_labels", wraps=_normalize_labels) as normalize, patch(
        "visdom.do_tsne", return_value=TSNE_XY
    ), patch.object(offline_client, "_send", return_value="w"):
        offline_client.embeddings(FEATURES, labels, env="e")
    normalize.assert_called_once_with(labels)


def updated_axis(capture_send, dims, axis, created, updated, prefix=None):
    """The axis after a client update went through the server's merge."""
    created = {axis + key: value for key, value in created.items()}
    prefix = axis if prefix is None else prefix
    updated = {prefix + key: value for key, value in updated.items()}
    points = np.arange(1.0, 1 + 2 * dims).reshape(2, dims)
    sent = capture_send(lambda v: v.scatter(points, opts=created))
    pane = window(json.loads(json.dumps(sent["payload"])))
    sent = capture_send(lambda v: v.update_window_opts("w1", updated))
    update_window(pane, json.loads(json.dumps(sent["payload"], cls=NanSafeEncoder)))
    layout = pane["content"]["layout"]
    return (layout["scene"] if dims == 3 else layout)[axis + "axis"]


LOG_LIMITS = {"type": "log", "tickmin": 1, "tickmax": 100}
every_axis = pytest.mark.parametrize(
    "dims, axis", [(2, "x"), (2, "y"), (3, "x"), (3, "y"), (3, "z")]
)
with_and_without_type = pytest.mark.parametrize("retyped", [{}, {"type": "log"}])


@every_axis
@with_and_without_type
def test_new_limits_on_a_log_axis_become_exponents(capture_send, dims, axis, retyped):
    updated = dict(retyped, tickmin=1, tickmax=1000, tickstep=1)
    merged = updated_axis(capture_send, dims, axis, LOG_LIMITS, updated)
    assert merged["type"] == "log"
    assert merged["range"] == pytest.approx([0, 3])
    if dims == 3:
        assert merged["nticks"] == pytest.approx(3)


@every_axis
@with_and_without_type
@pytest.mark.filterwarnings("ignore:.*tickmin and:UserWarning")
def test_limits_a_log_axis_cannot_show_reset_its_range(
    capture_send, dims, axis, retyped
):
    updated = dict(retyped, tickmin=0, tickmax=1000)
    merged = updated_axis(capture_send, dims, axis, LOG_LIMITS, updated)
    assert merged["type"] == "log"
    assert "range" not in merged


@every_axis
@with_and_without_type
@pytest.mark.parametrize("low", [float("nan"), float("inf")])
@pytest.mark.filterwarnings("ignore:.*tickmin and:UserWarning")
def test_non_finite_limits_reset_a_log_range(capture_send, dims, axis, retyped, low):
    updated = dict(retyped, tickmin=low, tickmax=1000)
    merged = updated_axis(capture_send, dims, axis, LOG_LIMITS, updated)
    assert merged["type"] == "log"
    assert "range" not in merged


@every_axis
@pytest.mark.parametrize(
    "override, expected",
    [({"range": [1, 3]}, [1, 3]), ({"title": {"text": "new"}}, [0, 2])],
)
def test_an_explicit_plotly_axis_is_not_fitted(
    capture_send, dims, axis, override, expected
):
    plotly = {axis + "axis": override}
    updated = {
        axis + "tickmin": 1,
        axis + "tickmax": 3,
        "layoutopts": {"plotly": {"scene": plotly} if dims == 3 else plotly},
    }
    merged = updated_axis(capture_send, dims, axis, LOG_LIMITS, updated, prefix="")
    assert merged["range"] == expected


@every_axis
def test_an_update_without_limits_keeps_a_log_range(capture_send, dims, axis):
    merged = updated_axis(capture_send, dims, axis, LOG_LIMITS, {"label": "depth"})
    assert merged["range"] == [0, 2]


@every_axis
@pytest.mark.parametrize("old_type", [{}, {"type": "linear"}])
def test_changing_only_the_type_to_log_converts_the_range(
    capture_send, dims, axis, old_type
):
    created = dict(old_type, tickmin=10, tickmax=1000)
    merged = updated_axis(capture_send, dims, axis, created, {"type": "log"})
    assert merged["type"] == "log"
    assert merged["range"] == pytest.approx([1, 3])


@every_axis
def test_changing_only_the_type_to_linear_converts_the_range(capture_send, dims, axis):
    created = {"type": "log", "tickmin": 10, "tickmax": 1000, "tickstep": 1}
    merged = updated_axis(capture_send, dims, axis, created, {"type": "linear"})
    assert merged["type"] == "linear"
    assert merged["range"] == pytest.approx([10, 1000])
    assert "nticks" not in merged


@every_axis
@pytest.mark.parametrize(
    "created, new_type",
    [
        ({"type": "linear", "tickmin": 0, "tickmax": 10}, "log"),
        ({"type": "log", "tickmin": 1, "tickmax": 100}, "category"),
        ({"type": "date", "tickmin": "2026-01-01", "tickmax": "2026-02-01"}, "log"),
    ],
)
def test_a_range_the_new_type_cannot_show_is_cleared(
    capture_send, dims, axis, created, new_type
):
    merged = updated_axis(capture_send, dims, axis, created, {"type": new_type})
    assert merged["type"] == new_type
    assert "range" not in merged


@every_axis
def test_naming_the_type_of_an_untyped_axis_keeps_the_range(capture_send, dims, axis):
    created = {"tickmin": 1, "tickmax": 100}
    merged = updated_axis(capture_send, dims, axis, created, {"type": "linear"})
    assert merged["range"] == [1, 100]


@every_axis
def test_repeating_the_type_keeps_the_range(capture_send, dims, axis):
    merged = updated_axis(capture_send, dims, axis, LOG_LIMITS, {"type": "log"})
    assert merged["range"] == [0, 2]


def test_changing_the_type_of_a_secondary_axis_converts_its_range(capture_send):
    axis = {"type": "log", "range": [1, 3]}
    data = [{"type": "scatter", "x": [1], "y": [10], "yaxis": "y2"}]
    pane = window({"data": data, "layout": {"yaxis2": axis}, "opts": {}})
    opts = {"layoutopts": {"plotly": {"yaxis2": {"type": "linear"}}}}
    sent = capture_send(lambda v: v.update_window_opts("w1", opts))
    update_window(pane, json.loads(json.dumps(sent["payload"], cls=NanSafeEncoder)))
    merged = pane["content"]["layout"]["yaxis2"]
    assert merged["range"] == pytest.approx([10, 1000])


@every_axis
def test_new_limits_on_a_linear_axis_stay_as_given(capture_send, dims, axis):
    limits = {"tickmin": 1, "tickmax": 100}
    updated = dict(limits, tickmax=1000)
    merged = updated_axis(capture_send, dims, axis, limits, updated)
    assert merged["range"] == [1, 1000]


def test_a_content_update_fits_its_limits_to_the_3d_log_axis():
    axis = {"type": "log", "range": [0, 2]}
    data = [{"type": "scatter3d", "x": [1], "y": [1], "z": [1]}]
    pane = window({"data": data, "layout": {"scene": {"zaxis": axis}}, "opts": {}})
    args = {
        "data": data,
        "layout": {"scene": {"zaxis": {"range": [1, 1000]}}},
        "opts": {"ztickmin": 1, "ztickmax": 1000},
    }
    update_window(pane, args)
    merged = pane["content"]["layout"]["scene"]["zaxis"]
    assert merged["range"] == pytest.approx([0, 3])
    assert UpdateHandler.window_args_are_noops(pane, args)


def test_a_content_update_keeps_an_explicit_scene_range():
    axis = {"type": "log", "range": [0, 2]}
    data = [{"type": "scatter3d", "x": [1], "y": [1], "z": [1]}]
    pane = window({"data": data, "layout": {"scene": {"zaxis": axis}}, "opts": {}})
    scene = {"zaxis": {"range": [1, 3]}}
    opts = {"ztickmin": 1, "ztickmax": 3, "layoutopts": {"plotly": {"scene": scene}}}
    update_window(pane, {"data": data, "layout": {"scene": scene}, "opts": opts})
    assert pane["content"]["layout"]["scene"]["zaxis"]["range"] == [1, 3]


def test_a_scene_update_with_nothing_set_adds_no_scene():
    data = [{"type": "scatter3d", "x": [1], "y": [1], "z": [1]}]
    pane = window({"data": data, "layout": {}, "opts": {}})
    update_window(pane, {"layout": {"scene": {"zaxis": {"range": None}}}})
    assert "scene" not in pane["content"]["layout"]
