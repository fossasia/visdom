#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

from visdom.utils.shared_utils import (
    DEFAULT_HEATMAP_COLORMAP,
    get_new_window_id,
    get_rand_id,
    _coerce_image_slider_index,
    _is_torch_tensor,
    _normalize_table_data,
    _prepare_tensor,
    _resolve_torch_types,
    log_axis_range,
)
from visdom import server
import os
import os.path
import requests
import ssl
import traceback
import threading
import websocket  # type: ignore
import json
import hashlib
import ipaddress

import datetime
import math
import re
import base64
import binascii
import datetime
import numpy as np  # type: ignore
from PIL import Image  # type: ignore
import base64 as b64  # type: ignore
from decimal import Decimal
import numbers
import operator
from urllib.parse import quote, unquote, urlparse, urlunparse
import logging
import warnings
import time
import errno
from collections import Counter, OrderedDict
from collections.abc import Mapping
from io import BytesIO, StringIO
from functools import wraps
import html

try:
    import bs4  # type: ignore

    BS4_AVAILABLE = True
except ImportError:
    BS4_AVAILABLE = False

import sys

if sys.version_info < (3, 12):
    raise RuntimeError("Visdom requires Python 3.12 or newer.")


def _normalize_tsne(Y):
    """Rescale 2-D t-SNE coordinates to [-1, 1], ignoring NaN when finding bounds."""
    Y = np.asarray(Y)
    xmin, xmax = (
        (0, 0)
        if np.all(np.isnan(Y[:, 0]))
        else (np.nanmin(Y[:, 0]), np.nanmax(Y[:, 0]))
    )
    ymin, ymax = (
        (0, 0)
        if np.all(np.isnan(Y[:, 1]))
        else (np.nanmin(Y[:, 1]), np.nanmax(Y[:, 1]))
    )
    xrange = xmax - xmin
    yrange = ymax - ymin
    normx = (
        ((Y[:, 0] - xmin) / xrange) * 2 - 1 if xrange > 0 else np.zeros_like(Y[:, 0])
    )
    normy = (
        ((Y[:, 1] - ymin) / yrange) * 2 - 1 if yrange > 0 else np.zeros_like(Y[:, 1])
    )
    return list(zip(normx, normy))


