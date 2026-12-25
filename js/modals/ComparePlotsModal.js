/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import './ComparePlotsModal.css';

import React, { useContext, useEffect, useMemo, useRef, useState } from 'react';
import ReactModal from 'react-modal';

import ApiContext from '../api/ApiContext';
import {
  getComparablePlots,
  getRawTraceName,
  normalizeTraceName,
  resolvePaneSource,
} from '../panes/utils/comparePlots';
import { MODAL_STYLE } from '../settings';

const MAX_COMPARE_SOURCES = 20;

const COMPARE_MODAL_STYLE = {
  ...MODAL_STYLE,
  content: {
    ...MODAL_STYLE.content,
    maxHeight: 'calc(100vh - 40px)',
    overflowY: 'auto',
    width: 'min(640px, calc(100vw - 40px))',
  },
};

const liveNamedKey = (win, rawName, occurrence) =>
  `live::${JSON.stringify([win, 'named', rawName, occurrence])}`;
const liveUnnamedKey = (win, unnamedIdx) =>
  `live::${JSON.stringify([win, 'unnamed', unnamedIdx])}`;
const unavailableKey = (idx) => `unavailable::${JSON.stringify([idx])}`;

const buildSelectionMeta = ({
  key,
  win,
  traceIdx,
  traceName,
  unnamedIdx,
  label,
}) => {
  const meta = {
    key,
    win,
    traceIdx,
    traceName: traceName || '',
    label,
  };
  if (!meta.traceName && Number.isInteger(unnamedIdx) && unnamedIdx >= 0) {
    meta.unnamedIdx = unnamedIdx;
  }
  return meta;
};

const toSourcePayload = (item) => {
  const payload = { win: item.win, traceIdx: item.traceIdx };
  const name = item.rawName ?? item.traceName;
  if (name) {
    payload.traceName = name;
  } else if (Number.isInteger(item.unnamedIdx) && item.unnamedIdx >= 0) {
    payload.unnamedIdx = item.unnamedIdx;
  }
  return payload;
};

