#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""
Utilities that could be potentially useful in various different
parts of the visdom stack. Not to be used for particularly specific
helper functions.
"""

import copy
import importlib
import json
import math
import numbers
import re
import threading
import uuid
import warnings
import os
import sys

import numpy as np

# The colormap a heatmap is created with when ``opts.colormap`` is not given.
DEFAULT_HEATMAP_COLORMAP = "Viridis"

_seen_warnings = set()
_seen_warnings_lock = threading.Lock()


def _reinit_warn_once_lock_after_fork():
    """Hand a forked child a fresh lock (registered via ``register_at_fork``).

    A child forked while some thread holds ``_seen_warnings_lock``
    inherits the lock as held by a thread that does not exist in the
    child, so its first ``warn_once`` would block forever. Rebinding the
    module global here drops the stale lock. The seen-message set is
    inherited on purpose: a message the parent already suppressed stays
    suppressed in the child.
    """
    global _seen_warnings_lock
    _seen_warnings_lock = threading.Lock()


if hasattr(os, "register_at_fork"):  # POSIX only; Windows cannot fork
    os.register_at_fork(after_in_child=_reinit_warn_once_lock_after_fork)


def warn_once(msg, warningtype=None):
    """
    Raise a warning, but only once. Safe to call from any thread: the
    decision of whether a message is new is made while holding a lock, so
    two threads racing on the same message cannot both warn.
    :param str msg: Message to display
    :param Warning warningtype: Type of warning, e.g. DeprecationWarning
    """
    with _seen_warnings_lock:
        first_time = msg not in _seen_warnings
        if first_time:
            _seen_warnings.add(msg)
    if first_time:
        # Warned outside the lock: the warnings machinery may run arbitrary
        # filter callbacks, and holding the lock through it would serialize
        # every thread that warns on that machinery.
        warnings.warn(msg, warningtype, stacklevel=2)


def get_rand_id():
    """Returns a random id string"""
    return str(uuid.uuid4())


def get_new_window_id():
    """Return a string to be used for a new window"""
    return f"window_{get_rand_id()}"


def ensure_dir_exists(path):
    """Make sure the dir exists so we can write a file."""
    os.makedirs(os.path.abspath(path), exist_ok=True)


def get_visdom_path(filename=None):
    """Get the path to an asset."""
    cwd = os.path.dirname(importlib.util.find_spec("visdom").origin)
    if filename is None:
        return cwd
    return os.path.join(cwd, filename)


def _coerce_image_slider_index(index):
    """Validate and normalize a slider index to a plain Python int."""
    if _is_torch_tensor(index):
        if index.numel() != 1:
            raise TypeError("image slider index must be a single integer value")
        index = _prepare_tensor(index).item()
    elif isinstance(index, np.ndarray):
        if index.size != 1:
            raise TypeError("image slider index must be a single integer value")
        index = index.item()
    elif isinstance(index, np.generic):
        index = index.item()

    if isinstance(index, bool):
        raise TypeError("image slider index must be an integer, got bool")

    if isinstance(index, numbers.Integral):
        return int(index)

    if isinstance(index, numbers.Real):
        if not math.isfinite(index):
            raise ValueError("image slider index must be finite")
        # Check in the original precision before converting to a frame number.
        if index % 1 == 0:
            return int(index)
        raise ValueError(
            "image slider index must be an integer, got {!r}".format(index)
        )

    raise TypeError(
        "image slider index must be an integer, got {}".format(type(index).__name__)
    )


def _resolve_torch_types():
    """Return the torch tensor types to unwrap, without importing torch.

    ``import torch`` at module scope cost every ``import visdom`` well over a
    second, to build an isinstance tuple. It is not needed: a caller cannot be
    holding a tensor unless they imported torch themselves, so torch being
    absent from ``sys.modules`` is proof there is nothing here to unwrap. When
    it is present this is three attribute reads, not an import.

    The types are read fresh every call rather than cached. A cache would have
    to be invalidated whenever torch rebinds them -- a reload keeps the same
    module object, and a torch caught mid-import has no ``nn`` yet but grows
    one moments later -- and a stale entry there is silent: tensors would stop
    being converted and reach the server as unserialisable objects. Rereading
    costs a dict lookup per plotted argument, which is what the old
    module-scope list cost to iterate.

    Each type is resolved on its own. A partially initialised torch -- an
    ``import visdom`` from inside torch's own import, or a stub standing in
    for it -- can have ``Tensor`` without ``nn`` yet, and dropping the type it
    does have would pass a real tensor through unconverted, to reach the
    server as an object it cannot serialise.
    """
    torch = sys.modules.get("torch")
    if torch is None:
        return ()
    nn = getattr(torch, "nn", None)
    kinds = (getattr(torch, "Tensor", None), getattr(nn, "Parameter", None))
    return tuple(kind for kind in kinds if isinstance(kind, type))


def _is_torch_tensor(value):
    kinds = _resolve_torch_types()
    return bool(kinds) and isinstance(value, kinds)


def _prepare_tensor(tensor):
    if getattr(tensor, "is_quantized", False):
        tensor = tensor.dequantize()
    torch = sys.modules.get("torch")
    strided = getattr(torch, "strided", None)
    if strided is not None and getattr(tensor, "layout", strided) != strided:
        tensor = tensor.to_dense()
    return tensor


def _is_numpy_temporal_dtype(dtype):
    return np.issubdtype(dtype, np.datetime64) or np.issubdtype(dtype, np.timedelta64)


def _ndarray_to_list(arr):
    native = arr.tolist()
    if not _is_numpy_temporal_dtype(arr.dtype):
        return native
    raw = arr.data if np.ma.isMaskedArray(arr) else arr
    if arr.ndim == 1:
        return [str(r) if type(v) is int else v for r, v in zip(raw, native)]
    return [
        [str(r) if type(v) is int else v for r, v in zip(rrow, vrow)]
        for rrow, vrow in zip(raw, native)
    ]


def _temporal_header_keys(arr):
    raw = arr.data if np.ma.isMaskedArray(arr) else arr
    mask = np.ma.getmaskarray(arr) if np.ma.isMaskedArray(arr) else None
    native_values = arr.tolist()
    keys_per_header = []
    for idx, (raw_h, native_h) in enumerate(zip(raw, native_values)):
        if mask is not None and mask[idx]:
            keys_per_header.append((None,))
            continue
        candidates = []
        if native_h is not None:
            candidates.append(native_h)
        candidates.append(str(raw_h))
        candidates.append(raw_h)
        keys_per_header.append(tuple(candidates))
    return keys_per_header


def _lookup_dict_header(row, candidates):
    for key in candidates:
        if key in row:
            return row[key]
    return ""


def _table_cell_to_native(cell):
    """Coerce a single table cell/header to a JSON-serializable native
    type. Handles numpy scalars, 0-D arrays, and 0-D torch tensors that
    json.dumps and NanSafeEncoder cannot serialize on their own.
    """
    if _is_torch_tensor(cell):
        if cell.ndim == 0:
            cell = _prepare_tensor(cell).item()
    elif isinstance(cell, np.ndarray):
        if cell.ndim == 0:
            if np.ma.is_masked(cell):
                return None
            if _is_numpy_temporal_dtype(cell.dtype):
                native = cell.item()
                if type(native) is int:
                    return str(cell)
                cell = native
            else:
                cell = cell.item()
    elif isinstance(cell, (np.datetime64, np.timedelta64)):
        native = cell.item()
        if type(native) is int:
            return str(cell)
        cell = native
    elif isinstance(cell, np.generic):
        cell = cell.item()
    if isinstance(cell, np.floating):
        as_float = float(cell)
        if (math.isinf(as_float) and np.isfinite(cell)) or (
            as_float == 0 and cell != 0
        ):
            return str(cell)
        cell = as_float
    if cell is None or isinstance(cell, (str, int, float, bool)):
        return cell
    return str(cell)


_TABLE_NUMBER_RE = re.compile(r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$")


def _parse_unquoted_table_scalar(text):
    """Parse a trimmed string into int, float, bool, or None if it is a scalar."""
    if text == "true":
        return True
    if text == "false":
        return False
    if text == "null":
        return None
    if _TABLE_NUMBER_RE.match(text):
        if "." in text or "e" in text.lower():
            num = float(text)
            return num if math.isfinite(num) else text
        return int(text)
    return text


def parse_table_cell_value(value):
    """Convert an edited table cell value into a JSON-native scalar or string.

    - ``None``, ``bool``, ``int``, and finite ``float`` values pass through.
    - A string starting with ``'`` followed by a scalar literal or another ``'``
      strips one leading ``'`` and returns the remainder as a literal string.
    - Otherwise, trimmed ``true``, ``false``, ``null``, and JSON-format numbers
      (without leading zeros like ``007``) convert to ``bool``, ``None``,
      ``int``, or ``float``; ordinary text, quoted text, empty strings, and
      leading-zero identifiers remain strings.
    """
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if not isinstance(value, str):
        return _table_cell_to_native(value)

    if value.startswith("'"):
        rest = value[1:]
        if rest.startswith("'") or (
            _parse_unquoted_table_scalar(rest.strip()) != rest.strip()
        ):
            return rest
        return value

    stripped = value.strip()
    if not stripped:
        return value
    parsed = _parse_unquoted_table_scalar(stripped)
    return value if parsed == stripped and isinstance(parsed, str) else parsed


def _normalize_table_data(data, headers):
    """Shared normalization/validation for tabular data, currently
    used by both `table()` and `html_table()` so that the two can
    accept identical set of input shapes:

    - `data`: a 2D list/tuple of rows (each a list, tuple, 1-D numpy
      array, or 1-D torch tensor), a 2D numpy array or torch tensor, or
      a list of dicts (in which case `headers` is derived from the first
      dict's keys unless `headers` is explicitly given). A row that is
      itself a multi-dimensional array or tensor is rejected.
    - `headers`: a list/tuple/1D numpy array/1D torch tensor of column
      names. Optional only when `data` is a list of dicts.

    Returns a `(headers, rows)` tuple, both already coerced to native
    (JSON/HTML-safe) types via `_table_cell_to_native`.
    """
    if _is_torch_tensor(data):
        assert (
            data.ndim == 2
        ), "`data` as a tensor must be 2-dimensional (rows x columns)"
        data = _prepare_tensor(data).detach().cpu().tolist()
    elif isinstance(data, np.ndarray):
        assert (
            data.ndim == 2
        ), "`data` as a numpy array must be 2-dimensional (rows x columns)"
        data = _ndarray_to_list(data)
    elif data is not None and not isinstance(data, (list, tuple)):
        raise AssertionError(
            "`data` must be a list, tuple, numpy array, or tensor (got %s)"
            % type(data).__name__
        )

    header_lookup_keys = None
    if _is_torch_tensor(headers):
        assert headers.ndim == 1, "`headers` as a tensor must be 1-dimensional"
        headers = _prepare_tensor(headers).detach().cpu().tolist()
    elif isinstance(headers, np.ndarray):
        assert headers.ndim == 1, "`headers` as a numpy array must be 1-dimensional"
        if _is_numpy_temporal_dtype(headers.dtype):
            header_lookup_keys = _temporal_header_keys(headers)
        headers = _ndarray_to_list(headers)
    elif headers is not None and not isinstance(headers, (list, tuple)):
        raise AssertionError(
            "`headers` must be a list, tuple, numpy array, or tensor (got %s)"
            % type(headers).__name__
        )

    has_data = data is not None and len(data) > 0
    has_headers = headers is not None and len(headers) > 0

    if not has_data and not has_headers:
        raise AssertionError("either `data` or `headers` must be provided")

    if has_headers:
        assert isinstance(headers, (list, tuple)), (
            "headers should be a list (got %s)" % type(headers).__name__
        )

    if has_data and isinstance(data[0], dict):
        assert all(
            isinstance(row, dict) for row in data
        ), "all rows in `data` must be dicts if the first row is a dict"
        headers = list(headers) if has_headers else list(data[0].keys())
        if has_headers and header_lookup_keys is not None:
            rows = [
                [_lookup_dict_header(row, keys) for keys in header_lookup_keys]
                for row in data
            ]
        else:
            rows = [[row.get(h, "") for h in headers] for row in data]
    else:
        assert has_headers, "headers required when data rows are lists/tuples"
        if has_data:
            normalized_rows = []
            for row in data:
                if _is_torch_tensor(row) and row.ndim == 1:
                    normalized_rows.append(_prepare_tensor(row).detach().cpu().tolist())
                elif isinstance(row, np.ndarray) and row.ndim == 1:
                    normalized_rows.append(_ndarray_to_list(row))
                else:
                    normalized_rows.append(row)
            data = normalized_rows
            assert all(
                isinstance(row, (list, tuple)) for row in data
            ), "each row in `data` should be a list, tuple, 1-D numpy array, or 1-D tensor"
        headers = list(headers)
        rows = [list(r) for r in data] if has_data else []

    assert all(
        len(r) == len(headers) for r in rows
    ), "each row must have the same number of columns as headers"

    rows = [[_table_cell_to_native(cell) for cell in row] for row in rows]
    headers = [_table_cell_to_native(h) for h in headers]

    return headers, rows


#: The types a JSON document's scalars arrive as. Matched by exact type, never
#: by ``isinstance``: each of these is immutable, so a copy can hand back the
#: original object rather than build another -- which is what ``copy.deepcopy``
#: does with them too -- but a *subclass* of one carries instance state that is
#: not, and must be copied like any other object.
_JSON_SCALAR_TYPES = frozenset((str, int, float, bool, type(None)))


def copy_json_data(value):
    """Deep-copy JSON-shaped data without ``copy.deepcopy``'s per-element cost.

    Environment data is JSON all the way down -- it arrives as a parsed request
    body and leaves through ``json.dumps`` -- so copying it needs none of what
    makes ``copy.deepcopy`` general: no dispatch table lookup per element, no
    ``__reduce_ex__`` protocol, and no memo write for the scalars at the leaves,
    which is where a plot keeps its points. A list holding only scalars is
    copied by slicing it, in C, instead of one element at a time.

    Equivalent to ``copy.deepcopy`` for anything JSON can represent, and the
    three ways that could be wrong are each handled rather than assumed away:

    * **Shared references and cycles.** Containers are memoised on the way in,
      the way ``copy.deepcopy`` memoises them, so a pane reachable twice is
      copied once and still reachable twice, and a cycle terminates instead of
      exhausting the stack.
    * **Anything that is not JSON.** A tuple, a numpy array, a ``datetime``,
      and a subclass of a JSON scalar, whose instance state is no more
      immutable than any other object's -- none of them can reach the fast
      paths, and each goes to ``copy.deepcopy``, sharing this call's memo so a
      value that appears both inside and outside the JSON part is still copied
      once.
    * **Mutable leaves.** The slice shortcut is taken only when *every* element
      is one of the immutable JSON scalar types, not merely when none of them is a
      dict or a list, so a list of tuples is not quietly shared with the copy.

    Measured on realistic environments -- one 20k-point trace, or forty
    1k-point panes -- this is 8-10x faster than ``copy.deepcopy``.
    """
    return _copy_json_value(value, {})


def _copy_json_value(value, memo):
    """Copy one value, recording containers in ``memo`` as they are copied."""
    kind = type(value)
    if kind is dict:
        seen = memo.get(id(value))
        if seen is not None:
            return seen
        copied = {}
        memo[id(value)] = copied
        for key, item in value.items():
            # JSON keys are strings, and a string needs no copy. Anything else
            # is outside what this function can assume, so it takes the long
            # way round, as the value does.
            if type(key) is not str:
                key = _copy_json_value(key, memo)
            copied[key] = _copy_json_value(item, memo)
        return copied
    if kind is list:
        seen = memo.get(id(value))
        if seen is not None:
            return seen
        if _JSON_SCALAR_TYPES.issuperset(map(type, value)):
            copied = value[:]
            memo[id(value)] = copied
            return copied
        copied = []
        memo[id(value)] = copied
        for item in value:
            copied.append(_copy_json_value(item, memo))
        return copied
    if kind in _JSON_SCALAR_TYPES:
        return value
    return copy.deepcopy(value, memo)


def _sanitize_nan_key(key):
    """Unwrap a numpy scalar dict key that json cannot stringify itself.

    A non-finite *value* becomes None, but a key cannot: JSON keys are
    strings, so json writes the float itself as "NaN", "Infinity" or
    "-Infinity" -- which is exactly what this module emitted under the
    ``allow_nan=True`` default it encoded with historically. Leaving the
    float a float rather than pre-stringifying it here is what keeps
    ``sort_keys=True`` comparing it against the other numeric keys instead
    of a str against an int.

    json only recognises a real float, though, and np.float32 is not one, so
    for a non-finite numpy scalar the wrapper is what has to go. Finite keys
    are handed over untouched, numpy or not.
    """
    if not isinstance(key, np.generic):
        return key
    value = key.item()
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return value
    return key


def _sanitize_nans(obj):
    """Recursively replace NaN/Inf floats with None in nested structures.

    Also coerces numpy scalars (e.g. np.int64, np.bool_) to native Python
    types first: unlike np.floating, they aren't json-serializable on
    their own, so a value like X.min() on an integer array would
    otherwise reach json.dumps() unconverted and raise.
    """
    if isinstance(obj, np.generic):
        obj = obj.item()
    if isinstance(obj, (float, np.floating)) and (math.isnan(obj) or math.isinf(obj)):
        return None
    if isinstance(obj, dict):
        return {_sanitize_nan_key(k): _sanitize_nans(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_nans(v) for v in obj]
    return obj


# The message json raises for a NaN or an Inf under allow_nan=False. The C and
# the pure-Python encoders word it identically up to a trailing ": <repr>".
_NON_FINITE_FLOAT_ERROR = "Out of range float values are not JSON compliant"


def _is_non_finite_float_error(error):
    """Whether ``error`` is json reporting a non-finite float, and not something else.

    ``JSONEncoder`` also raises ``ValueError`` for a circular reference, and a
    circular payload handed to ``_sanitize_nans`` recurses until the
    interpreter gives up -- turning a clear "Circular reference detected" into
    a ``RecursionError``. Only the non-finite report is worth a retry.
    """
    return str(error).startswith(_NON_FINITE_FLOAT_ERROR)


def log_axis_range(limits):
    """``limits`` as the powers of ten Plotly wants, or None if one has none."""
    # A bool would pass for 0 or 1.
    if any(isinstance(limit, (bool, np.bool_)) for limit in limits):
        return None
    try:
        exponents = [math.log10(limit) for limit in limits]
    except (TypeError, ValueError):
        return None
    return exponents if all(math.isfinite(e) for e in exponents) else None


def _is_missing_value(value):
    """Whether a plotted coordinate carries no value.

    Clients mark gaps in a series with None, NaN or Inf. Only numbers can be
    NaN or Inf: a categorical axis carries strings, and passing one to
    ``math.isnan`` raises ``TypeError``, so anything non-numeric is present by
    definition.
    """
    if value is None:
        return True
    if isinstance(value, numbers.Real):
        return math.isnan(value) or math.isinf(value)
    return False


class NanSafeEncoder(json.JSONEncoder):
    """JSON encoder that converts NaN and Inf float values to None.

    Standard JSON does not support NaN/Inf. This encoder handles them
    automatically so callers don't need manual nan2none() preprocessing.

    ``_sanitize_nans`` rebuilds the whole payload in pure Python, so it runs
    only once the C encoder has proven it is needed. ``allow_nan=False`` is
    what makes that proof free: it turns a non-finite float into a
    ``ValueError`` raised at the first offending value instead of a ``NaN``
    token buried somewhere in the output. A clean payload therefore pays
    nothing for the check, and -- unlike searching the encoded output for the
    token -- a *string* containing "NaN" cannot trigger the slow path, because
    only a real non-finite float can raise.

    ``encode()`` is deliberately not overridden. ``JSONEncoder.encode`` calls
    ``self.iterencode`` internally, so overriding both sanitized every payload
    twice before the C encoder ever saw it.

    Recovering from that ``ValueError`` means re-encoding from the start, which
    is free on the ``json.dumps`` path and wrong on the other two, so the fast
    path is taken only when both of these hold:

    * ``_one_shot`` is set -- that is, ``json.dumps``, which joins the chunks
      into a single string on return regardless. ``json.dump`` streams instead,
      and restarting there would mean either buffering the whole payload, which
      costs the bounded memory that is the point of streaming, or resuming
      after the caller had already written part of the output.
    * no caller-supplied ``default()`` hook is in play, since a restart would
      hand every object the first attempt reached to the hook a second time.

    Both excluded cases sanitize up front instead: one pass, same output, and
    ``json.dump`` keeps streaming lazily.
    """

    def __init__(self, **kwargs):
        self._requested_allow_nan = kwargs.get("allow_nan", True)
        kwargs["allow_nan"] = False
        super().__init__(**kwargs)

    def _has_custom_default(self):
        """Whether ``default()`` is json's own, or a hook someone supplied.

        A subclass overrides the method; ``json.dumps(default=...)`` lands on
        the instance instead, so both spellings have to be checked.
        """
        subclassed = type(self).default is not json.JSONEncoder.default
        return subclassed or "default" in vars(self)

    def _iterencode_sanitized(self, o, _one_shot):
        """Encode a sanitized payload under the ``allow_nan`` the caller asked for.

        ``allow_nan=False`` is this encoder's detector, not a setting anyone
        requested, and the sanitized payload must not be judged by it: every
        non-finite *value* is None by now, but a non-finite *key* is still a
        float, and json is the one that turns it into "NaN", "Infinity" or
        "-Infinity". Restoring the caller's value is therefore what makes the
        two passes add up to what a single ``allow_nan``-honouring pass over
        the sanitized payload would have emitted.
        """
        encoder = self
        if self._requested_allow_nan:
            encoder = copy.copy(self)
            encoder.allow_nan = True
        return json.JSONEncoder.iterencode(
            encoder, _sanitize_nans(o), _one_shot=_one_shot
        )

    def iterencode(self, o, _one_shot=False):
        if not _one_shot or self._has_custom_default():
            return self._iterencode_sanitized(o, _one_shot)
        try:
            # Materialized so a non-finite value raises here, where the retry
            # can still start from the beginning. json.dumps is about to join
            # these chunks anyway, so this holds nothing new.
            return iter(list(json.JSONEncoder.iterencode(self, o, _one_shot=True)))
        except ValueError as error:
            if not _is_non_finite_float_error(error):
                raise
        except TypeError:
            # A numpy scalar: json cannot serialize one, but _sanitize_nans
            # coerces it via .item(). With no custom default() hook in play,
            # every TypeError arriving here is json's own.
            pass
        return self._iterencode_sanitized(o, True)
