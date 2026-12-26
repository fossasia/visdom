#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Handler that builds the hyper-parameter pane.

``/experiments/hparams`` selects experiments, flattens them into the records
matrix the pane renders from, and registers an ``hparams`` window with that
content — so the ``Visdom.hparams`` client is a thin call to this endpoint
rather than gathering, flattening and creating the window itself. It reads
through the server's ``DataStore`` (:class:`ExperimentStore` over
``handler.storage``), so it stays backend-agnostic. Those reads -- a query reads
the metadata of every stored environment -- run on the storage worker, over a
snapshot of the experiments the server is holding in memory: the loop names
those blobs rather than copying them, so handing the selection over is cheap
however much the server holds.

The window is registered like any other pane (:func:`register_window`): written
into the env state and broadcast to connected clients, so it appears live and is
also served on the next env load; the environment is saved as soon as the pane
exists, so a pane survives a server crash without waiting for an explicit save.
That save goes through ``save_env_off_loop`` as well; only the window itself is
registered on the loop.
``/experiments/hparams/update`` is the matching write path for an existing pane
— replace its selection or re-run the stored one — since the generic
``/update`` endpoint only understands plot-shaped windows. It reads and saves
off the loop the same way.

That update path is also how a pane refreshes itself: :func:`make_live_queue`
builds the queue that logging a run feeds, and drains it back into this module's
own update handler, so a live refresh and a hand-written one are the same code.
A drain is a coroutine on the server's loop that awaits each rebuild in turn.
"""

import logging
from collections.abc import Mapping

import tornado.web

from visdom.experiments import (
    DEFAULT_DEBOUNCE_SECONDS,
    DEFAULT_SORT_FIELD,
    METADATA_KEY,
    ExperimentStore,
    LiveUpdateQueue,
    QueryParseError,
    flatten_experiments,
    resolve_targets,
)
from visdom.server.handlers.base_handlers import BaseHandler
from visdom.server.handlers.web_handlers import (
    ExperimentSearchHandler,
    _decode_json_body,
)
from visdom.utils.server_utils import (
    LazyEnvData,
    check_auth,
    ensure_env_loaded,
    ensure_env_present,
    env_is_deleting,
    extract_eid,
    hold_envs,
    register_window,
    check_readonly_message,
    run_on_storage_executor,
    save_env_off_loop,
    watch_env_deletes,
    window,
)

READONLY_MESSAGE = "Experiment writes are disabled while the server is in readonly mode"

VALID_MODES = ("query", "env_ids", "both")
DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 1000


def _page_spec(spec, args):
    """Keep pagination options on the saved selection only when supplied."""
    page = dict(spec)
    for key in ("offset", "limit"):
        if key in args:
            page[key] = args[key]
    offset = page.get("offset", 0)
    limit = page.get("limit", DEFAULT_PAGE_SIZE)
    if type(offset) is not int or offset < 0:
        raise tornado.web.HTTPError(400, reason="offset must be a non-negative integer")
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE_SIZE:
        raise tornado.web.HTTPError(
            400, reason=f"limit must be an integer from 1 to {MAX_PAGE_SIZE}"
        )
    ExperimentSearchHandler._require_window(offset, limit)
    return page


#: How many unknown ids a 404 names before it summarizes the rest.
UNKNOWN_IDS_SHOWN = 5


def _reason(text):
    """Return ``text`` as a reason phrase that is safe to put on the status line.

    Reason phrases are latin-1 encoded by Tornado and cannot span lines, so
    anything built from the request body — an env id, a query — is escaped to
    ASCII and flattened onto one line first. A run named with an emoji should
    come back as the 404 it is rather than a 500 from the error path itself.
    """
    return " ".join(text.split()).encode("ascii", "backslashreplace").decode("ascii")


def _unknown_env_ids(unknown):
    """Return the 404 naming the ``env_ids`` that have no experiment."""
    named = ", ".join("'{0}'".format(env_id) for env_id in unknown[:UNKNOWN_IDS_SHOWN])
    if len(unknown) > UNKNOWN_IDS_SHOWN:
        named += " (and {0} more)".format(len(unknown) - UNKNOWN_IDS_SHOWN)
    return tornado.web.HTTPError(
        404, reason=_reason("no experiment for env_ids: {0}".format(named))
    )


# ---- Pane selection, as it runs on the storage worker ---- #


def _resident_experiments(state, env_ids=None):
    """Name what a selection reads from the envs the server holds in memory.

    Taken on the loop and handed to the storage worker, which must never read
    ``state`` itself: the loop goes on editing those envs for as long as the
    worker runs. Only the experiment blob is named, since it is all a selection
    reads. A materialised env with no blob is kept, as an empty env, because in
    memory it has no experiment and its file must not be asked instead; an env
    never read off disk is left out, because its file is current and the worker
    reads that.

    The blob is handed over as it stands rather than copied. Deep-copying every
    resident experiment here put the whole of the server's metadata through
    ``copy.deepcopy`` on the loop before any of the reads could leave it --
    work that grows with how much the server holds, which is exactly what this
    endpoint moved off the loop. Passing the object is safe because a blob is
    never edited in place once it is stored: :class:`ExperimentStore` writes one
    by rebinding ``env["experiment"]`` to a freshly built ``to_dict``, and
    ``retarget_experiment`` only ever rewrites one belonging to an env that was
    just deep-copied. That rebound dict is shallow, so it can share the metric
    series of the blob it replaced; the series is append-only and copied before
    it is appended to (:class:`~visdom.experiments.models.LazyMetricList`), so a
    list reachable from a stored blob never grows underneath a reader either.
    The worker therefore reads a blob the loop can replace but cannot alter, so
    the most it can see is a slightly older experiment.

    ``env_ids`` bounds the walk to the ids a selection can reach: an
    ``env_ids`` spec names its destinations up front, so there is no reason to
    visit every env the server holds. A query has to be offered all of them,
    since it is the scan that decides which ones match.
    """
    if env_ids is None:
        items = state.items()
    else:
        items = [(eid, state[eid]) for eid in dict.fromkeys(env_ids) if eid in state]
    resident = {}
    for eid, env in items:
        if isinstance(env, LazyEnvData) and not env.is_loaded:
            continue
        blob = env.get(METADATA_KEY)
        resident[eid] = {METADATA_KEY: blob} if isinstance(blob, dict) else {}
    return resident


def _select_hparams(store, spec, resident):
    """Select the runs ``spec`` names and flatten them into pane content.

    Runs on the storage worker. Every experiment comes off disk except those in
    ``resident``, the loop's view of the envs the server is holding, which win
    over their files exactly as the live envs did when the selection ran on the
    loop. It takes the ``DataStore`` and that view rather than the handler, so
    the worker never looks at state the loop may be editing underneath it, and
    it flattens on the way out, so what crosses back is the content itself.
    """
    experiments, total = ExperimentHparamsHandler._select(
        ExperimentStore(store, env_provider=resident.get), spec
    )
    content = flatten_experiments([experiment.to_dict() for experiment in experiments])
    offset = spec.get("offset", 0)
    limit = spec.get("limit", DEFAULT_PAGE_SIZE)
    if offset or total > limit or spec.get("page_request"):
        content["page"] = {"offset": offset, "limit": limit, "total": total}
    return content


def _validated_eid(args):
    """Return the eid a request names, or ``main`` when it names none.

    ``extract_eid`` hands whatever it finds to ``escape_eid``, which is written
    for strings; an ``eid`` of any other type used to escape as the
    ``AttributeError`` it raised and a 500 rather than a request the client
    could read. ``None`` stays the default env, which is what the Python client
    sends whenever the caller did not name one.
    """
    eid = args.get("eid")
    if eid is not None and not isinstance(eid, str):
        raise tornado.web.HTTPError(400, reason="'eid' must be a string")
    return extract_eid(args)


def _validated_opts(args):
    """Return the opts a request carries, or ``None`` when it carries none.

    Opts are merged into the pane with ``dict`` and ``update``, which are
    written for mappings; anything else a JSON body can carry under ``opts`` --
    a number, a list, a string -- used to escape as the ``TypeError`` it raised
    and a 500, on the update route only after the pane had already been
    rebuilt. ``None`` is what a request without pane options sends.
    """
    opts = args.get("opts")
    if opts is not None and not isinstance(opts, Mapping):
        raise tornado.web.HTTPError(400, reason="'opts' must be an object")
    return opts


def _validated_data(args):
    """Refuse a ``data`` a hparams request has no use for.

    Neither hparams route reads ``data`` -- the pane's content is built from
    the selection, so the field is dead weight in a body -- but a body still
    carrying one deserves the same answer every other unread shape gets rather
    than passing quietly. Omitted is the one shape that stays fine: it is what
    the client sends. An object is accepted and ignored exactly as before, and
    anything else a body supplies under the name -- ``null`` included, which is
    supplied, not omitted -- is a 400 naming the field, so the field cannot
    look meaningful where the route ignores it.
    """
    if "data" not in args:
        return None
    data = args["data"]
    if not isinstance(data, Mapping):
        raise tornado.web.HTTPError(400, reason="'data' must be an object")
    return data


def _is_number(value):
    """Whether ``value`` is a JSON number, which names a window beside strings.

    ``window()`` files a pane under ``str(win)``, and the client's docstring
    says ``win`` behaves as it does for the plotting methods, where a number
    has always been accepted and stringified -- ``42`` registers the pane
    ``"42"``. ``bool`` is an ``int`` to Python but is never a window id: a
    body that sends one under ``win`` misnamed a field, not a pane.
    """
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class ExperimentHparamsHandler(BaseHandler):
    """POST ``/experiments/hparams`` — select experiments and open the pane.

    The JSON body selects which runs to show and how:

    * ``query`` — filter with the syntax of :mod:`~visdom.experiments.query`
      (``"lr < 0.01 AND acc > 90"``).
    * ``env_ids`` — an explicit list of environments, kept in the order given.
      Every id must have an experiment; one that does not is a 404 naming it,
      like ``/experiments/compare``, since a mistyped id dropped from the
      selection would open a pane quietly missing a run that was asked for.
    * ``mode`` — ``"query"``, ``"env_ids"`` or ``"both"``; when omitted it is
      inferred from which of ``query``/``env_ids`` were supplied. Each mode
      rejects the argument it does not accept, and with neither supplied there is
      nothing to select (400). A blank query counts as no query.

    ``win``/``eid``/``opts`` behave as for any other window. The selected runs
    are flattened (:func:`~visdom.experiments.flatten_experiments`) into the
    window content and registered as a window (env state + broadcast); the reply
    is the created window id.

    The selection is read on the storage worker, so the loop keeps serving
    while it runs; the env the pane lands in is read before that and
    materialised once it is back. A destination that changed in the meantime
    -- deleted, deleted and recreated, or with a delete still on its way to
    disk -- answers 400 rather than coming back as a new env holding the pane:
    registering a window files its env under ``state`` and the save behind it
    writes the file. An env that was never there to begin with is still
    created, exactly as registering a window in an unknown env has always
    done.

    Creating the pane writes a window into the env, so the endpoint is rejected
    with 403 while the server runs in readonly mode.
    """

    @staticmethod
    def _resolve_spec(query, env_ids, mode):
        """Validate a selection and return it as the spec stored on the window.

        The spec — ``{"query", "env_ids", "mode"}`` with the mode resolved and
        ``env_ids`` de-duplicated in caller order — is plain JSON data: it is
        written onto the window dict, persists with the environment, and is what
        a later bare ``/experiments/hparams/update`` replays. Invalid argument
        combinations raise ``HTTPError(400)``.
        """
        if mode is not None and mode not in VALID_MODES:
            raise tornado.web.HTTPError(
                400, reason="mode must be one of {0}".format(VALID_MODES)
            )
        if query is not None and not isinstance(query, str):
            raise tornado.web.HTTPError(400, reason="'query' must be a string")
        if env_ids is not None:
            if not isinstance(env_ids, list):
                raise tornado.web.HTTPError(
                    400, reason="'env_ids' must be a list of ids"
                )
            if not all(isinstance(env_id, str) for env_id in env_ids):
                raise tornado.web.HTTPError(
                    400, reason="'env_ids' must contain strings"
                )

        has_query = isinstance(query, str) and query.strip() != ""
        has_env_ids = env_ids is not None and len(env_ids) > 0

        if mode is None:
            if has_query and has_env_ids:
                mode = "both"
            elif has_query:
                mode = "query"
            elif has_env_ids:
                mode = "env_ids"
            else:
                raise tornado.web.HTTPError(
                    400, reason="a query, env_ids, or both is required"
                )
        elif mode == "query":
            if not has_query:
                raise tornado.web.HTTPError(
                    400, reason="mode='query' requires a non-empty query"
                )
            if env_ids is not None:
                raise tornado.web.HTTPError(
                    400, reason="mode='query' does not accept env_ids"
                )
        elif mode == "env_ids":
            if query is not None:
                raise tornado.web.HTTPError(
                    400, reason="mode='env_ids' does not accept a query"
                )
            if not has_env_ids:
                raise tornado.web.HTTPError(
                    400, reason="mode='env_ids' requires a non-empty env_ids"
                )
        else:
            if not has_query:
                raise tornado.web.HTTPError(
                    400, reason="mode='both' requires a non-empty query"
                )
            if not has_env_ids:
                raise tornado.web.HTTPError(
                    400, reason="mode='both' requires a non-empty env_ids"
                )

        return {
            "query": query if has_query else None,
            "env_ids": (
                list(dict.fromkeys(env_ids)) if mode in ("env_ids", "both") else None
            ),
            "mode": mode,
        }

    @staticmethod
    def _select(store, spec):
        """Fetch the experiments a resolved spec names.

        Search the whole store or the named runs in caller order. A
        malformed query raises ``HTTPError(400)``; ids that name no experiment
        at all raise ``HTTPError(404)``. Under ``both`` that is only the ids
        with no experiment behind them — one that exists but does not match the
        query is filtered out as the query asked.
        """
        wanted = spec.get("env_ids")

        def named_runs():
            # Validate even the IDs outside the requested page. A missing run
            # is an error, not a run silently dropped by the query.
            unknown = []
            for env_id in wanted:
                experiment = store.get_experiment(env_id)
                if experiment is None:
                    unknown.append(env_id)
                else:
                    yield experiment
            if unknown:
                raise _unknown_env_ids(unknown)

        default_sort = DEFAULT_SORT_FIELD if wanted is None else None
        try:
            return store.search_page(
                query=spec.get("query"),
                experiments=named_runs() if wanted is not None else None,
                sort_by=spec.get("sort_by", default_sort),
                descending=spec.get("descending", True),
                offset=spec.get("offset", 0),
                limit=spec.get("limit", DEFAULT_PAGE_SIZE),
            )
        except QueryParseError as e:
            raise tornado.web.HTTPError(400, reason=_reason(str(e)))

    @staticmethod
    async def _build_content_off_loop(handler, spec):
        """Select the runs ``spec`` names and flatten them into pane content.

        The reads run on the storage worker: a query selection reads the
        metadata of every environment the store knows, and an ``env_ids`` one a
        file per id; on the loop, either would stall every other request for
        the whole of it.

        The snapshot the worker reads resident envs from is narrowed to match:
        an ``env_ids`` selection only ever asks for the ids it names, so only
        those are named in it.
        """
        wanted = spec["env_ids"]
        return await run_on_storage_executor(
            handler,
            _select_hparams,
            handler.storage,
            spec,
            _resident_experiments(handler.state, wanted),
        )

    @staticmethod
    async def wrap_func(handler, args):
        spec = ExperimentHparamsHandler._resolve_spec(
            args.get("query"), args.get("env_ids"), args.get("mode")
        )
        spec = _page_spec(spec, args)
        eid = _validated_eid(args)
        win = args.get("win")
        # The pane is filed under ``str(win)`` whatever the id arrives as, and
        # the client takes ``win`` here as it does for the plotting methods,
        # where a number has always been accepted and stringified -- so one
        # keeps working here too: ``42`` registers the pane the reply names,
        # ``"42"``. What can never address a pane -- a list, a dict, a bool,
        # an empty string -- is refused: it would register a pane no later
        # request could ever name again, the update route taking ids by the
        # string they are filed under.
        if win is not None and not ((isinstance(win, str) and win) or _is_number(win)):
            raise tornado.web.HTTPError(
                400, reason="'win' must be a non-empty string or a number"
            )
        opts = _validated_opts(args)
        _validated_data(args)
        # read before the first await, to be compared against once the last
        # one is done: the env the pane lands in has to still be the env this
        # request started with. A delete that lands while the selection is on
        # the worker leaves nothing under the id, and a delete followed by a
        # recreate leaves a different env entirely -- registering the window
        # into either one puts the pane somewhere the caller never asked for,
        # and saves it there. ``None`` means ``state`` held nothing under the
        # id, which is not the same as there being nothing to go stale: the
        # env may exist as a file the server has never materialised, and the
        # delete of one of those is caught by the watch rather than by this.
        destination = handler.state.get(eid)

        # the watch covers the delete this would otherwise miss: the one that
        # is over before the check runs. ``env_is_deleting`` answers only while
        # the worker still has it, so a selection that takes longer is told
        # nothing when it resumes -- and with the env known only by its file
        # there is no ``state`` entry to have changed identity either, so the
        # window would be registered into a fresh env and saved, which is the
        # deleted env back on disk carrying a pane. The two are asked together
        # below: one for a delete that has landed, one for a delete still on
        # its way.
        with watch_env_deletes(handler, eid) as deleted_meanwhile:
            content = await ExperimentHparamsHandler._build_content_off_loop(
                handler, spec
            )

            # the pane lands in an env the server may know only by its file,
            # and registering a window reads that env; bringing it in first
            # keeps the read on the worker -- ``ensure_env_present`` rather
            # than ``ensure_env_loaded`` because an env the server has never
            # materialised is exactly that case, and priming only what
            # ``state`` already tracks would leave ``register_window`` to file
            # an empty env over a file full of windows. Nothing awaits between
            # here and the snapshot the save takes, so the window saved is the
            # window registered.
            await ensure_env_present(handler, eid)
            if (
                deleted_meanwhile.deleted
                or env_is_deleting(handler, eid)
                or (
                    destination is not None
                    and handler.state.get(eid) is not destination
                )
            ):
                # the eid stays out of the reason: it is echoed on the status
                # line, which is latin-1 only, and eids are free-form unicode.
                raise tornado.web.HTTPError(
                    400, reason="env the pane targets changed while it was built"
                )
            opts = dict(opts or {})
            opts.setdefault("title", "Hyperparameters")
            p = window(
                {
                    "data": [{"content": content, "type": "hparams"}],
                    "win": win,
                    "opts": opts,
                }
            )
            p["hparams"] = spec
            register_window(handler, p, eid)
            await save_env_off_loop(handler, eid)

    @check_auth
    @check_readonly_message(READONLY_MESSAGE)
    async def post(self):
        args = _decode_json_body(self.request.body)
        await self.wrap_func(self, args)


class ExperimentHparamsPageHandler(BaseHandler):
    """Read a page without moving, saving or broadcasting the shared pane."""

    @check_auth
    async def post(self):
        args = _decode_json_body(self.request.body)
        eid = _validated_eid(args)
        win = args.get("win")
        if not isinstance(win, str) or not win:
            raise tornado.web.HTTPError(400, reason="'win' is required")
        await ensure_env_loaded(self, eid)
        lookup = ExperimentHparamsUpdateHandler._hparams_window
        pane = lookup(self, eid, win)
        saved = pane.get("hparams")
        if not isinstance(saved, dict):
            raise tornado.web.HTTPError(400, reason="window has no stored selection")

        # The browser chooses a page and ordering, never a replacement query.
        spec = ExperimentHparamsHandler._resolve_spec(
            saved.get("query"), saved.get("env_ids"), saved.get("mode")
        )
        spec["limit"] = saved.get("limit", DEFAULT_PAGE_SIZE)
        spec = _page_spec(spec, args)
        spec["page_request"] = True
        if "sort_by" in args:
            sort_by = args["sort_by"]
            if not isinstance(sort_by, str) or not sort_by:
                raise tornado.web.HTTPError(400, reason="sort_by must be a field name")
            spec["sort_by"] = sort_by
        if "descending" in args:
            if not isinstance(args["descending"], bool):
                raise tornado.web.HTTPError(400, reason="descending must be boolean")
            spec["descending"] = args["descending"]

        with hold_envs(self, [eid]):
            content = await ExperimentHparamsHandler._build_content_off_loop(self, spec)
        if lookup(self, eid, win) is not pane:
            raise tornado.web.HTTPError(409, reason="window changed while loading page")
        self.write_json(content)


class ExperimentHparamsUpdateHandler(BaseHandler):
    """POST ``/experiments/hparams/update`` — change or refresh an hparams pane.

    ``/update`` cannot touch an hparams window: it is gated on plot-shaped
    content, and an hparams window holds a records matrix instead. This is the
    dedicated write path for those panes, and it is *only* that — the target
    ``win`` must name an existing window of type ``hparams`` (404 when the env
    or window is unknown, 400 for any other window type).

    With ``query``/``env_ids``/``mode`` in the body the pane's selection is
    replaced, under exactly the rules of ``/experiments/hparams``. With none of
    them the selection stored on the window is re-run — a manual refresh that
    picks up runs logged since the pane was built (400 if the window predates
    stored selections). ``opts`` may override title/size; absent opts keep the
    window's current ones.

    The rebuilt window keeps its id (and so its position) but carries a fresh
    ``contentID``, which is what the client re-renders on; it is written into
    the env state, broadcast to that env's subscribers, and the env is saved so
    disk reflects the update immediately.

    The refresh case is what a live update is, so :func:`make_live_queue` drives
    :meth:`wrap_func` directly rather than growing a second rebuild path.

    The selection is read on the storage worker, exactly as on create, and the
    env is saved through ``save_env_off_loop``. The window is checked again once
    that read is back, because the loop kept serving requests while it ran: an
    env deleted or a window closed or retyped in the meantime answers as it
    would have up front, and a rebuild that would undo a newer one is dropped
    rather than written: the pane has since been rebuilt when its ``contentID``
    has moved, which editing the window in place does not do. A refresh is held
    to that the same way an explicit update is -- it replays the selection the
    pane stores, so a newer rebuild of the same selection leaves nothing but
    the ``contentID`` to tell them apart. Either way the reply is still the
    window id: the pane the caller asked about is there, carrying content at
    least as new as the content this request built.

    That write reaches disk, so the endpoint is rejected with 403 while the
    server runs in readonly mode.
    """

    @staticmethod
    def _hparams_window(handler, eid, win):
        """Return the hparams window ``win`` in env ``eid``, or raise.

        404 when the env or the window is unknown, 400 when the window is some
        other type.
        """
        env = handler.state.get(eid)
        if env is None:
            raise tornado.web.HTTPError(404, reason="unknown env {0!r}".format(eid))
        existing = env["jsons"].get(win)
        if existing is None:
            raise tornado.web.HTTPError(
                404, reason="no window {0!r} in env {1!r}".format(win, eid)
            )
        if existing.get("type") != "hparams":
            raise tornado.web.HTTPError(
                400, reason="window {0!r} is not an hparams window".format(win)
            )
        return existing

    @staticmethod
    async def wrap_func(handler, args):
        win = args.get("win")
        if not isinstance(win, str) or not win:
            raise tornado.web.HTTPError(400, reason="'win' is required")

        eid = _validated_eid(args)
        opts_override = _validated_opts(args)
        # ``data`` is as dead here as on the create route -- the rebuilt content
        # is built from the selection -- so a body that sends one that is not an
        # object gets the same 400 naming the field, before anything is read.
        _validated_data(args)
        # the pane's env may be known only by its file; reading its windows
        # would load that file on the loop.
        await ensure_env_loaded(handler, eid)
        existing = ExperimentHparamsUpdateHandler._hparams_window(handler, eid, win)

        has_selection = any(
            args.get(key) is not None for key in ("query", "env_ids", "mode")
        )
        if has_selection:
            spec = ExperimentHparamsHandler._resolve_spec(
                args.get("query"), args.get("env_ids"), args.get("mode")
            )
        else:
            spec = existing.get("hparams")
            if not isinstance(spec, dict):
                raise tornado.web.HTTPError(
                    400,
                    reason="window {0!r} has no stored selection; "
                    "pass a query and/or env_ids".format(win),
                )

        spec = _page_spec(spec, args)
        rebuilt_from = existing.get("contentID")
        with hold_envs(handler, [eid]):
            content = await ExperimentHparamsHandler._build_content_off_loop(
                handler, spec
            )

        # the loop kept serving while the selection was read, so the pane may be
        # gone, retyped, or rebuilt by another update since it was looked up.
        existing = ExperimentHparamsUpdateHandler._hparams_window(handler, eid, win)
        if existing.get("contentID") != rebuilt_from:
            # another rebuild landed while this one was reading, so the content
            # on the pane is newer than the content this holds -- every rebuild
            # carries a fresh contentID, which an edit to the window in place
            # does not. Writing this one would put the older content back and
            # queue its snapshot behind the newer save.
            #
            # A refresh is held to this as firmly as an explicit update. It
            # replays the selection stored on the pane, so a newer rebuild that
            # only changed the content leaves the two specs equal and a check
            # on the spec alone waves the stale content through; one that
            # changed the selection too is caught either way. The contentID
            # moves for both.
            handler.write(win)
            return

        opts = {
            "title": existing.get("title", ""),
            "inflate": existing.get("inflate", True),
            "width": existing.get("width"),
            "height": existing.get("height"),
            "comment": existing.get("comment", ""),
        }
        opts.update(opts_override or {})
        p = window(
            {
                "data": [{"content": content, "type": "hparams"}],
                "win": win,
                "version": existing.get("version", 1),
                "opts": opts,
            }
        )
        p["hparams"] = spec
        # nothing awaits between registering and the snapshot the save takes,
        # so the window saved is the window registered.
        register_window(handler, p, eid)
        await save_env_off_loop(handler, eid)

    @check_auth
    @check_readonly_message(READONLY_MESSAGE)
    async def post(self):
        args = _decode_json_body(self.request.body)
        await self.wrap_func(self, args)


class LivePaneWriter:
    """The shared server state, shaped like the handler the window helpers
    expect.

    ``wrap_func`` was written to run without a live request — it takes the
    handler and a plain args dict, and every ``post`` in the server is a decode
    followed by a call to it. The one thing it still assumes is a response:
    :func:`register_window` finishes by writing the window id back to the
    client. A live rebuild has nobody to answer, so that write is dropped here
    and everything else the rebuild touches — ``state``, ``subs``, ``storage``,
    ``mark_dirty`` — is read off the same ``ServerState`` a real handler reaches
    through, so a rebuild can never see staler values than a request does.
    """

    def __init__(self, server_state):
        self._server_state = server_state

    def __getattr__(self, name):
        return getattr(self._server_state, name)

    def write(self, chunk):
        """Swallow the window id ``register_window`` writes to the response."""


def make_live_queue(server_state, delay=DEFAULT_DEBOUNCE_SECONDS):
    """Build the queue that keeps ``server_state``'s hparams panes in step with
    its runs.

    Logging a run marks its environment on this queue; a drain asks
    :func:`~visdom.experiments.live.resolve_targets` which panes that could
    affect, and refreshes each through
    :meth:`ExperimentHparamsUpdateHandler.wrap_func` with args naming only the
    window — the endpoint's "re-run the stored selection" case. Going through
    the handler rather than around it means a live refresh is validated exactly
    like a requested one, and cannot drift from it.

    Those checks reject what a detached rebuild is bound to meet eventually: a
    pane closed or retyped between the mark and the drain. That is an ordinary
    race rather than a fault, so an ``HTTPError`` is logged at debug and the
    remaining panes still update.

    The decorators on ``post`` are deliberately not re-run here. Authorisation
    and the readonly refusal belong to the ``experiments/log`` request that
    triggered this, and it passed both before anything was marked.
    """
    writer = LivePaneWriter(server_state)

    async def rebuild(eid, win_id):
        try:
            await ExperimentHparamsUpdateHandler.wrap_func(
                writer, {"win": win_id, "eid": eid}
            )
        except tornado.web.HTTPError as e:
            logging.debug(
                "skipped live update of hparams window %r in env %r: %s",
                win_id,
                eid,
                e,
            )

    return LiveUpdateQueue(
        resolve=lambda changed: resolve_targets(server_state.state, changed),
        rebuild=rebuild,
        delay=delay,
    )