function ComparePlotsModal({
  show,
  panes,
  editingPane,
  onModalClose,
  onSubmit,
}) {
  const { connected, sessionInfo } = useContext(ApiContext);
  const canWrite = connected && !sessionInfo?.readonly;
  const isEditing = Boolean(editingPane);

  const [title, setTitle] = useState('');
  const [filterText, setFilterText] = useState('');
  const [selectedMap, setSelectedMap] = useState({});
  const [submitError, setSubmitError] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const sessionTokenRef = useRef(0);

  const plotGroups = useMemo(() => {
    if (!show) return [];
    return getComparablePlots(panes).map((group) => {
      const nameOccurrences = new Map();
      let unnamedCount = 0;
      return {
        ...group,
        traces: group.traces.map((trace) => {
          let selectionKey;
          let unnamedIdx = null;
          if (trace.rawName) {
            const occ = nameOccurrences.get(trace.rawName) || 0;
            nameOccurrences.set(trace.rawName, occ + 1);
            selectionKey = liveNamedKey(trace.win, trace.rawName, occ);
          } else {
            unnamedIdx = unnamedCount;
            unnamedCount += 1;
            selectionKey = liveUnnamedKey(trace.win, unnamedIdx);
          }
          return {
            ...trace,
            unnamedIdx,
            selectionKey,
            groupTitle: group.title,
          };
        }),
      };
    });
  }, [show, panes]);

  const liveByKey = useMemo(() => {
    const map = new Map();
    plotGroups.forEach((group) => {
      group.traces.forEach((trace) => {
        map.set(trace.selectionKey, trace);
      });
    });
    return map;
  }, [plotGroups]);

  const unavailableSources = useMemo(() => {
    if (!show || !editingPane || !Array.isArray(editingPane.sources)) {
      return [];
    }
    const fallbackData = Array.isArray(editingPane.content?.data)
      ? editingPane.content.data
      : [];
    const items = [];
    editingPane.sources.forEach((src, idx) => {
      if (!src || typeof src.win !== 'string') {
        return;
      }
      const resolved = resolvePaneSource(panes, src);
      if (!resolved.trace) {
        const snapTrace = fallbackData[idx];
        const trimmedName = normalizeTraceName(src.traceName);
        const item = {
          key: unavailableKey(idx),
          win: src.win,
          traceIdx: src.traceIdx,
          label:
            getRawTraceName(snapTrace) ||
            trimmedName ||
            `${src.win} (trace ${src.traceIdx})`,
        };
        if (trimmedName) {
          item.traceName = trimmedName;
        } else if (Number.isInteger(src.unnamedIdx) && src.unnamedIdx >= 0) {
          item.unnamedIdx = src.unnamedIdx;
        }
        items.push(item);
      }
    });
    return items;
  }, [show, editingPane, panes]);

  const unavailableByKey = useMemo(() => {
    const map = new Map();
    unavailableSources.forEach((src) => {
      map.set(src.key, src);
    });
    return map;
  }, [unavailableSources]);

  useEffect(() => {
    sessionTokenRef.current += 1;
    if (!show) return;
    setFilterText('');
    setSubmitError('');
    setSubmitting(false);
    if (editingPane) {
      setTitle(editingPane.title || '');
      const initial = {};
      if (Array.isArray(editingPane.sources)) {
        editingPane.sources.forEach((src, idx) => {
          if (!src || typeof src.win !== 'string') {
            return;
          }
          const resolved = resolvePaneSource(panes, src);
          if (resolved.trace) {
            const matched = plotGroups
              .find((g) => g.win === src.win)
              ?.traces.find((t) => t.traceIdx === resolved.resolvedIdx);
            if (matched) {
              initial[matched.selectionKey] = buildSelectionMeta({
                key: matched.selectionKey,
                win: matched.win,
                traceIdx: matched.traceIdx,
                traceName: matched.rawName,
                unnamedIdx: matched.unnamedIdx,
                label: `${matched.groupTitle}: ${matched.name}`,
              });
            }
          } else {
            const uKey = unavailableKey(idx);
            const unavail = unavailableByKey.get(uKey);
            if (unavail) {
              initial[uKey] = buildSelectionMeta({
                key: uKey,
                win: unavail.win,
                traceIdx: unavail.traceIdx,
                traceName: unavail.traceName,
                unnamedIdx: unavail.unnamedIdx,
                label: unavail.label,
              });
            }
          }
        });
      }
      setSelectedMap(initial);
    } else {
      setTitle('');
      setSelectedMap({});
    }
  }, [show, editingPane]);

  // If an already-saved editing source becomes unavailable while the modal is
  // open, migrate its live selection key to its saved-snapshot key so it
  // remains preserved instead of flagging as newly vanished.
  useEffect(() => {
    if (!show || !isEditing || unavailableSources.length === 0) {
      return;
    }
    setSelectedMap((prev) => {
      let changed = false;
      const next = { ...prev };
      const claimedUnavail = new Set(
        Object.keys(prev).filter((k) => unavailableByKey.has(k))
      );
      Object.entries(prev).forEach(([key, entry]) => {
        if (!key.startsWith('live::') || liveByKey.has(key)) {
          return;
        }
        const match =
          unavailableSources.find(
            (u) =>
              !claimedUnavail.has(u.key) &&
              u.win === entry.win &&
              u.traceIdx === entry.traceIdx &&
              (u.traceName || '') === (entry.traceName || '') &&
              (u.unnamedIdx ?? null) === (entry.unnamedIdx ?? null)
          ) ||
          (entry.traceName
            ? unavailableSources.find(
                (u) =>
                  !claimedUnavail.has(u.key) &&
                  u.win === entry.win &&
                  u.traceName === entry.traceName
              )
            : Number.isInteger(entry.unnamedIdx)
              ? unavailableSources.find(
                  (u) =>
                    !claimedUnavail.has(u.key) &&
                    u.win === entry.win &&
                    !u.traceName &&
                    u.unnamedIdx === entry.unnamedIdx
                )
              : null);
        if (match) {
          claimedUnavail.add(match.key);
          delete next[key];
          next[match.key] = buildSelectionMeta(match);
          changed = true;
        }
      });
      return changed ? next : prev;
    });
  }, [show, isEditing, liveByKey, unavailableSources, unavailableByKey]);

  const missingSelections = useMemo(() => {
    if (!show) return [];
    return Object.values(selectedMap).filter(
      (entry) => !liveByKey.has(entry.key) && !unavailableByKey.has(entry.key)
    );
  }, [show, selectedMap, liveByKey, unavailableByKey]);

  const filteredGroups = useMemo(() => {
    const query = filterText.trim().toLowerCase();
    if (!query) return plotGroups;
    return plotGroups
      .map((group) => {
        if (group.title.toLowerCase().includes(query)) {
          return group;
        }
        const matchingTraces = group.traces.filter((t) =>
          t.name.toLowerCase().includes(query)
        );
        return matchingTraces.length > 0
          ? { ...group, traces: matchingTraces }
          : null;
      })
      .filter(Boolean);
  }, [plotGroups, filterText]);

  const filteredUnavailable = useMemo(() => {
    const query = filterText.trim().toLowerCase();
    if (!query) return unavailableSources;
    return unavailableSources.filter(
      (item) =>
        item.label.toLowerCase().includes(query) ||
        item.win.toLowerCase().includes(query)
    );
  }, [unavailableSources, filterText]);

  const filteredMissing = useMemo(() => {
    const query = filterText.trim().toLowerCase();
    if (!query) return missingSelections;
    return missingSelections.filter(
      (item) =>
        item.label.toLowerCase().includes(query) ||
        item.win.toLowerCase().includes(query)
    );
  }, [missingSelections, filterText]);

  const toggleItem = (key, meta) => {
    setSubmitError('');
    setSelectedMap((prev) => {
      const next = { ...prev };
      if (Object.prototype.hasOwnProperty.call(next, key)) {
        delete next[key];
      } else {
        next[key] = meta;
      }
      return next;
    });
  };

  const toggleGroup = (group) => {
    const allSelected = group.traces.every((t) =>
      Object.prototype.hasOwnProperty.call(selectedMap, t.selectionKey)
    );
    setSubmitError('');
    setSelectedMap((prev) => {
      const next = { ...prev };
      if (allSelected) {
        group.traces.forEach((t) => {
          delete next[t.selectionKey];
        });
      } else {
        group.traces.forEach((t) => {
          next[t.selectionKey] = buildSelectionMeta({
            key: t.selectionKey,
            win: t.win,
            traceIdx: t.traceIdx,
            traceName: t.rawName,
            unnamedIdx: t.unnamedIdx,
            label: `${group.title}: ${t.name}`,
          });
        });
      }
      return next;
    });
  };

  const orderedSelectedSources = useMemo(() => {
    const available = [];
    const seen = new Set();
    plotGroups.forEach((group) => {
      group.traces.forEach((trace) => {
        if (
          Object.prototype.hasOwnProperty.call(
            selectedMap,
            trace.selectionKey
          ) &&
          !seen.has(trace.selectionKey)
        ) {
          seen.add(trace.selectionKey);
          available.push(toSourcePayload(trace));
        }
      });
    });
    unavailableSources.forEach((src) => {
      if (Object.prototype.hasOwnProperty.call(selectedMap, src.key)) {
        available.push(toSourcePayload(src));
      }
    });
    return available;
  }, [plotGroups, unavailableSources, selectedMap]);

  const hasMissingSelections = missingSelections.length > 0;
  const exceedsLimit = orderedSelectedSources.length > MAX_COMPARE_SOURCES;
  const canSubmit =
    canWrite &&
    !submitting &&
    !hasMissingSelections &&
    orderedSelectedSources.length >= 2 &&
    !exceedsLimit;

  const handleClose = () => {
    sessionTokenRef.current += 1;
    onModalClose();
  };

  const handleConfirm = () => {
    if (!canSubmit) return;
    setSubmitError('');
    const submitToken = sessionTokenRef.current;
    const finishSubmit = (sent) => {
      if (submitToken !== sessionTokenRef.current) {
        return;
      }
      setSubmitting(false);
      if (sent === false) {
        setSubmitError(
          'Failed to send compare request. Check your connection and try again.'
        );
        return;
      }
      handleClose();
    };
    const sent = onSubmit({
      win: editingPane ? editingPane.id : null,
      title: title.trim() || null,
      sources: orderedSelectedSources,
    });
    if (sent && typeof sent.then === 'function') {
      setSubmitting(true);
      sent.then(finishSubmit, () => finishSubmit(false));
      return;
    }
    finishSubmit(sent);
  };

  const selectedCount = orderedSelectedSources.length;
  const hintText = hasMissingSelections
    ? `${missingSelections.length} selected trace(s) no longer available`
    : selectedCount < 2
      ? `Select at least 2 traces (${selectedCount} selected)`
      : exceedsLimit
        ? `Select at most ${MAX_COMPARE_SOURCES} traces ` +
          `(${selectedCount} selected)`
        : `${selectedCount} traces selected`;

  return (
    <ReactModal
      isOpen={show}
      onRequestClose={handleClose}
      contentLabel="Compare Plots Modal"
      ariaHideApp={false}
      style={COMPARE_MODAL_STYLE}
    >
      <span className="visdom-title">
        {isEditing ? 'Edit Compared Plots' : 'Compare Plots'}
      </span>

      <div className="compare-modal-field">
        <label htmlFor="compare-pane-title">Chart title (optional)</label>
        <input
          id="compare-pane-title"
          aria-label="Compare plot title"
          className="form-control"
          type="text"
          placeholder="Auto-generated from selected plots"
          value={title}
          onChange={(ev) => {
            setSubmitError('');
            setTitle(ev.target.value);
          }}
        />
      </div>

      <div className="compare-modal-field">
        <label htmlFor="compare-pane-filter">Select traces to compare</label>
        <input
          id="compare-pane-filter"
          aria-label="Filter plot traces"
          className="form-control"
          type="text"
          placeholder="Filter plots or traces..."
          value={filterText}
          onChange={(ev) => setFilterText(ev.target.value)}
        />
      </div>

      <div className="compare-modal-list">
        {filteredGroups.length === 0 &&
        filteredUnavailable.length === 0 &&
        filteredMissing.length === 0 ? (
          <div className="compare-modal-empty">
            {plotGroups.length === 0 &&
            unavailableSources.length === 0 &&
            missingSelections.length === 0
              ? 'No plot panes with traces found in this environment.'
              : 'No plots match your filter.'}
          </div>
        ) : (
          <>
            {filteredGroups.map((group) => {
              const allGroupSelected = group.traces.every((t) =>
                Object.prototype.hasOwnProperty.call(
                  selectedMap,
                  t.selectionKey
                )
              );
              return (
                <div key={group.win} className="compare-modal-group">
                  <div className="compare-modal-group-header">
                    <span>{group.title}</span>
                    {group.traces.length > 1 && (
                      <button
                        type="button"
                        className="btn btn-link btn-xs"
                        onClick={() => toggleGroup(group)}
                      >
                        {allGroupSelected ? 'Deselect all' : 'Select all'}
                      </button>
                    )}
                  </div>
                  {group.traces.map((trace) => {
                    const key = trace.selectionKey;
                    return (
                      <label key={key} className="compare-modal-trace">
                        <input
                          type="checkbox"
                          checked={Object.prototype.hasOwnProperty.call(
                            selectedMap,
                            key
                          )}
                          onChange={() =>
                            toggleItem(
                              key,
                              buildSelectionMeta({
                                key,
                                win: trace.win,
                                traceIdx: trace.traceIdx,
                                traceName: trace.rawName,
                                unnamedIdx: trace.unnamedIdx,
                                label: `${group.title}: ${trace.name}`,
                              })
                            )
                          }
                        />
                        <span>{trace.name}</span>
                        <span className="compare-modal-trace-type">
                          ({trace.type})
                        </span>
                      </label>
                    );
                  })}
                </div>
              );
            })}
            {filteredUnavailable.length > 0 && (
              <div
                className={
                  'compare-modal-group compare-modal-unavailable-group'
                }
              >
                <div className="compare-modal-group-header">
                  <span>Saved Traces (Source Unavailable)</span>
                </div>
                {filteredUnavailable.map((src) => (
                  <label key={src.key} className="compare-modal-trace">
                    <input
                      type="checkbox"
                      checked={Object.prototype.hasOwnProperty.call(
                        selectedMap,
                        src.key
                      )}
                      onChange={() =>
                        toggleItem(src.key, buildSelectionMeta(src))
                      }
                    />
                    <span>{src.label}</span>
                    <span className="compare-modal-trace-type">
                      (saved snapshot)
                    </span>
                  </label>
                ))}
              </div>
            )}
            {filteredMissing.length > 0 && (
              <div
                className={
                  'compare-modal-group compare-modal-unavailable-group'
                }
              >
                <div className="compare-modal-group-header">
                  <span>No Longer Available</span>
                </div>
                {filteredMissing.map((item) => (
                  <label key={item.key} className="compare-modal-trace">
                    <input
                      type="checkbox"
                      checked={Object.prototype.hasOwnProperty.call(
                        selectedMap,
                        item.key
                      )}
                      onChange={() => toggleItem(item.key, item)}
                    />
                    <span>{item.label}</span>
                    <span className="compare-modal-trace-type">
                      (unavailable)
                    </span>
                  </label>
                ))}
              </div>
            )}
          </>
        )}
      </div>

      {(submitError || hasMissingSelections) && (
        <div className="compare-modal-error" role="alert">
          {submitError ||
            'One or more selected traces are no longer available. Uncheck them before submitting.'}
        </div>
      )}

      <div className="compare-modal-footer">
        <span className="compare-modal-hint">{hintText}</span>
        <div className="compare-modal-actions">
          <button
            type="button"
            className="btn btn-default"
            onClick={handleClose}
          >
            Cancel
          </button>
          <button
            type="button"
            className="btn btn-primary"
            disabled={!canSubmit}
            onClick={handleConfirm}
          >
            {isEditing ? 'Update Compare Pane' : 'Create Compare Pane'}
          </button>
        </div>
      </div>
    </ReactModal>
  );
}

export default ComparePlotsModal;
