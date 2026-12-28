#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Window CRUD over real HTTP: create, exists, read, write, close.

Covers the routes a client touches for the whole life of a pane --
``/events``, ``/win_exists``, ``/win_data``, ``/update`` and ``/close`` --
against a real ``Application``. Pane construction itself is unit-tested in
``unit/window_builder.py``; here we assert what survives the round trip
through the server's state.

The same five routes are also the ones a plotting client hits in a loop, so
the second half of this file exercises them against an environment that is
still on disk. Each used to reach into ``handler.state[eid]`` and run a whole
``load_env`` inline, with every other connection waiting on that read; they are
coroutines now and prime the environment through the storage executor first.
The proof is which thread the read lands on, so ``ThreadRecordingStore``
remembers it -- a correct answer proves nothing on its own, because the
blocking version returned the same body, just later and at everyone else's
expense.
"""

import inspect
import json
import threading
import unittest
from unittest import mock

import numpy as np
import pytest

import visdom
from visdom.data_model.json_store import JSONStore
from visdom.server.handlers.web_handlers import (
    CloseHandler,
    DataHandler,
    ExistsHandler,
    PostHandler,
    UpdateHandler,
)
from visdom.utils.server_utils import LazyEnvData
from visdom.utils.shared_utils import trace_identity

from testutils.fakes import SpyStore
from testutils.http import VisdomHTTPTestCase
from testutils.payloads import env_payload

pytestmark = pytest.mark.integration


class TestWindowCreate(VisdomHTTPTestCase):
    def test_create_returns_nonempty_id(self):
        self.assertTrue(len(self.create_text_window()) > 0)

    def test_auto_generated_id_is_prefixed(self):
        self.assertTrue(self.create_text_window().startswith("window_"))

    def test_supplied_id_is_used_verbatim(self):
        self.assertEqual(self.create_text_window(win="my_id"), "my_id")


class TestWindowExists(VisdomHTTPTestCase):
    def test_window_exists_after_creation(self):
        self.assertTrue(self.win_exists(self.create_text_window()))

    def test_window_does_not_exist_when_never_created(self):
        self.assertFalse(self.win_exists("no_such_win"))

    def test_window_does_not_exist_in_another_env(self):
        win = self.create_text_window(eid="env_a")
        self.assertFalse(self.win_exists(win, eid="main"))


class TestWindowRead(VisdomHTTPTestCase):
    def test_read_single_window(self):
        win = self.create_text_window(content="get me")
        self.assertEqual(self.get_win_data(win)["content"], "get me")

    def test_read_every_window_at_once(self):
        first = self.create_text_window(content="first")
        second = self.create_text_window(content="second")
        self.assertEqual(set(self.get_win_data()), {first, second})

    def test_read_all_windows_nonexistent_env_returns_empty_dict(self):
        self.assertEqual(self.get_win_data(eid="nonexistent_env"), {})

    def test_read_specific_window_nonexistent_env_returns_404(self):
        resp = self.post_json("/win_data", {"eid": "nonexistent_env", "win": "w1"})
        self.assertEqual(resp.code, 404)
        self.assertEqual(resp.reason, "environment not found")

    def test_read_nonexistent_env_unicode_eid_returns_404(self):
        resp = self.post_json(
            "/win_data", {"eid": "nonexistent_env_日本語_🚀", "win": "any_win"}
        )
        self.assertEqual(resp.code, 404)
        self.assertEqual(resp.reason, "environment not found")


class TestWindowWrite(VisdomHTTPTestCase):
    def test_window_data_can_be_replaced(self):
        win = self.create_text_window(content="original")
        replacement = {
            "type": "text",
            "content": "replaced",
            "id": win,
            "command": "window",
        }
        resp = self.post_json(
            "/win_data", {"eid": "main", "win": win, "data": json.dumps(replacement)}
        )
        self.assertEqual(resp.code, 200)
        self.assertEqual(self.get_win_data(win)["content"], "replaced")


class TestWindowClose(VisdomHTTPTestCase):
    def test_close_removes_only_the_named_window(self):
        keep = self.create_text_window(content="keep")
        drop = self.create_text_window(content="drop")
        self.assertEqual(self.close_window(drop).code, 200)
        self.assertTrue(self.win_exists(keep))
        self.assertFalse(self.win_exists(drop))

    def test_close_with_no_window_clears_the_env(self):
        self.create_text_window(content="a")
        self.create_text_window(content="b")
        self.close_window(None)
        self.assertEqual(self.get_win_data(), {})

    def test_close_nonexistent_env_is_noop(self):
        resp = self.close_window(win="w1", eid="nonexistent_env")
        self.assertEqual(resp.code, 200)

    def test_close_all_windows_nonexistent_env_is_noop(self):
        resp = self.close_window(win=None, eid="nonexistent_env")
        self.assertEqual(resp.code, 200)

    def test_close_window_in_nonexistent_unicode_env_is_noop(self):
        win = self.create_text_window(content="preserve")
        resp = self.close_window(win=win, eid="nonexistent_env_日本語_🚀")
        self.assertEqual(resp.code, 200)
        self.assertTrue(self.win_exists(win))


class TestCloseWritesUndoOffTheLoop(VisdomHTTPTestCase):
    """``/close`` records the panes it closed without writing on the loop.

    The route became a coroutine with the other hot posts, but the undo entry
    it leaves behind was still written inline: one read and one rewrite of the
    environment's undo file per pane, on the thread serving every other
    request. Closing an environment with a screenful of panes therefore stalled
    the server for as many file writes as it had panes.
    """

    def get_app(self):
        # ``ServerState`` keeps its own reference to the store, so the spy has
        # to be what the application builds for itself.
        with mock.patch("visdom.server.app.JSONStore", SpyStore):
            app = super().get_app()
        self.spy = app.storage
        return app

    def setUp(self):
        super().setUp()
        for win in ("win_0", "win_1", "win_2"):
            self.create_text_window(win=win)
        self.spy.threads.clear()

    def threads_for(self, method):
        return [name for called, name in self.spy.threads if called == method]

    def assertOnTheStorageWorker(self, *methods):
        """Each of ``methods`` reached the store, and only on the worker."""
        for method in methods:
            ran = self.threads_for(method)
            self.assertTrue(ran, "{0} never reached the store".format(method))
            for name in ran:
                self.assertTrue(name.startswith("visdom-storage"), (method, name))

    def test_the_undo_stack_is_read_and_written_on_the_storage_worker(self):
        self.assertEqual(self.close_window("win_0").code, 200)

        self.assertOnTheStorageWorker("load_undo", "save_undo")

    def test_closing_the_whole_env_writes_the_stack_once(self):
        self.assertEqual(self.close_window(None).code, 200)

        self.assertEqual(self.panes(), {})
        self.assertEqual(len(self.threads_for("save_undo")), 1)
        self.assertOnTheStorageWorker("load_undo", "save_undo")

    def test_every_closed_pane_is_still_recorded_for_undo(self):
        self.close_window(None)

        self.assertEqual(self._app.storage.load_undo("main")[-1][0], "win_2")
        self.assertEqual(len(self._app.storage.load_undo("main")), 3)

    def test_closing_the_whole_env_marks_it_once_per_pane(self):
        """The save counter is what it was when each pane wrote its own entry."""
        before = self._app.dirty_envs["main"]

        self.close_window(None)

        self.assertEqual(self._app.dirty_envs["main"] - before, 3)

    def test_a_pane_that_is_already_gone_writes_no_undo_entry(self):
        self.close_window("win_0")
        self.spy.threads.clear()

        self.assertEqual(self.close_window("win_0").code, 200)

        self.assertEqual(self.threads_for("save_undo"), [])

    def test_the_close_wrap_function_is_a_coroutine(self):
        """It awaits the undo write, so a caller that forgets to await it breaks."""
        self.assertTrue(inspect.iscoroutinefunction(CloseHandler.wrap_func))


class TestUpdateMissingWindow(VisdomHTTPTestCase):
    def test_update_missing_window_is_reported_not_created(self):
        resp = self.update("no_such_win", [{"type": "text", "content": "nope"}])
        self.assertEqual(resp.code, 200)
        self.assertEqual(resp.body.decode(), "win does not exist")
        self.assertFalse(self.win_exists("no_such_win"))

    def test_update_missing_window_with_append_creates_it(self):
        resp = self.update(
            "auto_created", [{"type": "text", "content": "made by append"}], append=True
        )
        self.assertEqual(resp.code, 200)
        self.assertTrue(self.win_exists("auto_created"))


class TestCreateOnAppendLayout(VisdomHTTPTestCase):
    """``layout_create`` styles the window an append had to create.

    An append sends ``layout: {}`` on purpose -- it must never restyle a window
    that already exists -- so the window this branch creates used to come out
    with no layout at all, which is the only reason a client asks
    ``/win_exists`` before every append. ``layout_create`` carries the layout
    the client would have created with, and is read on this branch alone.
    """

    SCATTER = [{"type": "scatter", "x": [1, 2], "y": [3, 4], "name": "t1"}]

    def append_scatter(self, win, **extra):
        return self.update(win, self.SCATTER, append=True, **extra)

    def layout_of(self, win):
        return self.get_win_data(win)["content"]["layout"]

    def test_layout_create_lays_out_the_window_the_append_created(self):
        self.append_scatter("made", layout={}, layout_create={"title": "from create"})
        self.assertEqual(self.layout_of("made"), {"title": "from create"})

    def test_layout_create_leaves_an_existing_window_alone(self):
        """The append contract: a window that is already there is never restyled."""
        win = self.create_window(self.SCATTER, layout={"title": "original"})
        resp = self.append_scatter(win, layout={}, layout_create={"title": "ignored"})
        self.assertEqual(resp.code, 200, resp.body)
        self.assertEqual(self.layout_of(win), {"title": "original"})

    def test_opts_create_names_the_created_pane(self):
        self.update(
            "named",
            self.SCATTER,
            append=True,
            layout={},
            layout_create={"title": {"text": "inner"}},
            opts_create={"title": "t"},
        )
        self.assertEqual(self.get_win_data("named")["title"], "t")

    def test_opts_title_wins_over_opts_create(self):
        self.update(
            "both",
            self.SCATTER,
            append=True,
            layout={},
            opts={"title": "opts"},
            opts_create={"title": "default"},
        )
        self.assertEqual(self.get_win_data("both")["title"], "opts")

    def test_opts_create_keys_never_change_an_existing_pane(self):
        """A client also sends them in opts; for a window that's there they're dropped."""
        win = self.create_window(self.SCATTER, opts={"title": "mine"})
        resp = self.update(
            win,
            self.SCATTER,
            append=True,
            layout={},
            opts={"title": "default", "width": 300},
            opts_create={"title": "default"},
        )
        self.assertEqual(resp.code, 200, resp.body)
        pane = self.get_win_data(win)
        self.assertEqual(pane["title"], "mine")
        self.assertEqual(pane["width"], 300)

    def test_opts_create_must_be_an_object(self):
        resp = self.update("bad", self.SCATTER, append=True, opts_create="t")
        self.assertEqual(resp.code, 400)
        self.assertEqual(resp.reason, "opts_create must be an object")

    def test_a_non_object_layout_create_is_rejected(self):
        resp = self.append_scatter("made", layout={}, layout_create="title")
        self.assertEqual(resp.code, 400)
        self.assertFalse(self.win_exists("made"))


class TestClientCreatesWithoutPreflight(VisdomHTTPTestCase):
    """``use_preflight_checks=False`` builds the same pane the probe would have.

    With the probe on, a missing window turns the call into an ``/events``
    create. With it off, the client sends one ``/update`` with ``append`` and
    trusts the server's create-on-append branch to do that job. The unit tests
    pin the payload; these send it through a real ``Visdom`` to a real server
    with the window genuinely absent and compare what gets created.
    """

    def client(self, use_preflight_checks, server_reads_opts_create=True):
        with (
            mock.patch.object(visdom.Visdom, "_handle_post", return_value=True),
            mock.patch.object(visdom.Visdom, "_start_session_reaper"),
            mock.patch.object(visdom.logger, "warning"),
        ):
            vis = visdom.Visdom(
                use_incoming_socket=False,
                raise_exceptions=True,
                use_preflight_checks=use_preflight_checks,
            )
        vis.requests = []

        def post(url, data=None):
            endpoint = url.rsplit("/", 1)[1]
            vis.requests.append(endpoint)
            if not server_reads_opts_create:
                # What a server from before opts_create sees: it ignores the key.
                body = json.loads(data)
                body.pop("opts_create", None)
                data = json.dumps(body)
            resp = self.fetch("/" + endpoint, method="POST", body=data)
            self.assertEqual(resp.code, 200, resp.body)
            return resp.body.decode()

        vis._handle_post = post
        return vis

    def created_by(self, call, win):
        """Run ``call`` both ways against a missing window; return both panes."""
        panes = {}
        for preflight in (True, False):
            vis = self.client(preflight)
            name = "{}_{}".format(win, "probed" if preflight else "direct")
            self.assertFalse(self.win_exists(name))
            call(vis, name)
            self.assertEqual(
                vis.requests, ["win_exists", "events"] if preflight else ["update"]
            )
            panes[preflight] = self.get_win_data(name)
        return panes[True], panes[False]

    def assertSamePane(self, probed, direct):
        for pane in (probed, direct):
            for per_window in ("id", "contentID", "i"):
                pane.pop(per_window, None)
        self.assertEqual(direct, probed)

    def test_learning_curve_append_creates_the_same_pane(self):
        probed, direct = self.created_by(
            lambda vis, win: vis.learning_curve(
                {"loss": [0.9]}, step=[1], win=win, update="append"
            ),
            "lc",
        )
        self.assertEqual(direct["title"], "Learning Curve")
        layout = direct["content"]["layout"]
        self.assertEqual(layout["title"], {"text": "Learning Curve"})
        self.assertEqual(layout["yaxis"]["title"], {"text": "metric"})
        self.assertSamePane(probed, direct)

    def test_learning_curve_append_after_the_window_closed_creates_the_same_pane(
        self,
    ):
        """The probe saw the window, then it closed: the append still names it."""
        probed, _ = self.created_by(
            lambda vis, win: vis.learning_curve(
                {"loss": [0.9]}, step=[1], win=win, update="append"
            ),
            "lc_gone",
        )
        vis = self.client(True)
        with mock.patch.object(vis, "win_exists", return_value=True):
            vis.learning_curve(
                {"loss": [0.9]}, step=[1], win="lc_gone_raced", update="append"
            )
        raced = self.get_win_data("lc_gone_raced")
        self.assertEqual(raced["title"], "Learning Curve")
        self.assertEqual(raced["content"]["layout"]["xaxis"]["title"], {"text": "step"})
        self.assertSamePane(probed, raced)

    def test_learning_curve_append_names_the_pane_on_a_server_without_opts_create(
        self,
    ):
        vis = self.client(False, server_reads_opts_create=False)
        vis.learning_curve({"loss": [0.9]}, step=[1], win="lc_old", update="append")
        self.assertEqual(vis.requests, ["update"])
        pane = self.get_win_data("lc_old")
        self.assertEqual(pane["title"], "Learning Curve")
        layout = pane["content"]["layout"]
        self.assertEqual(layout["title"], {"text": "Learning Curve"})
        self.assertEqual(layout["xaxis"]["title"], {"text": "step"})
        self.assertEqual(layout["yaxis"]["title"], {"text": "metric"})

    def test_learning_curve_append_without_preflight_keeps_the_pane_title(self):
        vis = self.client(False)
        vis.learning_curve(
            {"loss": [0.9]}, step=[1], win="lc_mine", opts={"title": "Mine"}
        )
        vis.learning_curve({"loss": [0.5]}, step=[2], win="lc_mine", update="append")
        pane = self.get_win_data("lc_mine")
        self.assertEqual(pane["title"], "Mine")
        self.assertEqual(pane["content"]["data"][0]["y"], [0.9, 0.5])

    def test_learning_curve_append_with_a_plotly_title_creates_the_same_pane(self):
        """The layout is titled by layoutopts, the pane by opts, either way."""
        opts = {"layoutopts": {"plotly": {"title": {"text": "Inner plot"}}}}
        probed, direct = self.created_by(
            lambda vis, win: vis.learning_curve(
                {"loss": [0.9]}, step=[1], win=win, update="append", opts=opts
            ),
            "lc_inner",
        )
        self.assertEqual(probed["title"], "Learning Curve")
        self.assertEqual(direct["title"], "Learning Curve")
        self.assertEqual(direct["content"]["layout"]["title"], {"text": "Inner plot"})
        self.assertSamePane(probed, direct)

    def test_image_store_history_creates_an_image_history_pane(self):
        opts = dict(store_history=True, title="frames", caption="c0")
        image = np.zeros((4, 6), dtype=np.uint8)
        probed, direct = self.created_by(
            lambda vis, win: vis.image(image, win=win, opts=dict(opts)), "img"
        )
        self.assertEqual(direct["type"], "image_history")
        self.assertEqual(len(direct["content"]), 1)
        self.assertTrue(direct["content"][0]["src"].startswith("data:image/png"))
        self.assertEqual(direct["content"][0]["caption"], "c0")
        self.assertEqual(direct["selected"], 0)
        self.assertTrue(direct["show_slider"])
        self.assertEqual(direct["title"], "frames")
        self.assertEqual((direct["width"], direct["height"]), (6, 4))
        self.assertSamePane(probed, direct)

    def test_scatter_store_history_creates_a_plot_history_pane(self):
        opts = dict(store_history=True, title="snapshots", xlabel="x")
        points = np.array([[1.0, 2.0], [3.0, 4.0]])
        probed, direct = self.created_by(
            lambda vis, win: vis.scatter(points, win=win, opts=dict(opts)), "hist"
        )
        self.assertEqual(direct["type"], "plot_history")
        self.assertEqual(len(direct["content"]), 1)
        frame = direct["content"][0]
        self.assertEqual(frame["data"][0]["x"], [1.0, 3.0])
        self.assertEqual(frame["data"][0]["y"], [2.0, 4.0])
        self.assertEqual(frame["layout"]["title"], {"text": "snapshots"})
        self.assertEqual(frame["layout"]["xaxis"]["title"], {"text": "x"})
        self.assertEqual(direct["selected"], 0)
        self.assertEqual(direct["title"], "snapshots")
        self.assertSamePane(probed, direct)

    def test_scatter_append_creates_a_laid_out_plot(self):
        opts = dict(title="appended", xlabel="step")
        points = np.array([[0.0, 1.0], [1.0, 2.0]])
        probed, direct = self.created_by(
            lambda vis, win: vis.scatter(
                points, win=win, name="loss", update="append", opts=dict(opts)
            ),
            "app",
        )
        self.assertEqual(direct["type"], "plot")
        traces = direct["content"]["data"]
        self.assertEqual([t["name"] for t in traces], ["loss"])
        self.assertEqual(traces[0]["x"], [0.0, 1.0])
        self.assertEqual(direct["content"]["layout"]["title"], {"text": "appended"})
        self.assertEqual(
            direct["content"]["layout"]["xaxis"]["title"], {"text": "step"}
        )
        self.assertSamePane(probed, direct)

    def test_the_next_frame_appends_to_the_pane_it_created(self):
        vis = self.client(use_preflight_checks=False)
        for shade in (0, 255):
            vis.image(
                np.full((4, 4), shade, dtype=np.uint8),
                win="frames",
                opts=dict(store_history=True),
            )
        self.assertEqual(vis.requests, ["update", "update"])
        pane = self.get_win_data("frames")
        self.assertEqual(pane["type"], "image_history")
        self.assertEqual(len(pane["content"]), 2)
        self.assertNotEqual(pane["content"][0]["src"], pane["content"][1]["src"])

    def test_missing_heatmap_gets_the_same_layout_as_normal_creation(self):
        vis = self.client(use_preflight_checks=False)
        data = np.array([[1.0, 2.0], [3.0, 4.0]])
        opts = dict(title="Heat", xlabel="epoch", ylabel="sample", marginleft=7)
        vis.heatmap(data, win="normal", opts=dict(opts))
        normal = self.get_win_data("normal")["content"]
        self.assertEqual(normal["layout"]["xaxis"]["title"], {"text": "epoch"})
        self.assertEqual(normal["layout"]["yaxis"]["title"], {"text": "sample"})
        self.assertEqual(normal["layout"]["margin"]["l"], 7)

        for update in ("appendRow", "appendColumn", "prependRow", "prependColumn"):
            with self.subTest(update=update):
                self.assertFalse(self.win_exists(update))
                vis.heatmap(data, win=update, update=update, opts=dict(opts))
                self.assertEqual(self.get_win_data(update)["content"], normal)
        self.assertEqual(vis.requests, ["events"] + ["update"] * 4)

    def test_later_appends_keep_the_existing_layout_and_extend_data(self):
        vis = self.client(use_preflight_checks=False)
        data = np.array([[1.0, 2.0], [3.0, 4.0]])
        opts = dict(title="Original", xlabel="epoch", ylabel="sample", marginleft=7)
        for update in ("appendRow", "appendColumn", "prependRow", "prependColumn"):
            for append_created in (False, True):
                with self.subTest(update=update, append_created=append_created):
                    win = "{}_{}".format(update, append_created)
                    vis.heatmap(
                        data,
                        win=win,
                        update=update if append_created else None,
                        opts=dict(opts),
                    )
                    layout = self.get_win_data(win)["content"]["layout"]
                    axis = 0 if update.endswith("Row") else 1
                    extra = np.full((1, 2) if axis == 0 else (2, 1), 5.0)
                    vis.heatmap(
                        extra,
                        win=win,
                        update=update,
                        opts=dict(title="Changed", xlabel="changed", marginleft=99),
                    )
                    content = self.get_win_data(win)["content"]
                    self.assertEqual(content["layout"], layout)
                    pieces = (
                        (extra, data) if update.startswith("prepend") else (data, extra)
                    )
                    self.assertEqual(
                        content["data"][0]["z"],
                        np.concatenate(pieces, axis=axis).tolist(),
                    )

    def test_scatter_updates_apply_new_labels_and_an_explicit_size(self):
        vis = self.client(use_preflight_checks=False)
        points = np.array([[1.0, 2.0], [3.0, 4.0]])
        for update, text, size in (
            ("append", ["", "", "a", "b"], [5, 10, 30, 30]),
            ("replace", ["a", "b"], 30),
        ):
            with self.subTest(update=update):
                vis.scatter(points, win=update, opts=dict(markersize=np.array([5, 10])))
                vis.scatter(
                    points,
                    win=update,
                    update=update,
                    opts=dict(textlabels=["a", "b"], markersize=30),
                )
                trace = self.get_win_data(update)["content"]["data"][0]
                self.assertEqual(trace["mode"], "markers+text")
                self.assertEqual(trace["text"], text)
                self.assertEqual(trace["marker"]["size"], size)

    def test_line_update_without_opts_keeps_the_markers_and_sizes(self):
        vis = self.client(use_preflight_checks=False)
        opts = dict(markers=True, markersize=np.array([5, 10]))
        for update in ("append", "replace"):
            with self.subTest(update=update):
                vis.line([1, 2], [0, 1], win=update, opts=opts)
                vis.line([3, 4], [2, 3], win=update, update=update)
                trace = self.get_win_data(update)["content"]["data"][0]
                self.assertEqual(trace["mode"], "lines+markers")
                self.assertEqual(trace["marker"]["size"][:2], [5, 10])


class TestNamedAppendsWithALegend(VisdomHTTPTestCase):
    client = TestClientCreatesWithoutPreflight.client

    def traces(self, win):
        data = self.get_win_data(win)["content"]["data"]
        return sorted((trace["name"], trace["y"]) for trace in data)

    def test_each_name_appends_to_its_own_trace(self):
        for preflight in (True, False):
            with self.subTest(preflight=preflight):
                vis = self.client(preflight)
                win = "loss_{}".format(preflight)
                opts = dict(title="Loss", legend=["train", "val"])
                for step in range(3):
                    for name, sign in (("val", -1.0), ("train", 1.0)):
                        vis.line(
                            X=np.array([step]),
                            Y=np.array([sign * (step + 1)]),
                            win=win,
                            update="append",
                            name=name,
                            opts=opts,
                        )
                self.assertEqual(
                    self.traces(win),
                    [("train", [1.0, 2.0, 3.0]), ("val", [-1.0, -2.0, -3.0])],
                )
                self.assertEqual(opts, dict(title="Loss", legend=["train", "val"]))
                layout = self.get_win_data(win)["content"]["layout"]
                self.assertTrue(layout.get("showlegend"))

    def test_appends_to_a_plot_created_with_the_legend(self):
        vis = self.client(True)
        opts = dict(legend=["train", "val"])
        vis.line(X=np.array([0]), Y=np.array([[1.0, -1.0]]), win="acc", opts=opts)
        for step in (1, 2):
            vis.line(
                X=np.array([step]),
                Y=np.array([1.0 + step]),
                win="acc",
                update="append",
                name="train",
                opts=opts,
            )
            vis.line(
                X=np.array([step]),
                Y=np.array([-1.0 - step]),
                win="acc",
                update="append",
                name="val",
                opts=opts,
            )
        self.assertEqual(
            self.traces("acc"),
            [("train", [1.0, 2.0, 3.0]), ("val", [-1.0, -2.0, -3.0])],
        )

    def test_alternating_named_appends_stay_on_the_fast_path(self):
        vis = self.client(True)
        sent = []
        post = vis._handle_post

        def record(url, data=None):
            sent.append(json.loads(data))
            return post(url, data)

        vis._handle_post = record
        opts = dict(title="Loss", legend=["train", "val"])
        for step in range(3):
            for name in ("train", "val"):
                vis.line(
                    X=np.array([step]),
                    Y=np.array([float(step)]),
                    win="fast",
                    update="append",
                    name=name,
                    opts=opts,
                )
        updates = [args for args in sent if args.get("append")]
        pane = self.get_win_data("fast")
        for args in updates[-2:]:
            self.assertTrue(UpdateHandler.appendable(pane, args), args["name"])

    def test_a_single_entry_legend_still_renames_the_trace(self):
        vis = self.client(True)
        vis.line(X=np.array([0, 1]), Y=np.array([1.0, 2.0]), win="r", name="first")
        vis.line(
            X=np.array([2]),
            Y=np.array([3.0]),
            win="r",
            update="append",
            name="first",
            opts=dict(legend=["renamed"]),
        )
        # The renamed trace still answers to "first", so the appended point
        # joins it instead of starting a second trace.
        self.assertEqual(self.traces("r"), [("renamed", [1.0, 2.0, 3.0])])

    def test_a_one_entry_legend_labels_one_trace_across_named_appends(self):
        for preflight in (True, False):
            with self.subTest(preflight=preflight):
                vis = self.client(preflight)
                win = "label_{}".format(preflight)
                opts = dict(title="Loss", legend=["Training loss"])
                for epoch in range(5):
                    vis.line(
                        X=np.array([epoch]),
                        Y=np.array([2.0 - 0.5 * epoch]),
                        win=win,
                        update="append",
                        name="train",
                        opts=opts,
                    )
                self.assertEqual(
                    self.traces(win),
                    [("Training loss", [2.0, 1.5, 1.0, 0.5, 0.0])],
                )
                self.assertEqual(opts, dict(title="Loss", legend=["Training loss"]))

                vis.line(X=None, Y=None, win=win, update="remove", name="train")
                self.assertEqual(self.traces(win), [])

    def test_a_name_missing_from_a_positional_legend_gets_its_own_trace(self):
        vis = self.client(True)
        opts = dict(legend=["train", "val"])
        vis.line(
            X=np.array([0, 1]),
            Y=np.column_stack([[1.0, 2.0], [3.0, 4.0]]),
            win="extra",
            opts=opts,
        )
        for step in range(2, 6):
            vis.line(
                X=np.array([step]),
                Y=np.array([float(step)]),
                win="extra",
                update="append",
                name="test",
                opts=opts,
            )
        self.assertEqual(
            self.traces("extra"),
            [
                ("test", [2.0, 3.0, 4.0, 5.0]),
                ("train", [1.0, 2.0]),
                ("val", [3.0, 4.0]),
            ],
        )

    def test_a_name_in_the_legend_keeps_its_name_as_identity(self):
        vis = self.client(True)
        opts = dict(legend=["train", "val"])
        for step in range(2):
            for name in ("train", "val"):
                vis.line(
                    X=np.array([step]),
                    Y=np.array([float(step)]),
                    win="plain",
                    update="append",
                    name=name,
                    opts=opts,
                )
        data = self.get_win_data("plain")["content"]["data"]
        self.assertEqual(
            sorted((trace["name"], trace["x"]) for trace in data),
            [("train", [0.0, 1.0]), ("val", [0.0, 1.0])],
        )
        self.assertFalse(any("_visdom_trace_name" in trace for trace in data))

    def test_traceopts_cannot_override_the_named_trace_identity(self):
        # With a one-entry legend Visdom sets the identity itself; without one
        # the identity is the name. traceopts must not replace either.
        for label, legend in (("Training loss", ["Training loss"]), ("train", None)):
            with self.subTest(legend=legend):
                vis = self.client(True)
                win = "reserved_{}".format(label)
                opts = dict(
                    traceopts={"plotly": {label: {"_visdom_trace_name": "other"}}}
                )
                if legend is not None:
                    opts["legend"] = legend
                for epoch in range(3):
                    vis.line(
                        X=np.array([epoch]),
                        Y=np.array([float(epoch)]),
                        win=win,
                        update="append",
                        name="train",
                        opts=opts,
                    )
                data = self.get_win_data(win)["content"]["data"]
                self.assertEqual(
                    [(trace["name"], trace["x"]) for trace in data],
                    [(label, [0.0, 1.0, 2.0])],
                )
                self.assertEqual(trace_identity(data[0]), "train")

    def test_an_unnamed_legend_update_still_renames_positionally(self):
        vis = self.client(True)
        vis.line(
            X=np.array([0, 1]),
            Y=np.column_stack([[1.0, 2.0], [3.0, 4.0]]),
            win="positional",
            opts=dict(legend=["a", "b"]),
        )
        vis.update_window_opts("positional", dict(legend=["train", "val"]))
        self.assertEqual(
            [
                trace["name"]
                for trace in self.get_win_data("positional")["content"]["data"]
            ],
            ["train", "val"],
        )
        vis.line(
            X=np.array([2]),
            Y=np.array([[5.0, 6.0]]),
            win="positional",
            update="append",
            opts=dict(legend=["first", "second"]),
        )
        self.assertEqual(
            self.traces("positional"),
            [("first", [1.0, 2.0, 5.0]), ("second", [3.0, 4.0, 6.0])],
        )

    def relabelled(self, vis, win):
        """Two traces: ``train`` labelled "Training loss", and ``val``."""
        for name, legend in (("train", ["Training loss"]), ("val", None)):
            vis.line(
                X=np.array([0]),
                Y=np.array([1.0]),
                win=win,
                update="append",
                name=name,
                opts=dict(legend=legend) if legend else {},
            )

    def test_a_positional_rename_is_the_name_later_updates_reach(self):
        vis = self.client(True)
        for update, expected in (
            ("append", [("renamed", [1.0, 2.0, 3.0]), ("val", [1.0])]),
            ("replace", [("renamed", [2.0, 3.0]), ("val", [1.0])]),
            ("remove", [("val", [1.0])]),
        ):
            with self.subTest(update=update):
                self.relabelled(vis, update)
                vis.update_window_opts(update, dict(legend=["renamed", "val"]))
                points = (
                    dict(X=None, Y=None)
                    if update == "remove"
                    else dict(X=np.array([1, 2]), Y=np.array([2.0, 3.0]))
                )
                vis.line(win=update, update=update, name="renamed", **points)
                self.assertEqual(self.traces(update), expected)

    def test_resending_the_same_labels_positionally_keeps_the_identity(self):
        vis = self.client(True)
        self.relabelled(vis, "same")
        vis.update_window_opts("same", dict(legend=["Training loss", "val"]))
        vis.line(
            X=np.array([1]),
            Y=np.array([2.0]),
            win="same",
            update="append",
            name="train",
        )
        self.assertEqual(
            self.traces("same"), [("Training loss", [1.0, 2.0]), ("val", [1.0])]
        )

    def test_a_relabelled_trace_is_reached_next_to_an_unnamed_one(self):
        vis = self.client(True)
        for update, expected in (
            ("append", [(None, [7]), ("Training loss", [1.0, 1.5, 2.0, 3.0])]),
            ("replace", [(None, [7]), ("Training loss", [2.0, 3.0])]),
            ("remove", [(None, [7])]),
        ):
            with self.subTest(update=update):
                win = self.create_window(
                    [
                        {"type": "scatter", "x": [0], "y": [7]},
                        {"type": "scatter", "x": [0], "y": [1.0], "name": "train"},
                    ],
                    win="mixed_" + update,
                )
                vis.line(
                    X=np.array([0.5]),
                    Y=np.array([1.5]),
                    win=win,
                    update="append",
                    name="train",
                    opts=dict(legend=["Training loss"]),
                )
                points = (
                    dict(X=None, Y=None)
                    if update == "remove"
                    else dict(X=np.array([1, 2]), Y=np.array([2.0, 3.0]))
                )
                vis.line(win=win, update=update, name="train", **points)
                data = self.get_win_data(win)["content"]["data"]
                self.assertEqual([(t.get("name"), t["y"]) for t in data], expected)

    def test_a_new_plot_keeps_the_legend_entry_of_its_label(self):
        vis = self.client(True)
        vis.scatter(
            X=np.array([[0.0, 1.0]]),
            Y=np.array([2]),
            win="s",
            name="train",
            opts=dict(legend=["train", "val"]),
        )
        self.assertEqual([name for name, _ in self.traces("s")], ["val"])

    def test_a_named_initial_plot_with_one_legend_entry_appends_to_it(self):
        vis = self.client(True)
        vis.line(
            X=np.array([0, 1]),
            Y=np.array([1.0, 2.0]),
            win="named_initial",
            name="train",
            opts=dict(legend=["Training loss"]),
        )
        vis.line(
            X=np.array([2]),
            Y=np.array([3.0]),
            win="named_initial",
            update="append",
            name="train",
        )
        self.assertEqual(
            self.traces("named_initial"),
            [("Training loss", [1.0, 2.0, 3.0])],
        )

    def test_a_one_entry_legend_can_restore_the_original_trace_label(self):
        vis = self.client(True)
        self.relabelled(vis, "restore_name")
        vis.line(
            X=np.array([1]),
            Y=np.array([2.0]),
            win="restore_name",
            update="append",
            name="train",
            opts=dict(legend=["Training loss"]),
        )
        vis.line(
            X=np.array([2]),
            Y=np.array([3.0]),
            win="restore_name",
            update="append",
            name="train",
            opts=dict(legend=["train"]),
        )
        data = self.get_win_data("restore_name")["content"]["data"]
        self.assertEqual(
            [(trace.get("name"), trace["y"]) for trace in data],
            [("train", [1.0, 2.0, 3.0]), ("val", [1.0])],
        )
        self.assertNotIn("_visdom_trace_name", data[0])

    def test_append_and_remove_by_visible_name_after_one_entry_legend_rename(self):
        vis = self.client(True)
        self.relabelled(vis, "visible_fallback")
        vis.line(
            X=np.array([1]),
            Y=np.array([2.0]),
            win="visible_fallback",
            update="append",
            name="Training loss",
        )
        self.assertEqual(
            self.traces("visible_fallback"),
            [("Training loss", [1.0, 2.0]), ("val", [1.0])],
        )
        vis.line(
            X=None,
            Y=None,
            win="visible_fallback",
            update="remove",
            name="Training loss",
        )
        self.assertEqual(self.traces("visible_fallback"), [("val", [1.0])])

    def test_repeated_rename_via_visible_name_preserves_original_identity(self):
        vis = self.client(True)
        self.relabelled(vis, "repeated_visible_rename")
        vis.line(
            X=np.array([1]),
            Y=np.array([2.0]),
            win="repeated_visible_rename",
            update="append",
            name="Training loss",
            opts=dict(legend=["Final loss"]),
        )
        vis.line(
            X=np.array([2]),
            Y=np.array([3.0]),
            win="repeated_visible_rename",
            update="append",
            name="train",
        )
        self.assertEqual(
            self.traces("repeated_visible_rename"),
            [("Final loss", [1.0, 2.0, 3.0]), ("val", [1.0])],
        )


class TestWindowOrdering(VisdomHTTPTestCase):
    def test_windows_are_indexed_in_creation_order(self):
        wins = [self.create_text_window(content=str(n)) for n in range(3)]
        panes = self.panes()
        self.assertEqual([panes[win]["i"] for win in wins], [0, 1, 2])

    def test_recreating_a_window_keeps_its_index(self):
        """Posting the same win id twice replaces the pane instead of adding one."""
        created_id = self.create_text_window(win="stable", content="v1")
        recreated_id = self.create_text_window(win="stable", content="v2")

        # both calls hand back the id they asked for, so only one pane exists
        self.assertEqual(created_id, recreated_id)
        self.assertEqual(len(self.panes()), 1)

        pane = self.get_win_data("stable")
        self.assertEqual(pane["i"], 0)
        self.assertEqual(pane["content"], "v2")

    def test_an_index_is_never_reused_after_a_close(self):
        wins = [self.create_text_window(content=str(n)) for n in range(3)]
        self.close_window(wins[1])

        added = self.create_text_window(content="after the close")

        panes = self.panes()
        self.assertEqual(sorted(pane["i"] for pane in panes.values()), [0, 2, 3])
        self.assertEqual(panes[added]["i"], 3)

    def test_indices_stay_unique_while_windows_churn(self):
        live = [self.create_text_window(content=str(n)) for n in range(4)]

        for round_ in range(4):
            self.close_window(live.pop(0))
            live.append(self.create_text_window(content="round {}".format(round_)))

            indices = [pane["i"] for pane in self.panes().values()]
            self.assertEqual(len(set(indices)), len(indices), indices)


COLD = "cold"
COLD_WIN = "win_cold"


def cold_env():
    """One text pane, as an environment that was written by an earlier run."""
    return env_payload(
        jsons={COLD_WIN: {"id": COLD_WIN, "type": "text", "content": "seeded", "i": 0}}
    )


class ThreadRecordingStore(JSONStore):
    """JSONStore that remembers which thread each read ran on."""

    def __init__(self, env_path):
        super().__init__(env_path)
        self.load_threads = []

    def load_env(self, eid):
        self.load_threads.append(threading.current_thread().name)
        return super().load_env(eid)


class ColdEnvTestCase(VisdomHTTPTestCase):
    """App booted with ``cold`` already on disk, so state holds it lazily."""

    def get_app(self):
        JSONStore(self.env_path).save_env(COLD, cold_env())
        # The recorder has to be the store the app builds for itself:
        # ``ServerState`` takes its own reference at construction, so one
        # swapped onto the app afterwards would be read by nobody.
        with mock.patch("visdom.server.app.JSONStore", ThreadRecordingStore):
            app = super().get_app()
        self.recorder = app.storage
        return app

    def assertLoadedOffLoop(self):
        """The cold read happened, and not on the thread serving requests."""
        self.assertEqual(len(self.recorder.load_threads), 1)
        self.assertNotEqual(
            self.recorder.load_threads[0], threading.current_thread().name
        )
        self.assertTrue(self.recorder.load_threads[0].startswith("visdom-storage"))


class TestColdEnvStartsLazy(ColdEnvTestCase):
    def test_the_seeded_env_is_not_read_at_boot(self):
        self.assertIsInstance(self._app.state[COLD], LazyEnvData)
        self.assertFalse(self._app.state[COLD].is_loaded)

    def test_a_request_for_another_env_leaves_it_cold(self):
        self.create_text_window(eid="main")

        self.assertFalse(self._app.state[COLD].is_loaded)
        self.assertEqual(self.recorder.load_threads, [])


class TestEventsPrimesOffLoop(ColdEnvTestCase):
    def test_the_read_runs_on_the_storage_worker(self):
        self.create_text_window(eid=COLD, win="fresh")

        self.assertLoadedOffLoop()

    def test_the_new_pane_joins_the_ones_from_disk(self):
        self.create_text_window(eid=COLD, win="fresh")

        self.assertEqual(set(self.panes(COLD)), {COLD_WIN, "fresh"})

    def test_the_new_pane_is_numbered_after_the_seeded_one(self):
        self.create_text_window(eid=COLD, win="fresh")

        self.assertEqual(self.panes(COLD)["fresh"]["i"], 1)


class TestWinExistsPrimesOffLoop(ColdEnvTestCase):
    def test_the_read_runs_on_the_storage_worker(self):
        self.win_exists(COLD_WIN, eid=COLD)

        self.assertLoadedOffLoop()

    def test_a_pane_only_on_disk_is_reported_present(self):
        self.assertTrue(self.win_exists(COLD_WIN, eid=COLD))

    def test_a_pane_in_no_env_is_still_reported_absent(self):
        self.assertFalse(self.win_exists("ghost", eid=COLD))


class TestUpdatePrimesOffLoop(ColdEnvTestCase):
    def test_the_read_runs_on_the_storage_worker(self):
        self.update(COLD_WIN, [{"content": " more"}], eid=COLD)

        self.assertLoadedOffLoop()

    def test_the_pane_from_disk_is_the_one_appended_to(self):
        resp = self.update(COLD_WIN, [{"content": " more"}], eid=COLD, append=True)

        self.assertEqual(resp.body.decode(), COLD_WIN)
        self.assertIn("seeded", self.panes(COLD)[COLD_WIN]["content"])

    def test_an_append_to_a_missing_pane_still_creates_it(self):
        self.update("fresh", [{"type": "text", "content": "hi"}], eid=COLD, append=True)

        self.assertIn("fresh", self.panes(COLD))


class TestClosePrimesOffLoop(ColdEnvTestCase):
    def test_the_read_runs_on_the_storage_worker(self):
        self.close_window(COLD_WIN, eid=COLD)

        self.assertLoadedOffLoop()

    def test_a_pane_only_on_disk_can_be_closed(self):
        self.close_window(COLD_WIN, eid=COLD)

        self.assertEqual(self.panes(COLD), {})

    def test_closing_marks_the_env_for_saving(self):
        self.close_window(COLD_WIN, eid=COLD)

        self.assertEqual(self._app.dirty_envs[COLD], 1)


class TestWinDataPrimesOffLoop(ColdEnvTestCase):
    def test_the_read_runs_on_the_storage_worker(self):
        self.get_win_data(COLD_WIN, eid=COLD)

        self.assertLoadedOffLoop()

    def test_the_pane_from_disk_is_returned(self):
        self.assertEqual(self.get_win_data(COLD_WIN, eid=COLD)["content"], "seeded")

    def test_a_write_through_win_data_lands_on_the_primed_env(self):
        self.post_json(
            "/win_data", {"eid": COLD, "win": "fresh", "data": '{"id": "fresh"}'}
        )

        self.assertEqual(set(self.panes(COLD)), {COLD_WIN, "fresh"})


class TestWarmEnvIsNotReRead(ColdEnvTestCase):
    def test_a_second_request_reuses_the_primed_env(self):
        self.win_exists(COLD_WIN, eid=COLD)
        self.win_exists(COLD_WIN, eid=COLD)

        self.assertEqual(len(self.recorder.load_threads), 1)

    def test_two_different_routes_share_one_read(self):
        self.win_exists(COLD_WIN, eid=COLD)
        self.get_win_data(COLD_WIN, eid=COLD)
        self.create_text_window(eid=COLD, win="fresh")

        self.assertEqual(len(self.recorder.load_threads), 1)


class TestHotPostsAreCoroutines(VisdomHTTPTestCase):
    """The decorators hand their return value back, so the shells stay awaitable.

    ``check_auth`` discarding the wrapped result is what made this conversion
    impossible before -- an ``async def post`` became a coroutine nobody
    awaited, and the client got a silent empty 200. Guard the shape.
    """

    def test_every_hot_post_is_a_coroutine_function(self):
        for handler in (
            PostHandler,
            ExistsHandler,
            UpdateHandler,
            CloseHandler,
            DataHandler,
        ):
            with self.subTest(handler=handler.__name__):
                self.assertTrue(
                    inspect.iscoroutinefunction(inspect.unwrap(handler.post))
                )


class TestErrorsSurviveTheAsyncShells(VisdomHTTPTestCase):
    """An exception raised inside a coroutine still reaches the client."""

    def test_update_without_a_win_is_a_400(self):
        self.assertEqual(self.post_json("/update", {"eid": "main"}).code, 400)

    def test_win_exists_without_a_win_is_a_400(self):
        self.assertEqual(self.post_json("/win_exists", {"eid": "main"}).code, 400)

    def test_the_lua_torch_payload_still_fails_loudly(self):
        self.assertEqual(self.post_json("/events", {"func": "anything"}).code, 500)


if __name__ == "__main__":
    unittest.main()
