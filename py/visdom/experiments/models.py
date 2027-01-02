#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Schemas for the experiment metadata attached to Visdom environments.

An :class:`Experiment` is a small, JSON-serialisable record describing a
training run: the hyper-parameters it was launched with, the metrics logged
against it over time, and free-form tags. It is stored inside its
environment's persisted data under the ``"experiment"`` key, so it travels
with the env through the existing ``DataStore`` and needs no new storage
backend.

The classes are deliberately thin: they validate and (de)serialise, and are
the single definition of the on-disk metadata shape that the query and search
layers build on.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Optional

from visdom.experiments.alerts import Alert, condition_name, MAX_ALERTS_PER_ENV

STATUS_RUNNING = "running"
STATUS_FINISHED = "finished"
STATUS_FAILED = "failed"
VALID_STATUSES = (STATUS_RUNNING, STATUS_FINISHED, STATUS_FAILED)


class ExperimentFinishedError(Exception):
    """Raised when logging to an experiment already in a terminal state."""


def infer_dtype(value: Any) -> str:
    """Return a stable dtype tag (``bool``/``int``/``float``/``str``) for ``value``.

    Used so the query layer can cast a stored string back to the type it was
    logged as. ``bool`` is checked before ``int`` because ``bool`` is an ``int``
    subclass in Python and would otherwise be mislabelled.
    """
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    return "str"


@dataclass
class Param:
    """A single hyper-parameter: its name, value, and inferred dtype."""

    key: str
    value: Any
    dtype: str = ""

    def __post_init__(self):
        if not self.dtype:
            self.dtype = infer_dtype(self.value)

    def to_dict(self) -> dict:
        return {"key": self.key, "value": self.value, "dtype": self.dtype}

    @classmethod
    def from_dict(cls, data: dict) -> "Param":
        return cls(
            key=data["key"],
            value=data.get("value"),
            dtype=data.get("dtype", ""),
        )


@dataclass
class Metric:
    """One logged metric observation, optionally at a training ``step``."""

    key: str
    value: float
    step: Optional[int] = None
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "value": self.value,
            "step": self.step,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Metric":
        return cls(
            key=data["key"],
            value=data.get("value"),
            step=data.get("step"),
            timestamp=data.get("timestamp", time.time()),
        )


def _metric_fields(metric: "Metric") -> tuple:
    """The values :meth:`Metric.to_dict` would write, as a comparable tuple.

    Kept for every observation this list has handed out as an object, so
    :meth:`LazyMetricList.publish` can tell an edited one from an untouched
    one without re-serialising either. A tuple rather than the dict itself
    because this is only ever compared, never read field by field.
    """
    return (metric.key, metric.value, metric.step, metric.timestamp)