def _get_perplexity(num_entities):
    if num_entities >= 150:
        base = 50
    elif num_entities >= 21:
        base = num_entities // 3
    else:
        base = 7
    max_perplexity = max(1, (num_entities - 1) // 3)
    return min(base, max_perplexity)


NO_TSNE_BACKEND = (
    "In order to use the embeddings feature, you'll "
    "need to install a backend to support the calculation. "
    "Currently we support openTSNE "
    "(https://github.com/pavlin-policar/openTSNE) for "
    "t-SNE computation, or the bhtsne implementation at "
    "https://github.com/lvdmaaten/bhtsne/. Install openTSNE via "
    "pip install openTSNE, or install bhtsne by cloning it into "
    "the /py/visdom/extra_deps/ directory and running the "
    "installation steps as listed on that github "
    "in the created /py/visdom/extra_deps/bhtsne directory."
)

#: The t-SNE backend, resolved on first use and kept. ``None`` means the
#: search has not run yet, which is not the same as having run and found
#: nothing -- that is recorded as a function that raises.
_tsne_backend = None


def _resolve_tsne_backend():
    """Pick a t-SNE backend, preferring openTSNE over the bundled bhtsne.

    The search used to run at import time, which meant every ``import visdom``
    paid for openTSNE -- and so for scikit-learn and SciPy underneath it --
    to support ``embeddings()``, the one call that needs them. Running it here
    keeps the same preference order and the same error, and charges it to the
    callers that actually reach for a backend.
    """
    try:
        from openTSNE import TSNE as TSNE_OPEN
    except ImportError:
        pass
    else:

        def with_opentsne(X):
            perplexity = _get_perplexity(len(X))
            tsne = TSNE_OPEN(n_components=2, perplexity=perplexity, verbose=True)
            Y = tsne.fit(X)
            return _normalize_tsne(Y)

        return with_opentsne

    try:
        import visdom.extra_deps.bhtsne.bhtsne as bhtsne
    except ImportError:
        pass
    else:

        def with_bhtsne(X):
            perplexity = _get_perplexity(len(X))
            Y = bhtsne.run_bh_tsne(
                X, initial_dims=X.shape[1], perplexity=perplexity, verbose=True
            )
            return _normalize_tsne(Y)

        return with_bhtsne

    def without_a_backend(X):
        raise Exception(NO_TSNE_BACKEND)

    return without_a_backend


def do_tsne(X):
    """Embed ``X`` in two dimensions with whichever backend is installed."""
    global _tsne_backend
    if _tsne_backend is None:
        _tsne_backend = _resolve_tsne_backend()
    return _tsne_backend(X)


here = os.path.abspath(os.path.dirname(__file__))

try:
    with open(os.path.join(here, "VERSION")) as version_file:
        __version__ = version_file.read().strip()
except Exception:
    __version__ = "no_version_file"

logging.getLogger("requests").setLevel(logging.CRITICAL)
logging.getLogger("urllib3").setLevel(logging.CRITICAL)
logger = logging.getLogger(__name__)

REFUSED_STATUSES = (401, 402, 403)
REFUSALS_REMEMBERED = 100


def _one_line(text):
    return "".join(ch for ch in " ".join(text.split()) if ch.isprintable())


def _refusal_reason(body):
    """The reason a server gave for turning a request down, as one line."""
    text = (body or "").strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        for key in ("detail", "error", "message"):
            if isinstance(parsed.get(key), str) and _one_line(parsed[key]):
                return _one_line(parsed[key])[:200]
    if not text or text.startswith("<"):
        return "no reason given"
    return _one_line(text)[:200]


SESSION_IDLE_TIMEOUT = 600
SESSION_IDLE_CHECK_INTERVAL = 60

# Endpoints that change what the server holds, so replay_log() can rebuild it.
# Reads (search, compare, get_tags, ...) stay out: replaying one only asks
# the question again.
LOGGED_ENDPOINTS = frozenset(
    {
        "events",
        "update",
        "delete_env",
        "fork_env",
        "experiments/log",
        "experiments/tags",
        "experiments/hparams",
        "experiments/hparams/update",
    }
)

# Held while a line is added, so threads sharing a log don't mix theirs.
_LOG_LOCK = threading.Lock()

# requests' (connect, read) for a POST. The read half is unbounded because a
# send can carry a video the server is still writing out; a caller that
# cannot wait that long sets its own.
POST_TIMEOUT = (20, None)

KEY_HEADERS = ("X-API-KEY", "X-Visdom-Workspace")


def _is_loopback(host):
    """Whether ``host`` names this machine, and so never reaches a network."""
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _KeySession(requests.Session):
    def rebuild_auth(self, prepared_request, response):
        if self.should_strip_auth(response.request.url, prepared_request.url):
            for name in KEY_HEADERS:
                prepared_request.headers.pop(name, None)
        super().rebuild_auth(prepared_request, response)


def isstr(s):
    return isinstance(s, (str,))


def isnum(n):
    return isinstance(n, numbers.Number) and not isinstance(n, bool)


def _is_finite_real(value):
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return True


def _audio_sample_rate(rate, channels):
    """``rate`` as an int that fits the WAV header of 16-bit audio.

    The header stores the rate and the bytes per second (rate * channels * 2)
    in 32 bits each. The range is checked before anything turns ``rate`` into
    a float, so a huge int, NaN and inf are all rejected.
    """
    # A 0-d numpy array or a one-element tensor holds a plain number.
    size = rate.size if isinstance(rate, np.ndarray) else None
    if size is None and callable(getattr(rate, "numel", None)):
        size = rate.numel()
    if size == 1 and callable(getattr(rate, "item", None)):
        rate = rate.item()
    limit = 0xFFFFFFFF // (2 * channels)
    if (
        isinstance(rate, (bool, np.bool_))
        or not isinstance(rate, numbers.Real)
        or not 0 < rate <= limit
        or rate != int(rate)
    ):
        raise ValueError(
            "sample_frequency should be a positive whole number up to {} for "
            "{}-channel audio, got {!r}".format(limit, channels, rate)
        )
    return int(rate)


def isndarray(n):
    return isinstance(n, (np.ndarray))


from visdom.utils.shared_utils import NanSafeEncoder

# TODO: In appropriate places, we need to change many numpy calls to use
#       nan-aware ones, e.g., `X.max` => `np.nanmax(X)`.


def loadfile(filename):
    filename = os.fsdecode(filename)
    assert os.path.isfile(filename), "could not find file %s" % filename
    with open(filename, "rb") as fileobj:
        return fileobj.read()


# The markup _extract_svg() looks at: a comment, a CDATA section, a processing
# instruction, a declaration such as <!DOCTYPE>, an <svg> start tag or an
# </svg> end tag. The tag name may be followed by any whitespace (Inkscape puts
# each attribute on its own line), by "/" or by ">".
_SVG_MARKUP = re.compile(r"<(?:!--|!\[CDATA\[|\?|!|svg(?=[\s/>])|/svg\s*>)")
# The rest of an <svg> start tag; quoted attribute values may contain ">".
_SVG_START_TAG_REST = re.compile(r"[^>\"']*(?:(?:\"[^\"]*\"|'[^']*')[^>\"']*)*>")
_SVG_SECTION_ENDS = {"<!--": "-->", "<![CDATA[": "]]>", "<?": "?>"}


def _skip_declaration(svgstr, pos):
    """Return the index just past the declaration (such as ``<!DOCTYPE``)
    whose body starts at ``pos``, or -1 if it is not terminated.

    The quoted strings, comments, processing instructions and ``[...]``
    internal subset of a DOCTYPE may contain ">", so they are stepped over.
    """
    depth = 0
    while pos < len(svgstr):
        char = svgstr[pos]
        if char in "\"'":
            close = svgstr.find(char, pos + 1)
            if close < 0:
                return -1
            pos = close + 1
        elif svgstr.startswith(("<!--", "<?"), pos):
            # Search past the whole opener, as "<!-->" does not close itself.
            opener = "<!--" if svgstr.startswith("<!--", pos) else "<?"
            end = _SVG_SECTION_ENDS[opener]
            close = svgstr.find(end, pos + len(opener))
            if close < 0:
                return -1
            pos = close + len(end)
        elif char == ">" and depth <= 0:
            return pos + 1
        else:
            depth += {"[": 1, "]": -1}.get(char, 0)
            pos += 1
    return -1


def _extract_svg(svgstr):
    """Return the root ``<svg>`` element of ``svgstr``, or None if it has none.

    Comments, CDATA sections, processing instructions and declarations are
    skipped, so ``<svg>`` text inside them is neither taken for the root nor
    for its end. A self-closing root is returned as it is; otherwise the
    element runs to the last ``</svg>``. The input is read in a single pass,
    so malformed markup cannot make it slow.
    """
    start = end = None
    pos = 0
    while True:
        match = _SVG_MARKUP.search(svgstr, pos)
        if match is None:
            break
        token = match.group(0)
        pos = match.end()
        if token == "<svg":
            if start is not None:
                continue
            tag = _SVG_START_TAG_REST.match(svgstr, pos)
            if tag is None:
                return None
            if svgstr[tag.end() - 2] == "/":
                return svgstr[match.start() : tag.end()]
            start, pos = match.start(), tag.end()
        elif token.startswith("</"):
            if start is not None:
                end = pos
        else:
            if token in _SVG_SECTION_ENDS:
                close = svgstr.find(_SVG_SECTION_ENDS[token], pos)
                if close >= 0:
                    close += len(_SVG_SECTION_ENDS[token])
            else:
                close = _skip_declaration(svgstr, pos)
            if close < 0:
                break
            pos = close
    if start is None or end is None:
        return None
    return svgstr[start:end]


# Anything not 'append' replaces the data, so a typo such as 'apend' would
# silently wipe the plot. 'insert' and 'new' are kept because the examples
# use them to add a trace.
LINE_UPDATES = (None, "append", "replace", "remove", "insert", "new")


def _check_line_update(update):
    """Raise for an ``update`` that line/scatter/learning_curve don't know."""
    # A str check first: a list reaches here as a numpy array, whose `in`
    # compares element by element and would let ['append'] through.
    if not (update is None or isinstance(update, str)) or update not in LINE_UPDATES:
        raise ValueError(
            "update must be one of {}, got {!r}".format(LINE_UPDATES, update)
        )


def _finite_range(ar, *, as_float=True):
    """Smallest and largest finite value in `ar`, or `None` if it has none.

    This is `ar[np.isfinite(ar)].min()/.max()`, except that the mask does not
    materialise: the fancy index builds a compacted copy of every finite
    element just to read two numbers off it, which on an image-sized array is
    a second full array per call. `fmin`/`fmax` skip NaN the same way and
    reduce in place, so only an infinity -- which they propagate rather than
    skip -- needs the mask at all. Set `as_float=False` to retain extended
    floating-point extrema for image normalization.
    """
    if ar.size == 0:
        return None
    ar_min = np.fmin.reduce(ar, axis=None)
    ar_max = np.fmax.reduce(ar, axis=None)
    if np.isnan(ar_min):  # fmin only returns NaN when every value is NaN
        return None
    if np.isneginf(ar_min) or np.isposinf(ar_max):
        finite = ar[np.isfinite(ar)]
        if finite.size == 0:
            return None
        ar_min, ar_max = finite.min(), finite.max()
    if as_float:
        return float(ar_min), float(ar_max)
    return ar_min.item(), ar_max.item()


def _split_i64_u64_to_f64_parts(array):
    """Split integer values into exact float64 high and low 32-bit parts."""
    integer = np.uint64 if array.dtype.kind == "u" else np.int64
    values = array.astype(integer, copy=False)
    high = (values >> integer(32)).astype(np.float64)
    high *= 4294967296.0
    low = (values & integer(0xFFFFFFFF)).astype(np.float64)
    return high, low


def _exact_64bit_sum_to_f64(grid, vectors):
    """Add integer operands exactly before a single float64 rounding."""
    grid, vectors = np.broadcast_arrays(grid, vectors)
    high, low = _split_i64_u64_to_f64_parts(grid)
    vector_high, vector_low = _split_i64_u64_to_f64_parts(vectors)
    # Each component sum has at most 33 significant bits, so these additions
    # are exact in float64. High parts remain multiples of 2**32; only the
    # final addition rounds, including when opposing integers nearly cancel.
    high += vector_high
    low += vector_low
    high += low
    return high


def _quiver_tips(grid, vectors):
    """Add offsets without losing masks or exact integer cancellation."""
    if np.ma.isMaskedArray(grid) or np.ma.isMaskedArray(vectors):
        tips = grid + vectors
        grid_data, vector_data = np.ma.getdata(grid), np.ma.getdata(vectors)
        if grid_data.dtype.kind in "iu" and vector_data.dtype.kind in "iu":
            mask = np.ma.getmaskarray(tips)
            exact = _quiver_tips(grid_data, vector_data)
            # column_stack drops masks later. Preserve masked addition's
            # backing values too, so hidden shafts still end at their origin.
            return np.ma.array(
                np.where(mask, np.ma.getdata(tips), exact), mask=mask, copy=False
            )
        return tips

    grid = np.asarray(grid)
    vectors = np.asarray(vectors)
    dtype = np.result_type(grid, vectors)

    if grid.dtype.kind in "iu" and vectors.dtype.kind in "iu":
        if dtype.kind not in "iu":
            # Mixed signed/unsigned operands can promote to float64.
            return _exact_64bit_sum_to_f64(grid, vectors)
    else:
        return grid + vectors

    # Keep NumPy's vectorized path for integer-promoting combinations.
    grid, vectors = np.broadcast_arrays(
        np.asarray(grid, dtype=dtype),
        np.asarray(vectors, dtype=dtype),
    )

    with np.errstate(over="ignore"):
        tips = grid + vectors

    if dtype.kind == "u":
        wrapped = tips < grid
    else:
        wrapped = ((grid >= 0) & (vectors >= 0) & (tips < 0)) | (
            (grid < 0) & (vectors < 0) & (tips >= 0)
        )

    if not np.any(wrapped):
        return tips
    if dtype.itemsize == 8 and np.all(wrapped):
        return _exact_64bit_sum_to_f64(grid, vectors)

    result = np.asarray(tips, dtype=np.float64)
    if dtype.itemsize < 8:
        # Even the sum of two uint32 values fits exactly in int64 and float64.
        result[wrapped] = (
            grid[wrapped].astype(np.int64) + vectors[wrapped].astype(np.int64)
        ).astype(np.float64)
    else:
        result[wrapped] = _exact_64bit_sum_to_f64(grid[wrapped], vectors[wrapped])
    return result


def _float_image_to_uint8(img, normalize):
    """Scale and clip floating-point pixels before encoding."""
    finite_range = _finite_range(img, as_float=False)
    if finite_range is not None:
        img_min, img_max = finite_range
    else:
        img_min, img_max = 0.0, 0.0
    if normalize:
        if img_max > img_min:
            with np.errstate(over="ignore"):
                span = img_max - img_min
            if span > np.finfo(img.dtype).max.item():
                scale = max(abs(img_min), abs(img_max))
                img = img / scale
                img_min, img_max = img_min / scale, img_max / scale
                span = img_max - img_min
            img = (img - img_min) / span * 255.0
        else:
            img = np.zeros_like(img)
    elif img_min >= -1e-5 and img_max <= 1.0 + 1e-5:
        img = img * 255.0
    elif img_min >= -1.0 - 1e-5 and img_max <= 1.0 + 1e-5:
        img = (img + 1.0) / 2.0 * 255.0
    img = np.nan_to_num(img, nan=0.0, posinf=255.0, neginf=0.0)
    img = np.uint8(np.clip(img, 0, 255))

    return img


def _json_strings(value):
    """``value`` with an ndarray turned into a list and bytes decoded to text."""
    if isndarray(value):
        value = value.tolist()
    if isinstance(value, (list, tuple)):
        return [_json_strings(item) for item in value]
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _title2str(opts):
    if opts.get("title") is not None:
        if isnum(opts.get("title")):
            title = str(opts.get("title"))
            logger.warning("Numerical title %s has been cast to a string" % title)
            opts["title"] = title
            return opts
        else:
            return opts


def _scrub_dict(d):
    """Recursively drop the keys whose value is None; Plotly rejects nulls.

    A key survives on ``v is not None`` alone. The test used to also require
    ``_scrub_dict(v) is not None``, which can never fail -- a dict comes back a
    dict (an emptied one included) and anything else comes back itself -- so it
    only bought a second full recursion per key, doubling the work at every
    level of nesting.
    """
    if isinstance(d, dict):
        return {k: _scrub_dict(v) for k, v in d.items() if v is not None}
    return d


def _scrub_layout_update(layout):
    """Drop unset fields without turning them into explicit empty-dict resets."""
    if not isinstance(layout, dict):
        return layout
    result = {}
    for name, value in layout.items():
        if value is None:
            continue
        cleaned = _scrub_layout_update(value)
        # A supplied {} resets an object; a dict emptied by scrubbing is omitted.
        if isinstance(value, dict) and value and not cleaned:
            continue
        result[name] = cleaned
    return result


TICK_FIELD_SUFFIXES = (
    "type",
    "label",
    "tickmin",
    "tickmax",
    "tickvals",
    "ticklabels",
    "tick",
    "tickfont",
    "tickstep",
)


def _axis_range(axis, opts):
    """Plotly ``range`` for ``opts``' tick limits, or None to autorange.

    Plotly reads the range of a log axis as powers of ten, so the limits, which
    are data values, are converted. A log axis has no place for a limit that is
    not positive, so it autoranges instead.
    """
    limits = [opts.get(axis + "tickmin"), opts.get(axis + "tickmax")]
    if any(limit is None for limit in limits):
        return None
    if opts.get(axis + "type") != "log":
        return limits
    exponents = log_axis_range(limits)
    if exponents is None:
        warnings.warn(
            "{0}tickmin and {0}tickmax should be finite positive numbers on a "
            "log axis, got {1!r} and {2!r}; ignoring them".format(axis, *limits),
            UserWarning,
        )
        return None
    return exponents


def _axisformat(xy, opts):
    fields = TICK_FIELD_SUFFIXES
    if any(opts.get(xy + i) is not None for i in fields):
        label = opts.get(xy + "label")
        return {
            "type": opts.get(xy + "type"),
            "title": {"text": label} if label is not None else None,
            "range": _axis_range(xy, opts),
            "tickvals": opts.get(xy + "tickvals"),
            "ticktext": opts.get(xy + "ticklabels"),
            "dtick": opts.get(xy + "tickstep"),
            "showticklabels": opts.get(xy + "tick"),
            "tickfont": opts.get(xy + "tickfont"),
            "automargin": opts.get("tight_layout", False) or None,
        }


def _axisformat3d(xyz, opts):
    fields = TICK_FIELD_SUFFIXES
    if any(opts.get(xyz + i) is not None for i in fields):
        tick_range = _axis_range(xyz, opts)
        # A zero step means automatic ticks to Plotly, so it gets no nticks.
        # Nor do date bounds, which Plotly takes as strings: there is no
        # dividing their span, and the step reaches Plotly as dtick anyway.
        has_step = (
            tick_range is not None
            and bool(opts.get(xyz + "tickstep"))
            and all(
                isinstance(opts.get(xyz + i), numbers.Real)
                for i in ("tickmin", "tickmax", "tickstep")
            )
        )
        label = opts.get(xyz + "label")
        return {
            "type": opts.get(xyz + "type"),
            "title": {"text": label} if label is not None else None,
            "range": tick_range,
            "tickvals": opts.get(xyz + "tickvals"),
            "ticktext": opts.get(xyz + "ticklabels"),
            "nticks": (
                (tick_range[1] - tick_range[0]) / opts.get(xyz + "tickstep")
                if has_step
                else None
            ),
            "dtick": opts.get(xyz + "tickstep"),
            "showticklabels": opts.get(xyz + "tick"),
            "tickfont": opts.get(xyz + "tickfont"),
        }


def _secondary_axes(layout):
    """Names of the extra x and y axes in ``layout``, such as ``yaxis2``."""
    return [name for name in layout if re.fullmatch(r"[xy]axis\d+", str(name))]


def _opts2layout(opts, is3d=False, *, partial=False):
    tight = opts.get("tight_layout", False)
    layout = {
        "showlegend": opts.get("showlegend", opts.get("legend") is not None),
        "title": {"text": opts["title"]} if opts.get("title") is not None else None,
        "margin": {
            "l": opts.get("marginleft", 0 if (is3d or tight) else 60),
            "r": opts.get("marginright", 0 if tight else 60),
            "t": opts.get("margintop", 20 if is3d else (30 if tight else 60)),
            "b": opts.get("marginbottom", 0 if (is3d or tight) else 60),
        },
    }

    if partial:
        # Creation defaults must not overwrite options omitted from an update.
        if "legend" not in opts and "showlegend" not in opts:
            del layout["showlegend"]
        if "tight_layout" not in opts:
            layout["margin"] = {
                side: opts[option]
                for side, option in (
                    ("l", "marginleft"),
                    ("r", "marginright"),
                    ("t", "margintop"),
                    ("b", "marginbottom"),
                )
                if option in opts
            }
            if not layout["margin"]:
                del layout["margin"]

    if is3d:
        layout["scene"] = {
            "xaxis": _axisformat3d("x", opts),
            "yaxis": _axisformat3d("y", opts),
            "zaxis": _axisformat3d("z", opts),
            "aspectmode": opts.get("aspectmode"),
            "aspectratio": opts.get("aspectratio"),
        }
    else:
        layout["xaxis"] = _axisformat("x", opts)
        layout["yaxis"] = _axisformat("y", opts)

    if opts.get("stacked") or (partial and opts.get("stacked") is not None):
        layout["barmode"] = "stack" if opts.get("stacked") else "group"

    layout_opts = opts.get("layoutopts")
    if layout_opts is not None:
        if "plotly" in layout_opts:
            layout.update(layout_opts["plotly"])
    layout = _normalize_title_strings(layout)
    if not partial:
        layout = _scrub_dict(layout)
        if tight and not is3d:
            for axis in ("xaxis", "yaxis", *_secondary_axes(layout)):
                axis_options = layout.setdefault(axis, {})
                if isinstance(axis_options, dict):
                    axis_options.setdefault("automargin", True)
        return layout

    layout = _scrub_layout_update(layout)
    if not is3d and opts.get("tight_layout") is not None:
        for axis in ("xaxis", "yaxis", *_secondary_axes(layout)):
            axis_options = layout.get(axis)
            if axis_options is None:
                layout[axis] = {"automargin": bool(tight)}
            elif isinstance(axis_options, dict) and axis_options:
                axis_options.setdefault("automargin", bool(tight))
    return layout


def _normalize_labels(Y, max_label=None):
    """
    Normalizes arbitrary labels (int, float, string) to 1-based indices.
    Returns:
        Y_normalized (np.ndarray): 1-based integer labels
        label_values (np.ndarray or None): Original unique label values, or None if Y
                                           was already a valid set of 1-based integer labels.
        K (int): Number of unique labels
    """
    # A compact legend can name sparse labels by their sorted unique values.
    Y = np.ravel(Y)

    try:
        with np.errstate(invalid="ignore"):
            is_integer_labels = (
                np.issubdtype(Y.dtype, np.number)
                and np.equal(np.mod(Y, 1), 0).all()
                and np.nanmin(Y) >= 1
                and int(np.nanmax(Y)) <= np.iinfo(int).max
                and (max_label is None or int(np.nanmax(Y)) <= max_label)
            )
    except TypeError:
        is_integer_labels = False

    if is_integer_labels:
        Y_normalized = Y.astype(int, copy=False)
        K = int(np.nanmax(Y_normalized))
        label_values = None
    else:
        if np.issubdtype(Y.dtype, np.number):
            assert np.isfinite(Y).all(), "labels must be finite (no NaN/Inf)"
        label_values = np.unique(Y)
        K = len(label_values)
        Y_normalized = (np.searchsorted(label_values, Y) + 1).astype(int)

    return Y_normalized, label_values, K


def _markerColorCheck(mc, X, Y, L):
    assert isndarray(mc), "mc should be a numpy ndarray"
    if mc.ndim == 1:
        valid = (mc.shape[0] >= L) or (mc.shape[0] == X.shape[0])
    elif mc.ndim == 2:
        valid = (mc.shape[1] == 3) and (
            (mc.shape[0] >= L) or (mc.shape[0] == X.shape[0])
        )
    else:
        valid = False

    assert valid, (
        "marker colors have to be of size `%d` or `%d x 3` "
        "(per-point) or at least `%d` or at least `%d x 3` "
        "(palette), but got: %s"
    ) % (
        X.shape[0],
        X.shape[0],
        L,
        L,
        "x".join(map(str, mc.shape)),
    )

    assert (mc >= 0).all(), "marker colors have to be >= 0"
    assert (mc <= 255).all(), "marker colors have to be <= 255"
    assert (mc == np.floor(mc)).all(), "marker colors are assumed to be ints"

    mc = np.uint8(mc)

    if mc.ndim == 1:
        markercolor = ["rgba(0, 0, 255, %s)" % alpha for alpha in (mc / 255.0).tolist()]
    else:
        markercolor = ["#%02x%02x%02x" % (r[0], r[1], r[2]) for r in mc.tolist()]

    labels = Y.tolist()
    if mc.shape[0] != X.shape[0]:
        markercolor = [markercolor[label - 1] for label in labels]

    ret = {}
    for label, color in zip(labels, markercolor):
        ret.setdefault(label, []).append(color)

    return ret


def _markerSizeCheck(ms, X, Y):
    """Validate and return per-point marker sizes as a numpy array."""
    if isinstance(ms, (list, tuple)):
        ms = np.array(ms, dtype=float)
    assert isndarray(ms), "markersize array should be a numpy ndarray"
    assert ms.ndim == 1, "markersize array should be 1-dimensional"
    assert (ms > 0).all(), "all marker sizes must be positive"

    if ms.shape[0] == X.shape[0]:
        return np.array(ms, dtype=float)

    K = int(np.nanmax(Y)) if len(Y) > 0 else 0
    assert ms.shape[0] >= K, (
        "markersize should be of size `%d` (per-point) or at least `%d` "
        "(per-label), but got: %d" % (X.shape[0], K, ms.shape[0])
    )

    if len(Y) == 0:
        return np.array([], dtype=float)

    return ms[np.asarray(Y) - 1].astype(float)


def _lineColorCheck(lc, K):
    assert isndarray(lc), "lc should be a numpy ndarray"
    assert (
        lc.ndim == 2 and lc.shape[1] == 3
    ), "lc should be a 2-D Kx3 ndarray, but got shape: %s" % "x".join(
        map(str, lc.shape)
    )
    assert lc.shape[0] == K, "lc should be same shape as K"

    assert (lc >= 0).all(), "line colors have to be >= 0"
    assert (lc <= 255).all(), "line colors have to be <= 255"
    assert (lc == np.floor(lc)).all(), "line colors are assumed to be ints"

    # Safe to truncate: the checks above guarantee integer-valued entries in [0, 255].
    lc = np.uint8(lc)

    return ["#%02x%02x%02x" % (i[0], i[1], i[2]) for i in lc.tolist()]


def _dashCheck(dash, K):
    assert isndarray(dash), "dash should be a numpy ndarray"
    assert dash.shape[0] == K, "dash should be same shape as K"

    return dash


def _assert_opts(opts):
    remove_nones = ["title"]
    for to_remove in remove_nones:
        if to_remove in opts and opts[to_remove] is None:
            logger.warning(
                "None-incompatible opt {} was provided None value "
                "and was thus ignored".format(to_remove)
            )
            del opts[to_remove]

    if opts.get("color"):
        assert isstr(opts.get("color")), "color should be a string"

    if opts.get("colormap"):
        assert isstr(opts.get("colormap")), "colormap should be string"

    if opts.get("mode"):
        assert isstr(opts.get("mode")), "mode should be a string"

    if opts.get("aspectmode") is not None:
        assert opts.get("aspectmode") in (
            "auto",
            "cube",
            "data",
            "manual",
        ), "aspectmode should be one of 'auto', 'cube', 'data', 'manual'"

    if opts.get("aspectratio") is not None:
        ar = opts.get("aspectratio")
        assert isinstance(ar, dict) and all(
            k in ar for k in ("x", "y", "z")
        ), "aspectratio should be a dict with 'x', 'y' and 'z' keys"
        assert all(
            isnum(ar[k]) and math.isfinite(ar[k]) and ar[k] > 0 for k in ("x", "y", "z")
        ), "aspectratio values should be finite positive numbers"

    if opts.get("markersymbol"):
        assert isstr(opts.get("markersymbol")), "marker symbol should be string"

    if opts.get("markersize") is not None:
        ms = opts.get("markersize")
        if isinstance(ms, (list, tuple, np.ndarray)):
            assert np.all(np.asarray(ms) > 0), "all marker sizes must be positive"
        else:
            assert isnum(ms) and ms > 0, "marker size should be a positive number"

    if opts.get("markerborderwidth"):
        assert (
            isnum(opts.get("markerborderwidth")) and opts.get("markerborderwidth") >= 0
        ), "marker border width should be a nonnegative number"

    if opts.get("columnnames"):
        assert isinstance(
            opts.get("columnnames"), list
        ), "columnnames should be a list with column names"

    if opts.get("rownames"):
        assert isinstance(
            opts.get("rownames"), list
        ), "rownames should be a list with row names"

    jpgquality = opts.get("jpgquality")
    if jpgquality is not None:
        if not (
            _is_finite_real(jpgquality)
            and 0 <= jpgquality <= 100
            and jpgquality == int(jpgquality)
        ):
            raise AssertionError("JPG quality must be an integer between 0 and 100")
        opts["jpgquality"] = int(jpgquality)

    if opts.get("compresslevel") is not None:
        assert isinstance(
            opts.get("compresslevel"), numbers.Integral
        ) and not isinstance(
            opts.get("compresslevel"), bool
        ), "PNG compress level should be an integer"
        assert (
            0 <= opts.get("compresslevel") <= 9
        ), "PNG compress level should be an integer between 0 and 9"

    if opts.get("opacity"):
        assert isnum(opts.get("opacity")), "opacity should be a number"
        assert (
            0 <= opts.get("opacity") <= 1
        ), "opacity should be a number between 0 and 1"

    if opts.get("fps"):
        assert isnum(opts.get("fps")), "fps should be a number"
        assert opts.get("fps") > 0, "fps must be greater than 0"

    if "title" in opts and opts.get("title") is not None:
        assert isstr(opts.get("title")), "title should be a string"


def _assert_sunburst_opts(opts):
    """
    Validation for opts that are specific for sunburst charts.
    Kept separate from `_assert_opts` on purpose --`_assert_opts`
    is called by every plot type, and these keys (especially the
    generic-sounding `size`) are not reserved names elsewhere, so
    validating them globally would risk breaking unrelated plot calls that
    happen to carry an opts key of the same name for unrelated reasons.
    """
    if opts.get("font_size") is not None or opts.get("size") is not None:
        fs = opts.get("font_size")
        fs = fs if fs is not None else opts.get("size")
        assert isnum(fs) and fs > 0, "font_size should be a positive number"

    if opts.get("line_width") is not None or opts.get("marker_width") is not None:
        lw = opts.get("line_width")
        lw = lw if lw is not None else opts.get("marker_width")
        assert isnum(lw) and lw >= 0, "line_width should be a nonnegative number"

    if opts.get("font_color") is not None:
        assert isstr(opts.get("font_color")), "font_color should be a string"

    if opts.get("maxdepth") is not None:
        md = opts.get("maxdepth")
        assert isinstance(md, (int, np.integer)) and not isinstance(
            md, bool
        ), "maxdepth should be an integer"
        assert (
            md == -1 or md >= 1
        ), "maxdepth should be -1 (show all levels) or a positive integer"

    if opts.get("branchvalues") is not None:
        assert opts.get("branchvalues") in (
            "total",
            "remainder",
        ), "branchvalues must be 'total' or 'remainder'"


#: Extra types ``_to_numpy`` should unwrap, beyond the torch ones it finds on
#: its own. Left here as the extension point the module-scope list used to be.
torch_types = []


def _to_numpy(a):
    if isinstance(a, list):
        return np.array(a)
    # one isinstance against the whole tuple rather than a Python loop: this
    # runs per argument of every plot call, and with no torch imported and
    # nothing registered in torch_types it is a single dict lookup.
    kinds = _resolve_torch_types()
    if torch_types:
        kinds = tuple(torch_types) + kinds
    if kinds and isinstance(a, kinds):
        a = a.detach().cpu()
        if _is_torch_tensor(a):
            a = _prepare_tensor(a)
            torch = sys.modules.get("torch")
            bfloat16 = getattr(torch, "bfloat16", None)
            if bfloat16 is not None and getattr(a, "dtype", None) == bfloat16:
                a = a.float()
        return a.numpy()
    return a


def _plain_array(a):
    """Return ``a`` as a plain array, keeping the mask of a masked array.

    ``np.asarray`` alone drops the mask, so hidden values would be plotted.
    """
    if np.ma.isMaskedArray(a):
        return np.ma.array(np.asarray(a), mask=np.ma.getmask(a))
    return np.asarray(a)


def _dates_to_text(values):
    """Return ``values`` with every date as ISO 8601 text.

    Plotly reads that text as dates, while JSON has no date type and NumPy
    can't stack dates next to numbers. A missing date (``NaT``) becomes None.
    A time with a time zone is converted to UTC, because Plotly ignores the zone.
    Anything else is kept, and an array without dates is returned as it is.
    """
    data = np.asarray(values)
    if data.dtype.kind == "M":
        if np.datetime_data(data.dtype)[0] == "Y":
            # "2026" alone would be read as a number, "2026-01-01" is a date.
            data = data.astype("datetime64[D]")
        # A single date gives a plain string here, asarray makes it an array.
        text = np.asarray(np.datetime_as_string(data), dtype=object)
        text[np.isnat(data)] = None
    elif data.dtype.kind == "O":
        dates = [
            (index, value)
            for index, value in np.ndenumerate(data)
            if isinstance(value, (np.datetime64, datetime.date))
        ]
        if not dates:
            return values
        text = data.copy()
        for index, value in dates:
            if isinstance(value, np.datetime64):
                text[index] = _dates_to_text(np.array([value]))[0]
            elif value != value:
                # pandas' NaT is a date too, and the only one not equal to itself.
                text[index] = None
            else:
                if isinstance(value, datetime.datetime) and value.utcoffset():
                    value = value.astimezone(datetime.timezone.utc)
                text[index] = value.isoformat()
    else:
        return values

    if np.ma.isMaskedArray(values):
        return np.ma.array(text, mask=np.ma.getmask(values))
    return text


def _booleans_to_numbers(values):
    """Return ``values`` as an array with ``True`` and ``False`` as 1 and 0."""
    values = _plain_array(values)
    if values.dtype.kind == "b":
        return values.astype(int)
    if values.dtype.kind != "O":
        return values
    numbers = values.copy()
    # Writing to a masked array would show the hidden points, its data doesn't.
    data = np.asarray(numbers)
    for index, value in np.ndenumerate(data):
        if isinstance(value, (bool, np.bool_)):
            data[index] = int(value)
    return numbers


def _stackable_dates(*columns):
    """Return ``columns`` ready to be stacked, with dates as text.

    Stacking a boolean array next to numbers gives 0 and 1. Next to text it
    would not, so it is converted here. Columns can be None.
    """
    texts = [None if column is None else _dates_to_text(column) for column in columns]
    if all(text is column for text, column in zip(texts, columns)):
        return columns
    return [None if text is None else _booleans_to_numbers(text) for text in texts]


def _plain_scalar(value, what):
    """Turn a one-element tensor or numpy value into a plain Python number.

    Anything else is returned as it is, except a complex number, which JSON
    can't carry.
    """
    item = getattr(value, "item", None)
    if callable(item):
        numel = getattr(value, "numel", None)
        count = numel() if callable(numel) else getattr(value, "size", 1)
        if count != 1:
            raise TypeError(
                "{} must be a single value, got {} values".format(what, count)
            )
        # A masked value is missing; item() would give its hidden fill instead.
        if np.ma.is_masked(value):
            return None
        value = item()
    if isinstance(value, (complex, np.complexfloating)):
        raise TypeError("{} must be a real number, got {}".format(what, value))
    if not isinstance(value, np.floating):
        return value
    # np.longdouble.item() stays a numpy scalar, which json can't encode.
    number = float(value)
    # A float can't hold it, and inf or 0 would send a different value. The
    # message uses str(): format() would print the value as that float.
    if math.isinf(number) and np.isfinite(value):
        raise ValueError("{} is too large to send: {!s}".format(what, value))
    if number == 0 and value != 0:
        raise ValueError("{} is too small to send: {!s}".format(what, value))
    return number


def pytorch_wrap(f):
    @wraps(f)
    def wrapped_f(*args, **kwargs):
        args = (_to_numpy(arg) for arg in args)
        kwargs = {k: _to_numpy(v) for (k, v) in kwargs.items()}
        return f(*args, **kwargs)

    return wrapped_f


def _ravel_preserving_mask(arr):
    """Flatten ``arr`` to 1-D while preserving MaskedArray masks and object sequences."""
    if np.ma.isMaskedArray(arr):
        return np.ma.ravel(arr)
    if isinstance(arr, (list, tuple)):
        return np.array(arr, dtype=object).ravel()
    return np.ravel(arr)


def _filter_binary_clf_inputs(y_true, y_score):
    """Validate and mask-filter binary classification labels and scores."""
    y_true_masked = np.ma.isMaskedArray(y_true)
    y_score_masked = np.ma.isMaskedArray(y_score)
    if isinstance(y_true, (list, tuple)) and not y_true_masked:
        y_true_arr = np.array(y_true, dtype=object)
    else:
        y_true_arr = np.asarray(y_true)
    y_score_arr = np.asarray(y_score)

    if y_true_arr.ndim != 1:
        raise ValueError("y_true should have 1 dim")
    if y_score_arr.ndim != 1:
        raise ValueError("y_score should have 1 dim")
    if y_true_arr.shape[0] != y_score_arr.shape[0]:
        raise ValueError("y_true and y_score should match")

    if y_true_masked or y_score_masked:
        mask = np.zeros(y_true_arr.shape[0], dtype=bool)
        if y_true_masked:
            mask |= np.ma.getmaskarray(y_true)
        if y_score_masked:
            mask |= np.ma.getmaskarray(y_score)
        if mask.any():
            keep = ~mask
            y_true_arr = y_true_arr[keep]
            y_score_arr = y_score_arr[keep]

    if y_true_arr.shape[0] == 0:
        raise ValueError("y_true and y_score should be non-empty")
    if not np.all(np.isfinite(y_score_arr)):
        raise ValueError("y_score should only contain finite values")

    if y_true_arr.dtype.kind in ("f", "c"):
        if not np.all(np.isfinite(y_true_arr)):
            raise ValueError("y_true should only contain finite values")
    elif y_true_arr.dtype.kind in ("M", "m"):
        if np.any(np.isnat(y_true_arr)):
            raise ValueError("y_true should only contain finite values")
    elif y_true_arr.dtype == object:
        kinds = _resolve_torch_types()
        if torch_types:
            kinds = tuple(torch_types) + kinds
        raw_vals = y_true_arr.tolist()
        if kinds and any(isinstance(v, kinds) for v in raw_vals):
            raw_vals = [_to_numpy(v) for v in raw_vals]
            y_true_arr = np.array(raw_vals, dtype=object)
        for val in raw_vals:
            if _is_missing(val):
                raise ValueError(_LABEL_KINDS)
            if isinstance(val, Decimal) and not val.is_finite():
                raise ValueError("y_true should only contain finite values")
            if isinstance(val, complex) and not (
                math.isfinite(val.real) and math.isfinite(val.imag)
            ):
                raise ValueError("y_true should only contain finite values")
            if isinstance(val, (np.floating, np.complexfloating)) and not bool(
                np.isfinite(val)
            ):
                raise ValueError("y_true should only contain finite values")
            if isinstance(val, np.ndarray) and val.ndim == 0:
                if val.dtype.kind in ("f", "c") and not bool(np.isfinite(val)):
                    raise ValueError("y_true should only contain finite values")
                if val.dtype.kind in ("M", "m") and bool(np.isnat(val)):
                    raise ValueError("y_true should only contain finite values")
            if isinstance(val, float) and not math.isfinite(val):
                raise ValueError("y_true should only contain finite values")

    return y_true_arr, y_score_arr


def _binary_clf_curve(y_true, y_score, pos_label=1):
    """Compute true/false positives per distinct score threshold."""
    y_true_arr, y_score_arr = _filter_binary_clf_inputs(y_true, y_score)
    pos_label = _to_numpy(pos_label)

    y_true_pos = y_true_arr == pos_label
    desc_score_indices = np.argsort(y_score_arr, kind="mergesort")[::-1]
    y_score_arr = y_score_arr[desc_score_indices]
    y_true_pos = y_true_pos[desc_score_indices]

    distinct_value_indices = np.where(y_score_arr[1:] != y_score_arr[:-1])[0]
    threshold_idxs = np.r_[distinct_value_indices, y_true_pos.size - 1]

    tps = np.cumsum(y_true_pos, dtype=float)[threshold_idxs]
    fps = 1 + threshold_idxs - tps
    return fps, tps


def _compute_roc_curve(y_true, y_score, pos_label=1):
    """Compute ROC curve (fpr, tpr) from raw labels and scores."""
    fps, tps = _binary_clf_curve(y_true=y_true, y_score=y_score, pos_label=pos_label)
    pos_total = float(tps[-1])
    neg_total = float(fps[-1])
    if pos_total <= 0:
        raise ValueError("y_true has no positive samples")
    if neg_total <= 0:
        raise ValueError("y_true has no negative samples")

    fpr = np.r_[0.0, fps / neg_total]
    tpr = np.r_[0.0, tps / pos_total]
    return fpr, tpr


def _compute_pr_curve(y_true, y_score, pos_label=1):
    """Compute precision-recall curve from raw labels and scores."""
    fps, tps = _binary_clf_curve(y_true=y_true, y_score=y_score, pos_label=pos_label)
    pos_total = float(tps[-1])
    if pos_total <= 0:
        raise ValueError("y_true has no positive samples")

    precision = tps / (tps + fps)
    recall = tps / pos_total

    precision = np.r_[1.0, precision]
    recall = np.r_[0.0, recall]
    return precision, recall


def _squeeze_vector(x):
    """Turn an (n, 1) column into 1-D; other shapes are left as they are.

    A (1, k) row is not flattened: it may be one sample's class scores.
    """
    x = np.asarray(x)
    if x.ndim == 2 and x.shape[1] == 1:
        x = x.reshape(-1)
    return x


def _is_missing(value):
    if value is None:
        return True
    try:
        return bool(value != value)  # NaN and NaT
    except (TypeError, ValueError):
        return True  # pandas NA can't be compared


_LABEL_KINDS = "y_true should hold only numbers or only strings, with no missing values"


def _label_vector(y_true):
    """Return labels as a typed 1-D array, refusing missing or mixed values.

    Checked value by value first: numpy would turn ``["yes", nan]`` into
    ``["yes", "nan"]`` and ``[0, "1"]`` into ``["0", "1"]``. Labels that a
    typed array would merge, such as ``2**63 - 1`` and ``2**63`` as floats,
    are kept as objects.
    """
    if isinstance(y_true, (list, tuple)):
        y_true = np.array(y_true, dtype=object)
    y_true = _squeeze_vector(y_true)
    if y_true.dtype.kind not in "biufUSO":
        raise ValueError(_LABEL_KINDS)  # complex, datetime (NaT), ...
    if y_true.dtype != object or y_true.ndim != 1:
        return y_true
    values = y_true.tolist()
    if any(isinstance(value, (list, tuple)) for value in values):
        raise ValueError("y_true and y_prob should have 1 dim")
    kinds = {
        str if isinstance(value, str) else bytes if isinstance(value, bytes) else None
        for value in values
    }
    if len(kinds) > 1 or any(_is_missing(v) for v in values):
        raise ValueError(_LABEL_KINDS)
    values = [_plain_label(value) for value in values]
    if not all(isinstance(v, (str, bytes, numbers.Real)) for v in values):
        raise ValueError(_LABEL_KINDS)
    if any(
        (isinstance(v, float) and not math.isfinite(v))
        or (isinstance(v, np.floating) and not bool(np.isfinite(v)))
        for v in values
    ):
        raise ValueError("y_true should only contain finite values")
    typed = np.array(values)
    if typed.dtype.kind in "biufUS" and typed.tolist() != values:
        typed = np.array(values, dtype=object)
    return typed


def _could_be_label(labels, pos_label):
    """Whether ``pos_label`` is a value of the same kind as ``labels``."""
    if _is_missing(pos_label):
        return False
    kind = labels.dtype.kind
    if kind == "O" and isinstance(labels[0], (str, bytes)):
        return isinstance(pos_label, str if isinstance(labels[0], str) else bytes)
    if kind in "biuf" or kind == "O" and isinstance(labels[0], numbers.Real):
        return isinstance(pos_label, numbers.Integral) or (
            isinstance(pos_label, numbers.Real) and math.isfinite(pos_label)
        )
    if kind == "U":
        return isinstance(pos_label, str)
    if kind == "S":
        return isinstance(pos_label, bytes)
    return False


def _plain_label(value):
    """A numpy number as a Python one, which compares exactly with any other."""
    return value.item() if isinstance(value, (np.number, np.bool_)) else value


def _same_label(a, b):
    return bool(_plain_label(a) == _plain_label(b))


def _equal_to(values, labels, label):
    """``values == label``, given the distinct ``labels`` in ``values``.

    Only those are compared with it, since numpy would cast the values first:
    an int array against a float compares ``2**53`` and ``2**53 + 1`` as equal.
    """
    if values.dtype == object:
        return np.array([_same_label(value, label) for value in values])
    mask = np.zeros(values.shape, dtype=bool)
    for value in labels:
        if _same_label(value, label):
            mask |= values == value
    return mask


def _calibration_pos_label(labels, pos_label):
    """Return the positive class, following sklearn.

    With ``pos_label=None`` the labels must be {0, 1} or {-1, 1} (or one of
    them), and 1 is positive. A given ``pos_label`` must be a value of the
    same kind as the labels, and one of them when both classes are present.
    A single class can't show what the other class is, so there it may be
    absent: those samples are all negatives.
    """
    if pos_label is None:
        values = set(labels.tolist())
        if labels.dtype.kind not in "biuf" or not (
            values <= {0, 1} or values <= {-1, 1}
        ):
            raise ValueError(
                "y_true takes values {} and pos_label is not specified: make "
                "y_true take values in {{0, 1}} or {{-1, 1}}, or pass "
                "pos_label".format(labels.tolist())
            )
        return 1
    if not _could_be_label(labels, pos_label):
        raise ValueError(
            "pos_label={!r} can't be a label of y_true, which holds {}".format(
                pos_label, labels.tolist()
            )
        )
    if len(labels) == 2 and not any(_same_label(v, pos_label) for v in labels):
        raise ValueError(
            "pos_label={!r} is not one of the labels {}".format(
                pos_label, labels.tolist()
            )
        )
    return pos_label


# Each bin costs a few arrays of n_bins floats, so a huge count would only
# exhaust memory; no reliability diagram needs more bins than this.
_MAX_CALIBRATION_BINS = 10**6


def _compute_calibration_curve(
    y_true, y_prob, n_bins=10, strategy="uniform", pos_label=1
):
    """Bin predicted probabilities and compare them with observed frequencies.

    Returns ``(prob_true, prob_pred, counts, ece)`` for the non-empty bins:
    the fraction of positives, the mean predicted probability, the number of
    samples in each bin, and the expected calibration error. The binning and
    the ``pos_label`` rules are the same as
    ``sklearn.calibration.calibration_curve``.
    """
    # Check before _squeeze_vector drops masks via np.asarray.
    for name, values in (("y_true", y_true), ("y_prob", y_prob)):
        if np.ma.is_masked(values):
            raise ValueError(f"{name} must not contain masked values")

    y_true = _label_vector(y_true)
    y_prob = _squeeze_vector(y_prob)
    if y_prob.dtype == object and y_prob.ndim == 1:
        y_prob = np.array(y_prob.tolist())
    if np.iscomplexobj(y_prob):
        raise ValueError("y_prob should only contain real values")
    if y_prob.dtype.kind not in "biuf":
        raise ValueError("y_prob should be numeric probabilities")
    y_prob = y_prob.astype(float)
    if y_true.ndim != 1 or y_prob.ndim != 1:
        raise ValueError("y_true and y_prob should have 1 dim")
    if y_true.shape[0] != y_prob.shape[0]:
        raise ValueError("y_true and y_prob should match")
    if y_true.shape[0] == 0:
        raise ValueError("y_true and y_prob should be non-empty")
    if not np.all(np.isfinite(y_prob)):
        raise ValueError("y_prob should only contain finite values")
    if y_prob.min() < 0 or y_prob.max() > 1:
        raise ValueError("y_prob should be probabilities in [0, 1]")
    if y_true.dtype.kind == "f" and not np.all(np.isfinite(y_true)):
        raise ValueError("y_true should only contain finite values")
    labels = np.unique(y_true)
    if len(labels) > 2:
        raise ValueError("calibration_curve supports binary labels only")
    pos_label = _calibration_pos_label(labels, pos_label)
    if isinstance(n_bins, bool) or not isinstance(n_bins, (int, np.integer)):
        raise ValueError("n_bins should be a positive integer")
    if not 1 <= n_bins <= _MAX_CALIBRATION_BINS:
        raise ValueError(
            "n_bins should be a positive integer up to {}".format(_MAX_CALIBRATION_BINS)
        )

    if strategy == "uniform":
        bins = np.linspace(0.0, 1.0, n_bins + 1)
    elif strategy == "quantile":
        bins = np.percentile(y_prob, np.linspace(0, 1, n_bins + 1) * 100)
    else:
        raise ValueError("strategy should be 'uniform' or 'quantile'")

    positive = _equal_to(y_true, labels, pos_label).astype(float)
    if not positive.any():
        warnings.warn(
            "y_true has no samples of pos_label={!r}, so every bin's fraction "
            "of positives is 0".format(pos_label),
            stacklevel=3,
        )
    binids = np.searchsorted(bins[1:-1], y_prob)
    bin_sums = np.bincount(binids, weights=y_prob, minlength=n_bins)
    bin_true = np.bincount(binids, weights=positive, minlength=n_bins)
    bin_total = np.bincount(binids, minlength=n_bins)

    nonzero = bin_total != 0
    counts = bin_total[nonzero]
    prob_true = bin_true[nonzero] / counts
    prob_pred = bin_sums[nonzero] / counts
    ece = float(np.sum(counts * np.abs(prob_true - prob_pred)) / y_prob.shape[0])
    return prob_true, prob_pred, counts, ece


def _coerce_curve_xy(x, y, x_name, y_name, y_tiebreak_descending=False):
    """Validate and sort precomputed curve arrays by x, breaking ties in y.

    A tied-``x`` group must be ordered to match how the curve was
    actually traversed, or downstream area calculations that are
    sensitive to point order (e.g. :func:`_average_precision`'s
    precision-weighted sum) can silently compute the wrong value even
    though a trapezoidal area (:func:`_trapz_area`, used for ROC) would
    be unaffected either way.

    For a precision-recall curve, precision only decreases as more
    points are accepted at a fixed recall, so pass
    ``y_tiebreak_descending=True`` to put the higher-precision point
    first within each tied-recall group. ROC's fpr/tpr pairs need no
    such tiebreak (tpr ascends within a tied-fpr group, matching a plain
    ascending sort), so the default preserves that.
    """
    x = np.asarray(x)
    y = np.asarray(y)
    if x.ndim != 1:
        raise ValueError("{} should have 1 dim".format(x_name))
    if y.ndim != 1:
        raise ValueError("{} should have 1 dim".format(y_name))
    if x.shape[0] != y.shape[0]:
        raise ValueError("{} and {} should match".format(x_name, y_name))
    if x.shape[0] <= 1:
        raise ValueError(
            "{} and {} should have at least 2 points".format(x_name, y_name)
        )

    # Negating an unsigned array wraps instead of changing sign, which would
    # order a tied group by ascending y, so widen before negating.
    tiebreak = -y.astype(np.float64) if y_tiebreak_descending else y
    order = np.lexsort((tiebreak, x))
    return x[order], y[order]


def _validate_curve_range(values, name):
    """Validate that values are finite and within [0, 1]."""
    values = np.asarray(values)
    if not np.all(np.isfinite(values)):
        raise ValueError("{} should only contain finite values".format(name))
    if not np.all((values >= 0.0) & (values <= 1.0)):
        raise ValueError("{} should be within [0, 1]".format(name))


def _curve_legend(legend, default_legend, required=None):
    """Return exactly ``required`` legend labels (defaults to the length of
    ``default_legend``), falling back to the defaults if too few are given."""
    if required is None:
        required = len(default_legend)
    if not isinstance(legend, (tuple, list)) or len(legend) < required:
        if legend is not None:
            warnings.warn(
                "legend should be a list/tuple with at least {} element{}, "
                "falling back to default: {}".format(
                    required,
                    "" if required == 1 else "s",
                    default_legend[:required],
                ),
                UserWarning,
            )
        return list(default_legend[:required])
    return list(legend[:required])


def _column_legend_opts(opts):
    """Return ``opts`` with an ndarray ``legend`` converted to a list.

    ``bar``, ``boxplot`` and ``violin`` name one series per column from
    ``opts.legend``. An ndarray there cannot be tested for truth and is not
    JSON serializable, so it is replaced by its ``tolist()`` in a copy of
    ``opts``; the caller's dict is left as it was. Byte-string labels, as in
    ``np.array([b"a", b"b"])``, are decoded to text since JSON has no bytes.
    NumPy scalars that ``tolist()`` keeps, such as ``longdouble`` entries of
    an object array, are turned into plain Python values.
    """
    if opts is None:
        return {}
    legend = opts.get("legend")
    if isndarray(legend):
        opts = dict(opts, legend=_label_list(legend))
    return opts


def _list_name_opts(opts):
    """Return ``opts`` with ndarray ``rownames`` and ``columnnames`` as lists.

    The caller's dict is copied, not changed, when something is converted.
    Names are one per row or column, so an array of any shape is read flat.
    """
    if opts is None:
        return {}
    names = {
        key: _label_list(opts[key])
        for key in ("rownames", "columnnames")
        if isndarray(opts.get(key))
    }
    return dict(opts, **names) if names else opts


def _label_list(labels):
    """Return an ndarray of labels as a flat list of values JSON can carry.

    The elements are read one by one rather than through ``tolist()``, which
    turns a nanosecond ``datetime64`` into a bare integer. ``flat`` is used as
    ``ravel()`` leaves an ``np.matrix`` two-dimensional.
    """
    return [_json_legend_label(label) for label in labels.flat]


def _json_legend_label(label):
    """Return ``label`` as a value JSON can carry.

    ``item()`` hands back a NumPy scalar for extended precision types, so
    those go through ``float``/``complex`` instead. One too large for a
    double is kept as its text rather than collapsing to infinity. Dates and
    times become ISO 8601 text, which Plotly reads as dates. A masked entry
    is missing, so it is sent as ``null``, as ``tolist()`` would give it. A
    record of a structured masked array goes through its own ``tolist()``,
    which gives its masked fields as ``null`` too, where ``item()`` would give
    their hidden values.
    """
    if label is np.ma.masked:
        return None
    if isinstance(label, np.ma.mvoid):
        return label.tolist()
    if isinstance(label, (np.datetime64, np.timedelta64, datetime.timedelta)):
        return str(label)
    if isinstance(label, (datetime.date, datetime.time)):
        return label.isoformat()
    if isinstance(label, bytes):
        return label.decode("utf-8", errors="replace")
    if isinstance(label, np.generic):
        label = label.item()
        if isinstance(label, np.complexfloating):
            label = str(label)
        elif isinstance(label, np.floating):
            as_float = float(label)
            if np.isfinite(label) and not np.isfinite(as_float):
                return str(label)
            label = as_float
    if isinstance(label, complex):
        return str(label)
    return label


class _LineMode(str):
    """The display mode ``line`` fills in for ``scatter``, not one a caller chose."""


def _trapz_area(y, x):
    """Compute trapezoidal area under curve, compatible with numpy >= 2.0."""
    # Boolean addition acts like OR, and float16 can round adjacent heights
    # before they are averaged. Widen only the affected integration inputs.
    if np.asarray(y).dtype.type in (np.bool_, np.float16):
        y = np.asarray(y, dtype=np.float64)
    if np.asarray(x).dtype.type in (np.bool_, np.float16):
        x = np.asarray(x, dtype=np.float64)
    trapezoid = getattr(np, "trapezoid", None)
    if trapezoid is not None:
        return float(trapezoid(y, x))
    return float(np.trapz(y, x))


def _average_precision(precision, recall):
    """Compute average precision: AP = sum((R_n - R_{n-1}) * P_n)."""
    precision = np.asarray(precision)
    recall = np.asarray(recall)
    return float(np.sum(np.diff(recall) * precision[1:]))


def _compute_confusion_matrix(y_true, y_pred, labels):
    """Build an NxN confusion matrix from label vectors (numpy only).

    ``y_true``/``y_pred`` are expected to be 1-D numpy arrays; the public
    ``confusion_matrix`` caller ravels them before calling this helper.
    """
    if y_true.shape[0] != y_pred.shape[0]:
        raise ValueError("y_true and y_pred must have the same length")
    if y_true.shape[0] == 0:
        raise ValueError("y_true and y_pred must be non-empty")

    label_to_idx = {label: i for i, label in enumerate(labels)}
    n = len(labels)

    def label_indices(values):
        """Map a value vector to label indices, -1 where the label is unknown.

        The dict is consulted once per *distinct* value rather than once per
        sample, so a long run of a few labels costs a sort and a gather.
        Object arrays may hold values that cannot be ordered against each
        other (``None`` beside numbers, numbers beside strings), which the
        sort inside ``np.unique`` rejects, so those keep the per-sample
        lookup, which only ever needs the labels to be hashable.
        """
        if values.dtype == object:
            return np.fromiter(
                (label_to_idx.get(value, -1) for value in values.tolist()),
                dtype=np.intp,
                count=values.shape[0],
            )
        uniq, inverse = np.unique(values, return_inverse=True)
        lookup = np.fromiter(
            (label_to_idx.get(value, -1) for value in uniq.tolist()),
            dtype=np.intp,
            count=uniq.shape[0],
        )
        return lookup[inverse.ravel()]

    true_idx = label_indices(y_true)
    pred_idx = label_indices(y_pred)
    counted = (true_idx >= 0) & (pred_idx >= 0)
    skipped = int(counted.shape[0] - np.count_nonzero(counted))

    cm = (
        np.bincount(
            true_idx[counted] * n + pred_idx[counted],
            minlength=n * n,
        )
        .reshape(n, n)
        .astype(int)
    )
    if skipped > 0:
        warnings.warn(
            "{} samples had labels not in the provided labels list "
            "and were ignored".format(skipped),
            UserWarning,
        )
    return cm


def _normalize_title_strings(layout):
    """Recursively wrap any plain-string 'title' value as {'text': ...}.

    plotly.js v3.0+ no longer accepts a bare string for any 'title'
    attribute (chart title, xaxis/yaxis title, scene axis title, legend
    title, colorbar title, etc.). Visdom's own layout-building functions
    already emit the object form, but plotlyplot() forwards a user-supplied
    raw figure layout untouched, so a plain string can appear at any depth
    (e.g. layout['scene']['xaxis']['title']). This walks the whole layout
    and fixes every occurrence in place, returning a new structure.

    It belongs to the layout: it descends into lists -- a title can hide in a
    list of dicts such as layout['annotations'] -- so handing it a trace makes
    one call per plotted coordinate, and a list of numbers can hold no title to
    find. Normalize whatever a caller merges into a trace, not the trace.

    ``meta`` and ``customdata`` contain arbitrary user data, so their keys are
    not Plotly attributes and must not be normalized.
    """
    if isinstance(layout, dict):
        fixed = {}
        for key, value in layout.items():
            if key in ("meta", "customdata"):
                fixed[key] = value
            elif key == "title" and isinstance(value, str):
                fixed[key] = {"text": value}
            else:
                fixed[key] = _normalize_title_strings(value)
        return fixed
    if isinstance(layout, list):
        return [_normalize_title_strings(v) for v in layout]
    return layout


def _decode_binary_arrays(obj):
    """Decode canonical Plotly array encodings, preserving other mappings."""
    if isinstance(obj, dict):
        if {"dtype", "bdata"} <= obj.keys() <= {"dtype", "bdata", "shape"}:
            try:
                arr = np.frombuffer(
                    base64.b64decode(obj["bdata"]), dtype=np.dtype(obj["dtype"])
                )
                if "shape" in obj:
                    shape = obj["shape"]
                    if isinstance(shape, str):
                        shape = tuple(int(dim) for dim in shape.split(","))
                    arr = arr.reshape(shape)
                return arr.tolist()
            except (binascii.Error, ValueError, TypeError, OverflowError):
                return obj
        return {k: _decode_binary_arrays(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_decode_binary_arrays(v) for v in obj]
    return obj


def _replay_recorded(endpoint, msg, reply):
    """Whether a replayed experiment write was stored, going by its reply.

    Each endpoint answers a stored write its own way: ``experiments/log`` with
    the experiment, ``experiments/tags`` with the env's tags, and the hparams
    endpoints with the pane's id. A lost connection gives False, a rejected
    call an error page, and a refused one (a readonly server, say)
    ``{"success": false, ...}``, none of which is such a reply.
    """
    if endpoint in ("experiments/hparams", "experiments/hparams/update"):
        return isstr(reply) and reply == msg.get("win")
    if isinstance(reply, (str, bytes)):
        try:
            reply = json.loads(reply)
        except ValueError:
            return False
    if not isinstance(reply, dict):
        return False
    if endpoint == "experiments/tags":
        return all(isstr(k) and isstr(v) for k, v in reply.items())
    return isinstance(reply.get("env_id"), str) and isinstance(reply.get("status"), str)


def _without_userinfo(url):
    """``url`` with any ``user:password@`` dropped from its host.

    ``show()`` puts the server URL in markup a notebook saves and people
    share, ``__repr__`` prints it, and the connection diagnostics name it in
    a warning the same notebook saves. A password typed into ``server=`` has
    no business in any of them.
    """
    parsed = urlparse(url)
    if "@" not in parsed.netloc:
        return url
    host = parsed.hostname or ""
    if ":" in host:
        host = "[{0}]".format(host)
    if parsed.port is not None:
        host = "{0}:{1}".format(host, parsed.port)
    return urlunparse((parsed.scheme, host, "", "", "", ""))


def _url_eid(eid):
    """An env id as the server keys it, for building a dashboard URL.

    ``escape_eid`` is the server's own choke point for this, but it lives in
    ``visdom.utils.server_utils`` and the client deliberately does not import
    the server side; ``Visdom.__init__`` inlines the same replacements for
    ``self.env`` for the same reason. Whitespace is stripped here because the
    server strips it too, so ``"run 7 "`` is keyed -- and routed -- as
    ``"run 7"``.
    """
    return (
        eid.strip()
        .replace("/", "_")
        .replace("\\", "_")
        .replace("\n", "-")
        .replace("\r", "-")
    )


def _embed_size(value):
    """An iframe dimension as a CSS length.

    A number is pixels, matching the ``height=600`` default, and has to be
    finite and positive; a string is the CSS the caller wants, such as
    ``"100%"`` or ``"40vh"``. It has to be a length and nothing else -- these
    end up in a ``style`` attribute, and a second declaration smuggled in after
    a semicolon would be styling the notebook rather than sizing the frame.
    """
    if isinstance(value, bool):
        raise ValueError(
            "iframe dimensions must be a number or a CSS length, got {0!r}".format(
                value
            )
        )
    if not isinstance(value, numbers.Number):
        text = str(value).strip()
        if not text or ";" in text:
            raise ValueError(
                "iframe dimensions must be a CSS length, got {0!r}".format(value)
            )
        return text
    if not math.isfinite(value):
        # nan and inf are Numbers that survive the comparison below -- nan
        # fails every comparison, inf passes -- and would format into a
        # 'nanpx' / 'infpx' length the browser drops on the floor.
        raise ValueError("iframe dimensions must be finite, got {0!r}".format(value))
    if value <= 0:
        raise ValueError("iframe dimensions must be positive, got {0!r}".format(value))
    if isinstance(value, numbers.Integral):
        return "{0}px".format(int(value))
    return "{0}px".format(value)


class _NotebookEmbed:
    """A dashboard URL that renders as an iframe in a notebook cell.

    Jupyter, VS Code and every other notebook frontend call ``_repr_html_``
    when the displayed object has one, so nothing here imports IPython. A
    terminal has
    no such hook and falls back to ``__repr__``, which is the URL itself rather
    than a wall of markup.
    """

    def __init__(self, url, height=600, width="100%", note=None):
        self.url = url
        # Normalized up front so a bad dimension raises from the show() call
        # that passed it, rather than later from whatever displays the result.
        self.height = _embed_size(height)
        self.width = _embed_size(width)
        self.note = note

    def __repr__(self):
        return self.note if self.url is None else self.url

    def _repr_html_(self):
        if self.url is None:
            return "<p>{0}</p>".format(html.escape(self.note))
        # The sizes go in the style, not in width=/height=: the HTML attributes
        # are a legacy length that reads '40vh' as 40 pixels and drops the unit.
        style = "width:{0};height:{1};border:0".format(self.width, self.height)
        return '<iframe src="{0}" style="{1}" frameborder="0"></iframe>'.format(
            html.escape(self.url, quote=True), html.escape(style, quote=True)
        )


_SOCKS_PROXY_SCHEMES = frozenset({"socks4", "socks4a", "socks5", "socks5h"})


def _parse_proxy_url(proxy_url):
    """Extract ``(host, port, auth, proxy_type)`` from a proxy URL or ``host:port``."""
    if not isinstance(proxy_url, str):
        return None, None, None, None
    proxy_url = proxy_url.strip()
    if not proxy_url:
        return None, None, None, None
    has_scheme = "://" in proxy_url
    candidate = proxy_url if has_scheme else "http://{}".format(proxy_url)
    try:
        parsed = urlparse(candidate)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ValueError("Invalid HTTP proxy URL in proxies['http']") from None
    if not host:
        raise ValueError("Invalid HTTP proxy URL in proxies['http']: missing host")
    auth = None
    if parsed.username is not None or parsed.password is not None:
        auth = (unquote(parsed.username or ""), unquote(parsed.password or ""))
    scheme = parsed.scheme.lower()
    proxy_type = None if (not has_scheme or scheme == "http") else scheme
    return host, port, auth, proxy_type


class _EmbeddingEventHandler:
    def __init__(self, eid, callback):
        self.eid = eid
        self.callback = callback

    def __call__(self, event):
        if event.get("eid", self.eid) == self.eid:
            self.callback(event)


class Visdom(object):
    # A class attribute rather than a constructor argument: the constructor
    # POSTs before it returns, so there is no instance to set it on yet.
    post_timeout = POST_TIMEOUT

    def __init__(
        self,
        server="http://localhost",
        endpoint="events",
        port=8097,
        base_url="/",
        ipv6=True,
        http_proxy_host=None,
        http_proxy_port=None,
        env="main",
        *,
        raise_exceptions=None,
        use_incoming_socket=True,
        log_to_filename=None,
        username=None,
        password=None,
        api_key=None,
        workspace=None,
        proxies=None,
        offline=False,
        use_polling=False,
        session_idle_timeout=SESSION_IDLE_TIMEOUT,
        session_idle_check_interval=SESSION_IDLE_CHECK_INTERVAL,
        ssl_verify=None,
        use_preflight_checks=True,
    ):
        parsed_url = urlparse(server)
        if not parsed_url.scheme:
            parsed_url = urlparse("http://{}".format(server))

        if parsed_url.scheme == "http" and ssl_verify is not None:
            raise ValueError(
                "ssl_verify is only valid with HTTPS. "
                "Use server='https://...' to enable HTTPS."
            )

        if ssl_verify is None:
            ssl_verify = True

        self.ssl_verify = ssl_verify
        self.server_base_name = parsed_url.netloc
        self.server = urlunparse((parsed_url.scheme, parsed_url.netloc, "", "", "", ""))
        self.endpoint = endpoint
        self.port = port
        # preprocess base_url
        self.base_url = base_url if base_url != "/" else ""
        assert self.base_url == "" or self.base_url.startswith(
            "/"
        ), "base_url should start with /"
        assert self.base_url == "" or not self.base_url.endswith(
            "/"
        ), "base_url should not end with / as it is appended automatically"

        self.ipv6 = ipv6
        # Whether this client's environment exists on the server. A caller
        # that deep-links to it rather than plotting into it -- the notebook
        # embed does -- has a 404 to show otherwise.
        self._env_registered = False
        # The status of the last POST, or None when it never reached a
        # response. Read by _register_env, right after its own send.
        self._last_post_status = None
        self.env = (
            env.replace("/", "_")
            .replace("\\", "_")
            .replace("\n", "-")
            .replace("\r", "-")
        )
        self.env_list = {self.env}  # default env
        self.event_handlers = {}  # Haven't registered any events
        self.socket_alive = False
        self.socket_connection_achieved = False
        self.use_socket = use_incoming_socket or use_polling
        # Flag to indicate whether to raise errors or suppress them
        self.raise_exceptions = raise_exceptions
        self.log_to_filename = log_to_filename
        self.offline = offline
        self.use_preflight_checks = use_preflight_checks
        # Optional hook used by tracked clients to capture replay messages.
        self._on_send = None
        self._session = None
        self._pid = os.getpid()
        self._session_lock = threading.Lock()
        self._last_post_time = time.time()
        self.session_idle_timeout = session_idle_timeout
        self.session_idle_check_interval = session_idle_check_interval
        self.proxies = (
            {
                k: v.strip()
                for k, v in proxies.items()
                if isinstance(k, str) and isinstance(v, str) and v.strip()
            }
            if proxies is not None
            else None
        )
        self.http_proxy_host = None
        self.http_proxy_port = None
        self.http_proxy_auth = None
        self.http_proxy_type = None
        if self.proxies and "http" in self.proxies:
            (
                self.http_proxy_host,
                self.http_proxy_port,
                self.http_proxy_auth,
                self.http_proxy_type,
            ) = _parse_proxy_url(self.proxies["http"])

        if http_proxy_host is not None or http_proxy_port is not None:
            warnings.warn(
                "HTTP Proxy Port and Host args Deprecated. " "Please use proxies arg.",
                DeprecationWarning,
            )
            self.http_proxy_host = http_proxy_host
            self.http_proxy_port = http_proxy_port
            self.http_proxy_auth = None
            self.http_proxy_type = None

        self.username = username
        if self.username:
            assert password, "no password given for authentication"
            # Login wire format shared with run_server.py, not password storage.
            self.password = hashlib.sha256(password.encode("utf-8")).hexdigest()

        self.api_key = api_key
        self.workspace = workspace
        if self.api_key:
            assert self.workspace, "workspace is required when api_key is given"
            parsed_server = urlparse(self.server)
            if parsed_server.scheme != "https" and not _is_loopback(
                parsed_server.hostname
            ):
                logger.warning(
                    "Sending an API key to %s over an unencrypted connection: "
                    "it can be read in transit. Use an https:// server url to "
                    "protect it.",
                    parsed_server.hostname,
                )

        self.win_data = {}
        if self.offline:
            self.use_socket = False
            assert (
                self.log_to_filename is not None
            ), "Must use a log_to_filename for offline visdom"

            return  # No need for the rest of this setup in offline visdom
        # storage for data associated with specific windows

        # Setup for online interactions
        if not self._register_env(env):
            # Without the userinfo: a notebook saves this message into the
            # .ipynb, which is no place for a password typed into server=.
            unreachable = "Could not connect to server at {}:{}.".format(
                _without_userinfo(self.server), self.port
            )
            if self.raise_exceptions:
                raise ConnectionError(unreachable)
            else:
                logger.warning(unreachable)
        # when talking to a server, get a backchannel
        if use_incoming_socket:
            self.setup_socket()
        elif use_polling:
            self.setup_polling()
        else:
            logger.warning(
                "Without the incoming socket you cannot receive events from "
                "the server or register event handlers to your Visdom client."
            )
        self._start_session_reaper()
        # Wait for initialization before starting
        time_spent = 0
        inc = 0.1
        while self.use_socket and not self.socket_alive and time_spent < 5:
            time.sleep(inc)
            time_spent += inc
            inc *= 2
        if time_spent > 5:
            logger.warning(
                "Visdom python client failed to establish socket to get "
                "messages from the server. This feature is optional and "
                "can be disabled by initializing Visdom with "
                "`use_incoming_socket=False`, which will prevent waiting for "
                "this request to timeout."
            )

    @property
    def session(self):
        with self._session_lock:
            current_pid = os.getpid()
            if self._session and self._pid == current_pid:
                return self._session

            if self._session:
                try:
                    self._session.close()
                except Exception:
                    pass
            self._pid = current_pid
            logger.warning("Setting up a new session...")
            sess = _KeySession()
            if self.proxies:
                sess.proxies.update(self.proxies)
            if isinstance(self.ssl_verify, str):
                sess.verify = self.ssl_verify
            elif not self.ssl_verify:
                sess.verify = False
            if self.api_key:
                sess.headers.update(
                    {"X-API-KEY": self.api_key, "X-Visdom-Workspace": self.workspace}
                )
            if self.username:
                resp = sess.post(
                    "%s:%s%s" % (self.server, self.port, self.base_url),
                    json=dict(username=self.username, password=self.password),
                )
                if resp.status_code != requests.codes.ok:
                    raise RuntimeError("Authentication failed")
                logger.info("Authentication succeeded")
            self._session = sess
            return sess

    def _start_session_reaper(self):
        stop = self._session_reaper_stop = threading.Event()

        def run_reaper():
            while not stop.wait(self.session_idle_check_interval):
                idle_for = time.time() - self._last_post_time
                if idle_for <= self.session_idle_timeout:
                    continue
                with self._session_lock:
                    if (
                        self._session is not None
                        and time.time() - self._last_post_time
                        > self.session_idle_timeout
                    ):
                        logger.info(
                            "Closing idle visdom HTTP session after %ds of "
                            "inactivity; it will be recreated on the next send.",
                            int(idle_for),
                        )
                        try:
                            self._session.close()
                        except Exception:
                            pass
                        self._session = None

        self.session_reaper_thread = threading.Thread(
            target=run_reaper, name="Visdom-Session-Reaper", daemon=True
        )
        self.session_reaper_thread.start()

    def _stop_session_reaper(self, timeout=1.0):
        """Stop the session reaper thread and close the HTTP session.

        For a caller that holds clients only for a while -- the notebook magic,
        which releases them on ``%unload_ext`` -- so a discarded client does
        not leave its thread running for the life of the process. The client
        still works afterwards: the next send opens a new session.
        """
        stop = getattr(self, "_session_reaper_stop", None)
        if stop is not None:
            stop.set()
        thread = getattr(self, "session_reaper_thread", None)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        with self._session_lock:
            if self._session is not None:
                try:
                    self._session.close()
                except Exception:
                    pass
                self._session = None

    def register_event_handler(self, handler, target, env=None):
        assert callable(handler), "Event handler must be a function"
        assert (
            self.use_socket
        ), "Must be using the incoming socket to register events to web actions"

        key = (env, target)
        if key not in self.event_handlers:
            self.event_handlers[key] = []
        self.event_handlers[key].append(handler)

    def clear_event_handlers(self, target, env=None):
        self.event_handlers.pop((env, target), None)

    def _handle_incoming_message(self, raw_message):
        try:
            message = json.loads(raw_message)
        except (TypeError, ValueError) as e:
            logger.warning("Visdom failed to decode incoming message: %s", e)
            return

        if not isinstance(message, dict):
            logger.warning(
                "Visdom ignored incoming message with unexpected type %s",
                type(message).__name__,
            )
            return

        if "command" in message:
            # Handle server commands
            if message["command"] == "alive":
                if "data" in message and message["data"] == "vis_alive":
                    logger.info("Visdom successfully connected to server")
                    self.socket_alive = True
                    self.socket_connection_achieved = True
                else:
                    logger.warning(
                        "Visdom server failed handshake, may not "
                        "be properly connected"
                    )
        if "target" in message:
            env = message.get("eid")
            key = (env, message["target"])

            handlers = list(self.event_handlers.get(key, []))
            if env is not None:
                global_key = (None, message["target"])
                handlers.extend(list(self.event_handlers.get(global_key, [])))

            for handler in handlers:
                try:
                    handler(message)
                except Exception as e:
                    logger.warning(
                        "Visdom failed to handle a handler for {}: {}"
                        "".format(message, e)
                    )
                    traceback.print_exc()

    def _run_polling(self):
        while self.use_socket:
            try:
                resp_json = self._handle_post(
                    "{0}:{1}{2}/vis_socket_wrap".format(
                        self.server, self.port, self.base_url
                    ),
                    data=json.dumps({"message_type": "init"}),
                )
                resp = json.loads(resp_json)
                self.vis_sid = resp["sid"]
                while self.use_socket:
                    resp_json = self._handle_post(
                        "{0}:{1}{2}/vis_socket_wrap".format(
                            self.server, self.port, self.base_url
                        ),
                        data=json.dumps({"message_type": "query", "sid": self.vis_sid}),
                    )
                    resp = json.loads(resp_json)
                    for msg in resp["messages"]:
                        self._handle_incoming_message(msg)
                    time.sleep(0.1)
            except Exception as e:
                logger.error("Polling had error {}, attempting restart".format(e))
            finally:
                self.socket_alive = False
            if self.use_socket:
                time.sleep(3)

    def _run_websocket(self):
        def on_message(ws, message):
            self._handle_incoming_message(message)

        def on_error(ws, error):
            if hasattr(error, "errno") and error.errno == errno.ECONNREFUSED:
                if not self.socket_connection_achieved:
                    #
                    # Visdom will stop trying to use the socket only if it
                    # never succeeded in acquiring it.
                    #
                    logger.info("Socket refused connection, running socketless")
                    self.use_socket = False
            logger.error(error)
            ws.close()

        def on_close(ws, close_status_code=None, close_msg=None):
            self.socket_alive = False
            if not self.socket_connection_achieved:
                logger.warning(
                    "WebSocket closed before connection achieved "
                    "(close_status_code=%s). If login is enabled, "
                    "pass username/password to Visdom().",
                    close_status_code,
                )
                self.use_socket = False

        host_scheme = urlparse(self.server).scheme
        if host_scheme == "https":
            ws_scheme = "wss"
        else:
            ws_scheme = "ws"
        while self.use_socket:
            try:
                sock_addr = "{}://{}:{}{}/vis_socket".format(
                    ws_scheme, self.server_base_name, self.port, self.base_url
                )
                ws_header = {
                    "Cookie": "user_password="
                    + self.session.cookies.get("user_password", "")
                }
                proxy_type = getattr(self, "http_proxy_type", None)
                if proxy_type is not None and proxy_type not in _SOCKS_PROXY_SCHEMES:
                    self.use_socket = False
                    raise ValueError(
                        "Unsupported WebSocket proxy scheme: {}".format(proxy_type)
                    )
                proxy_port = self.http_proxy_port
                if self.http_proxy_host and not proxy_port:
                    proxy_port = 1080 if proxy_type else 80
                connect_kwargs = {
                    "http_proxy_host": self.http_proxy_host,
                    "http_proxy_port": proxy_port,
                }
                if getattr(self, "http_proxy_auth", None) is not None:
                    connect_kwargs["http_proxy_auth"] = self.http_proxy_auth
                if self.http_proxy_host:
                    connect_kwargs["proxy_type"] = proxy_type or "http"
                if ws_scheme == "wss":
                    if isinstance(self.ssl_verify, str):
                        connect_kwargs["sslopt"] = {
                            "cert_reqs": ssl.CERT_REQUIRED,
                            "ca_certs": self.ssl_verify,
                        }
                    elif not self.ssl_verify:
                        connect_kwargs["sslopt"] = {
                            "cert_reqs": ssl.CERT_NONE,
                        }
                if self.api_key:
                    ws_header["X-API-KEY"] = self.api_key
                    ws_header["X-Visdom-Workspace"] = self.workspace
                    self._run_keyed_websocket(
                        sock_addr,
                        ws_header,
                        connect_kwargs,
                        on_message,
                        on_error,
                        on_close,
                    )
                else:
                    ws = websocket.WebSocketApp(
                        sock_addr,
                        on_message=on_message,
                        on_error=on_error,
                        on_close=on_close,
                        header=ws_header,
                    )
                    ws.run_forever(ping_timeout=100.0, **connect_kwargs)
                    ws.close()
            except Exception as e:
                if self.use_socket:
                    logger.error("Socket had error {}, attempting restart".format(e))
                else:
                    logger.error("Socket had error {}, disabling socket".format(e))
            if self.use_socket:
                time.sleep(3)

    def _run_keyed_websocket(
        self, sock_addr, header, connect_kwargs, on_message, on_error, on_close
    ):
        ws = None
        try:
            ws = websocket.create_connection(
                sock_addr, header=header, redirect_limit=0, timeout=20, **connect_kwargs
            )
            if ws.getstatus() != 101:
                location = (ws.getheaders() or {}).get("location")
                raise websocket.WebSocketException(
                    "Refused to follow the socket to {}, which would hand it "
                    "the API key".format(location)
                )
            ws.settimeout(1)
            while self.use_socket:
                try:
                    message = ws.recv()
                except websocket.WebSocketTimeoutException:
                    # An idle connection is healthy. Recheck the stop flag.
                    continue
                if not message:
                    break
                on_message(ws, message)
        except websocket.WebSocketConnectionClosedException:
            pass
        except Exception as error:
            if ws is None:
                ws = websocket.WebSocket()
            on_error(ws, error)
        finally:
            if ws is not None:
                if self.use_socket:
                    ws.close()
                else:
                    # Send the close frame without waiting for an idle peer to reply.
                    ws.close(timeout=0)
            on_close(ws)

    def setup_polling(self):
        self.setup_socket(polling=True)

    def setup_socket(self, polling=False):
        run_socket = self._run_polling if polling else self._run_websocket
        self.socket_thread = threading.Thread(
            target=run_socket,
            name="Visdom-Socket-Thread",
            daemon=True,
        )
        self.socket_thread.start()

    # Utils
    def _log(self, msg, endpoint, at=None):
        if self.log_to_filename is None or endpoint not in LOGGED_ENDPOINTS:
            return
        # get_tags shares its endpoint with set_tags; only the write is kept.
        if endpoint == "experiments/tags" and msg.get("action") == "get":
            return
        if endpoint in ("experiments/log", "experiments/tags"):
            # keep when the write was made, so a replay uses that time
            msg = dict(msg, timestamp=time.time() if at is None else at)
        line = json.dumps([endpoint, msg], cls=NanSafeEncoder).encode() + b"\n"
        with _LOG_LOCK, open(self.log_to_filename, "ab+") as log_file:
            if log_file.seek(0, os.SEEK_END):
                log_file.seek(-1, os.SEEK_END)
                if log_file.read(1) != b"\n":
                    # a crash cut the last line short: don't join this one to it
                    line = b"\n" + line
            log_file.write(line)

    @property
    def _last_response_status(self):
        """HTTP status of this thread's last request, or None."""
        local = self.__dict__.get("_response_local")
        return getattr(local, "status", None)

    @_last_response_status.setter
    def _last_response_status(self, status):
        # Per thread, so callbacks sharing one client can't read each other's.
        local = self.__dict__.get("_response_local")
        if local is None:
            local = self.__dict__.setdefault("_response_local", threading.local())
        local.status = status

    def _note_refusal(self, status, body):
        """Say so when the server turns a request down.

        A hosted server answers 401, 402 or 403 for a key that is wrong,
        revoked or read-only, for a workspace this key may not reach, and for a
        plan that is out of storage. The body still goes back to the caller,
        as it does for any status, but on its own it reads as a window id, so a
        script whose every plot was refused ran to the end looking as if it had
        worked.

        A warning and never an exception, whatever ``raise_exceptions`` says:
        a refused write has to look the way it does for ``requests``, which
        does not raise on a 4xx. Each distinct reason is logged once, so a
        training loop is not flooded.
        """
        self._last_response_status = status
        if status not in REFUSED_STATUSES:
            return
        message = "The visdom server refused this request ({0}): {1}".format(
            status, _refusal_reason(body)
        )
        lock = self.__dict__.get("_refusals_lock")
        if lock is None:
            lock = self.__dict__.setdefault("_refusals_lock", threading.Lock())
        with lock:
            seen = self.__dict__.setdefault("_refusals_seen", OrderedDict())
            if message in seen:
                seen.move_to_end(message)
                return
            seen[message] = True
            if len(seen) > REFUSALS_REMEMBERED:
                seen.popitem(last=False)
        logger.warning(message)

    def _register_env(self, env):
        """Create ``env`` on the server. ``False`` when no server answered.

        A method rather than a line in ``__init__`` so that a caller holding a
        client built while the server was down -- whose frame would show the
        ``404`` -- can ask again instead of carrying the failure for the life
        of the process.

        An answer is not an agreement: a read-only server, or one that wants a
        login, is reachable but refuses the env. That is no connection error,
        so only ``_env_registered`` records it.
        """
        self._last_post_status = None
        result = self._send({"eid": env}, endpoint="env/" + env)
        status = self._last_post_status
        reached = result is not False
        self._env_registered = reached and (status is None or status < 400)
        return reached

    def _handle_post(self, url, data=None):
        """
        This function has the responsibility of sending the request to the
        formatted endpoint. Classes that want to wrap the visdom functionality
        but use other methodologies may override either this or _send
        """
        if data is None:
            data = {}
        self._last_post_time = time.time()
        had_session = self._session is not None
        try:
            r = self.session.post(url, data=data, timeout=self.post_timeout)
            self._last_post_status = r.status_code
            self._note_refusal(r.status_code, r.text)
            return r.text
        except requests.exceptions.SSLError:
            raise
        except (requests.ConnectionError, requests.Timeout):
            if not had_session:
                raise
            logger.warning("Connection failed, resetting session and retrying...")
            with self._session_lock:
                try:
                    if self._session is not None:
                        self._session.close()
                except Exception:
                    pass
                self._session = None
            r = self.session.post(url, data=data, timeout=self.post_timeout)
            self._last_post_status = r.status_code
            self._note_refusal(r.status_code, r.text)
            return r.text

    def _send(
        self,
        msg,
        endpoint="events",
        quiet=False,
        from_log=False,
        create=True,
        default_eid=True,
    ):
        """
        This function sends specified JSON request to the Tornado server. This
        function should generally not be called by the user, unless you want to
        build the required JSON yourself. `endpoint` specifies the destination
        Tornado server endpoint for the request.

        If `create=True`, then if `win=None` in the message a new window will be
        created with a random name. If `create=False`, `win=None` indicates the
        operation should be applied to all windows.

        If `default_eid=False`, a message without an `eid` is left without one
        rather than being pointed at this client's env. Routes that treat a
        missing `eid` as "every env" need this: `/env_state` returns the env
        list only when no `eid` is supplied.
        """
        if msg.get("eid", None) is None and default_eid:
            msg["eid"] = self.env
            self.env_list.add(self.env)

        if msg.get("eid", None) is not None:
            self.env_list.add(msg["eid"])

        if "win" in msg and msg["win"] is None and create:
            msg["win"] = get_new_window_id()

        # The server can turn these calls down, so they are logged after the
        # reply, and only if a replay should make them.
        judged = not (from_log or self.offline) and (
            endpoint in ("delete_env", "fork_env")
            or endpoint.startswith("experiments/")
        )
        if judged:
            sent_at = time.time()
            self._last_response_status = None
        elif not from_log:
            self._log(msg, endpoint)

        # A tracked plot in another thread can restore the hook during a send.
        on_send = self._on_send
        if on_send is not None:
            on_send(msg, endpoint)

        if self.offline:
            # If offline, don't even try to post
            return msg["win"] if "win" in msg else True

        reply = False
        try:
            reply = self._handle_post(
                "{0}:{1}{2}/{3}".format(
                    self.server, self.port, self.base_url, endpoint
                ),
                data=json.dumps(msg, cls=NanSafeEncoder),
            )
            return reply
        except requests.exceptions.SSLError as e:
            ssl_msg = (
                "SSL certificate verification failed for {}:{}. "
                "If using a self-signed certificate, pass ssl_verify=False. "
                "If using mkcert, run: "
                "export REQUESTS_CA_BUNDLE=$(mkcert -CAROOT)/rootCA.pem".format(
                    _without_userinfo(self.server), self.port
                )
            )
            if self.raise_exceptions:
                raise ConnectionError(ssl_msg) from e
            else:
                if not quiet:
                    print("SSL Error:")
                    print("-" * 60)
                    print(ssl_msg)
                return False
        except (requests.RequestException, requests.ConnectionError, requests.Timeout):
            if self.raise_exceptions:
                raise ConnectionError("Error connecting to Visdom server")
            else:
                if self.raise_exceptions is None:
                    warnings.warn(
                        "Visdom is eventually changing to default to raising "
                        "exceptions rather than ignoring/printing. This change"
                        " is expected to happen by July 2018. Please set "
                        "`raise_exceptions` to False to retain current "
                        "behavior.",
                        PendingDeprecationWarning,
                    )
                if not quiet:
                    print("Exception in user code:")
                    print("-" * 60)
                    traceback.print_exc()
                return False
        finally:
            if judged:
                status = self._last_response_status
                if endpoint == "delete_env":
                    # A replay must not delete an env the server kept.
                    keep = reply is not False and (status is None or status < 300)
                else:
                    # Refused as invalid (400), or as the run is over (409): not
                    # logged. A finish is, since a retry gets 409 for the finish
                    # that went through.
                    keep = status not in (400, 409) or (
                        status == 409 and msg.get("action") == "finish"
                    )
                if keep:
                    self._log(msg, endpoint, sent_at)

    def save(self, envs):
        """
        This function allows the user to save envs that are alive on the
        Tornado server. The envs can be specified as a list of env ids.
        """
        assert isinstance(envs, list), "envs should be a list"
        if len(envs) > 0:
            for env in envs:
                assert isstr(env), "env should be a string"

        return self._send(
            {
                "data": envs,
            },
            "save",
        )

    def fork_env(self, prev_eid, eid):
        """This function allows the user to fork environments."""
        assert isstr(prev_eid), "prev_eid should be a string"
        assert isstr(eid), "eid should be a string"

        return self._send(msg={"prev_eid": prev_eid, "eid": eid}, endpoint="fork_env")

    def _experiment_request(self, msg, endpoint):
        """POST to an experiment `endpoint` and decode the JSON reply.

        Returns the decoded reply when the server replies with JSON, otherwise
        the raw response (e.g. an error string). ``_last_response_status`` then
        holds this request's HTTP status (None when nothing was sent).
        """
        self._last_response_status = None
        response = self._send(msg, endpoint=endpoint, quiet=True)
        if not isstr(response):
            return response
        try:
            return json.loads(response)
        except ValueError:
            return response

    def _experiment_query(self, msg, endpoint):
        """Ask an experiment `endpoint` a question and decode the JSON reply.

        Unlike the endpoints reached through :meth:`_experiment_send`, which
        record something, these ones ask a question that only a server can
        answer. An offline client never reaches one, and would otherwise fall
        through to the generic `_send` short circuit and hand back `True` — a
        value a caller expecting a reply dict cannot use and cannot tell apart
        from a real answer.

        Returns None when offline, as the other read methods do.
        """
        if self.offline:
            return None
        return self._experiment_request(msg, endpoint)

    def _experiment_send(self, msg, env):
        """POST an experiment action for `env` and decode the JSON reply.

        Shared plumbing for :meth:`experiment`, :meth:`log_metrics` and
        :meth:`finish_experiment`, each of which acts on a single environment.
        Returns the stored experiment as a dict.
        """
        msg["eid"] = env if env is not None else self.env
        return self._experiment_request(msg, "experiments/log")

    def experiment(self, name=None, params=None, tags=None, description=None, env=None):
        """Create or update the experiment metadata for an environment.

        Records the hyper-parameters (`params`), free-form `tags` (both dicts of
        `{name: value}`), a display `name`, and a `description` against `env`
        (defaults to this client's env). Calling it again for the same env merges
        in new params/tags and overwrites name/description, so it is safe to call
        at the start of and again during a run. Returns the stored experiment as
        a dict.
        """
        if params is not None and not isinstance(params, dict):
            raise TypeError("params must be a dict of {name: value}")
        if tags is not None and not isinstance(tags, dict):
            raise TypeError("tags must be a dict of {name: value}")
        if params is not None:
            params = {
                k: _plain_scalar(v, "param {!r}".format(k)) for k, v in params.items()
            }
        if tags is not None:
            tags = {k: _plain_scalar(v, "tag {!r}".format(k)) for k, v in tags.items()}
        return self._experiment_send(
            {
                "action": "log",
                "name": name,
                "params": params,
                "tags": tags,
                "description": description,
            },
            env,
        )

    def log_metrics(self, metrics, step=None, env=None):
        """Append one or more metric observations to an env's experiment.

        `metrics` is a dict of `{name: value}` recorded at an optional training
        `step`; the experiment is created automatically if it does not exist yet.
        Values and `step` may be one-element torch tensors or numpy values.
        Returns the updated experiment as a dict.
        """
        if not isinstance(metrics, dict) or not metrics:
            raise TypeError("metrics must be a non-empty dict of {name: value}")
        metrics = {
            k: _plain_scalar(v, "metric {!r}".format(k)) for k, v in metrics.items()
        }
        step = _plain_scalar(step, "step")
        return self._experiment_send(
            {"action": "metrics", "metrics": metrics, "step": step}, env
        )

    def finish_experiment(self, status="finished", env=None):
        """Mark an env's experiment terminal (`"finished"` or `"failed"`).

        An experiment that is already terminal cannot be finished again; the
        server rejects the attempt rather than restamping the existing record.

        Returns the stored experiment as a dict.
        """
        return self._experiment_send({"action": "finish", "status": status}, env)

    def set_tags(self, tags, env=None, append=False):
        """Replace or append key/value tags for an environment.

        ``tags`` is a mapping of string names to string values, for example
        ``{"dataset": "cifar10", "stable": ""}``. ``env`` defaults to this
        client's environment. Passing an empty mapping in replace mode clears
        the environment's tags. Returns the complete stored tag mapping.
        """
        if not isinstance(tags, Mapping):
            raise TypeError("tags must be a mapping of {name: value}")
        if not all(isstr(name) and isstr(value) for name, value in tags.items()):
            raise TypeError("tag names and values must be strings")
        if not isinstance(append, bool):
            raise TypeError("append must be a boolean")

        return self._experiment_request(
            {
                "action": "set",
                "eid": env if env is not None else self.env,
                "tags": dict(tags),
                "append": append,
            },
            "experiments/tags",
        )

    def get_tags(self, env=None):
        """Return an environment's key/value tags.

        ``env`` defaults to this client's environment. An environment without
        tags returns an empty mapping.
        """
        return self._experiment_request(
            {"action": "get", "eid": env if env is not None else self.env},
            "experiments/tags",
        )

    def search_experiments(
        self, query=None, limit=100, offset=0, sort_by=None, descending=True
    ):
        """Search the experiments logged on the server, across all environments.

        `query` filters the results using a small readable syntax — comparisons
        (`<`, `<=`, `>`, `>=`, `=`, `!=`, `contains`) over param, metric and tag
        names, combined with `AND`/`OR` and parentheses:

            vis.search_experiments("lr < 0.01 AND acc > 0.9")
            vis.search_experiments("status = finished AND (dataset contains mnist)")

        A name is matched bare (`acc`) or namespaced (`metric.acc`, `param.lr`,
        `tag.owner`) when it is ambiguous; metrics compare on their latest value.
        Quote a name that is not a plain identifier, such as one with a space or
        a slash: `"Train Loss" < 0.5`, `"metric.val/loss" < 0.5`.
        `query=None` returns everything. Results are sorted by `sort_by` (any of
        those same names, newest-created first by default) and paged with
        `limit`/`offset`.

        A page is capped by the server. `limit=None` asks for as many as it
        allows rather than for all of them, and a `limit` above the cap is
        answered at the cap instead of being refused — so a store larger than
        one page is read by paging with `offset`, using the `total` to know how
        far to go.

        Paging is not bottomless: `offset` + `limit` must stay within the
        server's window, and a page past it raises rather than quietly moving
        to a page you did not ask for. Deep pages are expensive to find, so
        reaching the end of a large `total` means narrowing `query` — filtering
        by a param, a tag or a metric threshold — rather than walking `offset`
        out to it.

        Returns the server's reply as a dict of `experiments` (a list of
        experiment dicts, one page worth), the unpaged `total` matching the
        query, and the `limit` the server actually applied alongside the
        `offset`/`query` used. Returns None on an offline client, which has no
        server to search.
        """
        if query is not None and not isstr(query):
            raise TypeError("query must be a string")
        if sort_by is not None and not isstr(sort_by):
            raise TypeError("sort_by must be a string")
        return self._experiment_query(
            {
                "query": query,
                "limit": limit,
                "offset": offset,
                "sort_by": sort_by,
                "descending": descending,
            },
            "experiments/search",
        )

    def compare_experiments(self, env_ids):
        """Compare the named experiments field by field, to see what differs.

        `env_ids` names the runs to compare, in the order given, and each must
        exist:

            vis.compare_experiments(["run-a", "run-b"])

        Finding the runs is :meth:`search_experiments`' job — it answers "which
        runs match?", this answers "how do these runs differ?". To compare a
        query's matches, search first and pass the ids on:

            found = vis.search_experiments("lr < 0.01")
            vis.compare_experiments([e["env_id"] for e in found["experiments"]])

        One search page always fits, since the server compares at most as many
        runs as a page can hold. A longer list is compared in batches rather
        than trimmed — a diff of some of the runs asked for would be a different
        answer, not a shorter one, so it raises instead.

        Returns the server's reply as a dict: the compared runs (`env_ids` and
        the full `experiments`), plus a `params`, `metrics` and `tags` section.
        Each section holds the union of `fields`, the `shared` ones every run
        agrees on, the `differing` rest, the per-run `values`, and `groups`.

        `shared`/`differing` answer "what changed?"; `groups` answers "which runs
        agree?", clustering the runs by value per field. Comparing three runs on
        two learning rates gives a `params` section whose `differing` is `['lr']`,
        whose `values['lr']` is `{'run-a': 0.1, 'run-b': 0.001, 'run-c': 0.1}`,
        and whose `groups['lr']` is
        `[{'value': 0.1, 'env_ids': ['run-a', 'run-c']},
          {'value': 0.001, 'env_ids': ['run-b']}]`.

        Returns None on an offline client, which has no server to compare on.
        """
        if isstr(env_ids) or not isinstance(env_ids, (list, tuple)):
            raise TypeError("env_ids must be a list of environment ids")
        if not all(isstr(env_id) for env_id in env_ids):
            raise TypeError("env_ids must contain strings")
        return self._experiment_query(
            {"env_ids": list(env_ids)},
            "experiments/compare",
        )

    def suggest_experiment(self, params=None, env=None):
        """Ask the server to suggest parameters for the next run.

        Reserved: the suggestion strategy (Optuna-backed) is not implemented
        yet, so this returns the server's stub reply — a dict of
        `{"status": "not_implemented", "suggestion": None, ...}` — rather than a
        real suggestion. The method, its `params` search space (a dict of
        `{name: spec}`) and the endpoint are in place so callers and the docs
        are ready for when the strategy is wired in.

        Returns the server's reply as a dict, or None on an offline client,
        which has no server to ask.
        """
        if params is not None and not isinstance(params, dict):
            raise TypeError("params must be a dict of {name: spec}")
        msg = {"params": params}
        if env is not None:
            msg["eid"] = env
        return self._experiment_query(msg, "experiments/suggest")

    def hparams(
        self, query=None, env_ids=None, mode=None, win=None, env=None, opts=None
    ):
        """Open a hyper-parameter pane over the experiments logged on the server.

        Posts the selection to the ``experiments/hparams`` endpoint, which picks
        the runs, flattens them into a table of hyper-parameters against their
        latest metric values (and tags), and registers a dedicated ``hparams``
        window with that content. The window persists/reloads like any pane.

        `mode` chooses how the runs to show are selected; when it is left as
        `None` the server infers it from which of `query`/`env_ids` were given:

        * ``"query"`` — the runs matching `query` (the readable syntax of
          :meth:`search_experiments`). The query must be non-empty and `env_ids`
          must not be given.
        * ``"env_ids"`` — the runs named in `env_ids`, in that order. `env_ids`
          must be non-empty and `query` must not be given; only those
          environments are read rather than every experiment.
        * ``"both"`` — the intersection: runs that match `query` *and* are named
          in `env_ids`, ordered by `env_ids`. Both must be given and non-empty.

        There is no "show everything" call: with neither `query` nor `env_ids`
        the server has nothing to select and rejects the request. A blank or
        whitespace-only `query` counts as no query. Every id in `env_ids` must
        name an environment that has an experiment: one that does not — a typo,
        a deleted run — is answered with a ``404`` naming it rather than left
        out of the pane unremarked.

        ::

            vis.hparams("lr < 0.01 AND acc > 0.9")          # query
            vis.hparams(env_ids=["run-a", "run-b"])         # env_ids
            vis.hparams("acc > 0.9", ["run-a", "run-b"])    # both
            vis.hparams("acc > 0.9", ["run-a"], mode="query")   # forced, errors

        `win`/`env`/`opts` behave as they do for the other plotting methods.
        Returns the created window id.

        The pane keeps itself current afterwards: logging a run refreshes every
        open pane whose selection that run could affect. A ``"query"`` pane is
        re-run by any logged run, since one that did not match before may match
        now; an ``"env_ids"`` pane only follows the runs it names.
        :meth:`update_hparams` remains the way to change the selection, or to
        refresh a pane the server has not loaded.
        """
        opts = {} if opts is None else opts
        _title2str(opts)
        _assert_opts(opts)

        return self._send(
            {
                "query": query,
                "env_ids": env_ids,
                "mode": mode,
                "win": win,
                "eid": env,
                "opts": opts,
            },
            endpoint="experiments/hparams",
        )

    def update_hparams(
        self, win, query=None, env_ids=None, mode=None, env=None, opts=None
    ):
        """Change or refresh an existing hyper-parameter pane.

        Posts to the ``experiments/hparams/update`` endpoint, the dedicated
        write path for ``hparams`` windows (the generic update route only
        understands plot windows). `win` must name a window created by
        :meth:`hparams`; the server rejects an unknown window (404) or a window
        of any other type (400). The pane keeps its id and position but is
        rebuilt in place — table, latest metric values and status badges — and
        the environment is saved, so the update reaches disk immediately.

        Called with a `query`/`env_ids`/`mode` selection, the pane's selection
        is **replaced**, under exactly the rules documented on :meth:`hparams`.
        Called with only `win`, the selection stored on the window is re-run —
        a manual refresh that picks up runs logged (or newly matching) since the
        pane was last built::

            win = vis.hparams("lr < 0.01")
            vis.update_hparams(win, "lr < 0.1 AND acc > 0.9")  # new selection
            vis.update_hparams(win)                            # refresh as-is

        `opts` overrides the pane's title/size; when omitted the current ones
        are kept. Returns the window id.
        """
        if not isstr(win) or not win:
            raise ValueError("win must be the id of an existing hparams window")
        if opts is not None:
            _title2str(opts)
            _assert_opts(opts)

        return self._send(
            {
                "win": win,
                "query": query,
                "env_ids": env_ids,
                "mode": mode,
                "eid": env,
                "opts": opts,
            },
            endpoint="experiments/hparams/update",
        )

    def get_window_data(self, win=None, env=None):
        """
        This function returns all the window data for a specified window in
        an environment. Use `win=None` to get all the windows in the given
        environment. Env defaults to main
        """

        return self._send(
            msg={"win": win, "eid": env},
            endpoint="win_data",
            create=False,
        )

    def get_window_history(self, win, env=None, *, offset=0, limit=1000):
        """Read a page from a plot created with `opts.archive_history=True`.

        Returns raw JSON with `points`, `offset` and `has_more`, or None offline.
        Points are ordered by arrival, starting at zero. Missing and nonfinite
        coordinates are JSON null. Advance the offset by the number of points
        returned, including gaps, to read the next page.
        """
        if not isstr(win) or not win:
            raise ValueError("win must be a non-empty window id")
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= 10_000:
            raise ValueError("limit must be an integer between 1 and 10000")
        if self.offline:
            return None
        return self._send(
            msg={"win": win, "eid": env, "history": {"offset": offset, "limit": limit}},
            endpoint="win_data",
            create=False,
        )

    def set_window_data(self, data, win=None, env=None):
        """
        This function sets all the window data for a specified window in
        an environment. Use `win=None` to set the data for all the windows in
        the given environment. Env defaults to main. `data` should be as returned
        from `get_window_data`.
        """
        return self._send(
            msg={"win": win, "eid": env, "data": data},
            endpoint="win_data",
            create=False,
        )

    def close(self, win=None, env=None):
        """
        This function closes a specific window.
        Use `win=None` to close all windows in an env.
        """

        return self._send(
            msg={"win": win, "eid": env},
            endpoint="close",
            create=False,
        )

    def delete_envs(self, env_list):
        """Delete a list of environments.

        Validate all environment ID types before sending any delete request.
        """
        if not isinstance(env_list, list):
            raise TypeError("env_list must be a list of strings")
        env_list = tuple(env_list)
        for env in env_list:
            if not isinstance(env, str):
                raise TypeError(f"Environment ID must be a string, got {type(env)}")
        responses = []
        for env in env_list:
            responses.append(self.delete_env(env))
        return responses

    def delete_env(self, env):
        """This function deletes a specific environment."""
        return self._send(msg={"eid": env}, endpoint="delete_env")

    def _win_exists_wrap(self, win, env=None):
        """
        This function returns a string indicating whether
        or not a window exists on the server already. ['true' or 'false']
        Returns False if something went wrong
        """
        assert win is not None

        return self._send(
            {
                "win": win,
                "eid": env,
            },
            endpoint="win_exists",
            quiet=True,
        )

    def _parse_json_reply(self, response, expected_type, item_type=None):
        """Parse and validate JSON; return None on bad replies unless raise_exceptions."""
        if not self.raise_exceptions and not isinstance(
            response, (str, bytes, bytearray)
        ):
            return None
        try:
            parsed = json.loads(response)
        except (ValueError, RecursionError):
            if self.raise_exceptions:
                raise
            return None

        if not isinstance(parsed, expected_type):
            if self.raise_exceptions:
                raise ValueError(
                    "Expected {} response, got {}".format(
                        expected_type.__name__, type(parsed).__name__
                    )
                )
            return None
        if item_type is not None and not all(
            isinstance(item, item_type) for item in parsed
        ):
            if self.raise_exceptions:
                raise ValueError(
                    "Expected {} of {} items".format(
                        expected_type.__name__, item_type.__name__
                    )
                )
            return None
        return parsed

    def get_env_list(self):
        """
        This function returns a list of all of the env names that are currently
        in the server, or None if the request fails or returns an invalid reply
        (when raise_exceptions is not True).
        """
        if self.offline:
            return list(self.env_list)
        # `default_eid=False` matters here: `/env_state` answers with one
        # env's windows when it is given an `eid`, and with the env list
        # only when it is not.
        response = self._send({}, endpoint="env_state", quiet=True, default_eid=False)
        return self._parse_json_reply(response, list, item_type=str)

    def get_env_state(self, env):
        """
        This function returns the state of a specific environment,
        containing all window data as a dict of {window_id: window_json}.

        Returns None if the environment does not exist, or if the request fails
        or returns an invalid reply (when raise_exceptions is not True).
        """
        assert isinstance(env, str), "env should be a string"
        if self.offline:
            return None
        response = self._send({"eid": env}, endpoint="env_state", quiet=True)
        parsed = self._parse_json_reply(response, dict)
        # A missing environment returns an error string, but a window named
        # "error" is a pane object in a successful environment snapshot.
        if parsed is None or isinstance(parsed.get("error"), str):
            return None
        return parsed

    def win_exists(self, win, env=None):
        """
        This function returns a bool indicating whether
        or not a window exists on the server already.
        Returns None if something went wrong
        """
        try:
            e = self._win_exists_wrap(win, env)
        except ConnectionError:
            print("Error connecting to Visdom server!")
            return None

        if e == "true":
            return True
        elif e == "false":
            return False
        else:
            return None

    def _has_connection(self):
        """
        This function returns a bool indicating whether or
        not the server is connected.
        """
        return (self.win_exists("") is not None) and (
            self.socket_alive or not self.use_socket
        )

    def check_connection(self, timeout_seconds=0):
        """
        This function returns a bool indicating whether or
        not the server is connected within some timeout. It waits for
        timeout_seconds before determining if the server responds.
        """
        while not self._has_connection() and timeout_seconds > 0:
            time.sleep(0.1)
            timeout_seconds -= 0.1
            print("waiting")

        return self._has_connection()

    def replay_log(self, log_filename):
        """
        This function takes the contents of a visdom log and replays them to
        the current server to restore the state or handle any missing entries.

        Experiment calls are replayed too, metric, log and tag writes stamped
        with the time they were made. An env deleted in the log is deleted at
        the same point, so a run started in it again begins afresh, and a fork is
        made again where it was made. Metrics are
        appended, so a run still running gets them again if the log is
        replayed twice; a run the server already has finished keeps its
        metrics and status (its tags are set again, since tags can change
        after a finish). If a metric, log or tag call fails, the run's logged
        finish is not sent and it stays running, with a warning: finished, a
        run missing some of its calls would look complete. An hparams pane
        that can't be written is warned about too; it shows runs rather than
        recording one, so it doesn't hold a finish back. A line that can't be
        read, such as one cut short by a crash, is skipped with a warning; if it
        held an experiment call, the runs going at that point aren't finished.
        """
        with open(log_filename, encoding="utf-8", errors="replace") as f:
            log_entries = f.readlines()
        failed = Counter()  # calls each env's run is missing
        dropped = Counter()  # window calls that failed
        late = Counter()  # calls refused after this replay finished the run
        running, done, finished = set(), set(), set()
        for number, entry in enumerate(log_entries, 1):
            cut = False
            try:
                endpoint, msg = json.loads(entry)
            except (ValueError, TypeError, RecursionError):
                endpoint = msg = None
                cut = entry.startswith('["experiments/')
            if (
                not isstr(endpoint)
                or not isinstance(msg, dict)
                or not (msg.get("eid") is None or isstr(msg.get("eid")))
                or (endpoint == "fork_env" and not isstr(msg.get("prev_eid")))
            ):
                if entry.strip():
                    logger.warning(
                        "replay_log: skipping line %d of %s, which isn't a logged"
                        " call",
                        number,
                        log_filename,
                    )
                if cut:
                    # it can't say which run lost the call, so none looks complete
                    failed.update(running)
                continue
            eid = _url_eid(self.env if msg.get("eid") is None else msg["eid"])
            finish = endpoint == "experiments/log" and msg.get("action") == "finish"
            if finish and failed[eid]:
                logger.warning(
                    "replay_log: not finishing the experiment for %r, since %d of"
                    " its logged calls failed; it stays running",
                    eid,
                    failed[eid],
                )
                continue
            self._last_response_status = None
            reply = self._send(msg, endpoint, from_log=True)
            status = self._last_response_status
            refused = reply is False or (status is not None and status >= 400)
            if endpoint == "delete_env":
                if refused:
                    logger.warning("replay_log: deleting the env %r failed", eid)
                    failed[eid] += 1  # a run started again is mixed with the old one
                elif status == 200 and eid != "main":
                    # a new run starts here only if the env really went (main
                    # never does)
                    for seen in (failed, late):
                        seen.pop(eid, None)
                    for seen in (running, done, finished):
                        seen.discard(eid)
                continue
            if endpoint == "fork_env":
                if not self.offline and reply != eid:  # the server names the fork
                    logger.warning(
                        "replay_log: forking the env %r into %r failed",
                        msg["prev_eid"],
                        eid,
                    )
                    failed[eid] += 1
                    continue
                # the fork is a copy, so its run is missing what the source's is
                source = _url_eid(msg["prev_eid"])
                failed[eid] = failed[source]
                late.pop(eid, None)
                for seen in (running, done, finished):
                    if source in seen:
                        seen.add(eid)
                    else:
                        seen.discard(eid)
                continue
            if not endpoint.startswith("experiments/"):
                if refused or reply == "win does not exist":
                    dropped[eid] += 1
                continue
            # An error can look like a stored write: {"error": "..."} reads as tags.
            if self.offline or (not refused and _replay_recorded(endpoint, msg, reply)):
                if finish:
                    running.discard(eid)
                    done.add(eid)
                elif not endpoint.startswith("experiments/hparams"):
                    running.add(eid)
                continue
            if status == 409 and eid in done:
                if not finish:
                    late[eid] += 1
            elif status == 409:
                # the server has this run finished already, so nothing is lost
                finished.add(eid)
            elif finish:
                # Nothing is lost: a finish later in the log can still go through.
                logger.warning(
                    "replay_log: finishing the experiment for %r failed; it stays"
                    " running",
                    eid,
                )
            elif endpoint.startswith("experiments/hparams"):
                logger.warning(
                    "replay_log: the hparams pane %r in %r could not be written",
                    msg.get("win"),
                    eid,
                )
            else:
                failed[eid] += 1
        for eid in sorted(finished):
            logger.warning(
                "replay_log: the experiment for %r is already finished on the"
                " server, so the logged calls it refused were not applied again",
                eid,
            )
        for counts, text in (
            (late, "%d call(s) logged after the run in %r finished were refused"),
            (failed, "%d logged experiment call(s) for %r failed"),
            (dropped, "%d logged window call(s) for %r failed"),
        ):
            for eid, count in counts.items():
                if count:  # a fork copies a count of 0 too
                    logger.warning("replay_log: " + text, count, eid)

    def restore_run(self, json_path, env=None, delay=None):
        """Replay plots from a run recorded with ``record_data=True``.

        ``json_path`` names the run's metadata file; its sibling
        ``.events.jsonl`` file must also exist. Plots are sent in order to
        ``env`` (or the recorded environment by default). Set ``delay`` to
        wait between calls.

        Returns a summary with the run details and replay results. Raises
        ``RunRestoreError`` if the files contain no replayable calls and
        ``ValueError`` if ``delay`` is invalid.
        """
        from visdom.tracking.restore import restore_run

        return restore_run(json_path, self, env=env, delay=delay)

    # Notebooks

    def _dashboard_url(self, env=None):
        """The browser URL for one of this server's environments.

        ``env`` defaults to this client's own environment, as it does
        everywhere else in the API. The server renders the dashboard at
        ``/env/<eid>`` as well as at its root, so the URL deep-links straight
        to that environment.
        """
        base = "{0}:{1}{2}".format(
            _without_userinfo(self.server), self.port, self.base_url
        )
        eid = _url_eid(self.env if env is None else env)
        return "{0}/env/{1}".format(base, quote(eid, safe=""))

    def _repr_html_(self):
        return self.show()._repr_html_()

    def show(self, env=None, height=600, width="100%"):
        """Embed the dashboard in a notebook cell.

        Returns an object that renders as an iframe pointing at this client's
        server, so displaying it in Jupyter or VS Code shows the live
        dashboard where the plotting code is. A bare ``vis`` in a cell does
        the same thing, by way of ``_repr_html_``.

        Args:
            env : str, optional
                Environment to open; defaults to this client's own.
            height : number or str, optional
                Iframe height. A number is pixels; a string is a CSS length
                such as ``"40vh"``. Both are applied as CSS.
            width : number or str, optional
                Iframe width. Defaults to the full cell width.

        Nothing here imports IPython -- a notebook calls ``_repr_html_``
        itself -- so this works without any extra dependency. Outside a
        notebook the object prints the URL instead.

        The environment has to exist on the server, which plotting into it is
        what does: the dashboard answers ``404`` for an env it has never seen,
        and that is what the frame would show.

        The URL is built from this client's own ``server``, ``port`` and
        ``base_url``, so it has to be an address the *browser* can reach --
        which is the kernel's own machine when the notebook runs where you
        are. A kernel somewhere else (a remote host, or a hosted notebook
        such as Colab or Kaggle) serves its frontend from another origin, so
        ``localhost`` there names the browser's machine and the frame stays
        blank; that needs a port forward or a reverse proxy, and the client
        pointed at that address.

        Three things the embed cannot do anything about: a server started with
        ``-enable_login`` serves the login form inside the frame, a JupyterLab
        reached over HTTPS blocks a plain-HTTP frame to another port, and a
        workspace-scoped client gets the server's default view because a
        browser frame cannot send the header that selects a workspace.
        """
        if self.offline:
            return _NotebookEmbed(
                None,
                height,
                width,
                note=(
                    "This Visdom client is offline, so there is no server to "
                    "embed. Point a client at a running server to see its "
                    "dashboard here."
                ),
            )
        if self.workspace:
            logger.warning(
                "This client is scoped to workspace %r, but a browser frame "
                "cannot carry the X-Visdom-Workspace header that scoping "
                "needs. The embedded dashboard shows the server's default "
                "view, not this workspace.",
                self.workspace,
            )
        return _NotebookEmbed(self._dashboard_url(env), height, width)

    # Content

    def text(self, text, win=None, env=None, opts=None, append=False):
        """
        This function prints text in a box. ``text`` is a string, or a value
        that can be rendered as one: bytes, bytearray and a byte-typed
        one-dimensional memoryview are decoded as UTF-8 and everything else
        goes through ``str()``, so a numpy array or any other repr-able
        object is shown as its ``str(...)`` form instead of a cryptic
        ``Object of type ... is not JSON serializable`` from the JSON encoder.
        A memoryview over anything but bytes (an int64 array, a 2-D view) has
        no text to decode, so it raises ``TypeError`` rather than printing
        raw memory.
        No specific `opts` are currently supported.
        """
        opts = {} if opts is None else dict(opts)
        _title2str(opts)
        _assert_opts(opts)
        if isinstance(text, memoryview) and (
            text.ndim != 1 or text.format not in ("B", "b", "c")
        ):
            raise TypeError(
                "text() can only decode a one-dimensional byte memoryview; "
                "got a memoryview with format %r and %d dimension(s)"
                % (text.format, text.ndim)
            )
        if isinstance(text, (bytes, bytearray, memoryview)):
            text = bytes(text).decode("utf-8", errors="replace")
        elif not isinstance(text, str):
            text = str(text)
        data = [{"content": text, "type": "text"}]

        if append:
            endpoint = "update"
        else:
            endpoint = "events"

        return self._send(
            {
                "data": data,
                "win": win,
                "eid": env,
                "opts": opts,
            },
            endpoint=endpoint,
        )

    def properties(self, data, win=None, env=None, opts=None):
        """
        This function shows editable properties in a pane.
        Properties are expected to be a List of Dicts e.g.:
        ```
            properties = [
                {'type': 'text', 'name': 'Text input', 'value': 'initial'},
                {'type': 'number', 'name': 'Number input', 'value': '12'},
                {'type': 'button', 'name': 'Button', 'value': 'Start'},
                {'type': 'checkbox', 'name': 'Checkbox', 'value': True},
                {'type': 'select', 'name': 'Select', 'value': 1,
                 'values': ['Red', 'Green', 'Blue']},
            ]
        ```
        Supported types:
         - text: string
         - number: decimal number
         - button: button labeled with "value"
         - checkbox: boolean value rendered as a checkbox
         - select: multiple values select box
            - `value`: id of selected value (zero based)
            - `values`: list of possible values

        Callback are called on property value update:
         - `event_type`: `"PropertyUpdate"`
         - `propertyId`: position in the `properties` list
         - `value`: new value

        No specific `opts` are currently supported.
        """
        opts = {} if opts is None else opts
        _assert_opts(opts)
        data = [{"content": data, "type": "properties"}]

        return self._send(
            {
                "data": data,
                "win": win,
                "eid": env,
                "opts": opts,
            },
            endpoint="events",
        )

    @pytorch_wrap
    def svg(self, svgstr=None, svgfile=None, win=None, env=None, opts=None):
        """
        This function draws an SVG object. It takes as input an SVG string or
        the name or `pathlib.Path` of an SVG file (`os.PathLike` supported).
        The function does not support any plot-specific `opts`.
        """
        opts = {} if opts is None else dict(opts)
        _title2str(opts)
        _assert_opts(opts)

        if svgfile is not None:
            svgstr = loadfile(svgfile).decode("utf-8")

        assert svgstr is not None, "should specify SVG string or filename"
        svg = _extract_svg(svgstr)
        assert svg is not None, "could not parse SVG string"
        return self.text(text=svg, win=win, env=env, opts=opts)

    def matplot(self, plot, opts=None, env=None, win=None):
        """
        This function draws a Matplotlib `plot`. The function supports
        one plot-specific option: `resizable`. When set to `True` the plot
        is resized with the pane. You need `beautifulsoup4` and `lxml`
        packages installed to use this option.
        """
        opts = {} if opts is None else dict(opts)
        _title2str(opts)
        _assert_opts(opts)

        # write plot to SVG buffer:
        buffer = StringIO()
        plot.savefig(buffer, format="svg")
        buffer.seek(0)
        svg = buffer.read()
        buffer.close()

        if opts.get("resizable", False):
            if not BS4_AVAILABLE:
                raise ImportError("No module named 'bs4'")
            else:
                try:
                    soup = bs4.BeautifulSoup(svg, "xml")
                except bs4.FeatureNotFound as e:
                    raise ImportError("No module named 'lxml'") from e
                height = soup.svg.attrs.pop("height", None)
                width = soup.svg.attrs.pop("width", None)
                svg = str(soup)
        else:
            height = None
            width = None

        # show SVG:
        if "height" not in opts:
            height = height or re.search(r'height\="([0-9\.]*)pt"', svg)
            if height is not None:
                if not isstr(height):
                    height = height.group(1)
                height = height.replace("pt", "")
                opts["height"] = 1.4 * int(math.ceil(float(height)))
        if "width" not in opts:
            width = width or re.search(r'width\="([0-9\.]*)pt"', svg)
            if width is not None:
                if not isstr(width):
                    width = width.group(1)
                width = width.replace("pt", "")
                opts["width"] = 1.35 * int(math.ceil(float(width)))
        return self.svg(svgstr=svg, opts=opts, env=env, win=win)

    def save_plotly_figure(self, figure, filepath, **kwargs):
        """
        Save a Plotly figure to an image file from Python (no browser click required).

        This allows programmatic saving of plots that would otherwise require
        using the "Download plot as a png" button in the Visdom UI. You can
        build the same figure, save it to file with this method, and optionally
        display it in Visdom with plotlyplot().

        Args:
            figure: A Plotly Figure object (e.g. from plotly.graph_objects or
                make_subplots).
            filepath: Path for the output file (e.g. "plot.png", "figure.svg"),
                or a `pathlib.Path` / `os.PathLike` / `bytes` value. The format
                is inferred from the extension (png, svg, pdf, etc.). File-like
                objects are forwarded to Plotly untouched.
            **kwargs: Optional arguments passed to Plotly's write_image (e.g.
                width, height, scale).

        Raises:
            RuntimeError: If plotly or kaleido is not installed.

        Note: Requires the 'kaleido' package for image export. Install with
        `pip install kaleido`.
        """
        try:
            import plotly
        except ImportError:
            raise RuntimeError(
                "Plotly must be installed to save Plotly figures. "
                "Install with: pip install plotly"
            )
        if isinstance(filepath, (os.PathLike, bytes)):
            filepath = os.fsdecode(filepath)
        try:
            figure.write_image(filepath, **kwargs)
        except ValueError as e:
            if "kaleido" in str(e).lower() or "orca" in str(e).lower():
                raise RuntimeError(
                    "Saving Plotly figures to image requires the 'kaleido' package. "
                    "Install with: pip install kaleido"
                ) from e
            raise

    def plotlyplot(self, figure, win=None, env=None, save_path=None, save_kwargs=None):
        """
        This function draws a Plotly 'Figure' object. It does not explicitly
        take options as it assumes you have already explicitly configured the
        figure's layout.

        To save the figure as an image from code (without using the browser
        download button), pass save_path (e.g. save_path="plot.png"; a
        `pathlib.Path`, `os.PathLike`, or `bytes` is accepted too). Optional
        arguments for Plotly's write_image should be passed via save_kwargs,
        e.g. save_kwargs={"width": 800, "height": 600}. This requires the
        optional 'kaleido' package (pip install kaleido).

        Note: You must have the 'plotly' Python package installed to use
        this function.
        """
        if save_kwargs is None:
            save_kwargs = {}
        try:
            import plotly

            if save_path is not None:
                self.save_plotly_figure(figure, save_path, **save_kwargs)

            # We do a round-trip of JSON encoding and decoding to make use of
            # the Plotly JSON Encoder. The JSON encoder deals with converting
            # numpy arrays to Python lists and several other edge cases.
            figure_json = json.dumps(figure, cls=plotly.utils.PlotlyJSONEncoder)
            figure_dict = json.loads(figure_json)
            # Plotly 6+ encodes large arrays as binary dicts {"dtype":..., "bdata":...}.
            # Decode them back to plain Python lists so the frontend can render them.
            if '"bdata"' in figure_json:
                figure_dict = _decode_binary_arrays(figure_dict)

            figure_dict["layout"] = _normalize_title_strings(figure_dict["layout"])
            # If opts title is not added, the title is not added to the top right of the window.
            # We add the paramater to opts manually if it exists.
            opts = dict()
            # _normalize_title_strings has already turned a bare string title
            # into {"text": ...}. Only that text names the pane; a title that
            # just sets styling (title_x, title_font, ...), or anything else,
            # leaves the pane title unset.
            # Docs reference: https://plot.ly/python/reference/#layout-title-text
            title_prop = figure_dict["layout"].get("title")
            if isinstance(title_prop, dict) and title_prop.get("text") is not None:
                opts["title"] = title_prop["text"]
                _title2str(opts)
            if "width" in figure_dict["layout"]:
                opts["width"] = figure_dict["layout"]["width"]
            if "height" in figure_dict["layout"]:
                opts["height"] = figure_dict["layout"]["height"]

            return self._send(
                {
                    "data": figure_dict["data"],
                    "layout": figure_dict["layout"],
                    "win": win,
                    "eid": env,
                    "opts": opts,
                }
            )
        except ImportError:
            raise RuntimeError("Plotly must be installed to plot Plotly figures")

    def _register_embeddings(
        self,
        features,
        labels,
        points,
        data_getter,
        data_type,
        win,
        env,
        opts,
        label_groups=None,
        eid=None,
    ):
        if eid is None:
            eid = _url_eid(self.env if env is None else env)
        if label_groups is None:
            labels_normalized, _, _ = _normalize_labels(labels)
            _, label_groups = np.unique(labels_normalized, return_inverse=True)

        def embedding_event_handler(event):
            window = event["target"]
            if event["event_type"] == "EntitySelected":
                # Hover events lead us to get the expected element and serve
                # them via an append event
                entity_id = event["entityId"]
                id = event["idx"]
                if data_getter is not None and data_type == "html":
                    selected = {"html": data_getter(int(id))}
                else:
                    selected = {"html": "<div>No preview available</div>"}

                selected["entityId"] = entity_id
                send_data = {"update_type": "EntitySelected", "selected": selected}
                self._send(
                    {
                        "data": send_data,
                        "win": window,
                        "eid": eid,
                        "opts": opts,
                    },
                    endpoint="update",
                )
                return

            elif event["event_type"] == "RegionSelected":
                # lasso events give us a subset of the data to re-run tsne on
                # so we generate
                selection = event["selectedIdxs"]
                # Read the labels by position, as they are now.
                label_list = list(labels)
                sub_features = np.take(features, selection, axis=0)
                Y = do_tsne(sub_features)
                points = [
                    {
                        "group": int(label_groups[i]),
                        "name": "Entity {}".format(i),
                        "position": xy,
                        "label": label_list[i],
                        "idx": i,
                    }
                    for i, xy in zip(selection, Y)
                ]
                send_data = {
                    "update_type": "RegionSelected",
                    "points": points,
                }
            else:
                return  # Unsupported event
            self._send(
                {
                    "data": send_data,
                    "win": window,
                    "eid": eid,
                    "opts": opts,
                },
                endpoint="update",
            )

        self.register_event_handler(
            _EmbeddingEventHandler(eid, embedding_event_handler), win, env=env
        )
        self.win_data[win] = {
            "features": features,
            "labels": labels,
            "points": points,
            "data": data_getter,
            "data_type": data_type,
            "env": eid,
            "opts": opts,
        }

    def _remove_embedding_handler(self, win, eid):
        for (_, target), handlers in list(self.event_handlers.items()):
            if target != win:
                continue
            for handler in handlers:
                if isinstance(handler, _EmbeddingEventHandler) and handler.eid == eid:
                    handlers.remove(handler)
                    break
        if win in self.win_data and self.win_data[win]["env"] == eid:
            del self.win_data[win]

    def embeddings(
        self,
        features,
        labels,
        data_getter=None,
        data_type=None,
        win=None,
        env=None,
        opts=None,
    ):
        """
        This function handles taking arbitrary features and compiling them into
        a set of embeddings. It then leverages the _register_embeddings to
        actually run the visualization.

        We assume that there are no more than 10 unique labels at the moment,
        in the future we can include a colormap in opts for other cases

        If you want to provide a preview on hover for your data, you can supply
        a getting function for data_getter and a data_type. At the moment the
        only data_type supported is 'html', which means your data_getter takes
        in an index into features that is currently selected and returns
        the html for what you'd like to display.
        """
        opts = {} if opts is None else opts
        _title2str(opts)
        _assert_opts(opts)

        eid = _url_eid(self.env if env is None else env)
        loading_message = {
            "content": {"isLoading": True},
            "type": "embeddings",
        }
        win = self._send(
            {
                "data": [loading_message],
                "win": win,
                "eid": eid,
                "opts": opts,
            },
            endpoint="events",
        )

        if not win:
            return win
        self._remove_embedding_handler(win, eid)
        Y = do_tsne(features)

        labels_normalized, _, _ = _normalize_labels(labels)
        _, label_groups = np.unique(labels_normalized, return_inverse=True)
        # A pandas Series looks labels[i] up by index, not by position.
        label_list = list(labels)
        points = [
            {
                "group": int(label_groups[i]),
                "name": "Entity {}".format(i),
                "label": label_list[i],
                "position": xy,
                "idx": i,
            }
            for i, xy in enumerate(Y)
        ]
        send_data = [
            {
                "content": {"data": points},
                "type": "embeddings",
            }
        ]

        def publish_points():
            return self._send(
                {"data": send_data, "win": win, "eid": eid, "opts": opts},
                endpoint="events",
            )

        # Outbound-only clients can publish the points even when requesting
        # a handler raises. With incoming events, install it before publishing.
        receive_events = self.use_socket
        published = False if receive_events else publish_points()
        if opts.get("register_embedding_events", True):
            self._register_embeddings(
                features,
                labels,
                points,
                data_getter,
                data_type,
                win,
                env,
                opts,
                label_groups=label_groups,
                eid=eid,
            )
        try:
            if receive_events:
                published = publish_points()
            return published
        finally:
            if published != win:
                self._remove_embedding_handler(win, eid)

    def _send_image_payload(self, b64encoded, image_type, win, env, opts):
        data = [
            {
                "content": {
                    "src": "data:image/" + image_type + ";base64," + b64encoded,
                    "caption": opts.get("caption"),
                },
                "type": "image_history" if opts.get("store_history") else "image",
            }
        ]

        msg = {
            "data": data,
            "win": win,
            "eid": env,
            "opts": opts,
        }
        endpoint = "events"
        if opts.get("store_history") and win is not None:
            if self.use_preflight_checks:
                if self.win_exists(win, env):
                    endpoint = "update"
            else:
                msg["append"] = True
                endpoint = "update"

        return self._send(msg, endpoint=endpoint)

    @pytorch_wrap
    def image(self, img, win=None, env=None, opts=None):
        """
        This function draws an img. It takes as input a `CxHxW` (where C is 1, 3, or 4)
        or `HxW` tensor `img` that contains the image. The array values can be uint8 in
        [0, 255] or float. Float arrays are converted as follows: images whose
        full range is within [0, 1] are scaled to [0, 255]; images whose full
        range is within [-1, 1] but includes negative values are mapped from
        [-1, 1] to [0, 255]; all other float values are clipped to [0, 255].
        Pass `opts.normalize=True` to min-max scale the image to fill [0, 255]
        instead.

        The following `opts` are supported:

        - `opts.normalize`: min-max scale float image to [0, 255] (`boolean`; default = `False`)
        - `opts.jpgquality`: JPEG quality (whole number from 0 to 100; default = `None` for PNG)
        - `opts.compresslevel`: PNG compression level (`integer` in [0, 9]; default = `6`)
        - `opts.caption`: caption below the image (`string`; optional)
        - `opts.store_history`: append to image history pane (`boolean`)
        """
        opts = {} if opts is None else dict(opts)
        _title2str(opts)
        _assert_opts(opts)
        if np.issubdtype(img.dtype, np.floating):
            img = _float_image_to_uint8(img, opts.get("normalize", False))

        # extract dimensions and process formats
        if img.ndim == 2:
            # grayscale - shape(H,W)
            nchannels = 1
            opts["width"] = opts.get("width", img.shape[1])
            opts["height"] = opts.get("height", img.shape[0])
            im = Image.fromarray(img, mode="L")
        elif img.ndim == 3:
            nchannels = img.shape[0]
            opts["width"] = opts.get("width", img.shape[2])
            opts["height"] = opts.get("height", img.shape[1])

            if nchannels == 1:
                im = Image.fromarray(img[0, :, :], mode="L")
            elif nchannels == 3:
                img = np.transpose(img, (1, 2, 0))
                im = Image.fromarray(img, mode="RGB")
            elif nchannels == 4:  # RGBA (4,H,W)
                img = np.transpose(img, (1, 2, 0))
                im = Image.fromarray(img, mode="RGBA")
            else:
                message = (
                    f"Unsupported number of image channels: {nchannels}. "
                    "Only 1 (grayscale), 3 (RGB), or 4 (RGBA) channels are supported."
                )
                # (8, 8, 3) may be an HxWxC image or an 8-channel feature map,
                # so the transpose is offered, not asserted.
                if img.shape[0] > 4 and img.shape[1] > 4 and img.shape[2] in (1, 3, 4):
                    message += (
                        f" If shape {img.shape} is HxWxC (channels last), use"
                        " np.transpose(img, (2, 0, 1)), or img.permute(2, 0, 1)"
                        " for a torch tensor, first."
                    )
                raise ValueError(message)
        else:
            raise ValueError(
                f"Unsupported image dimensions: {img.ndim}. "
                "Image tensor must be 2D (HxW) or 3D (CxHxW)."
            )
        buf = BytesIO()
        image_type = "png"
        imsave_args = {}
        jpgquality = opts.get("jpgquality")
        if jpgquality is not None and nchannels != 4:
            image_type = "jpeg"
            imsave_args["quality"] = jpgquality
        elif opts.get("compresslevel") is not None:
            imsave_args["compress_level"] = int(opts["compresslevel"])

        im.save(buf, format=image_type.upper(), **imsave_args)

        b64encoded = b64.b64encode(buf.getvalue()).decode("utf-8")
        return self._send_image_payload(b64encoded, image_type, win, env, opts)

    def image_select(self, win, selected, env=None):
        """
        Set the selected frame index in an image_history window.

        This function updates which frame is currently displayed in a window
        that was created with ``opts=dict(store_history=True)`` via the
        `image` function.
        """
        assert win is not None, "Must specify a window"
        assert isinstance(selected, int), "selected must be an integer"

        data = [{"type": "image_update_selected", "selected": selected}]
        return self._send(
            {
                "data": data,
                "win": win,
                "eid": env,
            },
            endpoint="update",
        )

    @pytorch_wrap
    def image_heatmap(self, img, heatmap, win=None, env=None, opts=None):
        """
        Overlay a heatmap on an image.

        `img` is a `CxHxW` or `HxW` tensor (uint8 or float, same rules as
        `image()`). `heatmap` is an `HxW` float array. Values are expected in
        [0, 1] but any finite range is accepted — values outside [0, 1] are
        rescaled via min-max normalization before blending, except for
        nonconstant maps within rounding error of 1. NaN maps to 0;
        infinite values are clamped to the [0, 1] boundary. The two are
        blended in Python and sent as a single image, so no frontend changes
        are required.

        The following `opts` are supported:

        - `opts.alpha`:    heatmap blend strength (`float` in [0, 1]; default = 0.5)
        - `opts.colormap`: matplotlib colormap name (`string`; default = `'jet'`)
        - `opts.caption`:  caption below the image (`string`; optional)
        - `opts.jpgquality`: JPEG quality (whole number from 0 to 100; default = PNG)
        - `opts.compresslevel`: PNG compression level (`integer` in [0, 9]; default = `6`)
        - `opts.normalize`: min-max scale the base image (`boolean`; default = `False`)
        """
        opts = {} if opts is None else dict(opts)
        _title2str(opts)
        _assert_opts(opts)

        img = np.asarray(img)
        if not np.issubdtype(img.dtype, np.floating) and img.dtype != np.uint8:
            img = img.astype(np.float64)
        if np.issubdtype(img.dtype, np.floating):
            finite_range = _finite_range(img, as_float=False)
            if finite_range is not None:
                img_min, img_max = finite_range
            else:
                img_min, img_max = 0.0, 0.0
            if opts.get("normalize", False):
                if img_max > img_min:
                    with np.errstate(over="ignore"):
                        span = img_max - img_min
                    if span > np.finfo(img.dtype).max.item():
                        scale = max(abs(img_min), abs(img_max))
                        img = img / scale
                        img_min, img_max = img_min / scale, img_max / scale
                        span = img_max - img_min
                    img = (img - img_min) / span * 255.0
                else:
                    img = np.zeros_like(img)
            elif img_min >= -1e-5 and img_max <= 1.0 + 1e-5:
                img = img * 255.0
            elif img_min >= -1.0 - 1e-5 and img_max <= 1.0 + 1e-5:
                img = (img + 1.0) / 2.0 * 255.0
            img = np.nan_to_num(img, nan=0.0, posinf=255.0, neginf=0.0)
            img = np.uint8(np.clip(img, 0, 255))

        if img.ndim == 2:
            H, W = img.shape
            img_rgb = np.stack([img, img, img], axis=-1)
        elif img.ndim == 3:
            nchannels = img.shape[0]
            H, W = img.shape[1], img.shape[2]
            if nchannels == 1:
                img_rgb = np.stack([img[0], img[0], img[0]], axis=-1)
            elif nchannels == 3:
                img_rgb = np.transpose(img, (1, 2, 0))
            elif nchannels == 4:
                img_rgb = np.transpose(img, (1, 2, 0))[:, :, :3]
            else:
                raise ValueError(
                    "img must have 1, 3, or 4 channels; got {}".format(nchannels)
                )
        else:
            raise ValueError(
                "img must be 2D (H,W) or 3D (C,H,W); got {}D".format(img.ndim)
            )

        # Keep wider floats until rescaling so nearby activations stay distinct.
        heatmap = np.asarray(heatmap)
        if heatmap.dtype.kind != "f" or heatmap.dtype.itemsize < 4:
            heatmap = heatmap.astype(np.float32)
        if heatmap.shape != (H, W):
            raise ValueError(
                "heatmap shape {} does not match image ({},{})".format(
                    heatmap.shape, H, W
                )
            )
        finite = np.isfinite(heatmap)
        h_min = np.min(heatmap, where=finite, initial=np.inf)
        h_max = np.max(heatmap, where=finite, initial=-np.inf)
        # Summing many softmax probabilities can accumulate rounding error.
        # An absolute tolerance around zero would erase small signed ranges.
        tol = max(np.finfo(heatmap.dtype).eps, 1e-12)
        # Constant out-of-range maps still have zero overlay strength.
        near_one = 1.0 - tol <= h_min < h_max <= 1.0 + tol
        if np.isfinite(h_min) and (h_min < 0.0 or h_max > 1.0) and not near_one:
            if h_max > h_min:
                with np.errstate(over="ignore"):
                    span = h_max - h_min
                if not np.isfinite(span):
                    # Opposite finite extremes can overflow when subtracted.
                    scale = max(abs(h_min), abs(h_max))
                    heatmap = heatmap / scale
                    h_min = h_min / scale
                    span = h_max / scale - h_min
                heatmap = (heatmap - h_min) / span
            else:
                heatmap = np.where(finite, 0.0, heatmap)
        heatmap = heatmap.astype(np.float32, copy=False)
        heatmap = np.nan_to_num(heatmap, nan=0.0, posinf=1.0, neginf=0.0)
        np.clip(heatmap, 0.0, 1.0, out=heatmap)

        colormap = opts.get("colormap", "jet")
        try:
            import matplotlib.cm as _cm

            cmap = getattr(_cm, colormap, _cm.jet)
            heatmap_rgb = (cmap(heatmap)[:, :, :3] * 255).astype(np.uint8)
        except ImportError:
            # fallback: blue -> red gradient
            heatmap_rgb = np.stack(
                [heatmap, np.zeros_like(heatmap), 1.0 - heatmap], axis=-1
            )
            heatmap_rgb = (heatmap_rgb * 255).astype(np.uint8)

        alpha = float(opts.get("alpha", 0.5))
        if not 0.0 <= alpha <= 1.0:
            raise ValueError("alpha must be in [0, 1]; got {}".format(alpha))
        w = (heatmap * alpha)[:, :, np.newaxis].astype(np.float32)
        blended = (
            (
                (1.0 - w) * img_rgb.astype(np.float32)
                + w * heatmap_rgb.astype(np.float32)
            )
            .clip(0, 255)
            .astype(np.uint8)
        )

        im = Image.fromarray(blended, mode="RGB")
        buf = BytesIO()
        image_type = "png"
        imsave_args = {}
        jpgquality = opts.get("jpgquality")
        if jpgquality is not None:
            image_type = "jpeg"
            imsave_args["quality"] = jpgquality
        elif opts.get("compresslevel") is not None:
            imsave_args["compress_level"] = int(opts["compresslevel"])
        im.save(buf, format=image_type.upper(), **imsave_args)
        b64encoded = b64.b64encode(buf.getvalue()).decode("utf-8")

        opts["width"] = opts.get("width", W)
        opts["height"] = opts.get("height", H)

        data = [
            {
                "content": {
                    "src": "data:image/" + image_type + ";base64," + b64encoded,
                    "caption": opts.get("caption"),
                },
                "type": "image",
            }
        ]
        return self._send(
            {"data": data, "win": win, "eid": env, "opts": opts},
            endpoint="events",
        )

    def update_image_slider(self, win, index, env=None):
        """
        Set the displayed frame of an ``image_history`` window.

        Args:
            win (str): Window ID of an existing image_history pane.
            index: Frame index to display (0-based). Accepts Python integers,
                integral floats, NumPy integer scalars or single-element
                arrays, and single-element PyTorch tensors (including
                bfloat16, quantized, and sparse tensors). Fractional or
                non-finite values raise an error. Clamped to the valid range
                by the server.
            env (str, optional): Environment ID. Defaults to ``self.env``.
        """
        assert win is not None, "update_image_slider requires a window id"
        if isinstance(index, list):
            index = np.array(index)
        index = _coerce_image_slider_index(index)
        return self._send(
            {
                "data": [{"type": "image_update_selected", "selected": index}],
                "win": win,
                "eid": env,
            },
            endpoint="update",
        )

    @pytorch_wrap
    def images(self, tensor, nrow=8, padding=2, win=None, env=None, opts=None):
        """
        Given a 4D tensor of shape (B x C x H x W),
        or a list of images all of the same size,
        makes a grid of images of size (B / nrow, nrow).


        This is a modified from `make_grid()`
        https://github.com/pytorch/vision/blob/master/torchvision/utils.py
        """

        # Any non-negative integer index value, such as np.array(2) or torch.tensor(2).
        try:
            pad = (
                -1 if isinstance(padding, (bool, np.bool_)) else operator.index(padding)
            )
        except TypeError:
            pad = -1
        if pad < 0:
            raise ValueError(
                "padding should be a non-negative integer, got {!r}".format(padding)
            )

        # If list of images, convert to a 4D tensor
        if isinstance(tensor, list):
            tensor = np.stack(tensor, 0)

        if tensor.ndim == 2:  # single image H x W
            tensor = np.expand_dims(tensor, 0)
        if tensor.ndim == 3:  # single image
            if tensor.shape[0] == 1:  # if single-channel, convert to 3-channel
                tensor = np.repeat(tensor, 3, 0)
            return self.image(tensor, win, env, opts)
        if tensor.ndim == 4 and tensor.shape[1] not in (1, 3, 4):
            # Checked before the grid, so the message names the batch's shape.
            message = (
                f"Unsupported number of image channels: {tensor.shape[1]}. "
                "Only 1 (grayscale), 3 (RGB), or 4 (RGBA) channels are supported."
            )
            if (
                tensor.shape[1] > 4  # both sides look like an image's,
                and tensor.shape[2] > 4  # as in image()
                and tensor.shape[3] in (1, 3, 4)
                and tensor.size
            ):
                message += (
                    f" If shape {tensor.shape} is NxHxWxC (channels last), use"
                    " np.transpose(batch, (0, 3, 1, 2)), or batch.permute(0, 3, 1, 2)"
                    " for a torch tensor, first."
                )
            raise ValueError(message)
        if tensor.ndim == 4 and tensor.shape[1] == 1:  # single-channel images
            tensor = np.repeat(tensor, 3, 1)

        # make 4D tensor of images into a grid
        nmaps = tensor.shape[0]
        if nmaps == 0:
            raise ValueError("images() needs at least one image")
        # Any integer index value, such as np.array(2) or torch.tensor(2).
        try:
            rows = 0 if isinstance(nrow, bool) else operator.index(nrow)
        except TypeError:
            rows = 0
        if rows < 1:
            raise ValueError("nrow should be a positive integer, got {!r}".format(nrow))
        xmaps = min(rows, nmaps)
        ymaps = int(math.ceil(float(nmaps) / xmaps))
        height = int(tensor.shape[2] + 2 * pad)
        width = int(tensor.shape[3] + 2 * pad)

        offset = pad
        normalize = opts is not None and opts.get("normalize", False)
        if tensor.dtype != np.uint8 or normalize:
            tensor = _float_image_to_uint8(tensor.astype(np.float64), normalize)
        grid = np.full(
            [tensor.shape[1], height * ymaps, width * xmaps], 255, dtype=np.uint8
        )

        # One strided write per row of cells instead of one per tile: the grid
        # viewed as (ymaps, xmaps, C, cell height, cell width) addresses every
        # tile's slot at once, and a view is all of reshape/transpose/slice, so
        # assigning into it writes straight through to `grid`.
        cells = grid.reshape(tensor.shape[1], ymaps, height, xmaps, width).transpose(
            1, 3, 0, 2, 4
        )
        slots = cells[
            ..., offset : offset + tensor.shape[2], offset : offset + tensor.shape[3]
        ]
        full_rows = nmaps // xmaps
        if full_rows:
            slots[:full_rows] = tensor[: full_rows * xmaps].reshape(
                full_rows, xmaps, *tensor.shape[1:]
            )
        remainder = nmaps - full_rows * xmaps
        if remainder:
            slots[full_rows, :remainder] = tensor[full_rows * xmaps :]

        return self.image(grid, win, env, opts)

    @pytorch_wrap
    def audio(self, tensor=None, audiofile=None, win=None, env=None, opts=None):
        """
        This function plays audio. It takes as input the filename or `pathlib.Path`
        of the audio file (`os.PathLike` supported) or an `N` tensor containing the waveform (use an `Nx2` matrix for
        stereo audio). The `(channels, N)` layout that torchaudio and librosa
        return (`1xN` or `2xN`) is accepted too. The function does not support
        any plot-specific `opts`.

        The following `opts` are supported:

        - `opts.sample_frequency`: sample frequency of a `tensor` (`integer` > 0, a whole-number float such as `16e3` is accepted; default = 44100). An `audiofile` plays at its own rate, so the value is passed through unchecked.
        - `opts.caption`: caption to display below the player (`string`; optional)
        """
        opts = {} if opts is None else dict(opts)  # the caller's dict is left alone
        opts["sample_frequency"] = opts.get("sample_frequency", 44100)
        _title2str(opts)
        _assert_opts(opts)
        assert (
            tensor is not None or audiofile is not None
        ), "should specify audio tensor or file"
        if tensor is not None:
            # torchaudio and librosa give (channels, N); scipy writes (N, channels).
            # (N, 2) already is stereo, so only other shapes are turned around.
            if tensor.ndim == 2 and tensor.shape[1] != 2:
                if tensor.shape[0] == 2:
                    tensor = tensor.T
                elif 1 in tensor.shape:
                    tensor = tensor.reshape(-1)
            assert tensor.ndim == 1 or (
                tensor.ndim == 2 and tensor.shape[1] == 2
            ), "tensor should be 1D vector or 2D matrix with 2 columns (or 2 rows)"
            assert tensor.size > 0, "audio tensor must not be empty"
            # Checked after the shape, so the channel count is the real one.
            channels = tensor.shape[1] if tensor.ndim == 2 else 1
            opts["sample_frequency"] = _audio_sample_rate(
                opts["sample_frequency"], channels
            )

        if tensor is not None:
            import scipy.io.wavfile  # type: ignore

            # Non-finite samples (NaN, +/-inf) would make max_val, and the
            # whole scaled tensor, non-finite. Treat them as silence.
            tensor = np.nan_to_num(tensor, nan=0.0, posinf=0.0, neginf=0.0)
            # Widen integer inputs: np.abs(-32768) overflows in int16
            # and stays negative, which would scale clipped samples to the
            # opposite sign. Float64 represents every int32 sample exactly.
            # float16 rounds 32767 up to 32768, which wraps; float32 is exact.
            # Wider floats keep their dtype so extended-precision samples
            # that float64 would underflow or overflow stay intact.
            if tensor.dtype == np.uint8:
                work = tensor.astype(np.float64) - 128.0
            elif np.issubdtype(tensor.dtype, np.integer):
                work = tensor.astype(np.float64)
            elif np.issubdtype(tensor.dtype, np.float16):
                work = tensor.astype(np.float32)
            else:
                work = tensor
            max_val = np.max(np.abs(work))
            if max_val == 0:
                # When all zero tensor, skip normalisation to avoid division by zero
                tensor = np.zeros_like(tensor, dtype=np.int16)
            else:
                tensor = np.int16(work / max_val * 32767)
            with BytesIO() as buffer:
                scipy.io.wavfile.write(buffer, opts.get("sample_frequency"), tensor)
                bytestr = buffer.getvalue()
            mimetype = "wav"
        else:
            audiofile = os.fsdecode(audiofile)
            extension = audiofile.split(".")[-1].lower()
            mimetypes = {"wav": "wav", "mp3": "mp3", "ogg": "ogg", "flac": "flac"}
            mimetype = mimetypes.get(extension)
            assert mimetype is not None, "unknown audio type: %s" % extension
            bytestr = loadfile(audiofile)
        audiodata = """
            <audio controls>
                <source type="audio/%s" src="data:audio/%s;base64,%s">
                Your browser does not support the audio tag.
            </audio>
        """ % (
            mimetype,
            mimetype,
            base64.b64encode(bytestr).decode("utf-8"),
        )
        opts["height"] = 80
        opts["width"] = 330
        if opts.get("caption"):
            audiodata += "<p>%s</p>" % html.escape(str(opts["caption"]))
        return self.text(text=audiodata, win=win, env=env, opts=opts)

    def _encode(self, tensor, fps):
        """
        This follows the [PyAV cookbook]
        (http://docs.mikeboers.com/pyav/develop/cookbook/numpy.html#generating-video)
        """
        import av  # type: ignore

        # Float tensors are assumed to have a domain of [0, 1], for
        # backward-compatibility with OpenCV.
        if np.issubdtype(tensor.dtype, np.floating):
            tensor = 255 * tensor
        tensor = tensor.clip(0, 255).astype(np.uint8)
        # libx264 with yuv420p needs even dimensions. Pad one frame at a
        # time as it is encoded, so a large video is not copied whole.
        pad_h = tensor.shape[1] % 2
        pad_w = tensor.shape[2] % 2
        padding = ((0, pad_h), (0, pad_w), (0, 0))

        # Use BGR for backward-compatibility with OpenCV
        pixelformats = {1: "gray", 3: "bgr24"}
        pixelformat = pixelformats[tensor.shape[3]]

        content = BytesIO()
        container = av.open(content, "w", "mp4")

        stream = container.add_stream("h264", rate=fps)
        stream.height = tensor.shape[1] + pad_h
        stream.width = tensor.shape[2] + pad_w
        stream.pix_fmt = "yuv420p"

        for arr in tensor:
            if pad_h or pad_w:
                arr = np.pad(arr, padding, "edge")
            frame = av.VideoFrame.from_ndarray(arr, format=pixelformat)
            container.mux(stream.encode(frame))
        # Flushing the stream here causes a deprecation warning in ffmpeg
        # https://ffmpeg.zeranoe.com/forum/viewtopic.php?t=3678
        # It's old and benign and possibly only apparent in homebrew-installed ffmpeg?
        container.mux(stream.encode())

        container.close()
        content = content.getvalue()

        return content, "mp4"

    @pytorch_wrap
    def video(
        self, tensor=None, dim="LxHxWxC", videofile=None, win=None, env=None, opts=None
    ):
        """
        This function plays a video. It takes as input the filename or `pathlib.Path`
        of the video `videofile` (`os.PathLike` supported) or a `LxHxWxC` or `LxCxHxW`-sized `tensor` containing all
        the frames of the video as input, as specified in `dim`. The color
        channels must be in BGR order.

        Internally, video encoding is done with [PyAV]
        (http://docs.mikeboers.com/pyav/develop/installation.html).
        The import is deferred as it's a dependency most Visdom users won't encounter.

        The function does not support any plot-specific `opts`. The following
        video `opts` are supported:

        - `opts.fps`: FPS for the video (`integer` > 0; default = 25)
        - `opts.autoplay`: whether to autoplay the video when ready (`boolean`; default = `false`)
        - `opts.loop`: whether to loop the video (`boolean`; default = `false`)
        - `opts.caption`: caption to display below the player (`string`; optional)
        """
        opts = {} if opts is None else opts
        opts["fps"] = opts.get("fps", 25)
        opts["loop"] = opts.get("loop", False)
        opts["autoplay"] = opts.get("autoplay", False)
        _title2str(opts)
        _assert_opts(opts)
        assert (
            tensor is not None or videofile is not None
        ), "should specify video tensor or file"

        if tensor is None:
            videofile = os.fsdecode(videofile)
            extension = videofile.split(".")[-1].lower()
            mimetypes = {"mp4": "mp4", "ogv": "ogg", "avi": "avi", "webm": "webm"}
            mimetype = mimetypes.get(extension)
            assert mimetype is not None, "unknown video type: %s" % extension
            bytestr = loadfile(videofile)
        else:
            assert tensor.ndim == 4, "video should be in 4D tensor"
            assert (
                dim == "LxHxWxC" or dim == "LxCxHxW"
            ), "dimension argument should be LxHxWxC or LxCxHxW"
            if dim == "LxCxHxW":
                tensor = tensor.transpose([0, 2, 3, 1])
            if tensor.shape[-1] not in (1, 3):
                raise ValueError(
                    "video tensor's channel dim should be 1 (grayscale) or 3 (bgr)"
                )
            assert tensor.size > 0, "video tensor must not be empty"
            bytestr, mimetype = self._encode(tensor, opts["fps"])

        flags = " ".join([k for k in ("autoplay", "loop") if opts[k]])

        videodata = """
            <video controls %s>
                <source type="video/%s" src="data:video/%s;base64,%s">
                Your browser does not support the video tag.
            </video>
        """ % (
            flags,
            mimetype,
            mimetype,
            base64.b64encode(bytestr).decode("utf-8"),
        )
        if opts.get("caption"):
            videodata += "<p>%s</p>" % html.escape(str(opts["caption"]))
        return self.text(text=videodata, win=win, env=env, opts=opts)

    @pytorch_wrap
    def gif(
        self,
        tensor=None,
        dim="LxHxWxC",
        giffile=None,
        win=None,
        env=None,
        opts=None,
    ):
        """
        This function displays an animated GIF. It takes as input the filename
        or `pathlib.Path` (`os.PathLike` supported) of an existing GIF via
        `giffile`, or a 4D `LxHxWxC` or `LxCxHxW` `tensor` containing the frames
        in RGB/RGBA/grayscale order, as specified by `dim`.

        The following `opts` are supported:

        - `opts.fps`: frames per second when encoding a tensor (`number` > 0; default = `10`)
        - `opts.duration`: per-frame duration in milliseconds, overriding `fps` when encoding a tensor (`integer` > 0)
        - `opts.loop`: number of loops when encoding a tensor (`integer` >= 0, `0` loops forever; `boolean` also accepted; default = `0`)
        - `opts.normalize`: min-max scale float tensor to [0, 255] (`boolean`; default = `False`)
        - `opts.caption`: caption below the GIF (`string`; optional)
        - `opts.store_history`: append to image history pane (`boolean`)
        """
        opts = {} if opts is None else dict(opts)
        _title2str(opts)
        _assert_opts(opts)
        assert (
            tensor is not None or giffile is not None
        ), "should specify gif tensor or file"

        if tensor is None:
            giffile = os.fsdecode(giffile)
            bytestr = loadfile(giffile)
            with Image.open(BytesIO(bytestr)) as im:
                if im.format != "GIF":
                    raise ValueError(
                        f"Expected a GIF file, got {im.format or 'unknown format'}"
                    )
                opts["width"] = opts.get("width", im.size[0])
                opts["height"] = opts.get("height", im.size[1])
        else:
            assert tensor.ndim == 4, "gif should be in 4D tensor"
            assert tensor.shape[0] > 0, "gif tensor must contain at least one frame"
            assert (
                dim == "LxHxWxC" or dim == "LxCxHxW"
            ), "dimension argument should be LxHxWxC or LxCxHxW"
            if dim == "LxCxHxW":
                tensor = tensor.transpose([0, 2, 3, 1])

            nchannels = tensor.shape[-1]
            if nchannels not in (1, 3, 4):
                raise ValueError(
                    f"Unsupported number of image channels: {nchannels}. "
                    "Only 1 (grayscale), 3 (RGB), or 4 (RGBA) channels are supported."
                )

            if np.issubdtype(tensor.dtype, np.floating):
                tensor = _float_image_to_uint8(tensor, opts.get("normalize", False))
            if tensor.dtype == np.bool_:
                tensor = tensor.astype(np.uint8) * 255
            elif np.issubdtype(tensor.dtype, np.integer) and tensor.dtype != np.uint8:
                tensor = np.uint8(np.clip(tensor, 0, 255))
            elif tensor.dtype != np.uint8:
                raise TypeError(
                    f"Unsupported tensor dtype for gif: {tensor.dtype}. "
                    "Expected uint8, integer, bool, or float."
                )
            opts["width"] = opts.get("width", tensor.shape[2])
            opts["height"] = opts.get("height", tensor.shape[1])

            mode = {1: "L", 3: "RGB", 4: "RGBA"}[nchannels]
            frames = [
                Image.fromarray(
                    tensor[i, :, :, 0] if nchannels == 1 else tensor[i],
                    mode=mode,
                )
                for i in range(tensor.shape[0])
            ]

            if "duration" in opts and opts["duration"] is not None:
                duration_ms = float(opts["duration"])
                assert duration_ms > 0, "duration should be positive"
            else:
                fps = opts.get("fps", 10)
                assert fps > 0, "fps should be positive"
                duration_ms = 1000.0 / fps
            duration = max(20, int(round(duration_ms / 10.0)) * 10)

            loop_opt = opts.get("loop", 0)
            if isinstance(loop_opt, bool):
                loop = 0 if loop_opt else None
            else:
                loop = operator.index(loop_opt)
                assert loop >= 0, "loop count should be >= 0"

            save_kwargs = {
                "format": "GIF",
                "save_all": True,
                "append_images": frames[1:],
                "duration": duration,
            }
            if mode == "RGBA":
                save_kwargs["disposal"] = 2
            if loop is not None:
                save_kwargs["loop"] = loop

            buf = BytesIO()
            frames[0].save(buf, **save_kwargs)
            bytestr = buf.getvalue()

        b64encoded = b64.b64encode(bytestr).decode("utf-8")
        return self._send_image_payload(b64encoded, "gif", win, env, opts)

    def update_window_opts(self, win, opts, env=None):
        """
        This function allows pushing new options to an existing plot window
        without updating the content. Options not supplied or set to None
        are preserved. An empty dict in layoutopts["plotly"] explicitly resets
        that layout object. Upgrade the Python client and server together to obtain
        this behavior; older peers may retain the previous layout resets.
        """
        opts = {key: value for key, value in opts.items() if value is not None}
        layout = _opts2layout(opts, partial=True)
        # The window may be 3D, where the axes live under ``scene``. Only the
        # axes the opts name are sent; the server merges them into a 3D
        # window's scene and ignores them on a 2D one.
        # ``layoutopts`` can take the scene out with a ``None``.
        scene = _opts2layout(opts, is3d=True, partial=True).get("scene")
        if scene:
            layout["scene"] = scene
        data_to_send = {
            "win": win,
            "eid": env,
            "layout": layout,
            "opts": opts,
        }
        return self._send(data_to_send, endpoint="update")

    @pytorch_wrap
    def learning_curve(
        self,
        metrics,
        step=None,
        win=None,
        env=None,
        opts=None,
        update=None,
    ):
        """
        This function draws machine-learning learning curves using named metrics.
        It is a convenience wrapper around `line`, accepting a mapping from metric
        names to scalar values or equal-length 1D series.

        `metrics` should be a non-empty mapping, for example:

            {"train_loss": [1.0, 0.8], "val_loss": [1.1, 0.9]}

        `step` can be a scalar or a 1D series matching the metric length. When
        `update='append'`, `step` must be specified to avoid repeatedly appending
        points at the same x-coordinate.

        `opts.legend` can map metric names to display labels. Reuse this mapping
        on updates to keep labels attached to their metrics when the order changes
        or only a subset is updated. Missing keys use the metric name, which
        cannot match another metric's mapped label. List/tuple legends are
        positional at creation. Updates use metric names and warn if the supplied
        labels differ from the current metric names.

        `opts.linecolor` and `opts.dash` hold one row per metric, in the same order
        as `metrics`. When a subset is updated, pass only the rows of that subset.
        """
        _check_line_update(update)
        assert hasattr(metrics, "items"), "metrics should be a mapping"
        metric_items = list(metrics.items())
        assert len(metric_items) > 0, "must provide at least one metric"

        names = []
        series = []
        for metric_name, metric_values in metric_items:
            name = str(metric_name)
            values = _plain_array(_to_numpy(metric_values))
            values = np.squeeze(values)
            if values.ndim == 0:
                values = values.reshape(1)
            assert (
                values.ndim == 1
            ), "metric '{}' should be a scalar or one-dimensional".format(name)
            assert values.shape[0] > 0, "metric '{}' should not be empty".format(name)
            names.append(name)
            series.append(values)

        num_steps = series[0].shape[0]
        for name, values in zip(names, series):
            assert (
                values.shape[0] == num_steps
            ), "metric '{}' has length {}, expected {}".format(
                name, values.shape[0], num_steps
            )

        if step is None:
            assert update != "append", "must specify step when update='append'"
            X = np.arange(num_steps)
        else:
            X = _plain_array(_to_numpy(step))
            X = np.squeeze(X)
            if X.ndim == 0:
                X = X.reshape(1)
            assert X.ndim == 1, "step should be a scalar or one-dimensional"
            assert X.shape[0] == num_steps, "step has length {}, expected {}".format(
                X.shape[0], num_steps
            )

        opts = {} if opts is None else dict(opts)
        defaults = {"title": "Learning Curve", "xlabel": "step", "ylabel": "metric"}
        create_defaults = {k: v for k, v in defaults.items() if k not in opts}
        if update is None:
            # Only a new window gets the defaults; an update would rename it.
            opts.update(create_defaults)
        if opts.get("legend") is None:
            legend = names
            opts["legend"] = legend
        elif isinstance(opts["legend"], Mapping):
            mapping = opts["legend"]
            labels = mapping.values()
            assert all(
                isinstance(label, str) for label in labels
            ), "legend mapping values should be strings"
            reserved_labels = set(labels)
            assert len(reserved_labels) == len(
                mapping
            ), "legend labels should be unique"
            assert all(
                name in mapping or name not in reserved_labels for name in names
            ), "legend labels should be unique"
            legend = [mapping.get(name, name) for name in names]
            assert len(set(legend)) == len(legend), "legend labels should be unique"
            opts["legend"] = legend
        else:
            legend = opts["legend"]
            assert isinstance(legend, (tuple, list)), "legend should be a list or tuple"
            if update is None:
                assert len(legend) >= len(
                    names
                ), "legend should have at least as many entries as metrics"
            else:
                if list(legend) != names:
                    warnings.warn(
                        "Positional legends do not select traces on learning_curve updates. "
                        "Use a metric-name mapping for custom labels.",
                        UserWarning,
                        stacklevel=3,
                    )
                legend = names

        if update is not None:
            result = None
            # Validate the whole palette before sending the first update.
            # A single style still applies to every metric.
            styles = {}
            if update != "remove":
                for key, check in (
                    ("linecolor", _lineColorCheck),
                    ("dash", _dashCheck),
                ):
                    style = opts.get(key)
                    if isndarray(style) and style.ndim and len(style) > 1:
                        check(style, len(series))
                        styles[key] = style

            # A keyed legend keeps custom trace names stable across updates.
            for i, (name, values) in enumerate(zip(legend, series)):
                metric_opts = None
                if update != "remove":
                    metric_opts = dict(opts)
                    metric_opts["legend"] = [name]
                    for key, style in styles.items():
                        metric_opts[key] = style[i : i + 1]
                    if update == "append":
                        # Used only if this append ends up creating the window.
                        metric_opts["_create_defaults"] = create_defaults
                result = self.line(
                    X=X,
                    Y=values,
                    win=win,
                    env=env,
                    opts=metric_opts,
                    update=update,
                    name=name,
                )
            return result

        masked = any(np.ma.isMaskedArray(values) for values in series)
        Y = np.ma.column_stack(series) if masked else np.column_stack(series)

        return self.line(
            X=X,
            Y=Y,
            win=win,
            env=env,
            opts=opts,
            update=update,
        )

    @pytorch_wrap
    def scatter(self, X, Y=None, win=None, env=None, opts=None, update=None, name=None):
        """
        This function draws a 2D or 3D scatter plot. It takes in an `Nx2` or
        `Nx3` tensor `X` that specifies the locations of the `N` points in the
        scatter plot. An optional `N` tensor `Y` containing discrete labels that
        range between `1` and `K` can be specified as well -- the labels will be
        reflected in the colors of the markers. Dates in `X` are drawn on a date
        axis, and times with a time zone are shown in UTC.

        `update` can be used to efficiently update the data of an existing plot.
        Use 'append' to append data, 'replace' to use new data, and 'remove' to
        delete the trace that is specified in `name`. If updating a single
        trace, use `name` to specify the name of the trace to be updated.
        Update data that is all NaN is ignored (can be used for masking update).
        Using `update='append'` will create a plot if it doesn't exist
        and append to the existing plot otherwise.
        'insert' and 'new' are older names kept for compatibility: they act
        like 'replace' on the trace in `name`, adding it if it is missing.
        Any other value raises ValueError.

        The following `opts` are supported:

        - `opts.markersymbol`     : marker symbol (`string`; default = `'dot'`)
        - `opts.markersize`       : marker size (`number` or `np.array`; default = `'10'`)
        - `opts.markercolor`      : marker color (`np.array`; default = `None`)
        - `opts.markerborderwidth`: marker border line width (`float`; default = 0.5)
        - `opts.dash`             : dash type (`np.array`; default = 'solid'`)
        - `opts.textlabels`       : text label for each point (`list` or `ndarray`: default = `None`)
        - `opts.archive_history`  : archive all points of one 2D trace on disk
                                    when using `opts.max_points`
        - `opts.legend`           : `list` or `tuple` containing legend names
        - `opts.aspectmode`       : 3D axis scaling: `'auto'`, `'cube'`, `'data'`
                                    or `'manual'` (`string`; default = `'auto'`)
        - `opts.aspectratio`      : `{'x', 'y', 'z'}` scale dict, applied when
                                    `aspectmode` is `'manual'`
        """
        _check_line_update(update)
        if opts and opts.get("archive_history"):
            if opts.get("store_history"):
                raise ValueError("archive_history and store_history cannot be combined")
            limit = opts.get("max_points")
            if update is None and (type(limit) is not int or limit < 1):
                raise ValueError("archive_history requires a positive max_points")
        if opts and opts.get("store_history") and update is not None:
            raise ValueError(
                "Cannot use store_history=True together with the update parameter"
            )

        send_layout_create = False
        # Set by learning_curve on an append: the defaults it would create
        # the window with, which it leaves out of opts so as not to rename it.
        create_defaults = None
        known_to_exist = False
        if opts and "_create_defaults" in opts:
            opts = dict(opts)
            create_defaults = opts.pop("_create_defaults")
        named_update = update is not None and name is not None

        if update == "remove":
            assert win is not None
            assert name is not None, "A trace must be specified for deletion"
            assert opts is None, "Opts cannot be updated on trace deletion"
            data_to_send = {
                "data": [],
                "name": name,
                "delete": True,
                "win": win,
                "eid": env,
            }

            return self._send(data_to_send, endpoint="update")

        elif update is not None:
            if win is None:
                raise ValueError("Must define a window to update")

            if update == "append":
                if not self.use_preflight_checks or self.offline:
                    send_layout_create = True
                else:
                    exists = self.win_exists(win, env)
                    if exists is False:
                        update = None
                        opts = dict(create_defaults or {}, **(opts or {}))
                    elif exists is None or create_defaults is not None:
                        # The probe failed, or the window may be closed before
                        # the append lands: say how to create it, just in case.
                        send_layout_create = True
                        known_to_exist = exists is True
            # case when X is 1 dimensional and corresponding values on y-axis
            # are passed in parameter Y
            if name:
                assert len(name) > 0, "name of trace should be non-empty string"
                assert X.ndim == 1 or X.ndim == 2, (
                    "updating by name should" "have 1-dim or 2-dim X."
                )
                if X.ndim == 1:
                    assert (
                        Y.ndim == 1
                    ), "update by name should have 1-dim Y when X is 1-dim"
                    assert X.shape[0] == Y.shape[0], "X and Y should have same shape"
                    X, Y = _stackable_dates(X, Y)
                    masked = np.ma.isMaskedArray(X) or np.ma.isMaskedArray(Y)
                    column_stack = np.ma.column_stack if masked else np.column_stack
                    X = column_stack((X, Y))
                    Y = None

        (X,) = _stackable_dates(X)
        assert X.ndim == 2, "X should have two dims"
        assert X.shape[1] == 2 or X.shape[1] == 3, "X should have 2 or 3 cols"
        assert X.shape[0] > 0, "X should have at least one point"

        if Y is not None:
            Y = np.ravel(Y)
            assert X.shape[0] == Y.shape[0], "sizes of X and Y should match"
            legend = opts.get("legend") if opts else None
            max_label = len(legend) if isinstance(legend, (list, tuple)) else None
            Y, label_values, K = _normalize_labels(Y, max_label=max_label)
            labels = np.unique(Y)
            assert (
                len(labels) == 1 or name is None
            ), "name should not be specified with multiple labels or lines"
        else:
            Y = np.ones(X.shape[0], dtype=int)
            labels = np.ones(1, dtype=int)
            K = 1  # largest label
            label_values = None  # single unlabelled trace

        is3d = X.shape[1] == 3

        opts = {} if opts is None else dict(opts)
        explicit_opts = [
            opt
            for opt in ("mode", "markersize")
            if opts.get(opt) is not None
            # ``line`` always fills in a mode, which the caller did not choose.
            and not isinstance(opts[opt], _LineMode)
        ]
        if opts.get("textlabels") is None:
            opts["mode"] = opts.get("mode", "markers")
        else:
            opts["mode"] = opts.get("mode", "markers+text")
        opts["markersymbol"] = opts.get("markersymbol", "dot")
        opts["markersize"] = opts.get("markersize", 10)
        opts["markerborderwidth"] = opts.get("markerborderwidth", 0.5)

        if opts.get("markercolor") is not None:
            opts["markercolor"] = _markerColorCheck(opts["markercolor"], X, Y, K)

        if opts.get("markersize") is not None and isinstance(
            opts["markersize"], (list, tuple, np.ndarray)
        ):
            opts["markersize"] = _markerSizeCheck(opts["markersize"], X, Y)

        if opts.get("linecolor") is not None:
            opts["linecolor"] = _lineColorCheck(opts["linecolor"], K)

        if opts.get("dash") is not None:
            opts["dash"] = _dashCheck(opts["dash"], K)

        L = opts.get("textlabels")
        if L is not None:
            if isndarray(L):
                # ``opts`` is sent along with the traces, so it needs a list too.
                opts["textlabels"] = _label_list(L)
                # An object array keeps each label as it is. ``np.ravel`` would
                # settle on one dtype, making text of the 1 in ``[1, "a"]`` and
                # rounding large ``uint64`` values.
                L = np.empty(len(opts["textlabels"]), dtype=object)
                L[:] = opts["textlabels"]
            else:
                L = np.ravel(L)
            assert len(L) == X.shape[0], "textlabels and X should have same shape"

        _title2str(opts)
        _assert_opts(opts)

        if opts.get("legend") is not None:
            assert isinstance(
                opts["legend"], (tuple, list)
            ), "opts.legend must be a list or tuple"
            assert K <= len(
                opts["legend"]
            ), "largest label should not be greater than size of the legends table"
        else:
            opts.pop("legend", None)

        data = []
        trace_opts = opts.get("traceopts", {"plotly": {}})["plotly"]
        dash = opts.get("dash")
        mc = opts.get("markercolor")
        ms = (
            opts.get("markersize")
            if isinstance(opts.get("markersize"), np.ndarray)
            else None
        )
        lc = opts.get("linecolor")

        # Each coordinate column is extracted once here rather than once per
        # trace, and the points are grouped by label in a single pass: both
        # used to be redone for every label, so an M-trace plot walked all N
        # points M times.
        columns = [X.take(axis, 1) for axis in range(X.shape[1])]
        if len(labels) == 1:
            # One trace holding every point, which is what every unlabelled
            # plot (``line`` included) reduces to. No grouping work at all.
            runs = [slice(None)]
            run_lengths = [X.shape[0]]
        else:
            # ``labels`` is ``np.unique(Y)``, so it is sorted and covers every
            # value in ``Y``: one stable argsort lays the points out in
            # contiguous per-label runs, in their original order, and the left
            # boundaries alone partition it.
            grouped = np.argsort(Y, kind="stable")
            bounds = np.searchsorted(Y[grouped], labels, side="left").tolist()
            bounds.append(X.shape[0])
            runs = [grouped[bounds[i] : bounds[i + 1]] for i in range(len(labels))]
            run_lengths = [len(run) for run in runs]

        for position, k in enumerate(labels):
            ind = runs[position]
            if run_lengths[position]:
                if named_update:
                    trace_name = name
                elif opts.get("legend") is not None:
                    trace_name = opts["legend"][k - 1]
                elif len(labels) == 1 and name is not None:
                    trace_name = name
                else:
                    # For float-remapped labels show the original value;
                    # for integer labels keep existing str(k) behaviour.
                    if label_values is not None:
                        trace_name = str(label_values[k - 1])
                    else:
                        trace_name = str(k)
                use_gl = opts.get("webgl", False)
                _data = {
                    "x": columns[0][ind].tolist(),
                    "y": columns[1][ind].tolist(),
                    "name": trace_name,
                    "type": (
                        "scatter3d" if is3d else ("scattergl" if use_gl else "scatter")
                    ),
                    "mode": opts.get("mode"),
                    "text": L[ind].tolist() if L is not None else None,
                    "textposition": "right",
                    "line": {
                        "dash": dash[k - 1] if dash is not None else None,
                        "color": lc[k - 1] if lc is not None else None,
                    },
                    "marker": {
                        "size": (
                            ms[ind].tolist()
                            if ms is not None
                            else opts.get("markersize")
                        ),
                        "symbol": opts.get("markersymbol"),
                        "color": mc[k] if mc is not None else None,
                        "line": {
                            "color": "#000000",
                            "width": opts.get("markerborderwidth"),
                        },
                    },
                }
                if opts.get("fillarea"):
                    _data["fill"] = "tonexty"

                if is3d:
                    _data["z"] = columns[2][ind].tolist()

                if trace_name in trace_opts:
                    # Normalized here rather than over the finished trace below:
                    # these options are the only part of ``_data`` that can carry
                    # a title, and the helper walks into lists, so pointing it at
                    # the trace cost one call per plotted point to rewrite
                    # nothing.
                    _data.update(_normalize_title_strings(trace_opts[trace_name]))

                data.append(_scrub_dict(_data))

        if opts:
            for marker_prop in ["markercolor"]:
                if marker_prop in opts:
                    del opts[marker_prop]
            if ms is not None and "markersize" in opts:
                del opts["markersize"]
            for line_prop in ["linecolor"]:
                if line_prop in opts:
                    del opts[line_prop]
            for dash in ["dash"]:
                if dash in opts:
                    del opts[dash]

        if opts.get("store_history"):
            layout = _opts2layout(opts, is3d)
            data_to_send = {
                "data": [
                    {
                        "type": "plot_history",
                        "content": {
                            "data": data,
                            "layout": layout,
                            "caption": opts.get("caption"),
                        },
                    }
                ],
                "win": win,
                "eid": env,
                "opts": opts,
            }
            endpoint = "events"
            if win is not None:
                if self.use_preflight_checks:
                    if self.win_exists(win, env):
                        endpoint = "update"
                else:
                    data_to_send["append"] = True
                    endpoint = "update"
            return self._send(data_to_send, endpoint=endpoint)

        sent_opts = opts
        if update and name is not None:
            sent_opts = {key: val for key, val in opts.items() if key != "legend"}

        # Only send updates to the layout on the first plot, future updates
        # need to use `update_window_opts`
        data_to_send = {
            "data": data,
            "win": win,
            "eid": env,
            "layout": _opts2layout(opts, is3d) if update is None else {},
            "opts": sent_opts,
        }
        endpoint = "events"
        if update:
            data_to_send["name"] = name
            data_to_send["append"] = update == "append"
            if explicit_opts:
                # The trace also carries defaults, which must not restyle a plot.
                data_to_send["explicit_opts"] = explicit_opts
            if send_layout_create:
                create_opts = dict(create_defaults or {}, **opts)
                data_to_send["layout_create"] = _opts2layout(create_opts, is3d)
                if create_defaults:
                    # The pane title too, as if the window were created first.
                    data_to_send["opts_create"] = create_defaults
                    if not known_to_exist:
                        # For a server that ignores opts_create. One that reads
                        # it drops these keys if the window is already there.
                        data_to_send["opts"] = dict(create_defaults, **sent_opts)
            endpoint = "update"

        return self._send(data_to_send, endpoint=endpoint)

    @pytorch_wrap
    def line(
        self,
        Y,
        X=None,
        win=None,
        env=None,
        opts=None,
        update=None,
        name=None,
        Z=None,
        is3d=False,
    ):
        """
        This function draws a line plot. It takes in an `N` or `NxM` tensor
        `Y` that specifies the values of the `M` lines (that connect `N` points)
        to plot. It also takes an optional `X` tensor that specifies the
        corresponding x-axis values; `X` can be an `N` tensor (in which case all
        lines will share the same x-axis values) or have the same size as `Y`.
        An `N x 1` column vector is accepted wherever an `N` tensor is, for
        `X`, `Y` and `Z`. Dates (`datetime64`, `datetime` or `date` values) are
        drawn on a date axis, and times with a time zone are shown in UTC.

        For 3D line plots, an optional `Z` tensor can be provided with the same
        size as `Y` (or as an `N` tensor shared across lines). When `Z` is
        provided, the plot is rendered as a 3D line plot.

        `update` can be used to efficiently update the data of an existing line.
        Use 'append' to append data, 'replace' to use new data, and 'remove' to
        delete the trace that is specified in `name`. If updating a
        single trace, use `name` to specify the name of the trace to be updated.
        Update data that is all NaN is ignored (can be used for masking update).
        Using `update='append'` will create a plot if it doesn't exist
        and append to the existing plot otherwise.
        'insert' and 'new' are older names kept for compatibility: they act
        like 'replace' on the trace in `name`, adding it if it is missing.
        Any other value raises ValueError.

        The following `opts` are supported:

        - `opts.fillarea`    : fill area below line (`boolean`; not supported for 3D)
        - `opts.archive_history`: archive all points of a single 2D line on
                                  disk when using `opts.max_points`
        - `opts.markers`     : show markers (`boolean`; default = `false`)
        - `opts.markersymbol`: marker symbol (`string`; default = `'dot'`)
        - `opts.markersize`  : marker size (`number` or `np.array`; default = `'10'`)
        - `opts.linecolor`   : line colors (`np.array`; default = None)
        - `opts.dash`        : line dash type (`np.array`; default = None)
        - `opts.legend`      : `list` or `tuple` containing legend names
        - `opts.aspectmode`  : 3D axis scaling: `'auto'`, `'cube'`, `'data'` or
                               `'manual'` (`string`; default = `'auto'`)
        - `opts.aspectratio` : `{'x', 'y', 'z'}` scale dict for `'manual'` mode

        If `update` is specified, the figure will be updated without
        creating a new plot -- this can be used for efficient updating.
        """
        _check_line_update(update)
        if update is not None:
            if update == "remove":
                return self.scatter(
                    X=None,
                    Y=None,
                    opts=opts,
                    win=win,
                    env=env,
                    update=update,
                    name=name,
                )
            else:
                assert X is not None, "must specify x-values for line update"
        if is3d:
            assert Z is not None, (
                "Z values are required for 3D line plots. "
                "Pass Z when creating or updating a 3D line plot."
            )
        assert Y.ndim == 1 or Y.ndim == 2, "Y should have 1 or 2 dim"
        assert Y.shape[-1] > 0, "must plot one line at least"

        if Z is not None:
            assert Z.ndim == 1 or Z.ndim == 2, "Z should have 1 or 2 dim"

        # An ``np.matrix`` is always 2D, and ``ravel`` on one keeps it 2D, so
        # convert to plain arrays before anything below flattens or stacks.
        Y = _plain_array(Y)
        if X is not None:
            X = _plain_array(X)
        if Z is not None:
            Z = _plain_array(Z)

        X, Y, Z = _stackable_dates(X, Y, Z)

        if Y.ndim == 2 and Y.shape[1] == 1:
            Y = Y.ravel()
        if X is not None and X.ndim == 2 and X.shape[1] == 1:
            X = X.ravel()
        if Z is not None and Z.ndim == 2 and Z.shape[1] == 1:
            Z = Z.ravel()

        if X is not None:
            assert X.ndim == 1 or X.ndim == 2, "X should have 1 or 2 dim"
        else:
            X = np.linspace(0, 1, Y.shape[0])

        if Y.ndim == 2 and X.ndim == 1:
            X = np.tile(X, (Y.shape[1], 1)).transpose()

        if Z is not None and Y.ndim == 2 and Z.ndim == 1:
            Z = np.tile(Z, (Y.shape[1], 1)).transpose()

        assert X.shape == Y.shape, "X and Y should be the same shape"
        if Z is not None:
            assert Z.shape == Y.shape, "Z and Y should be the same shape"

        opts = {} if opts is None else dict(opts)
        opts["markers"] = opts.get("markers", False)
        opts["fillarea"] = opts.get("fillarea", False)
        if Z is not None and opts["fillarea"]:
            warnings.warn(
                "fillarea is not supported for 3D line plots",
                UserWarning,
                stacklevel=2,
            )
            opts["fillarea"] = False
        opts["mode"] = _LineMode("lines+markers" if opts.get("markers") else "lines")

        _title2str(opts)
        _assert_opts(opts)

        # np.column_stack drops masks, so masked input needs the np.ma version.
        masked = any(np.ma.isMaskedArray(a) for a in (X, Y, Z))
        column_stack = np.ma.column_stack if masked else np.column_stack

        if Y.ndim == 1:
            if Z is not None:
                linedata = column_stack((X, Y, Z))
            else:
                linedata = column_stack((X, Y))
        else:
            cols = [X.ravel(order="F"), Y.ravel(order="F")]
            if Z is not None:
                cols.append(Z.ravel(order="F"))
            linedata = column_stack(cols)

        labels = None
        if Y.ndim == 2:
            labels = np.arange(1, Y.shape[1] + 1)
            labels = np.tile(labels, (Y.shape[0], 1)).ravel(order="F")

        return self.scatter(
            X=linedata, Y=labels, opts=opts, win=win, env=env, update=update, name=name
        )

    def roc_curve(
        self,
        y_true=None,
        y_score=None,
        fpr=None,
        tpr=None,
        pos_label=1,
        win=None,
        env=None,
        opts=None,
    ):
        """
        Draw a ROC curve for binary classification.

        You can either provide raw labels/scores (`y_true`, `y_score`) or
        precomputed points (`fpr`, `tpr`).

        The following `opts` are supported:

        - `opts.title`      : plot title (`string`; default includes ROC-AUC)
        - `opts.legend`     : two legend labels for curve and baseline (`list`)
        - `opts.xlabel`     : x-axis label (`string`; default = `False Positive Rate`)
        - `opts.ylabel`     : y-axis label (`string`; default = `True Positive Rate`)
        - `opts.layoutopts` : additional backend layout options (`dict`)
        """
        opts = {} if opts is None else opts
        _title2str(opts)
        _assert_opts(opts)

        has_raw = y_true is not None or y_score is not None
        has_points = fpr is not None or tpr is not None
        if has_raw == has_points:
            raise ValueError(
                "provide exactly one input mode: (y_true, y_score) or (fpr, tpr)"
            )

        if has_raw:
            if y_true is None or y_score is None:
                raise ValueError("both y_true and y_score are required")
            if not isinstance(y_true, (list, tuple)):
                y_true = _to_numpy(y_true)
            y_score = _to_numpy(y_score)
            pos_label = _to_numpy(pos_label)
            fpr, tpr = _compute_roc_curve(
                y_true=_ravel_preserving_mask(y_true),
                y_score=_ravel_preserving_mask(y_score),
                pos_label=pos_label,
            )
        else:
            if fpr is None or tpr is None:
                raise ValueError("both fpr and tpr are required")
            fpr, tpr = _coerce_curve_xy(_to_numpy(fpr), _to_numpy(tpr), "fpr", "tpr")

        _validate_curve_range(fpr, "fpr")
        _validate_curve_range(tpr, "tpr")

        auc = _trapz_area(tpr, fpr)

        opts = dict(opts)
        opts["xlabel"] = opts.get("xlabel", "False Positive Rate")
        opts["ylabel"] = opts.get("ylabel", "True Positive Rate")
        opts["legend"] = _curve_legend(opts.get("legend"), ["ROC", "Chance"])
        opts["title"] = opts.get("title", "ROC Curve (AUC={:.4f})".format(auc))

        data = [
            {
                "x": fpr.tolist(),
                "y": tpr.tolist(),
                "name": opts["legend"][0],
                "type": "scatter",
                "mode": "lines",
            },
            {
                "x": [0.0, 1.0],
                "y": [0.0, 1.0],
                "name": opts["legend"][1],
                "type": "scatter",
                "mode": "lines",
                "line": {"dash": "dash"},
            },
        ]

        return self._send(
            {
                "data": data,
                "win": win,
                "eid": env,
                "layout": _opts2layout(opts),
                "opts": opts,
            }
        )

    def pr_curve(
        self,
        y_true=None,
        y_score=None,
        precision=None,
        recall=None,
        pos_label=1,
        win=None,
        env=None,
        opts=None,
    ):
        """
        Draw a precision-recall curve for binary classification.

        You can either provide raw labels/scores (`y_true`, `y_score`) or
        precomputed points (`precision`, `recall`). A baseline showing the
        true class prevalence is only drawn for the `y_true`/`y_score`
        path, since prevalence cannot be recovered from `precision`/
        `recall` points alone.

        The following `opts` are supported:

        - `opts.title`      : plot title (`string`; default includes PR-AUC)
        - `opts.legend`     : two legend labels for curve and baseline
          (`list`); only one label is needed when no baseline is drawn
        - `opts.xlabel`     : x-axis label (`string`; default = `Recall`)
        - `opts.ylabel`     : y-axis label (`string`; default = `Precision`)
        - `opts.layoutopts` : additional backend layout options (`dict`)
        """
        opts = {} if opts is None else opts
        _title2str(opts)
        _assert_opts(opts)

        has_raw = y_true is not None or y_score is not None
        has_points = precision is not None or recall is not None
        if has_raw == has_points:
            raise ValueError(
                "provide exactly one input mode:"
                " (y_true, y_score) or (precision, recall)"
            )

        if has_raw:
            if y_true is None or y_score is None:
                raise ValueError("both y_true and y_score are required")
            if not isinstance(y_true, (list, tuple)):
                y_true = _to_numpy(y_true)
            y_score = _to_numpy(y_score)
            pos_label = _to_numpy(pos_label)
            y_true_1d = _ravel_preserving_mask(y_true)
            y_score_1d = _ravel_preserving_mask(y_score)
            precision, recall = _compute_pr_curve(
                y_true=y_true_1d,
                y_score=y_score_1d,
                pos_label=pos_label,
            )
        else:
            if precision is None or recall is None:
                raise ValueError("both precision and recall are required")
            recall, precision = _coerce_curve_xy(
                _to_numpy(recall),
                _to_numpy(precision),
                "recall",
                "precision",
                y_tiebreak_descending=True,
            )

        _validate_curve_range(recall, "recall")
        _validate_curve_range(precision, "precision")

        auc = _average_precision(precision, recall)

        if has_raw:
            y_true_filtered, _ = _filter_binary_clf_inputs(y_true_1d, y_score_1d)
            positive_rate = float(np.mean(y_true_filtered == pos_label))
        else:
            # Precision/recall alone don't preserve class counts, so
            # prevalence can't be recovered from them.
            positive_rate = None

        baseline = [positive_rate, positive_rate] if positive_rate is not None else None

        opts = dict(opts)
        opts["xlabel"] = opts.get("xlabel", "Recall")
        opts["ylabel"] = opts.get("ylabel", "Precision")
        opts["legend"] = _curve_legend(
            opts.get("legend"),
            ["PR", "Baseline"],
            required=2 if baseline is not None else 1,
        )
        opts["title"] = opts.get("title", "PR Curve (AUC={:.4f})".format(auc))

        data = [
            {
                "x": recall.tolist(),
                "y": precision.tolist(),
                "name": opts["legend"][0],
                "type": "scatter",
                "mode": "lines",
            },
        ]
        if baseline is not None:
            data.append(
                {
                    "x": [0.0, 1.0],
                    "y": baseline,
                    "name": opts["legend"][1],
                    "type": "scatter",
                    "mode": "lines",
                    "line": {"dash": "dash"},
                }
            )

        return self._send(
            {
                "data": data,
                "win": win,
                "eid": env,
                "layout": _opts2layout(opts),
                "opts": opts,
            }
        )

    def calibration_curve(
        self,
        y_true,
        y_prob,
        n_bins=10,
        strategy="uniform",
        pos_label=1,
        win=None,
        env=None,
        opts=None,
    ):
        """
        Draw a calibration curve (reliability diagram) for binary
        classification.

        Predicted probabilities `y_prob` are grouped into `n_bins` bins, and
        each bin's mean predicted probability is plotted against the fraction
        of positives in it. `strategy` is `uniform` (equal-width bins) or
        `quantile` (bins with about the same number of samples). Empty bins
        are skipped, and `n_bins` can be up to 1,000,000. The title shows the
        expected calibration error (ECE).

        Masked entries in either NumPy input raise `ValueError`.
        `y_true` and `y_prob` are 1-D, or `(n, 1)` columns. Labels are numbers
        or strings. `pos_label` is the positive class (default 1, as in
        `roc_curve`). `None` infers it as sklearn does, for {0, 1} or {-1, 1}
        labels. It must be a value of the same kind as the labels, and one of
        them when both classes are present. If no sample is positive, a
        warning says so.

        The following `opts` are supported:

        - `opts.title`      : plot title (`string`; default includes ECE)
        - `opts.legend`     : two legend labels for curve and diagonal (`list`)
        - `opts.xlabel`     : x-axis label (`string`; default = `Mean predicted probability`)
        - `opts.ylabel`     : y-axis label (`string`; default = `Fraction of positives`)
        - `opts.layoutopts` : additional backend layout options (`dict`)
        """
        # Lists are not converted up front, so missing labels can be seen.
        if not isinstance(y_true, (list, tuple)):
            y_true = _to_numpy(y_true)
        y_prob = _to_numpy(y_prob)
        opts = {} if opts is None else dict(opts)
        _title2str(opts)
        _assert_opts(opts)

        prob_true, prob_pred, counts, ece = _compute_calibration_curve(
            y_true=y_true,
            y_prob=y_prob,
            n_bins=n_bins,
            strategy=strategy,
            pos_label=pos_label,
        )

        opts = dict(opts)
        opts["xlabel"] = opts.get("xlabel", "Mean predicted probability")
        opts["ylabel"] = opts.get("ylabel", "Fraction of positives")
        opts["legend"] = _curve_legend(
            opts.get("legend"), ["Model", "Perfectly calibrated"]
        )
        opts["title"] = opts.get("title", "Calibration Curve (ECE={:.4f})".format(ece))

        data = [
            {
                "x": prob_pred.tolist(),
                "y": prob_true.tolist(),
                "text": ["n={}".format(int(c)) for c in counts],
                "name": opts["legend"][0],
                "type": "scatter",
                "mode": "lines+markers",
            },
            {
                "x": [0.0, 1.0],
                "y": [0.0, 1.0],
                "name": opts["legend"][1],
                "type": "scatter",
                "mode": "lines",
                "line": {"dash": "dash"},
            },
        ]

        return self._send(
            {
                "data": data,
                "win": win,
                "eid": env,
                "layout": _opts2layout(opts),
                "opts": opts,
            }
        )

    @pytorch_wrap
    def heatmap(self, X, win=None, env=None, update=None, opts=None):
        """
        This function draws a heatmap. It takes as input an `NxM` tensor `X`
        that specifies the value at each location in the heatmap.

        `update` can be used to efficiently update the data of an existing plot
        saved to a window given by `win`. Use the value 'appendRow' to append
        data row-wise, 'appendColumn' to append data column-wise,
        'prependRow' to prepend data row-wise,
        'prependColumn' to prepend data column-wise, 'replace' to use new data,
        and 'remove' to delete the plot. Using `update=appendRow` or
        `update='appendColumn'` will create a plot if it doesn't exist and
        append to the existing plot otherwise.

        The following `opts` are supported:

        - `opts.colormap`: colormap (`string`; default = `'Viridis'`, or the
                           existing colormap when appending or prepending)
        - `opts.xmin`    : clip minimum value (`number`; default = `X:min()`)
        - `opts.xmax`    : clip maximum value (`number`; default = `X:max()`)
        - `opts.columnnames`: `list` or `ndarray` containing x-axis labels
        - `opts.rownames`: `list` or `ndarray` containing y-axis labels
        - `opts.nancolor`: if not None, color for plotting nan
                           (`string`; default = `None`)
        """
        validUpdateValues = [
            None,
            "replace",
            "remove",
            "appendRow",
            "appendColumn",
            "prependRow",
            "prependColumn",
        ]
        assert (
            update in validUpdateValues
        ), "update needs to take one of the following values: %s" % ", ".join(
            "'%s'" % str(s) if s is not None else "None" for s in validUpdateValues
        )
        is_appending = update in validUpdateValues[3:]

        if update == "remove":
            assert win is not None
            data_to_send = {
                "data": [],
                "delete": True,
                "win": win,
                "eid": env,
            }
            return self._send(data_to_send, endpoint="update")

        assert X.ndim == 2, "data should be two-dimensional"
        # Copied so a filled-in default cannot reach a later append that reuses
        # the caller's dict, where it would pass for a colormap they chose.
        opts = dict(_list_name_opts(opts))
        if not is_appending:
            # An append leaves the colormap out unless it was asked for: the
            # server ignores a missing one, so the plot keeps its own.
            opts["colormap"] = opts.get("colormap", DEFAULT_HEATMAP_COLORMAP)
        _title2str(opts)
        _assert_opts(opts)

        if opts.get("columnnames") is not None:
            assert (
                len(opts["columnnames"]) == X.shape[1]
            ), "number of column names should match number of columns in X"

        if opts.get("rownames") is not None:
            assert (
                len(opts["rownames"]) == X.shape[0]
            ), "number of row names should match number of rows in X"

        data = [
            {
                "z": X.tolist(),
                "x": opts.get("columnnames"),
                "y": opts.get("rownames"),
                "zmin": opts.get("xmin"),
                "zmax": opts.get("xmax"),
                "type": "heatmap",
                "colorscale": opts.get("colormap"),
            }
        ]

        nancolor = opts.get("nancolor")
        if nancolor is not None:
            # nan is plotted as transparent, so we just plot another trace as
            # background, before plotting real data.
            nantrace = {
                "z": np.zeros_like(X).tolist(),
                "x": data[0]["x"],
                "y": data[0]["y"],
                "type": "heatmap",
                "showscale": False,
                "colorscale": [[0, nancolor], [1, nancolor]],
            }
            data.insert(0, nantrace)

        # Only send updates to the layout on the first plot, future updates
        # need to use `update_window_opts`
        endpoint = "events"
        data_to_send = {
            "data": data,
            "win": win,
            "eid": env,
            "layout": _opts2layout(opts) if update is None else {},
            "opts": opts,
        }
        endpoint = "events"
        if update:
            data_to_send["append"] = is_appending
            data_to_send["updateDir"] = update
            if is_appending:
                # Used only when the append creates a missing window.
                data_to_send["layout_create"] = _opts2layout(opts)
            endpoint = "update"

        return self._send(data_to_send, endpoint=endpoint)

    @pytorch_wrap
    def confusion_matrix(
        self,
        y_true=None,
        y_pred=None,
        cm=None,
        labels=None,
        normalize=None,
        update=None,
        win=None,
        env=None,
        opts=None,
    ):
        """
        Draw a confusion matrix for classification evaluation.

        You can either provide raw label vectors (`y_true`, `y_pred`) or a
        precomputed confusion matrix (`cm`). If either label is masked in a
        NumPy array, the pair is omitted.

        The following `opts` are supported:

        - `opts.title`       : plot title (`string`; default = `Confusion Matrix`)
        - `opts.xlabel`      : x-axis label (`string`; default = `Predicted`)
        - `opts.ylabel`      : y-axis label (`string`; default = `Actual`)
        - `opts.colormap`    : Plotly colorscale (`string`; default = `Blues`)
        - `opts.showCounts`  : show raw counts in cells (`bool`; default = `True`)
        - `opts.showPercent` : show percentages in cells (`bool`; default = `True`
                               when normalized, `False` otherwise)
        - `opts.layoutopts`  : additional backend layout options (`dict`)

        `update` may be used to modify an existing confusion matrix window
        instead of creating a new one; it takes one of `None`, `'replace'`
        (redraw the whole matrix in `win`) or `'remove'` (delete `win`).
        """
        opts = {} if opts is None else dict(opts)
        _title2str(opts)
        _assert_opts(opts)

        valid_update = (None, "replace", "remove")
        assert update in valid_update, "update must be one of: {}".format(valid_update)

        if update == "remove":
            assert win is not None, "win must be provided to remove a window"
            return self._send(
                {"data": [], "delete": True, "win": win, "eid": env},
                endpoint="update",
            )

        has_raw = y_true is not None or y_pred is not None
        has_matrix = cm is not None
        if has_raw == has_matrix:
            raise ValueError("provide exactly one input mode: (y_true, y_pred) or (cm)")

        if has_raw:
            if y_true is None or y_pred is None:
                raise ValueError("both y_true and y_pred are required")
            y_true_raw = _plain_array(y_true).ravel()
            y_pred_raw = _plain_array(y_pred).ravel()
            if y_true_raw.shape[0] != y_pred_raw.shape[0]:
                raise ValueError("y_true and y_pred must have the same length")
            if np.ma.is_masked(y_true_raw) or np.ma.is_masked(y_pred_raw):
                valid = ~(
                    np.ma.getmaskarray(y_true_raw) | np.ma.getmaskarray(y_pred_raw)
                )
                y_true = np.asarray(y_true_raw)[valid]
                y_pred = np.asarray(y_pred_raw)[valid]
            else:
                y_true = np.asarray(y_true_raw)
                y_pred = np.asarray(y_pred_raw)
            if labels is None:
                if (
                    y_true.dtype.kind in "iu"
                    and y_pred.dtype.kind in "iu"
                    and np.result_type(y_true, y_pred).kind == "f"
                ):
                    # Mixed signed and unsigned integers can be promoted to
                    # float64, which cannot distinguish every 64-bit label.
                    labels = sorted(
                        set(np.unique(y_true).tolist())
                        | set(np.unique(y_pred).tolist())
                    )
                else:
                    labels = np.unique(np.concatenate([y_true, y_pred])).tolist()
        else:
            cm = np.asarray(cm)
            if cm.ndim != 2 or cm.shape[0] != cm.shape[1]:
                raise ValueError("cm must be a square 2D array")
            if labels is None:
                labels = list(range(cm.shape[0]))
            if len(labels) != cm.shape[0]:
                raise ValueError(
                    "number of labels must match confusion matrix dimensions"
                )

        if len(set(labels)) != len(labels):
            raise ValueError("labels must be unique")

        if has_raw:
            cm = _compute_confusion_matrix(y_true, y_pred, labels)

        valid_normalize = (None, "true", "pred", "all")
        if normalize not in valid_normalize:
            raise ValueError("normalize must be one of: {}".format(valid_normalize))

        raw_cm = cm.copy()
        if normalize == "true":
            row_sums = cm.sum(axis=1, keepdims=True, dtype=float)
            row_sums[row_sums == 0] = 1
            cm = cm.astype(float) / row_sums
        elif normalize == "pred":
            col_sums = cm.sum(axis=0, keepdims=True, dtype=float)
            col_sums[col_sums == 0] = 1
            cm = cm.astype(float) / col_sums
        elif normalize == "all":
            total = float(cm.sum(dtype=float))
            if total == 0:
                warnings.warn(
                    "confusion matrix sum is zero; normalized values will be zero",
                    UserWarning,
                )
                cm = cm.astype(float)
            else:
                cm = cm.astype(float) / total

        str_labels = [str(lbl) for lbl in labels]

        opts["xlabel"] = opts.get("xlabel", "Predicted")
        opts["ylabel"] = opts.get("ylabel", "Actual")
        opts["title"] = opts.get("title", "Confusion Matrix")
        colormap = opts.get("colormap", "Blues")

        show_counts = opts.get("showCounts", True)
        show_percent = opts.get("showPercent", normalize is not None)

        data = [
            {
                "z": cm.tolist(),
                "x": str_labels,
                "y": str_labels,
                "type": "heatmap",
                "colorscale": colormap,
                "showscale": True,
            }
        ]

        layout = _opts2layout(opts)
        layout["xaxis"] = layout.get("xaxis", {})
        layout["xaxis"]["title"] = {"text": opts["xlabel"]}
        layout["xaxis"]["side"] = "bottom"
        # Plotly reads numeric strings such as "3" as numbers, so class ids
        # would land on a linear axis with uneven cells. A range given for the
        # x axis is in label values, though, and a category axis would read it
        # as positions, so there the type is left to Plotly. The y axis needs
        # no such care: being reversed, it is always drawn in full.
        # ``layoutopts`` replaces a whole axis, so the type option is read again.
        if opts.get("xtype") is not None:
            layout["xaxis"].setdefault("type", opts["xtype"])
        elif layout["xaxis"].get("range") is None:
            layout["xaxis"].setdefault("type", "category")
        layout["yaxis"] = layout.get("yaxis", {})
        layout["yaxis"]["title"] = {"text": opts["ylabel"]}
        layout["yaxis"]["autorange"] = "reversed"
        layout["yaxis"].setdefault("type", opts.get("ytype") or "category")

        raw_total = float(raw_cm.sum(dtype=float))
        raw_is_integer = np.issubdtype(raw_cm.dtype, np.integer)

        cell_text = []
        for i in range(cm.shape[0]):
            row_text = []
            for j in range(cm.shape[1]):
                parts = []
                if show_counts:
                    raw_val = raw_cm[i, j]
                    if raw_is_integer:
                        parts.append(str(int(raw_val)))
                    else:
                        parts.append("{:.3g}".format(float(raw_val)))
                if show_percent:
                    if normalize is not None:
                        parts.append("{:.1%}".format(cm[i, j]))
                    else:
                        pct = float(raw_cm[i, j]) / raw_total if raw_total > 0 else 0
                        parts.append("{:.1%}".format(pct))
                row_text.append("<br>".join(parts))
            cell_text.append(row_text)
        # Drawn by the heatmap itself, so each label stays on its cell in any
        # category order, in a color that reads on it.
        data[0]["text"] = cell_text
        data[0]["texttemplate"] = "%{text}"
        data[0]["hoverinfo"] = "x+y+z"

        data_to_send = {
            "data": data,
            "win": win,
            "eid": env,
            "layout": layout,
            "opts": opts,
        }
        endpoint = "events"
        if update:
            data_to_send["updateDir"] = update
            endpoint = "update"
        return self._send(data_to_send, endpoint=endpoint)

    @pytorch_wrap
    def bar(self, X, Y=None, win=None, env=None, opts=None):
        """
        This function draws a regular, stacked, or grouped bar plot. It takes as
        input an `N` or `NxM` tensor `X` that specifies the height of each
        bar. If `X` contains `M` columns, the values corresponding to each row
        are either stacked or grouped (dependending on how `opts.stacked` is
        set). In addition to `X`, an (optional) `N` tensor `Y` can be specified
        that contains the corresponding x-axis values. When a NumPy masked
        array is passed directly as `X` or `Y`, masked entries are sent as JSON
        nulls, not as their hidden backing values. NumPy timedelta64 and Python
        timedelta positions use floating-point seconds (with normal float precision),
        including fractional and negative values. Temporal NaT values become nulls.
        Calendar-dependent month/year durations require explicit conversion to
        fixed-length units (or opts.rownames). Generic unitless NumPy durations
        retain native integer counts; no seconds unit is assumed.

        The following plot-specific `opts` are currently supported:

            - `opts.rownames`: `list` or `ndarray` containing x-axis labels
        - `opts.stacked` : stack multiple columns in `X`
            - `opts.legend`  : `list` containing legend labels
        """
        opts = _list_name_opts(_column_legend_opts(opts))
        legend = opts.get("legend")
        rownames = opts.get("rownames")
        if Y is not None:
            Y = np.atleast_1d(np.squeeze(_plain_array(Y)))
            assert Y.ndim == 1, "Y should be one-dimensional"

        X = _plain_array(X)
        # A single x-axis position or label identifies one group of bars.
        single_group = (
            X.ndim == 2
            and X.shape[0] == 1
            and (
                (Y is not None and len(Y) == 1)
                or (rownames is not None and len(rownames) == 1)
            )
        )
        if X.ndim != 2 or (legend is None and not single_group):
            X = np.atleast_1d(np.squeeze(X))
        elif (
            legend is not None
            and X.shape[1] == 1
            and X.shape[0] > 1
            and len(legend) == X.shape[0]
        ):
            # A label per row retains the legacy column-vector series layout.
            X = X[:, 0]

        assert X.ndim == 1 or X.ndim == 2, "X should be one or two-dimensional"
        if X.ndim == 1:
            if legend is not None:
                X = X[None, :]
                assert (
                    rownames is None
                ), "both rownames and legend cannot be specified \
                    for one-dimensional X values"
            else:
                X = X[:, None]
        if Y is not None:
            assert len(X) == len(Y), "sizes of X and Y should match"
        else:
            Y = np.arange(1, len(X) + 1)

        opts["stacked"] = opts.get("stacked", False)

        _title2str(opts)
        _assert_opts(opts)

        if opts.get("rownames") is not None:
            assert (
                len(opts["rownames"]) == X.shape[0]
            ), "number of row names should match number of rows in X"

        if opts.get("legend") is not None:
            assert (
                len(opts["legend"]) == X.shape[1]
            ), "number of legend labels must match number of columns in X"

        positions = rownames
        if rownames is None:
            positions = []
            seconds = {"W": 604800, "D": 86400, "h": 3600, "m": 60, "s": 1}
            powers = {"ms": 3, "us": 6, "ns": 9, "ps": 12, "fs": 15, "as": 18}
            for raw in Y.flat:
                if isinstance(raw, (np.datetime64, np.timedelta64)) and np.isnat(raw):
                    label = None
                elif isinstance(raw, np.timedelta64):
                    unit, multiplier = np.datetime_data(raw.dtype)
                    if unit in ("M", "Y"):
                        raise ValueError("bar Y: calendar-dependent durations")
                    # NumPy unit conversion can overflow int64; use native counts
                    # and Python integers, rounding only at the final float conversion.
                    count = int(raw.view("i8")) * multiplier
                    if unit == "generic":
                        label = int(raw.view("i8"))
                    elif unit in seconds:
                        label = float(count * seconds[unit])
                    else:
                        label = count / 10 ** powers[unit]
                elif isinstance(raw, datetime.timedelta):
                    label = raw.total_seconds()
                elif isinstance(raw, np.datetime64) and np.datetime_data(raw)[0] == "Y":
                    label = str(np.datetime64(raw, "D"))
                else:
                    label = _json_legend_label(raw)
                positions.append(label)
        data = []
        for k in range(X.shape[1]):
            _data = {
                "y": X.take(k, 1).tolist(),
                "x": positions,
                "type": "bar",
            }
            if opts.get("legend") is not None:
                _data["name"] = opts["legend"][k]
            data.append(_data)

        return self._send(
            {
                "data": data,
                "win": win,
                "eid": env,
                "layout": _opts2layout(opts),
                "opts": opts,
            }
        )

    @pytorch_wrap
    def histogram(self, X, win=None, env=None, opts=None):
        """
        This function draws a histogram of the specified data. It takes as input
        an `N` tensor `X` that specifies the data of which to construct the
        histogram. Masked entries in a NumPy masked array are not counted.

        The following plot-specific `opts` are currently supported:

        - `opts.numbins`: number of bins (`number`). By default, Visdom uses one bin per
          sample, up to 30 bins. Empty input defaults to one bin.
        """
        X = np.atleast_1d(np.squeeze(_plain_array(X)))
        assert X.ndim == 1, "X should be one-dimensional"
        if np.ma.isMaskedArray(X):
            X = X.compressed()

        opts = {} if opts is None else dict(opts)
        if opts.get("numbins") is None:
            opts["numbins"] = max(1, min(30, len(X)))
        _title2str(opts)
        _assert_opts(opts)

        finite_range = _finite_range(X)
        if finite_range is not None:
            minx, maxx = finite_range
        else:
            minx, maxx = 0.0, 1.0
        bins, edges = np.histogram(X, bins=opts["numbins"], range=(minx, maxx))
        edges = edges.astype(np.float64)
        centers = edges[:-1] + np.diff(edges) / 2

        return self.bar(X=bins, Y=centers, opts=opts, win=win, env=env)

    @pytorch_wrap
    def histogram2d(self, X, Y, win=None, env=None, opts=None):
        """
        This function draws a 2D histogram (density map) of paired data. It
        takes two `N` tensors `X` and `Y` of equal length that hold the
        coordinates of `N` points; the points are binned into a 2D grid and
        each cell is colored by the number of points that fall in it. If
        either coordinate is masked in a NumPy array, the pair is omitted.

        The following plot-specific `opts` are supported:

        - `opts.xnumbins`: number of bins along the x-axis
                           (`number`; default lets Plotly choose)
        - `opts.ynumbins`: number of bins along the y-axis
                           (`number`; default lets Plotly choose)
        - `opts.colormap`: colormap (`string`; default = `'Viridis'`)
        - `opts.histnorm`: normalization of the bin counts, one of `''`,
                           `'percent'`, `'probability'`, `'density'`, or
                           `'probability density'`
        """

        # Convert matrix-backed data to ndarrays so squeeze can remove an axis.
        X = np.ma.array(np.asarray(X), mask=np.ma.getmask(X), copy=False)
        Y = np.ma.array(np.asarray(Y), mask=np.ma.getmask(Y), copy=False)
        X = np.atleast_1d(X.squeeze())
        Y = np.atleast_1d(Y.squeeze())
        assert X.ndim == 1 and Y.ndim == 1, "X and Y should be one-dimensional"
        assert len(X) == len(Y), "X and Y should have the same length"

        if np.ma.is_masked(X) or np.ma.is_masked(Y):
            valid = ~(np.ma.getmaskarray(X) | np.ma.getmaskarray(Y))
            X, Y = X[valid], Y[valid]

        opts = {} if opts is None else opts
        opts["colormap"] = opts.get("colormap", "Viridis")
        _title2str(opts)
        _assert_opts(opts)

        trace = {
            "x": X.tolist(),
            "y": Y.tolist(),
            "type": "histogram2d",
            "colorscale": opts.get("colormap"),
        }
        if opts.get("xnumbins") is not None:
            trace["nbinsx"] = opts["xnumbins"]
        if opts.get("ynumbins") is not None:
            trace["nbinsy"] = opts["ynumbins"]
        if opts.get("histnorm") is not None:
            trace["histnorm"] = opts["histnorm"]

        return self._send(
            {
                "data": [trace],
                "win": win,
                "eid": env,
                "layout": _opts2layout(opts),
                "opts": opts,
            },
            endpoint="events",
        )

    @pytorch_wrap
    def boxplot(self, X, win=None, env=None, opts=None):
        """
        This function draws boxplots of the specified data. It takes as input
        an `N` or an `NxM` tensor `X` that specifies the `N` data values of
        which to construct the `M` boxplots.

        The following plot-specific `opts` are currently supported:
        - `opts.legend`: labels for each of the columns in `X`
        """

        # np.ma.asarray, not np.asarray: a masked array's mask marks entries
        # the caller wants excluded from a box's observations, and plain
        # np.asarray silently drops it.
        X = np.ma.asarray(X)
        if X.size == 1:
            # A single value -- a bare scalar, or a shape that's entirely
            # singleton like (1, 1, 1) -- stays one series with one
            # observation no matter how many dimensions it arrived in: with
            # only one value there's no row/column split left to be
            # ambiguous about. Anything else with more than two dimensions
            # is rejected outright below, rather than squeezed, since which
            # axis means "boxes" and which means "observations" would then
            # depend on which ones happened to be 1 -- e.g. (1, 3, 1) and
            # (3, 1, 1) hold the same three values but would silently
            # disagree on the number and meaning of the resulting boxes.
            X = X.reshape(1)
        assert X.ndim == 1 or X.ndim == 2, "X should be one or two-dimensional"
        if X.ndim == 1:
            X = X[:, None]

        opts = _column_legend_opts(opts)
        _title2str(opts)
        _assert_opts(opts)

        if opts.get("legend") is not None:
            assert (
                len(opts["legend"]) == X.shape[1]
            ), "number of legend labels must match number of columns"

        data = []
        for k in range(X.shape[1]):
            column = X.take(k, 1)
            _data = {
                "y": (
                    column.compressed().tolist()
                    if np.ma.is_masked(column)
                    else column.tolist()
                ),
                "type": "box",
            }
            if opts.get("legend") is not None:
                _data["name"] = opts["legend"][k]
            else:
                _data["name"] = "column " + str(k)

            data.append(_data)

        return self._send(
            {
                "data": data,
                "win": win,
                "eid": env,
                "layout": _opts2layout(opts),
                "opts": opts,
            }
        )

    @pytorch_wrap
    def _surface(self, X, stype, win=None, env=None, opts=None):
        """
        This function draws a surface plot. It takes as input an `NxM` tensor
        `X` that specifies the value at each location in the surface plot.

        `stype` is 'contour' (2D) or 'surface' (3D).

        The following `opts` are supported:

        - `opts.colormap`: colormap (`string`; default = `'Viridis'`)
        - `opts.xmin`    : clip minimum value (`number`; default = `X:min()`)
        - `opts.xmax`    : clip maximum value (`number`; default = `X:max()`)

        Contours keep Plotly's automatic color domain unless either color limit
        is supplied. A missing explicit limit then defaults to the data bound.
        """

        X = _plain_array(X)  # keeps the mask, so masked values are sent as gaps
        if X.ndim > 2:
            X = np.squeeze(X)
        assert X.ndim == 2, (
            "X should be two-dimensional; got ndim=%d after squeeze. "
            "Only singleton dimensions are removed — pass a 2D matrix." % X.ndim
        )
        if X.size == 0:
            raise AssertionError("X must not be empty")

        opts = {} if opts is None else opts.copy()
        explicit_bounds = opts.get("xmin") is not None or opts.get("xmax") is not None
        if stype == "surface" or explicit_bounds:
            # Only visible finite numbers set missing limits; X may have none.
            if opts.get("xmin") is None or opts.get("xmax") is None:
                visible = X.compressed() if np.ma.isMaskedArray(X) else X
                if visible.dtype == object:
                    visible = np.asarray(visible, dtype=float)
                bounds = _finite_range(visible)
                default_min, default_max = (
                    bounds if bounds is not None else (np.nan, np.nan)
                )
            else:
                default_min = default_max = np.nan
            for key, default in (("xmin", default_min), ("xmax", default_max)):
                if opts.get(key) is None:
                    opts[key] = default
                opts[key] = float(opts[key])
        opts["colormap"] = opts.get("colormap", "Viridis")
        _title2str(opts)
        _assert_opts(opts)

        lower_bound, upper_bound = (
            ("zmin", "zmax") if stype == "contour" else ("cmin", "cmax")
        )
        data = [
            {
                "z": X.tolist(),
                "type": stype,
                "colorscale": opts["colormap"],
            }
        ]

        if stype == "surface" or explicit_bounds:
            data[0][lower_bound] = opts["xmin"]
            data[0][upper_bound] = opts["xmax"]

        return self._send(
            {
                "data": data,
                "win": win,
                "eid": env,
                "layout": _opts2layout(
                    opts, is3d=True if stype == "surface" else False
                ),
                "opts": opts,
            }
        )

    @pytorch_wrap
    def surf(self, X, win=None, env=None, opts=None):
        """
        This function draws a surface plot. It takes as input an `NxM` tensor
        `X` that specifies the value at each location in the surface plot.

        The following `opts` are supported:

        - `opts.colormap`  : colormap (`string`; default = `'Viridis'`)
        - `opts.xmin`      : clip minimum value (`number`; default = `X:min()`)
        - `opts.xmax`      : clip maximum value (`number`; default = `X:max()`)
        - `opts.aspectmode`: 3D axis scaling: `'auto'`, `'cube'`, `'data'` or
                             `'manual'` (`string`; default = `'auto'`)
        - `opts.aspectratio`: `{'x', 'y', 'z'}` scale dict for `'manual'` mode
        """

        return self._surface(X=X, stype="surface", opts=opts, win=win, env=env)

    @pytorch_wrap
    def contour(self, X, win=None, env=None, opts=None):
        """
        This function draws a contour plot. It takes as input an `NxM` tensor
        `X` that specifies the value at each location in the contour plot.

        The following `opts` are supported:

        - `opts.colormap`: colormap (`string`; default = `'Viridis'`)
        - `opts.xmin`    : clip minimum value (`number`; default = automatic color domain)
        - `opts.xmax`    : clip maximum value (`number`; default = automatic color domain)
        """

        return self._surface(X=X, stype="contour", opts=opts, win=win, env=env)

    @pytorch_wrap
    def quiver(self, X, Y, gridX=None, gridY=None, win=None, env=None, opts=None):
        """
        This function draws a quiver plot in which the direction and length of the
        arrows is determined by the `NxM` tensors `X` and `Y`. Two optional `NxM`
        tensors `gridX` and `gridY` can be provided that specify the offsets of
        the arrows; by default, the arrows will be done on a regular grid.

        The following `opts` are supported:

        - `opts.normalize`:  length of longest arrows (`number`)
        - `opts.arrowheads`: show arrow heads (`boolean`; default = `true`)
        """

        # assertions:
        assert X.ndim == 2, "X should be two-dimensional"
        assert Y.ndim == 2, "Y should be two-dimensional"
        assert Y.shape == X.shape, "X and Y should have the same size"

        # make sure we have a grid:
        N, M = X.shape[0], X.shape[1]
        if gridX is None:
            gridX = np.broadcast_to(np.expand_dims(np.arange(0, N), axis=1), (N, M))
        if gridY is None:
            gridY = np.broadcast_to(np.expand_dims(np.arange(0, M), axis=0), (N, M))
        assert gridX.shape == X.shape, "X and gridX should have the same size"
        assert gridY.shape == Y.shape, "Y and gridY should have the same size"

        # default options:
        opts = {} if opts is None else opts
        opts["mode"] = "lines"
        opts["arrowheads"] = opts.get("arrowheads", True)
        _title2str(opts)
        _assert_opts(opts)

        # normalize vectors to unit length:
        if opts.get("normalize", False):
            assert (
                isinstance(opts["normalize"], numbers.Number)
                and opts["normalize"] > 0
                and np.isfinite(opts["normalize"])
            ), "opts.normalize should be a finite positive number"
            magnitude = np.hypot(X, Y, dtype=np.result_type(X, Y, np.float64))
            finite_mask = np.isfinite(magnitude)

            if not np.any(finite_mask):
                warnings.warn(
                    "Skipping quiver normalization: all magnitudes are non-finite (NaN or Inf)",
                    RuntimeWarning,
                )
            else:
                max_mag = magnitude[finite_mask].max()

                if max_mag <= 0:
                    warnings.warn(
                        "Skipping quiver normalization: max magnitude is zero",
                        RuntimeWarning,
                    )
                else:
                    with np.errstate(over="ignore", under="ignore"):
                        scale = max_mag / opts["normalize"]
                    nonzero_vectors = finite_mask & ((X != 0) | (Y != 0))
                    # NumPy 1.x can narrow a scalar divisor to the array dtype.
                    # Keep the components in the magnitude's working precision.
                    X = X.astype(magnitude.dtype, copy=False)
                    Y = Y.astype(magnitude.dtype, copy=False)
                    X = np.where(np.isfinite(X), X, np.nan)
                    Y = np.where(np.isfinite(Y), Y, np.nan)
                    if scale >= np.finfo(magnitude.dtype).tiny and np.isfinite(scale):
                        # Avoid losing tiny components with a normal scale.
                        X = X / scale
                        Y = Y / scale
                    else:
                        X = (X / max_mag) * opts["normalize"]
                        Y = (Y / max_mag) * opts["normalize"]
                    if np.any(nonzero_vectors & (X == 0) & (Y == 0)):
                        warnings.warn(
                            "Quiver normalization underflow: nonzero vectors became zero",
                            RuntimeWarning,
                            stacklevel=3,
                        )

        # interleave X and Y with copies / NaNs to get lines:
        nans = np.full((X.shape[0], X.shape[1]), np.nan).flatten()
        tipX = _quiver_tips(gridX, X)
        tipY = _quiver_tips(gridY, Y)
        dX = np.column_stack((gridX.flatten(), tipX.flatten(), nans))
        dY = np.column_stack((gridY.flatten(), tipY.flatten(), nans))

        # convert data to scatter plot format:
        dX = np.resize(dX, (dX.shape[0] * 3, 1))
        dY = np.resize(dY, (dY.shape[0] * 3, 1))
        data = np.column_stack((dX.flatten(), dY.flatten()))

        # add arrow heads:
        if opts["arrowheads"]:
            # compute tip points:
            alpha = 0.33  # size of arrow head relative to vector length
            beta = 0.33  # width of the base of the arrow head
            Xbeta = X * beta
            Ybeta = Y * beta
            lX = np.add(-alpha * np.add(X, Ybeta), tipX)
            rX = np.add(-alpha * np.add(X, -Ybeta), tipX)
            lY = np.add(-alpha * np.add(Y, -Xbeta), tipY)
            rY = np.add(-alpha * np.add(Y, Xbeta), tipY)

            # add to data:
            hX = np.column_stack((lX.flatten(), tipX.flatten(), rX.flatten(), nans))
            hY = np.column_stack((lY.flatten(), tipY.flatten(), rY.flatten(), nans))
            hX = np.resize(hX, (hX.shape[0] * 4, 1))
            hY = np.resize(hY, (hY.shape[0] * 4, 1))
            data = np.concatenate(
                (data, np.column_stack((hX.flatten(), hY.flatten()))), axis=0
            )

        # generate scatter plot:
        return self.scatter(X=data, opts=opts, win=win, env=env)

    @pytorch_wrap
    def stem(self, X, Y=None, win=None, env=None, opts=None):
        """
        This function draws a stem plot. It takes as input an `N` or `NxM`tensor
        `X` that specifies the values of the `N` points in the `M` time series.
        An optional `N` or `NxM` tensor `Y` containing timestamps can be given
        as well; if `Y` is an `N` tensor then all `M` time series are assumed to
        have the same timestamps. Timestamps can be numbers or dates,
        and times with a time zone are shown in UTC.

        The following `opts` are supported:

        - `opts.colormap`: colormap (`string`; default = `'Viridis'`)
        - `opts.legend`  : `list` containing legend names
        """

        X = _plain_array(X)
        if X.ndim > 2:
            X = np.squeeze(X)
        assert (
            X.ndim == 0 or X.ndim == 1 or X.ndim == 2
        ), "X should be one or two-dimensional"
        assert X.size > 0, "X should have at least one point"
        assert _dates_to_text(X) is X, "X should be values, pass dates as Y"

        # A (1, M) row matrix (M > 1) with a single-value Y specifies one
        # timestamp across M series (#2051). Otherwise preserve legacy behavior
        # and treat it as a 1D sequence of M points.
        is_row_matrix = X.ndim == 2 and X.shape[0] == 1 and X.shape[1] > 1
        single_ts_multi_series = (
            is_row_matrix and Y is not None and np.asarray(Y).size == 1
        )
        if is_row_matrix and not single_ts_multi_series:
            X = np.squeeze(X)

        is_1d_x = X.ndim <= 1
        if is_1d_x:
            X = np.atleast_1d(X)[:, None]

        if Y is None:
            Y = np.arange(1, X.shape[0] + 1)[:, None]
        else:
            X, Y = _stackable_dates(X, _plain_array(Y))
            if Y.ndim > 2:
                Y = np.squeeze(Y)
            assert (
                Y.ndim == 0 or Y.ndim == 1 or Y.ndim == 2
            ), "Y should be one or two-dimensional"

            if single_ts_multi_series:
                Y = np.atleast_2d(Y)
            else:
                if (
                    Y.ndim == 2
                    and Y.shape[0] == 1
                    and (is_1d_x or (X.shape[0] > 1 and Y.shape[1] == X.shape[0]))
                ):
                    Y = np.squeeze(Y)
                if Y.ndim <= 1:
                    Y = np.atleast_1d(Y)[:, None]
        assert Y.shape[0] == X.shape[0], "number of rows in X and Y must match"
        assert (
            Y.shape[1] == 1 or Y.shape[1] == X.shape[1]
        ), "Y should be a single column or the same number of columns as X"

        if Y.shape[1] < X.shape[1]:
            Y = np.tile(Y, (1, X.shape[1]))

        Z = np.zeros((Y.shape))  # Zeros
        with np.errstate(divide="ignore", invalid="ignore"):
            N = Z / Z  # NaNs
        x_stack = np.ma.column_stack if np.ma.isMaskedArray(X) else np.column_stack
        y_stack = np.ma.column_stack if np.ma.isMaskedArray(Y) else np.column_stack
        X = x_stack((Z, X, N)).reshape((X.shape[0] * 3, X.shape[1]))
        Y = y_stack((Y, Y, N)).reshape((Y.shape[0] * 3, Y.shape[1]))

        data_stack = (
            np.ma.column_stack
            if np.ma.isMaskedArray(X) or np.ma.isMaskedArray(Y)
            else np.column_stack
        )
        data = data_stack((Y.flatten(), X.flatten()))
        labels = np.arange(1, X.shape[1] + 1)[None, :]
        labels = np.tile(labels, (X.shape[0], 1)).flatten()

        opts = {} if opts is None else dict(opts)
        opts["mode"] = "lines"
        _title2str(opts)
        _assert_opts(opts)

        return self.scatter(X=data, Y=labels, opts=opts, win=win, env=env)

    @pytorch_wrap
    def sunburst(self, labels, parents, values=None, win=None, env=None, opts=None):
        """
        This function draws a sunburst chart. It takes two input arrays:
        `labels` and `parents`. Values from the `labels` array define the
        sector's label or name. Values from the `parents` array define the
        hierarchical structure, indicating which parent sector a sector
        belongs to -- note that at least one entry in `parents` must be an
        empty string `""` (or `None`, which is treated the same way),
        marking the root of the hierarchy. Keep in mind that the `labels`
        and `parents` arrays must be of equal length. There is an optional
        third array called `values`, which is used to display a numerical
        value when hovering over a sector. If provided, the `values` array
        must be the same length as `labels` and `parents`, and every entry
        must be a finite, non-negative real number. Omit `values` entirely if
        some sectors don't have a known value, rather than passing NaN.


        Examples: `vis.sunburst(labels, parents, opts)` or
        `vis.sunburst(labels, parents, values, opts)`

        The following `opts` are supported:

        - `opts.font_size`    : define font size of label (`int`)
        - `opts.font_color`    : define font color of label (`string`)
        - `opts.opacity`    : define opacity of chart (`float`, between 0 and 1)
        - `opts.line_width`    : define distance between two sectors and
                                  sector to its parents (`int`)
        - `opts.maxdepth`    :  maximum number of hierarchy levels visible
                                at once -- a positive integer, or `-1` to
                                show all levels (`int`)
        - `opts.branchvalues`    : `'total'` or `'remainder'` -- how
                                    `values` are interpreted relative to
                                    children (`string`; default = `'remainder'`)
        """
        opts = {} if opts is None else opts
        _title2str(opts)
        _assert_opts(opts)
        _assert_sunburst_opts(opts)

        labels = np.squeeze(np.asarray(labels))
        parents = np.squeeze(np.asarray(parents))
        assert labels.ndim <= 1, "labels should be one-dimensional"
        assert parents.ndim <= 1, "parents should be one-dimensional"
        labels = np.atleast_1d(labels)
        parents = np.atleast_1d(parents)
        if parents.dtype == object:
            parents = np.array(["" if p is None else p for p in parents], dtype=object)

        labels = labels.astype(str)
        parents = parents.astype(str)
        assert len(labels) > 0, "labels cannot be empty"
        assert len(labels) == len(
            parents
        ), "length of parents and labels should be equal"
        assert np.any(
            parents == ""
        ), "at least one node must have an empty parent ('') marking the root"

        font_size = opts.get("font_size")
        font_size = font_size if font_size is not None else opts.get("size")
        font_color = opts.get("font_color")
        opacity = opts.get("opacity")
        line_width = opts.get("line_width")
        line_width = line_width if line_width is not None else opts.get("marker_width")

        branchvalues = opts.get("branchvalues")
        branchvalues = branchvalues if branchvalues is not None else "remainder"

        data_dict = [
            {
                "labels": labels.tolist(),
                "parents": parents.tolist(),
                "outsidetextfont": {"size": font_size, "color": font_color},
                "leaf": {"opacity": opacity},
                "marker": {"line": {"width": line_width}},
                "type": "sunburst",
                "branchvalues": branchvalues,
            }
        ]

        if opts.get("maxdepth") is not None:
            data_dict[0]["maxdepth"] = opts.get("maxdepth")

        if values is not None:
            try:
                # Inspect mixed sequences without coercing their elements.
                raw_values = (
                    values
                    if isinstance(values, np.ndarray)
                    else np.asarray(values, dtype=object)
                )
                if np.iscomplexobj(raw_values) or (
                    raw_values.dtype == object
                    and any(
                        isinstance(value, (complex, np.complexfloating))
                        for value in raw_values.flat
                    )
                ):
                    raise AssertionError("values must be real numbers")
                values = np.array(values, dtype=np.float64, copy=True)
            except (TypeError, ValueError):
                raise AssertionError("values must be numeric")
            values = np.atleast_1d(np.squeeze(values))
            assert values.ndim == 1, "values should be one-dimensional"
            assert len(values) == len(
                labels
            ), "length of values should be equal to length of labels and parents"
            if np.any(np.isnan(values)):
                raise AssertionError("values cannot contain NaN")
            if not np.all(values >= 0):
                raise AssertionError("values cannot contain negative numbers")
            if np.any(values == np.inf):
                raise AssertionError("values must be finite")

            data_dict[0]["values"] = values.tolist()

        data = data_dict
        return self._send(
            {
                "data": data,
                "win": win,
                "eid": env,
                "layout": _opts2layout(opts),
                "opts": opts,
            }
        )

    @pytorch_wrap
    def pie(self, X, win=None, env=None, opts=None):
        """
        This function draws a pie chart based on the `N` tensor `X`.
        Unmasked slice values must be finite and non-negative.
        Masked entries are sent as JSON null values, regardless of the values they mask.

        The following `opts` are supported:

        - `opts.legend`: `list` containing legend names, one per slice
        """

        X = np.atleast_1d(np.squeeze(X)).copy()
        assert X.ndim == 1, "X should be one-dimensional"
        unmasked = X.compressed() if np.ma.isMaskedArray(X) else X
        if unmasked.size and (
            np.iscomplexobj(unmasked)
            or (
                unmasked.dtype == object
                and any(
                    isinstance(value, (complex, np.complexfloating))
                    for value in unmasked.flat
                )
            )
        ):
            raise AssertionError("X must be real numbers")
        if not np.all(np.greater_equal(unmasked, 0)):
            raise AssertionError("X cannot contain negative values")
        if np.any(unmasked == np.inf):
            raise AssertionError("X must contain finite values")

        opts = {} if opts is None else opts
        _title2str(opts)
        _assert_opts(opts)

        labels = opts.get("legend")
        if labels is not None:
            assert not isstr(labels), "legend should be a list of labels"
            # An ndarray legend is not JSON serializable as it is, and
            # neither are byte-string labels, so those are decoded to text.
            labels = labels.tolist() if isndarray(labels) else list(labels)
            labels = [
                (
                    label.decode("utf-8", errors="replace")
                    if isinstance(label, bytes)
                    else label
                )
                for label in labels
            ]
            assert len(labels) == len(
                X
            ), "number of legend labels must match number of values in X"
            opts = {**opts, "legend": labels}

        data = [
            {
                "values": X.tolist(),
                "labels": labels,
                "type": "pie",
            }
        ]
        return self._send(
            {
                "data": data,
                "win": win,
                "eid": env,
                "layout": _opts2layout(opts),
                "opts": opts,
            }
        )

    @pytorch_wrap
    def mesh(self, X, Y=None, win=None, env=None, opts=None):
        """
        This function draws a mesh plot from a set of vertices defined in an
        `Nx2` or `Nx3` matrix `X`, and polygons defined in an optional `Mx2` or
        `Mx3` matrix `Y`. In 2D, each row of `Y` is an edge between two
        vertices; without `Y`, the vertices outline one filled polygon.

        The following `opts` are supported:

        - `opts.color`: color (`string`)
        - `opts.opacity`: opacity of polygons (`number` between 0 and 1)
        - `opts.aspectmode`: 3D axis scaling: `'auto'`, `'cube'`, `'data'` or
          `'manual'` (`string`; default = `'auto'`; 3D mesh only)
        - `opts.aspectratio`: `{'x', 'y', 'z'}` scale dict for `'manual'` mode
        """
        opts = {} if opts is None else opts
        _title2str(opts)
        _assert_opts(opts)

        X = np.asarray(X)
        assert X.ndim == 2, "X must have 2 dimensions"
        assert X.shape[1] == 2 or X.shape[1] == 3, "X must have 2 or 3 columns"
        is3d = X.shape[1] == 3

        ispoly = Y is not None
        if ispoly:
            Y = np.asarray(Y)
            assert Y.ndim == 2, "Y must have 2 dimensions"
            assert Y.shape[1] == X.shape[1], "X and Y must have same number of columns"
            if np.issubdtype(Y.dtype, np.unsignedinteger) and np.any(Y >= len(X)):
                raise AssertionError("Y indexes a missing vertex")
            try:
                with np.errstate(invalid="ignore"):
                    indices = Y.astype(int)
            except (TypeError, ValueError, OverflowError):
                raise AssertionError("Y must hold whole vertex indices")
            if not np.all(indices == Y):
                raise AssertionError("Y must hold whole vertex indices")
            if not np.all((indices >= 0) & (indices < len(X))):
                raise AssertionError("Y indexes a missing vertex")

        if is3d:
            trace = {
                "x": X[:, 0].tolist(),
                "y": X[:, 1].tolist(),
                "z": X[:, 2].tolist(),
                "i": indices[:, 0].tolist() if ispoly else None,
                "j": indices[:, 1].tolist() if ispoly else None,
                "k": indices[:, 2].tolist() if ispoly else None,
                "color": opts.get("color"),
                "type": "mesh3d",
            }
        elif ispoly:
            # Plotly has no 2D mesh trace, so each row of Y is drawn as an edge.
            points = X.tolist()
            x, y = [], []
            for a, b in indices.tolist():
                x += [points[a][0], points[b][0], None]
                y += [points[a][1], points[b][1], None]
            trace = {"x": x, "y": y, "type": "scatter", "mode": "lines"}
        else:
            trace = {
                "x": X[:, 0].tolist() + X[:1, 0].tolist(),
                "y": X[:, 1].tolist() + X[:1, 1].tolist(),
                "type": "scatter",
                "mode": "lines",
                "fill": "toself",
            }
        if not is3d:
            # Marks a shape: it is neither smoothed nor trimmed to max_points.
            trace["meta"] = "mesh"
            if opts.get("color") is not None:
                trace["line"] = {"color": opts["color"]}
                if not ispoly:
                    trace["fillcolor"] = opts["color"]
        trace["opacity"] = opts.get("opacity")
        data = [trace]
        return self._send(
            {
                "data": data,
                "win": win,
                "eid": env,
                "layout": _opts2layout(opts, is3d),
                "opts": opts,
            }
        )

    @pytorch_wrap
    def sankey(self, source, target, value, labels=None, win=None, env=None, opts=None):
        """
        This function draws a Sankey (flow) diagram. Flows are defined by three
        equal-length arrays:

        - `source`: source node index of each link (`N` array of ints)
        - `target`: target node index of each link (`N` array of ints)
        - `value` : magnitude of each link (`N` array of finite, non-negative real numbers)

        `labels` is an optional list of node names. If omitted, nodes are
        referenced by their index alone.

        The following `opts` are supported:

        - `opts.labels`     : list/array of node labels (alternative to the `labels` arg)
        - `opts.pad`        : node padding in px (`number`; default = 15)
        - `opts.thickness`  : node thickness in px (`number`; default = 20)
        - `opts.orientation`: `'h'` (default) or `'v'`
        - `opts.nodecolor`  : node color(s) (`string` or list/array of strings)
        - `opts.linkcolor`  : link color(s) (`string` or list/array of strings)
        - `opts.layoutopts` : `dict` of additional backend layout options, e.g.
          `layoutopts = {'plotly': {'font': {'size': 10}}}`.
        """
        opts = {} if opts is None else dict(opts)
        _title2str(opts)
        _assert_opts(opts)
        # opts are sent along with the plot, so they have to be JSON serializable too.
        for key in ("labels", "nodecolor", "linkcolor"):
            if opts.get(key) is not None:
                opts[key] = _json_strings(opts[key])

        # Keep masks until all three inputs can be filtered together. A link
        # is valid only when its source, target, and weight are all unmasked.
        source = np.ma.asarray(source)
        target = np.ma.asarray(target)
        value = np.ma.asarray(value).copy()
        for name, arr in (("source", source), ("target", target), ("value", value)):
            assert arr.ndim <= 1, "sankey {} must be 1-D, got shape {}".format(
                name, arr.shape
            )
        source = source.ravel()
        target = target.ravel()
        value = value.ravel()
        assert (
            len(source) == len(target) == len(value)
        ), "source, target and value must have the same length"

        valid = ~(
            np.ma.getmaskarray(source)
            | np.ma.getmaskarray(target)
            | np.ma.getmaskarray(value)
        )
        # Keep per-link colors aligned with the filtered link arrays.
        link_colors = opts.get("linkcolor")
        if isinstance(link_colors, list) and len(link_colors) == len(valid):
            opts["linkcolor"] = [
                color for color, keep in zip(link_colors, valid) if keep
            ]
        source = np.asarray(source)[valid]
        target = np.asarray(target)[valid]
        value = np.asarray(value)[valid]

        # No links remain, so there are no link values to validate.
        if source.size:
            assert (source >= 0).all(), "sankey source indices must be non-negative"
            assert (target >= 0).all(), "sankey target indices must be non-negative"
            assert (
                source == source.astype(int)
            ).all(), "sankey source indices must be integers"
            assert (
                target == target.astype(int)
            ).all(), "sankey target indices must be integers"
            if (value.size and np.iscomplexobj(value)) or (
                value.dtype == object
                and any(
                    isinstance(weight, (complex, np.complexfloating))
                    for weight in value
                )
            ):
                raise AssertionError("sankey link values must be real numbers")
            if not (value >= 0).all():
                raise AssertionError("sankey link values must be non-negative")
            if np.any(value == np.inf):
                raise AssertionError("sankey link values must be finite")

        labels = labels if labels is not None else opts.get("labels")
        if labels is not None and len(source) > 0:
            num_nodes = max(int(source.max()), int(target.max())) + 1
            assert len(labels) >= num_nodes, (
                "labels must cover every referenced node "
                "({} labels for {} nodes)".format(len(labels), num_nodes)
            )

        pad = opts.get("pad", 15)
        thickness = opts.get("thickness", 20)
        orientation = opts.get("orientation", "h")
        if not (_is_finite_real(pad) and pad >= 0):
            raise AssertionError("opts.pad must be a non-negative number")
        if not (_is_finite_real(thickness) and thickness > 0):
            raise AssertionError("opts.thickness must be a positive number")
        assert orientation in ("h", "v"), "opts.orientation must be 'h' or 'v'"

        node = {"pad": pad, "thickness": thickness}
        if labels is not None:
            node["label"] = _json_strings(list(labels))
        if opts.get("nodecolor") is not None:
            node["color"] = opts.get("nodecolor")

        link = {
            "source": source.astype(int).tolist(),
            "target": target.astype(int).tolist(),
            "value": value.tolist(),
        }
        if opts.get("linkcolor") is not None:
            link["color"] = opts.get("linkcolor")

        data = [
            {
                "type": "sankey",
                "orientation": orientation,
                "node": node,
                "link": link,
            }
        ]

        return self._send(
            {
                "data": data,
                "win": win,
                "eid": env,
                "layout": _opts2layout(opts),
                "opts": opts,
            }
        )

    def dual_axis_lines(self, X=None, Y1=None, Y2=None, opts=None, win=None, env=None):
        """
        This function will create a line plot using plotly with different Y-Axis.

        `X`  = A numpy array of the range.

        `Y1` = A numpy array of the same count as `X`.

        `Y2` = A numpy array of the same count as `X`.

        Masked values in `Y1` or `Y2` appear as gaps in their own trace.
        A masked value in `X` leaves a gap in both.

        The following `opts` are supported:

        - `opts.height` : Height of the plot
        - `opts.width` :  Width of the plot
        - `opts.name_y1` : Axis name for Y1 plot
        - `opts.name_y2` : Axis name for Y2 plot
        - `opts.title` :  Title of the plot
        - `opts.color_title_y1` :  Color of the Y1 axis Title
        - `opts.color_tick_y1`  :  Color of the Y1 axis Ticks
        - `opts.color_title_y2` :  Color of the Y2 axis Title
        - `opts.color_tick_y2`  :  Color of the Y2 axis Ticks
        - `opts.side` :  Placement of y2 tick. Options 'right' or `left`.
        - `opts.showlegend` :  Display legends (boolean values)
        - `opts.top` :  Set the top margin of the plot
        - `opts.bottom` :  Set the bottom margin of the plot
        - `opts.right` :  Set the right margin of the plot
        - `opts.left` :  Set the left margin of the plot
        - `opts.xtype` :  Type of the x-axis (`'linear'`, `'log'`, `'date'`, or `'category'`)
        """
        assert X is not None, "X Cannot be None"
        assert Y1 is not None, "Y1 Cannot be None"
        assert Y2 is not None, "Y2 Cannot be None"

        opts = {} if opts is None else dict(opts)
        _title2str(opts)
        _assert_opts(opts)
        if opts.get("xtype") is not None:
            xtype = opts.get("xtype")
            assert isstr(xtype), "xtype should be a string"
            assert xtype in (
                "linear",
                "log",
                "date",
                "category",
            ), "xtype should be one of 'linear', 'log', 'date', 'category'"

        # Convert after preserving the raw sequence so mixed inputs like
        # [1, True] or ["Jan", True] cannot coerce booleans via np.array(...).
        raw_X = X
        X = _plain_array(_to_numpy(X))
        Y1 = _to_numpy(Y1)
        Y2 = _to_numpy(Y2)
        Y1 = np.ma.array(np.asarray(Y1), mask=np.ma.getmask(Y1), copy=False)
        Y2 = np.ma.array(np.asarray(Y2), mask=np.ma.getmask(Y2), copy=False)

        assert X.shape == Y1.shape, "values of X and Y1 are not in proper shape"
        assert X.shape == Y2.shape, "values of X and Y2 are not in proper shape"
        if X.ndim == 2 and X.shape[1] == 1:
            # The shapes match, so all three are column vectors holding one
            # value per row, which the ``float(value)`` loop this replaced
            # flattened implicitly. Every other 2-D shape still fails the
            # assertion below.
            X, Y1, Y2 = X.reshape(-1), Y1.reshape(-1), Y2.reshape(-1)
        assert X.ndim == 1, "values of X should be one-dimensional"

        # Hidden values must not affect the inferred axis type.
        hidden = np.ma.getmaskarray(X)
        X = np.ma.getdata(X)[~hidden]

        if isinstance(raw_X, (list, tuple)) and any(
            isinstance(
                row[0] if isinstance(row, (list, tuple)) else row,
                (bool, np.bool_),
            )
            for row in raw_X
        ):
            raise TypeError(
                "values of X must be numeric, datetime, or string categories"
            )

        inferred_xtype = None
        if hasattr(X, "dtype") and np.issubdtype(X.dtype, np.number):
            X = X.astype(float).tolist()
        elif hasattr(X, "dtype") and np.issubdtype(X.dtype, np.datetime64):
            X = X.astype(str).tolist()
            inferred_xtype = "date"
        elif hasattr(X, "dtype") and np.issubdtype(X.dtype, np.character):
            X = X.astype(str).tolist()
            inferred_xtype = "category"
        elif len(X) == 0:
            X = []
        elif all(
            isinstance(val, (datetime.date, datetime.datetime, np.datetime64))
            for val in X
        ):
            X = [
                val.isoformat() if hasattr(val, "isoformat") else str(val) for val in X
            ]
            inferred_xtype = "date"
        elif all(isinstance(val, str) for val in X):
            X = [str(val) for val in X]
            inferred_xtype = "category"
        elif all(
            isinstance(val, (numbers.Real, np.number, Decimal))
            and not isinstance(val, (bool, np.bool_))
            for val in X
        ):
            X = [float(val) for val in X]
        elif all(
            isinstance(val, (str, numbers.Real, np.number, Decimal))
            and not isinstance(val, (bool, np.bool_))
            for val in X
        ) and any(isinstance(val, str) for val in X):
            X = [str(val) for val in X]
            inferred_xtype = "category"
        else:
            raise TypeError(
                "values of X must be numeric, datetime, or string categories"
            )

        if hidden.any():
            visible = iter(X)
            X = [None if gap else next(visible) for gap in hidden]

        # Skip conversion of hidden values while serializing their gaps as nulls.
        Y1 = np.ma.array(Y1.filled(0), mask=Y1.mask, dtype=float).tolist()
        Y2 = np.ma.array(Y2.filled(0), mask=Y2.mask, dtype=float).tolist()
        trace1 = {
            "x": X,
            "y": Y1,
            "name": opts.get("name_y1", "Y1 axis"),
            "type": "scatter",
        }

        trace2 = {
            "x": X,
            "y": Y2,
            "yaxis": "y2",
            "name": opts.get("name_y2", "Y2 axis"),
            "type": "scatter",
        }

        data = [trace1, trace2]

        layout = {
            "title": {"text": opts.get("title", "Example Double Y axis")},
            "yaxis": {
                "title": {
                    "text": trace1["name"],
                    "font": {"color": opts.get("color_title_y1", "black")},
                },
                "tickfont": {"color": opts.get("color_tick_y1", "black")},
            },
            "yaxis2": {
                "title": {
                    "text": trace2["name"],
                    "font": {"color": opts.get("color_title_y2", "rgb(148, 103, 189)")},
                },
                "tickfont": {"color": opts.get("color_tick_y2", "rgb(148, 103, 189)")},
                "overlaying": "y",
                "side": opts.get("side", "right"),
            },
            "showlegend": opts.get("showlegend", True),
            "margin": {
                "b": opts.get("bottom", 60),
                "r": opts.get("right", 60),
                "t": opts.get("top", 60),
                "l": opts.get("left", 60),
            },
        }
        if opts.get("xtype") is not None:
            layout["xaxis"] = {"type": opts["xtype"]}
        elif inferred_xtype is not None:
            layout["xaxis"] = {"type": inferred_xtype}

        if "height" not in opts:
            opts["height"] = 300
        if "width" not in opts:
            opts["width"] = 500
        if env is None:
            env = self.env
        datasend = {
            "win": win,
            "eid": env,
            "data": data,
            "layout": layout,
            "opts": opts,
        }
        return self._send(datasend, "events")

    @pytorch_wrap
    def graph(
        self, edges, edgeLabels=None, nodeLabels=None, opts=None, env=None, win=None
    ):
        """
        This function draws interactive network graphs. It takes a list of
        edges as one of the arguments. The user can also provide custom edge
        labels and node labels through edgeLabels and nodeLabels respectively.
        The opts parameter provides additional customization options.

        Args:
            edges : list, required
                A list of graph edges in (source, destination) format.
            edgeLabels : list, optional
                List of custom edge labels. Length can match either the
                original input edges or the unique links. Labels correspond
                to input order, and when duplicate edges are collapsed, the
                first occurrence's label is used. Labels are accessed using
                edgeLabels[i]. Dictionary inputs must use integer keys
                matching these positions. For pandas Series, integer keys
                are interpreted as index labels rather than positional
                offsets.
            nodeLabels : list, optional
                List of custom node labels. Length should be equal to the
                number of nodes, and the sequence must follow ascending
                node-ID order.
            opts : dict, optional
                * `directed` : directed (True) or undirected (False) graph;
                  False by default.
                * `showVertexLabels` : boolean; False by default.
                * `showEdgeLabels` : boolean; False by default.
                * `scheme` : {"same", "different"}; "same" by default.
                * `height` : height of the Pane; 500 by default.
                * `width` : width of the Pane; 500 by default.
        """
        opts = {} if opts is None else opts

        try:
            import networkx as nx
        except ImportError:
            raise RuntimeError("networkx must be installed to plot Graph figures")

        input_edges = list(edges)
        directed = opts.get("directed", False)

        G = nx.DiGraph() if directed else nx.Graph()
        G.add_edges_from(input_edges)

        node_data = list(G.nodes())

        link_data = []
        seen = set()

        def edge_key(edge):
            endpoints = tuple(edge[:2])
            return endpoints if directed else frozenset(endpoints)

        for edge in input_edges:
            key = edge_key(edge)

            if key not in seen:
                seen.add(key)
                link_data.append(tuple(edge[:2]))

        node_data.sort()

        resolved_edge_labels = None

        if edgeLabels is not None:
            if len(edgeLabels) == len(input_edges):
                labels_by_edge = {}

                for i, edge in enumerate(input_edges):
                    key = edge_key(edge)

                    if key not in labels_by_edge:
                        labels_by_edge[key] = edgeLabels[i]

                resolved_edge_labels = [
                    labels_by_edge[edge_key(edge)] for edge in link_data
                ]

            elif len(edgeLabels) == len(link_data):
                resolved_edge_labels = [edgeLabels[i] for i in range(len(link_data))]

            else:
                raise AssertionError(
                    "shape of edgeLabels does not match with the "
                    "number of input edges or unique links "
                    "{len1} != {len2} or {len3}".format(
                        len1=len(edgeLabels),
                        len2=len(input_edges),
                        len3=len(link_data),
                    )
                )

        if nodeLabels is not None:
            assert len(nodeLabels) == len(
                node_data
            ), "length of nodeLabels does not match with the length of nodes {len1} != {len2}".format(
                len1=len(nodeLabels), len2=len(node_data)
            )

        for i in range(len(node_data)):
            if i != node_data[i]:
                raise RuntimeError(
                    "The nodes should be numbered from 0 to n-1 for n nodes! {} node is missing!".format(
                        i
                    )
                )

        opts["directed"] = directed
        opts["showVertexLabels"] = opts.get("showVertexLabels", False)
        opts["showEdgeLabels"] = opts.get("showEdgeLabels", False)
        opts["height"] = opts.get("height", 500)
        opts["width"] = opts.get("width", 500)
        opts["scheme"] = opts.get("scheme", "same")

        nodes = []
        edges = []

        for i in range(len(link_data)):
            edge = {}
            edge["source"] = int(link_data[i][0])
            edge["target"] = int(link_data[i][1])

            edge["label"] = (
                str(resolved_edge_labels[i])
                if resolved_edge_labels is not None
                else str(link_data[i][0]) + "-" + str(link_data[i][1])
            )

            edges.append(edge)

        for i in range(len(node_data)):
            node = {}
            node["name"] = int(node_data[i])

            node["label"] = (
                str(nodeLabels[i]) if nodeLabels is not None else str(node_data[i])
            )

            if opts["scheme"] == "different":
                node["club"] = int(i)

            nodes.append(node)

        data = [{"content": {"nodes": nodes, "edges": edges}, "type": "network"}]

        return self._send(
            {"data": data, "win": win, "eid": env, "opts": opts}, endpoint="events"
        )

    @pytorch_wrap
    def parallel_coordinates(self, X, Y=None, win=None, env=None, opts=None):
        """
        This function draws a parallel coordinates plot for comparing multiple
        experiments across different parameters. Each row in the `NxM` matrix
        `X` represents one experiment and each column represents a dimension
        (e.g., a hyperparameter or metric). Experiments with any masked
        dimension in a NumPy masked array are excluded from the plot and
        automatic dimension ranges.

        An optional `N`-length vector or scalar (for `N=1`) `Y` supplies
        per-experiment color values (e.g., accuracy or loss) so that the lines
        are shaded according to a continuous colorscale. Masked scores in
        NumPy arrays are treated as NaN and rank after measured scores.

        The following `opts` are supported:

        - `opts.dimensions`:       `list` of dimension label strings (length M)
        - `opts.colormap`:         colorscale name (default `'Electric'`)
        - `opts.reversescale`:     reverse the colorscale direction (`bool`)
        - `opts.ranges`:           `dict` mapping dimension index to `[min, max]`
        - `opts.constraintranges`: `dict` mapping dimension index to `[min, max]`
                                   preset filter ranges
        - `opts.tickvals`:         `dict` mapping dimension index to a `list` of
                                   tick positions
        - `opts.ticktext`:         `dict` mapping dimension index to a `list` of
                                   tick labels (requires matching `tickvals`)
        - `opts.max_experiments`:  `int`, cap to top N experiments sorted by `Y`
                                   descending (requires `Y`)
        - `opts.title`:            plot title
        """
        opts = {} if opts is None else dict(opts)
        _title2str(opts)
        _assert_opts(opts)

        mask = np.ma.getmaskarray(X) if np.ma.is_masked(X) else None
        # Defer conversion for masked input: discarded rows can contain text.
        X = np.asarray(X) if mask is not None else np.asarray(X, dtype=float)
        assert X.ndim == 2, "X must be a 2D matrix (N experiments x M dimensions)"
        N, M = X.shape
        assert N >= 1, "X must have at least 1 experiment (row)"
        assert M >= 2, "X must have at least 2 dimensions (columns)"

        if Y is not None:
            if np.ma.is_masked(Y):
                # Hidden placeholders may not be convertible to float.
                scores = np.full(Y.shape, np.nan)
                valid = ~np.ma.getmaskarray(Y)
                scores[valid] = np.asarray(Y)[valid]
                Y = scores
            Y = np.atleast_1d(np.squeeze(np.asarray(Y, dtype=float)))
            assert Y.ndim == 1, "Y must be a 1D vector"
            assert (
                len(Y) == N
            ), "Length of Y (%d) must match number of rows in X (%d)" % (len(Y), N)

        rows = None
        if mask is not None:
            # Plotly can draw null coordinates as zero. Omit incomplete runs.
            rows = np.flatnonzero(~mask.any(axis=1))
            if Y is not None:
                Y = Y[rows]
            N = len(rows)

        max_exp = opts.get("max_experiments")
        if max_exp is not None:
            assert Y is not None, "opts.max_experiments requires Y to be provided"
            assert (
                not isinstance(max_exp, bool)
                and isinstance(max_exp, (int, np.integer))
                and max_exp >= 1
            ), "opts.max_experiments must be a positive integer"
            if N > max_exp:
                # Negate Y so argsort places NaN scores last instead of first.
                top_idx = np.argsort(-Y, kind="stable")[:max_exp]
                if rows is None:
                    X = X[top_idx]
                else:
                    rows = rows[top_idx]
                Y = Y[top_idx]
                N = len(Y)

        if rows is not None:
            # Materialize only the selected complete rows, after the cap.
            X = np.asarray(X[rows], dtype=float)

        dim_labels = opts.get("dimensions")
        if dim_labels is None:
            dim_labels = ["Dim %d" % (i + 1) for i in range(M)]
        assert isinstance(dim_labels, (list, tuple)), (
            "opts.dimensions should be a list/tuple of length %d" % M
        )
        assert (
            len(dim_labels) == M
        ), "Length of opts.dimensions (%d) must match number of columns in X (%d)" % (
            len(dim_labels),
            M,
        )

        opt_ranges = opts.get("ranges") or {}
        opt_constraints = opts.get("constraintranges") or {}
        opt_tickvals = opts.get("tickvals") or {}
        opt_ticktext = opts.get("ticktext") or {}

        dimensions = []
        for i in range(M):
            col = X[:, i]
            dim = {
                "values": col.tolist(),
                "label": str(dim_labels[i]),
            }
            if i in opt_ranges:
                dim["range"] = opt_ranges[i]
            else:
                col_range = _finite_range(col)
                if col_range is not None:
                    col_min, col_max = col_range
                    pad = (col_max - col_min) * 0.05 if col_max > col_min else 0.5
                    lo, hi = col_min - pad, col_max + pad
                    dim["range"] = [
                        lo if math.isfinite(lo) else col_min,
                        hi if math.isfinite(hi) else col_max,
                    ]
                else:
                    dim["range"] = [0.0, 1.0]
            if i in opt_constraints:
                dim["constraintrange"] = opt_constraints[i]
            if i in opt_tickvals:
                dim["tickvals"] = opt_tickvals[i]
            if i in opt_ticktext:
                assert (
                    i in opt_tickvals
                ), "opts.ticktext[%d] requires matching opts.tickvals[%d]" % (i, i)
                assert len(opt_ticktext[i]) == len(opt_tickvals[i]), (
                    "opts.ticktext[%d] and opts.tickvals[%d] must have the same length"
                    % (i, i)
                )
                dim["ticktext"] = opt_ticktext[i]
            dimensions.append(dim)

        line_config = {}
        if Y is not None:
            line_config = {
                "color": Y.tolist(),
                "colorscale": opts.get("colormap", "Electric"),
                "showscale": True,
            }
            y_range = _finite_range(Y)
            if y_range is not None:
                line_config["cmin"], line_config["cmax"] = y_range
            if opts.get("reversescale"):
                line_config["reversescale"] = True

        title = opts.get("title")
        trace = {
            "type": "parcoords",
            "dimensions": dimensions,
            "line": line_config if line_config else None,
            "labelfont": {"size": 13},
            "tickfont": {"size": 11},
            "rangefont": {"size": 11},
        }
        if title:
            trace["domain"] = {"y": [0, 0.85]}

        data = [_scrub_dict(trace)]

        layout = _opts2layout(opts)
        layout.setdefault("paper_bgcolor", "white")
        layout.setdefault("plot_bgcolor", "white")
        if title:
            layout["title"] = {
                "text": str(title),
                "x": 0.5,
                "xanchor": "center",
            }

        has_colorbar = bool(line_config)
        if "width" not in opts:
            colorbar_room = 100 if has_colorbar else 0
            opts["width"] = max(600, M * 140 + colorbar_room)
        if "height" not in opts:
            opts["height"] = 450

        return self._send(
            {
                "data": data,
                "win": win,
                "eid": env,
                "layout": _scrub_dict(layout),
                "opts": opts,
            }
        )

    @pytorch_wrap
    def violin(self, X, win=None, env=None, opts=None):
        """
        This function draws violin plots of the specified data. It takes
        input `N` or `NxM` tensor `X` that specifies the `N` data values
        of which to construct the `M` violin plots.
        PyTorch `Tensor` and `nn.Parameter` inputs are accepted (detached
        and moved to CPU automatically), and masked entries in a NumPy
        masked array are excluded from each violin.

        The following plot-specific `opts` are currently supported:

        - `opts.legend` : labels for each of the columns in `X`
        - `opts.showbox` : overlay a mini box plot inside the violin
                                  (`bool` and default = `True`)
        - `opts.showmeanline` : overlay the mean line (`bool` and default = `True`)
        - `opts.points` : which raw points to show alongside the violin
                                  One of `all`, `outliers`,
                                  `suspectedoutliers`, or `False`
                                  (default = `False`)
        - `opts.jitter` : amount of jitter applied to displayed points
                                  (`float` in `[0, 1]`, default = `0.3`)
        - `opts.orientation` : `v` for vertical and `h` for horizontal
                                  violins
        - `opts.bandwidth` : bandwidth of the kernel density estimate
                                  `None` lets Plotly choose automatically
        - `opts.side` : which side of the centre line to draw.
                                  One of `both` , `positive`,
                                  or `negative`
        """

        # Strip matrix semantics so each column yields a flat sample list.
        X = np.ma.array(np.asarray(X), mask=np.ma.getmask(X), copy=False)
        if X.size == 1:
            X = X.reshape(1)
        elif X.ndim > 2:
            X = np.squeeze(X)
        assert X.ndim == 1 or X.ndim == 2, "X should be one or two-dimensional"
        if X.ndim == 1:
            X = X[:, None]

        opts = _column_legend_opts(opts)
        _title2str(opts)
        _assert_opts(opts)

        if opts.get("legend") is not None:
            assert (
                len(opts["legend"]) == X.shape[1]
            ), "number of legend labels must match number of columns in X"

        showbox = opts.get("showbox", True)
        showmeanline = opts.get("showmeanline", True)
        points = opts.get("points", False)
        jitter = opts.get("jitter", 0.3)
        orientation = opts.get("orientation", "v")
        bandwidth = opts.get("bandwidth", None)
        side = opts.get("side", "both")

        assert orientation in (
            "v",
            "h",
        ), "opts.orientation must be 'v' (vertical) or 'h' (horizontal)"
        assert side in (
            "both",
            "positive",
            "negative",
        ), "opts.side must be one of 'both', 'positive', or 'negative'"
        assert points in ("all", "outliers", "suspectedoutliers", False), (
            "opts.points must be one of 'all', 'outliers', "
            "'suspectedoutliers', or False"
        )
        if jitter is not None and not (_is_finite_real(jitter) and 0 <= jitter <= 1):
            raise AssertionError("opts.jitter must be a float between 0 and 1")
        if bandwidth is not None and not (_is_finite_real(bandwidth) and bandwidth > 0):
            raise AssertionError("opts.bandwidth must be a positive number")

        data = []
        for k in range(X.shape[1]):
            col_data = X[:, k].compressed().tolist()
            label = (
                opts["legend"][k]
                if opts.get("legend") is not None
                else "column " + str(k)
            )

            trace = {
                "type": "violin",
                "name": label,
                "box": {"visible": showbox},
                "meanline": {"visible": showmeanline},
                "points": points,
                "side": side,
            }
            if jitter is not None:
                trace["jitter"] = jitter

            if orientation == "v":
                trace["y"] = col_data
            else:
                trace["x"] = col_data
                trace["orientation"] = "h"

            if bandwidth is not None:
                trace["bandwidth"] = bandwidth

            if opts.get("opacity") is not None:
                trace["opacity"] = opts["opacity"]

            data.append(trace)

        return self._send(
            {
                "data": data,
                "win": win,
                "eid": env,
                "layout": _opts2layout(opts),
                "opts": opts,
            }
        )

    def html_table(self, data, headers=None, win=None, env=None, opts=None):
        """
        This function renders structured data as a styled HTML table.

        - `data`: a 2D `list`/`tuple` of row data (each row a `list`,
           `tuple`, 1-D numpy array, or 1-D torch tensor), a 2D numpy
           array or torch tensor, or a list of `dict`s (in which case
           `headers` is derived from the first dict's keys unless
           explicitly given). In case of an empty list, a table with
           only headers will be rendered.
        - `headers`: a `list`/`tuple`/1D numpy array/1D torch tensor of
           column header names (`string` or any type convertible to
           `string`). Required unless `data` is a list of dicts.

        The following `opts` are supported:

        - `opts.title`: title for the window (`string`; optional)
        """
        opts = {} if opts is None else opts
        _title2str(opts)
        _assert_opts(opts)

        headers, data = _normalize_table_data(data, headers)

        style = """
            <style>
            .visdom-table {
                font-family: monospace;
                border-collapse: collapse;
                width: 100%;
            }
            .visdom-table th {
                background-color: #2196F3;
                color: white;
                padding: 8px 12px;
                text-align: left;
            }
            .visdom-table td {
                padding: 6px 12px;
                border-bottom: 1px solid #ddd;
            }
            .visdom-table tr:nth-child(even) td {
                background-color: #f2f2f2;
            }
            .visdom-table tr:nth-child(odd) td {
                background-color: #ffffff;
            }
            .visdom-table tr:hover td {
                background-color: #ddeeff;
            }
            </style>
        """

        header_html = "".join("<th>%s</th>" % html.escape(str(h)) for h in headers)
        rows_html = "".join(
            "<tr>%s</tr>"
            % "".join("<td>%s</td>" % html.escape(str(cell)) for cell in row)
            for row in data
        )

        table_html = (
            "%s<table class='visdom-table'>"
            "<thead><tr>%s</tr></thead>"
            "<tbody>%s</tbody>"
            "</table>"
        ) % (style, header_html, rows_html)

        return self.text(text=table_html, win=win, env=env, opts=opts)

    def table(self, data, headers=None, win=None, env=None, opts=None):
        """
        Renders a native, structured, editable table pane.

        - `data`: a 2D list of rows (list of lists, tuples, 1-D numpy
           arrays, or 1-D torch tensors), a 2D numpy array or torch
           tensor, OR a list of dicts (in which case `headers` is
           derived from the first dict's keys unless explicitly given).
        - `headers`: list, tuple, 1-D numpy array, or 1-D torch tensor
           of column names. Required if `data` rows are plain
           lists/tuples; optional (and used to reorder/filter columns)
           if `data` is a list of dicts.

        The following `opts` are supported:

        - `opts.title`: title for the window (`string`; optional)
        - `opts.editable`: whether cells/rows/columns can be edited by
           anyone viewing the pane (`bool`; default `True`). Set to
           `False` for a read-only display table (e.g. a live
           leaderboard).
        """
        opts = {} if opts is None else dict(opts)
        _title2str(opts)
        _assert_opts(opts)
        opts.setdefault("editable", True)

        headers, rows = _normalize_table_data(data, headers)

        content = {"headers": headers, "rows": rows}

        return self._send(
            {
                "data": [{"content": content, "type": "table"}],
                "win": win,
                "eid": env,
                "opts": opts,
            },
            endpoint="events",
        )
