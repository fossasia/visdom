# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Unit tests for the disk-backed scalar metric history store (issue #2177)."""

import os
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from visdom.server.history_store import ScalarHistoryStore, _PageIndex

pytestmark = pytest.mark.unit


def test_append_read_count_and_pagination(tmp_path):
    store = ScalarHistoryStore(tmp_path)

    written = store.append("main", "loss", "train", [0, 1, 2], [1.5, 1.0, 0.5])
    assert written == 3
    assert store.append("main", "loss", "val", [0, 1], [1.8, 1.2]) == 2

    assert store.count("main", "loss") == 5
    assert store.count("main", "loss", trace_name="train") == 3
    assert store.count("main", "loss", trace_name="val") == 2

    page = store.read("main", "loss", trace_name="train", offset=1, limit=2)
    assert page == [
        {"trace": "train", "x": 1, "y": 1.0},
        {"trace": "train", "x": 2, "y": 0.5},
    ]
    assert store.read("main", "loss", limit=0) == []


def test_late_page_seeks_across_batches_without_skipping_filtered_points(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(_PageIndex, "stride", 4)
    store = ScalarHistoryStore(tmp_path)
    store.append("main", "loss", "α", range(7), range(7))
    store.append("main", "loss", "β", range(7, 15), [None] * 8)
    with patch.object(
        ScalarHistoryStore, "_decode_record", wraps=store._decode_record
    ) as decode:
        page = store.read("main", "loss", offset=13, limit=2)
        assert decode.call_count == 3
    assert [p["x"] for p in page] == [13, 14]
    assert store.read("main", "loss", trace_name="β", offset=6) == page
    assert store.read("main", "loss", offset=15) == []


def test_seek_hints_rebuild_on_reopen_damage_and_replacement(tmp_path, monkeypatch):
    monkeypatch.setattr(_PageIndex, "stride", 4)
    store = ScalarHistoryStore(tmp_path)
    store.append("main", "loss", "", range(12), range(12))
    path = Path(store._window_path("main", "loss"))
    assert store.read("main", "loss", offset=10)[0]["x"] == 10

    # Replace a valid line with a damaged one without changing the file size.
    replacement = path.with_suffix(".new")
    replacement.write_bytes(path.read_bytes().replace(b'"x":0', b'"x":?', 1))
    replacement.replace(path)
    assert store.read("main", "loss", offset=10)[0]["x"] == 11
    store.append("main", "loss", "", [12], [12])
    assert store.read("main", "loss", offset=11)[0]["x"] == 12
    reopened = ScalarHistoryStore(tmp_path)
    assert reopened.count("main", "loss") == 12
    with patch.object(
        ScalarHistoryStore, "_decode_record", wraps=reopened._decode_record
    ) as decode:
        assert reopened.read("main", "loss", offset=8, limit=1)[0]["x"] == 9
        assert decode.call_count == 1

    store.delete_window("main", "loss")
    store.append("main", "loss", "", [123], [456])
    assert store.read("main", "loss", offset=8) == []
    assert store.read("main", "loss")[0]["x"] == 123


def test_cold_page_yields_between_scans_and_allows_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(_PageIndex, "stride", 4)
    ScalarHistoryStore(tmp_path).append("main", "loss", "", range(14), range(14))
    store = ScalarHistoryStore(tmp_path)
    assert store.read_page_step("main", "loss", 12, 3) is None
    store.append("main", "loss", "", [14], [14])
    assert store.read_page_step("main", "loss", 12, 3, step=1) is None
    page = store.read_page_step("main", "loss", 12, 3, step=2)
    assert [p["x"] for p in page] == [12, 13, 14]
    assert store.read_page_step("main", "loss", 120, 3) == []
    assert store.read_page_step("main", "loss", 12, 3) == page
    store._index.cache_clear()
    assert store.read_page_step("main", "loss", 12, 3, step=1) == page


def test_read_and_count_missing_window_return_empty(tmp_path):
    store = ScalarHistoryStore(tmp_path)
    assert store.read("main", "missing") == []
    assert store.count("main", "missing") == 0


@pytest.mark.parametrize("failure", ["interrupted", "short", "close"])
def test_failed_batch_can_be_retried_without_duplicate_points(tmp_path, failure):
    store = ScalarHistoryStore(tmp_path)
    store.append("main", "loss", "", [1], [10])
    path = Path(store._window_path("main", "loss"))
    original = path.read_bytes()
    with path.open("a+b", buffering=0) as handle:
        write, close = handle.write, handle.close

        def interrupted(data):
            # One complete record and the start of the next reached disk.
            count = write(data[: data.index(b"\n") + 2])
            if failure == "short":
                return count
            raise OSError("disk full")

        def failed_close():
            close()
            raise OSError("delayed write error")

        def open_archive(*args, **kwargs):
            return open(*args, **kwargs) if handle.closed else handle

        fault = (
            patch.object(handle, "close", failed_close)
            if failure == "close"
            else patch.object(handle, "write", interrupted)
        )
        with fault, patch(
            "visdom.server.history_store.open", open_archive
        ), pytest.raises(OSError):
            store.append("main", "loss", "", [2, 3], [20, 30])

    assert path.read_bytes() == original
    store.append("main", "loss", "", [2, 3], [20, 30])
    assert [p["x"] for p in store.read("main", "loss")] == [1, 2, 3]


def test_other_writer_appends_after_rollback(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    store = ScalarHistoryStore(tmp_path)
    other = ScalarHistoryStore(tmp_path)
    store.append("main", "loss", "", [1], [10])
    path = store._window_path("main", "loss")
    started = threading.Event()

    def append_other():
        started.set()
        other.append("main", "loss", "", [3], [30])

    with ThreadPoolExecutor(max_workers=1) as pool:

        def fail_after_write(*args):
            nonlocal writer
            writer = pool.submit(append_other)
            assert started.wait(5)
            with pytest.raises(TimeoutError):
                writer.result(timeout=0.2)
            raise OSError("failed before close")

        writer = None
        with patch.object(store._index(path), "appended", fail_after_write):
            with pytest.raises(OSError, match="failed before close"):
                store.append("main", "loss", "", [2], [20])
        writer.result(timeout=5)
    assert [p["x"] for p in store.read("main", "loss")] == [1, 3]


def test_rollback_does_not_truncate_a_replacement_archive(tmp_path):
    store = ScalarHistoryStore(tmp_path)
    store.append("main", "loss", "", [1], [10])
    path = Path(store._window_path("main", "loss"))
    replacement = path.with_suffix(".new")
    replacement.write_bytes(path.read_bytes() * 2)

    def replace_on_flush(*args):
        replacement.replace(path)
        raise OSError("archive replaced")

    with patch.object(store._index(str(path)), "appended", replace_on_flush):
        with pytest.raises(OSError, match="archive replaced"):
            store.append("main", "loss", "", [2], [20])
    assert store.count("main", "loss") == 2


def test_append_validates_lengths_and_scalar_types(tmp_path):
    store = ScalarHistoryStore(tmp_path)

    with pytest.raises(ValueError, match="same length"):
        store.append("main", "loss", "train", [0, 1], [1.0])

    with pytest.raises(ValueError, match="numeric"):
        store.append("main", "loss", "train", [0], ["bad"])

    with pytest.raises(ValueError, match="numeric"):
        store.append("main", "loss", "train", [True], [1.0])

    assert store.append("main", "loss", "train", [], []) == 0


def test_gaps_keep_batch_order_and_page_offsets_after_reopening(tmp_path):
    store = ScalarHistoryStore(tmp_path)
    xs = [0, 1, 2, 3, None, 5]
    ys = [1, float("nan"), np.float32("inf"), float("-inf"), 4, 5]
    assert store.append("main", "loss", "train", xs, ys) == 6
    raw = Path(store._window_path("main", "loss")).read_text()
    assert raw.count("null") == 4
    assert "NaN" not in raw and "Infinity" not in raw

    reopened = ScalarHistoryStore(tmp_path)
    assert reopened.count("main", "loss", "train") == 6
    assert reopened.read("main", "loss", offset=1, limit=4) == [
        {"trace": "train", "x": 1, "y": None},
        {"trace": "train", "x": 2, "y": None},
        {"trace": "train", "x": 3, "y": None},
        {"trace": "train", "x": None, "y": 4},
    ]
    assert reopened.read("main", "loss", offset=5) == [
        {"trace": "train", "x": 5, "y": 5}
    ]


def test_append_accepts_numpy_arrays_and_scalars(tmp_path):
    store = ScalarHistoryStore(tmp_path)
    xs = np.array([0, 1, 2], dtype=np.int64)
    ys = np.array([1.25, 0.75, 0.5], dtype=np.float32)

    assert store.append("main", "loss", "train", xs, ys) == 3
    assert store.append("main", "loss", "train", np.array([]), np.array([])) == 0
    assert store.read("main", "loss") == [
        {"trace": "train", "x": 0, "y": 1.25},
        {"trace": "train", "x": 1, "y": 0.75},
        {"trace": "train", "x": 2, "y": 0.5},
    ]


def test_delete_window_and_delete_env(tmp_path):
    store = ScalarHistoryStore(tmp_path)
    store.append("exp1", "win_a", "loss", [0], [1.0])
    store.append("exp1", "win_b", "loss", [0], [2.0])

    assert store.delete_window("exp1", "win_a") is True
    assert store.delete_window("exp1", "win_a") is False
    assert store.count("exp1", "win_a") == 0
    assert store.count("exp1", "win_b") == 1

    assert store.delete_env("exp1") is True
    assert store.delete_env("exp1") is False
    assert store.count("exp1", "win_b") == 0


def test_window_path_is_contained_in_history_root(tmp_path):
    store = ScalarHistoryStore(tmp_path)
    store.append("../escape", "../../win", "loss", [1], [2.0])

    history_root = os.path.realpath(tmp_path / "history")
    stored_files = list((tmp_path / "history").rglob("*.jsonl"))
    assert len(stored_files) == 1
    assert (
        os.path.commonpath([history_root, os.path.realpath(stored_files[0])])
        == history_root
    )


def test_distinct_env_ids_do_not_collide_and_long_or_drive_ids_work(tmp_path):
    store = ScalarHistoryStore(tmp_path)
    store.append("a/b", "loss", "train", [0], [1.0])
    store.append("a_b", "loss", "train", [0], [2.0])
    assert store.read("a/b", "loss") == [{"trace": "train", "x": 0, "y": 1.0}]
    assert store.read("a_b", "loss") == [{"trace": "train", "x": 0, "y": 2.0}]

    assert store.delete_env("a/b") is True
    assert store.read("a_b", "loss") == [{"trace": "train", "x": 0, "y": 2.0}]

    long_eid = "env_" + ("x" * 400)
    assert store.append(long_eid, "loss", "train", [1], [3.0]) == 1
    assert store.count(long_eid, "loss") == 1

    assert store.append("C:drive_env", "loss", "train", [2], [4.0]) == 1
    assert store.read("C:drive_env", "loss") == [{"trace": "train", "x": 2, "y": 4.0}]


def test_symlinks_inside_history_root_are_rejected(tmp_path):
    store = ScalarHistoryStore(tmp_path)
    store.append("real", "win", "train", [0], [1.0])
    store.append("victim", "win", "train", [0], [2.0])

    victim_dir = store._env_dir("victim")
    symlink_env = store._env_dir("alias_env")
    os.symlink(victim_dir, symlink_env)
    with pytest.raises(ValueError, match="symlink"):
        store.delete_env("alias_env")

    real_file = store._window_path("real", "win")
    # Point a hashed window path at another window inside the same env.
    store.append("real", "other", "train", [0], [3.0])
    other_file = store._window_path("real", "other")
    os.remove(other_file)
    os.symlink(real_file, other_file)
    assert os.path.islink(other_file)
    with pytest.raises(ValueError, match="symlink"):
        store.delete_window("real", "other")


@pytest.fixture(params=["partial", "invalid-utf8", "integer-limit", "nesting-limit"])
def damaged_record(request):
    if request.param == "partial":
        return b'{"t":"train","x":2,"y":'
    if request.param == "invalid-utf8":
        return b'{"t":"tr\xffain","x":1,"y":2}'
    if request.param == "integer-limit":
        limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
        if not limit:
            pytest.skip("This interpreter has no integer digit limit")
        return b'{"t":"train","x":' + b"9" * (limit + 1) + b',"y":2}'
    # CPython's JSON decoder can have a separate C recursion limit.
    # Leave the arrays open so this is still malformed on other interpreters.
    return b"[" * 12000


def test_incomplete_trailing_record_is_recovered_consistently(tmp_path, damaged_record):
    store = ScalarHistoryStore(tmp_path)
    store.append("main", "loss", "train", [0, 1], [1.0, 2.0])
    path = store._window_path("main", "loss")

    with open(path, "ab") as handle:
        handle.write(damaged_record)

    expected = [
        {"trace": "train", "x": 0, "y": 1.0},
        {"trace": "train", "x": 1, "y": 2.0},
    ]
    assert store.read("main", "loss") == expected
    assert store.count("main", "loss") == 2
    assert store.count("main", "loss", trace_name="train") == 2

    # A subsequent append separates the fragment from the next valid point.
    assert store.append("main", "loss", "train", [2], [3.0]) == 1
    assert store.count("main", "loss") == 3
    assert store.count("main", "loss", trace_name="train") == 3
    assert store.read("main", "loss") == expected + [
        {"trace": "train", "x": 2, "y": 3.0}
    ]


def test_append_preserves_large_integers_without_overflow(tmp_path):
    store = ScalarHistoryStore(tmp_path)
    big = 10**400

    assert store.append("main", "loss", "train", [0], [big]) == 1
    assert store.read("main", "loss") == [{"trace": "train", "x": 0, "y": big}]
    assert store.count("main", "loss") == 1


def test_complete_final_record_without_newline_is_preserved(tmp_path):
    store = ScalarHistoryStore(tmp_path)
    store.append("main", "loss", "train", [0], [1.0])
    path = store._window_path("main", "loss")

    with open(path, "a", encoding="utf-8") as handle:
        handle.write('{"t":"train","x":1,"y":2.0}')

    assert store.count("main", "loss") == 2
    assert store.append("main", "loss", "train", [2], [3.0]) == 1
    assert store.read("main", "loss") == [
        {"trace": "train", "x": 0, "y": 1.0},
        {"trace": "train", "x": 1, "y": 2.0},
        {"trace": "train", "x": 2, "y": 3.0},
    ]


@pytest.mark.parametrize("last_record", [b'{"t":"train","x":1,"y":2}', b"{broken"])
def test_append_only_reads_the_last_byte(tmp_path, last_record):
    store = ScalarHistoryStore(tmp_path)
    store.append("main", "loss", "train", [0], [1.0])
    path = Path(store._window_path("main", "loss"))
    original = path.read_bytes() + last_record + b"\n" + b" \t\r\n" * 200
    path.write_bytes(original)
    with path.open("a+b") as handle, patch.object(
        handle, "read", wraps=handle.read
    ) as read, patch("visdom.server.history_store.open", return_value=handle):
        assert store.append("main", "loss", "train", [2], [3.0]) == 1

    read.assert_called_once_with(1)
    assert path.read_bytes().startswith(original)
    assert store.read("main", "loss")[-1]["x"] == 2


@pytest.mark.parametrize("suffix", [b"", b" \t", b"\n \t"])
def test_malformed_newline_terminated_record_does_not_block_append(
    tmp_path, damaged_record, suffix
):
    store = ScalarHistoryStore(tmp_path)
    store.append("main", "loss", "train", [0], [1.0])
    path = Path(store._window_path("main", "loss"))
    with path.open("ab") as handle:
        handle.write(damaged_record + b"\n" + suffix)
    original = path.read_bytes()

    # Reads skip the malformed record without modifying the file.
    assert store.read("main", "loss") == [{"trace": "train", "x": 0, "y": 1.0}]
    assert store.count("main", "loss") == 1

    assert store.append("main", "loss", "train", [1], [2.0]) == 1
    separator = b"" if original.endswith(b"\n") else b"\n"
    assert (
        path.read_bytes()
        == original + separator + b'{"t":"train","x":1,"y":2.0}' + os.linesep.encode()
    )
    assert store.count("main", "loss") == 2
    assert store.read("main", "loss") == [
        {"trace": "train", "x": 0, "y": 1.0},
        {"trace": "train", "x": 1, "y": 2.0},
    ]


@pytest.mark.parametrize("ending", [b"\n", b""])
def test_malformed_middle_line_does_not_hide_later_points(
    tmp_path, damaged_record, ending
):
    store = ScalarHistoryStore(tmp_path)
    store.append("main", "loss", "train", [0], [1.0])
    path = Path(store._window_path("main", "loss"))
    with path.open("ab") as handle:
        handle.write(damaged_record + b'\n{"t":"train","x":2,"y":3.0}' + ending)
    original = path.read_bytes()

    expected = [
        {"trace": "train", "x": 0, "y": 1.0},
        {"trace": "train", "x": 2, "y": 3.0},
    ]
    assert store.read("main", "loss") == expected
    assert store.count("main", "loss") == 2
    assert path.read_bytes() == original

    assert store.append("main", "loss", "train", [3], [4.0]) == 1
    separator = b"" if ending else b"\n"
    appended = b'{"t":"train","x":3,"y":4.0}' + os.linesep.encode()
    assert path.read_bytes() == original + separator + appended
    expected.append({"trace": "train", "x": 3, "y": 4.0})
    assert store.count("main", "loss", trace_name="train") == 3
    assert store.read("main", "loss") == expected
    assert store.read("main", "loss", offset=1, limit=2) == expected[1:]


def test_append_after_incomplete_only_line(tmp_path):
    store = ScalarHistoryStore(tmp_path)
    path = store._window_path("main", "loss")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write('{"t":"train","x":')

    assert store.append("main", "loss", "train", [0], [1.5]) == 1
    assert store.read("main", "loss") == [{"trace": "train", "x": 0, "y": 1.5}]


def test_invalid_records_are_skipped_in_read_and_count(tmp_path):
    store = ScalarHistoryStore(tmp_path)
    store.append("main", "loss", "train", [0], [1.0])
    path = store._window_path("main", "loss")

    invalid_lines = [
        "null",
        "123",
        '"hello"',
        "[1, 2]",
        "{}",
        '{"x":1,"y":2.0}',
        '{"t":null,"x":1,"y":2.0}',
        '{"t":42,"x":1,"y":2.0}',
        '{"t":"train","x":1}',
        '{"t":"train","x":"bad","y":2.0}',
        '{"t":"train","x":true,"y":2.0}',
        '{"t":"train","x":1,"y":NaN}',
    ]
    with open(path, "a", encoding="utf-8") as handle:
        for line in invalid_lines:
            handle.write(line + "\n")
        handle.write('{"t":"train","x":2,"y":3.0}\n')

    store.append("main", "loss", None, [3], [4.0])
    unnamed = {"trace": "", "x": 3, "y": 4.0}
    assert store.count("main", "loss") == 3
    assert store.count("main", "loss", trace_name="train") == 2
    assert store.count("main", "loss", trace_name="") == 1
    assert store.read("main", "loss", trace_name="") == [unnamed]
    assert store.read("main", "loss") == [
        {"trace": "train", "x": 0, "y": 1.0},
        {"trace": "train", "x": 2, "y": 3.0},
        unnamed,
    ]


@pytest.mark.parametrize("delete", [False, True])
def test_concurrent_operations_preserve_each_retained_point(tmp_path, delete):
    store = ScalarHistoryStore(tmp_path)
    errors = []

    def writer():
        try:
            for i in range(50):
                store.append("main", "loss", "train", [i], [float(i)])
        except Exception as exc:
            errors.append(exc)

    def reader():
        try:
            for _ in range(50):
                store.read("main", "loss")
                store.count("main", "loss")
        except Exception as exc:
            errors.append(exc)

    def deleter():
        try:
            for _ in range(15):
                store.delete_window("main", "loss")
        except Exception as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=writer),
        threading.Thread(target=reader),
    ]
    if delete:
        threads.append(threading.Thread(target=deleter))
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    # A delete can remove only a prefix of this single writer's sequence.
    points = store.read("main", "loss")
    start = 50 - len(points) if delete else 0
    assert start >= 0
    assert points == [
        {"trace": "train", "x": i, "y": float(i)} for i in range(start, 50)
    ]