class LazyMetricList(Sequence):
    """A metric series held as the dicts it is stored as, built on demand.

    A run's metrics are parsed far more often than they are read: every write
    of the experiment blob re-parses the whole series, and so does every
    search scan, comparison and hyper-parameter pane. What those callers want
    is the *latest* value per key or the serialised form back again — not one
    :class:`Metric` object per observation ever logged. Keeping the stored
    dicts and building a ``Metric`` only when one is actually indexed makes
    parsing an experiment cost the same whatever its history, which is what
    stops logging observation *m* from costing Θ(m).

    This is a ``Sequence``, so ``len``, indexing, slicing, iteration,
    ``reversed`` and ``in`` read exactly as they did when the field held a
    list. Equality against a list is spelled out because the ``Sequence``
    mixins do not provide it.

    The stored list is treated as read-only. It is the list living inside the
    environment's experiment blob, and the server hands that blob to the
    storage worker without copying it
    (``server.handlers.experiments_handler._resident_experiments``), so
    appending to it in place would mutate what another thread is reading.
    :meth:`append` therefore copies it first and appends to the copy it then
    owns; :meth:`publish` marks the list as handed out again.

    A ``Metric`` handed out by indexing is a live object, and editing one is
    how the series was edited when this field held a list. :meth:`publish`
    therefore writes an edited observation back before serialising, so that
    workflow still persists. Only observations that were actually indexed are
    considered, and only those whose fields have changed since they were
    built are rewritten -- an observation that was merely read is left in the
    stored form it arrived in, which is what keeps an unrecognised field, or
    a missing ``timestamp``, from being laundered by the act of reading it.
    """

    __slots__ = ("_data", "_objects", "_pristine", "_shared")

    def __init__(self, data: list, shared: bool = True):
        self._data = data
        self._objects: dict[int, Metric] = {}
        self._pristine: dict[int, tuple] = {}
        self._shared = shared

    def __len__(self) -> int:
        return len(self._data)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self._data)))]
        if index < 0:
            index += len(self._data)
        if not 0 <= index < len(self._data):
            raise IndexError("metric index out of range")
        metric = self._objects.get(index)
        if metric is None:
            metric = Metric.from_dict(self._data[index])
            self._objects[index] = metric
            self._pristine[index] = _metric_fields(metric)
        return metric

    def __eq__(self, other) -> bool:
        if isinstance(other, LazyMetricList):
            return self._effective_data() == other._effective_data()
        if isinstance(other, (list, tuple)):
            return len(self) == len(other) and all(
                mine == theirs for mine, theirs in zip(self, other)
            )
        return NotImplemented

    def __repr__(self) -> str:
        return "LazyMetricList({0!r})".format(self._effective_data())

    def publish(self) -> list:
        """Return the stored list, marking it as handed out to a caller.

        Whoever receives it may keep it — :meth:`Experiment.to_dict` puts it
        straight into the env blob — so the next :meth:`append` must copy
        rather than touch it.

        An observation that was handed out as a ``Metric`` and then edited is
        written back first, since that edit is what the caller means to
        persist. The comparison is against what the object held when it was
        built, not against the stored dict, so reading an observation never
        counts as changing it. A write-back copies the list for the same
        reason an append does: the one being replaced may be the list another
        thread is reading.
        """
        for index, metric in self._objects.items():
            fields = _metric_fields(metric)
            if fields == self._pristine.get(index):
                continue
            if self._shared:
                self._data = list(self._data)
                self._shared = False
            self._data[index] = metric.to_dict()
            self._pristine[index] = fields
        self._shared = True
        return self._data

    def append(self, metric: "Metric") -> None:
        """Append ``metric``, copying the stored list first if it was handed out.

        The copy is the correctness condition, not an optimisation: the list
        may be the one inside a blob the storage worker is iterating, and a
        list that grows underneath an iteration raises there. Appending to a
        private copy and letting :meth:`Experiment.to_dict` rebind the blob
        keeps the worker's view whole -- the most it can see is a slightly
        older experiment, which is what it was always promised.
        """
        if self._shared:
            self._data = list(self._data)
            self._shared = False
        self._objects[len(self._data)] = metric
        self._pristine[len(self._data)] = _metric_fields(metric)
        self._data.append(metric.to_dict())

    def _edits(self) -> dict:
        """The handed-out ``Metric`` objects that no longer match the store.

        Editing an indexed observation is how the series is edited, and the
        edit does not reach the stored dicts until the next :meth:`publish`,
        so a reader that summarises has to prefer the object. Only an object
        that actually differs counts, by the same comparison
        :meth:`publish` makes -- merely reading one leaves its stored dict
        authoritative, and an untouched series answers an empty mapping,
        which is what keeps the usual walk off the objects entirely.
        """
        if not self._objects:
            return {}
        return {
            index: metric
            for index, metric in self._objects.items()
            if _metric_fields(metric) != self._pristine.get(index)
        }

    def _effective_data(self) -> list:
        """Return the stored dicts with any unpublished in-place edits folded in."""
        edits = self._edits()
        if not edits:
            return self._data
        data = list(self._data)
        for index, metric in edits.items():
            data[index] = metric.to_dict()
        return data

    def latest_values(self) -> dict:
        """Return ``{key: latest value}`` without building a single ``Metric``.

        Walked newest-first with ``setdefault`` so the most recent observation
        of each key wins, which is the rule
        :func:`~visdom.experiments.query.build_record` has always applied. An
        entry with no usable ``key`` is skipped rather than raising, as the
        flatten path in :mod:`~visdom.experiments.records` already does.

        An edit counts from the moment it is made, not from the next
        :meth:`publish`: a comparison and a query record both read this, and
        reporting the pre-edit number would contradict what :meth:`latest`
        hands back for the same key. The edits are folded into a copy rather
        than branched on per entry, so a series carrying none -- every series
        a summarising reader sees -- is walked exactly as it was before.
        """
        data = self._effective_data()
        latest: dict = {}
        for entry in reversed(data):
            key = entry.get("key")
            if key is None:
                continue
            latest.setdefault(key, entry.get("value"))
        return latest

    def latest(self, key: str) -> Optional["Metric"]:
        """Return the most recently stored metric named ``key``, or ``None``.

        Matched on the key an observation currently carries, so an indexed
        one that was renamed answers to its new name and no longer to the one
        it was stored under.
        """
        edits = self._edits()
        for index in range(len(self._data) - 1, -1, -1):
            metric = edits.get(index)
            stored = metric.key if metric is not None else self._data[index].get("key")
            if stored == key:
                return self[index]
        return None


@dataclass
class Tag:
    """A free-form ``key=value`` label used to group/filter experiments."""

    key: str
    value: str

    def to_dict(self) -> dict:
        return {"key": self.key, "value": self.value}

    @classmethod
    def from_dict(cls, data: dict) -> "Tag":
        return cls(key=data["key"], value=data.get("value", ""))


@dataclass
class Experiment:
    """Metadata for one experiment, keyed to the environment it ran in.

    ``env_id`` is the only required field; ``name`` defaults to it. ``params``,
    ``metrics`` and ``tags`` are held as typed lists but are keyed by name in
    practice, so :meth:`set_param`/:meth:`set_tag` replace-or-append while
    :meth:`add_metric` always appends (metrics form a time series).

    ``alerts`` are the rules watching those metrics. They are keyed by metric
    *and* condition, so one metric may carry a threshold rule and a stall
    watch at once, and they are stored here rather than anywhere else because
    a rule's running state has to survive a restart and travel with a fork.
    """

    env_id: str
    name: str = ""
    description: str = ""
    status: str = STATUS_RUNNING
    created_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    params: list[Param] = field(default_factory=list)
    metrics: Sequence[Metric] = field(default_factory=list)
    tags: list[Tag] = field(default_factory=list)
    alerts: list[Alert] = field(default_factory=list)

    def __post_init__(self):
        if not self.name:
            self.name = self.env_id
        if self.status not in VALID_STATUSES:
            raise ValueError(
                "invalid status {0!r}; expected one of {1}".format(
                    self.status, ", ".join(VALID_STATUSES)
                )
            )

    def set_param(self, key: str, value: Any) -> Param:
        """Set ``key`` to ``value``, replacing any existing param of that name."""
        param = Param(key=key, value=value)
        for i, existing in enumerate(self.params):
            if existing.key == key:
                self.params[i] = param
                return param
        self.params.append(param)
        return param

    def get_param(self, key: str) -> Optional[Param]:
        """Return the param named ``key``, or ``None`` if it was never set."""
        for param in self.params:
            if param.key == key:
                return param
        return None

    def add_metric(self, key: str, value: float, step: Optional[int] = None) -> Metric:
        """Append a metric observation to this experiment's time series.

        An experiment read from a stored blob holds its series as a
        :class:`LazyMetricList`, which stores the observation in its stored
        form; one built by hand holds plain ``Metric`` objects and keeps
        doing so. Either way appending costs the same whether the run has
        logged ten observations or ten thousand.
        """
        metric = Metric(key=key, value=value, step=step)
        self.metrics.append(metric)
        return metric

    def latest_metric(self, key: str) -> Optional[Metric]:
        """Return the most recently logged metric named ``key``, or ``None``."""
        if isinstance(self.metrics, LazyMetricList):
            return self.metrics.latest(key)
        for metric in reversed(self.metrics):
            if metric.key == key:
                return metric
        return None

    def latest_metric_values(self) -> dict:
        """Return ``{key: latest value}`` across this experiment's series.

        The one shape every reader of a metric series actually wants: a
        comparison, a query record and a hyper-parameter pane all show one
        number per key, and it is the newest. Answering it here lets an
        experiment read from a blob answer from the stored dicts without
        building a ``Metric`` per observation first.
        """
        if isinstance(self.metrics, LazyMetricList):
            return self.metrics.latest_values()
        latest: dict = {}
        for metric in reversed(self.metrics):
            latest.setdefault(metric.key, metric.value)
        return latest

    def set_tag(self, key: str, value: str) -> Tag:
        """Set tag ``key`` to ``value``, replacing any existing tag of that name."""
        tag = Tag(key=key, value=value)
        for i, existing in enumerate(self.tags):
            if existing.key == key:
                self.tags[i] = tag
                return tag
        self.tags.append(tag)
        return tag

    def set_alert(self, alert: Alert) -> Alert:
        """Attach ``alert``, replacing any rule with the same identity.

        A repeat of the same metric and condition replaces the rule rather
        than adding a second one, and what goes in either way is
        :meth:`~visdom.experiments.alerts.Alert.rearmed`: re-stating a rule is
        how a caller changes its threshold, and carrying the old running state
        over would judge the new rule by observations the old one saw. The
        rearmed rule is what is returned, so a caller that goes on to read the
        rule reads the one that was stored.

        A first attachment is rearmed for a second reason, which is that the
        rule handed in is not necessarily a fresh one. Reading a rule with
        :meth:`get_alerts`, changing its threshold and setting it again is the
        obvious way to edit one -- and setting one experiment's rule on another
        experiment is the obvious way to copy it. Stored as it arrives, that
        second experiment would hold the *same object*, so an observation in
        either run would advance one shared streak and fire one of the two
        rules at a moment that has nothing to do with it. A copy with the state
        back at its start is the only thing an attachment can safely keep.

        :meth:`from_dict` is the restore path and does not come through here,
        so a rule reloaded from the record still arrives with the streak it
        was persisted with.
        """
        attached = alert.rearmed()
        for i, existing in enumerate(self.alerts):
            if existing.rule_id == attached.rule_id:
                self.alerts[i] = attached
                return attached
        if len(self.alerts) >= MAX_ALERTS_PER_ENV:
            raise ValueError(
                "an environment is limited to {0} alert rules".format(
                    MAX_ALERTS_PER_ENV
                )
            )
        self.alerts.append(attached)
        return attached

    def get_alerts(self, key: Optional[str] = None) -> list[Alert]:
        """This experiment's rules, or only those watching ``key``.

        Each rule comes back as a detached copy, so an edit made to one before
        it is set again cannot reach the rule attached here -- and a copy that
        fails validation is refused by :meth:`set_alert` without the attached
        rule having been touched.
        """
        rules = self.alerts if key is None else [a for a in self.alerts if a.key == key]
        return [Alert.from_dict(alert.to_dict()) for alert in rules]

    def clear_alerts(self, key: str, condition: Optional[str] = None) -> int:
        """Drop ``key``'s rules; return how many were removed.

        Without a ``condition`` every rule watching that metric goes, which is
        what a caller who set one rule means and what a caller who set three
        means too. With one, only that rule goes.

        A ``condition`` is read with
        :func:`~visdom.experiments.alerts.condition_name`, so the rule can be
        named either way round: ``">"`` names it, and so does the ``"> 2.0"``
        the caller wrote when they set it -- which is the spelling they have
        in hand, and which would otherwise match no stored rule at all and
        clear nothing while reporting success. A condition that is not one is
        a ``ValueError`` here rather than a silent nothing-removed.
        """
        wanted = None if condition is None else condition_name(condition)
        kept = [
            alert
            for alert in self.alerts
            if alert.key != key or (wanted is not None and alert.condition != wanted)
        ]
        removed = len(self.alerts) - len(kept)
        self.alerts = kept
        return removed

    def is_terminal(self) -> bool:
        """True if the experiment is in a terminal state (finished/failed)."""
        return self.status in (STATUS_FINISHED, STATUS_FAILED)

    def finish(self, status: str = STATUS_FINISHED) -> None:
        """Mark the experiment terminal and stamp ``finished_at``.

        ``status`` must be a terminal state (``finished`` or ``failed``);
        passing ``running`` is rejected since finishing implies it stopped.
        """
        if status not in (STATUS_FINISHED, STATUS_FAILED):
            raise ValueError(
                "finish status must be {0!r} or {1!r}, got {2!r}".format(
                    STATUS_FINISHED, STATUS_FAILED, status
                )
            )
        self.status = status
        self.finished_at = time.time()

    def to_dict(self, public: bool = False) -> dict:
        """Return the JSON-serialisable dict stored under ``env["experiment"]``.

        ``public`` gives the form an API response returns instead: each alert
        rule comes out through :meth:`Alert.to_public_dict`, so a webhook's
        secret path is never handed back. What is stored keeps the full URL.

        A series still in its stored form is handed back as it stands rather
        than rebuilt a dict at a time, so serialising an experiment costs the
        same whatever its history. The list is marked as handed out, which is
        what makes the next :meth:`add_metric` copy it instead of appending to
        a list this dict — and, once it is stored, the env blob — now holds.
        """
        metrics = self.metrics
        metric_data = (
            metrics.publish()
            if isinstance(metrics, LazyMetricList)
            else [m.to_dict() for m in metrics]
        )
        return {
            "env_id": self.env_id,
            "name": self.name,
            "description": self.description,
            "status": self.status,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "params": [p.to_dict() for p in self.params],
            "metrics": metric_data,
            "tags": [t.to_dict() for t in self.tags],
            "alerts": [
                a.to_public_dict() if public else a.to_dict() for a in self.alerts
            ],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Experiment":
        """Rebuild an :class:`Experiment` from its :meth:`to_dict` form.

        Params and tags are rebuilt as objects — there are a handful of each,
        and every caller reads them. The metric series is wrapped in a
        :class:`LazyMetricList` instead, so reading an experiment costs
        nothing per observation logged; anything that is not a list is
        rebuilt the way it always was, since only a list can be wrapped.
        """
        raw_metrics = data.get("metrics", [])
        metrics = (
            LazyMetricList(raw_metrics)
            if isinstance(raw_metrics, list)
            else [Metric.from_dict(m) for m in raw_metrics]
        )
        return cls(
            env_id=data["env_id"],
            name=data.get("name", ""),
            description=data.get("description", ""),
            status=data.get("status", STATUS_RUNNING),
            created_at=data.get("created_at", time.time()),
            finished_at=data.get("finished_at"),
            params=[Param.from_dict(p) for p in data.get("params", [])],
            metrics=metrics,
            tags=[Tag.from_dict(t) for t in data.get("tags", [])],
            alerts=[Alert.from_dict(a) for a in data.get("alerts", [])],
        )
