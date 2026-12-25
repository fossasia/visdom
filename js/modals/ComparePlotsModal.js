/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import './ComparePlotsModal.css';

import React, { useContext, useEffect, useMemo, useState } from 'react';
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

const sourceKey = (win, traceIdx) => `${win}::${traceIdx}`;
const unavailableKey = (idx) => `unavailable::${idx}`;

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
  const [selectedKeys, setSelectedKeys] = useState([]);
  const [submitError, setSubmitError] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const plotGroups = useMemo(
    () => (show ? getComparablePlots(panes) : []),
    [show, panes]
  );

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
        }
        items.push(item);
      }
    });
    return items;
  }, [show, editingPane, panes]);

  useEffect(() => {
    if (!show) return;
    setFilterText('');
    setSubmitError('');
    setSubmitting(false);
    if (editingPane) {
      setTitle(editingPane.title || '');
      const initial = Array.isArray(editingPane.sources)
        ? editingPane.sources
            .map((src, idx) => {
              if (!src || typeof src.win !== 'string') {
                return null;
              }
              const resolved = resolvePaneSource(panes, src);
              return resolved.trace
                ? sourceKey(src.win, resolved.resolvedIdx)
                : unavailableKey(idx);
            })
            .filter(Boolean)
        : [];
      setSelectedKeys(initial);
    } else {
      setTitle('');
      setSelectedKeys([]);
    }
  }, [show, editingPane]);

  const selectedSet = useMemo(() => new Set(selectedKeys), [selectedKeys]);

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

  const toggleKey = (key) => {
    setSubmitError('');
    setSelectedKeys((prev) =>
      prev.includes(key) ? prev.filter((k) => k !== key) : [...prev, key]
    );
  };

  const toggleGroup = (group) => {
    const groupKeys = group.traces.map((t) => sourceKey(t.win, t.traceIdx));
    const allSelected = groupKeys.every((k) => selectedSet.has(k));
    setSubmitError('');
    setSelectedKeys((prev) => {
      if (allSelected) {
        const removeSet = new Set(groupKeys);
        return prev.filter((k) => !removeSet.has(k));
      }
      const next = new Set(prev);
      groupKeys.forEach((k) => next.add(k));
      return Array.from(next);
    });
  };

  const orderedSelectedSources = useMemo(() => {
    const available = [];
    const seen = new Set();
    plotGroups.forEach((group) => {
      group.traces.forEach((trace) => {
        const key = sourceKey(trace.win, trace.traceIdx);
        if (selectedSet.has(key) && !seen.has(key)) {
          seen.add(key);
          const item = { win: trace.win, traceIdx: trace.traceIdx };
          if (trace.rawName) {
            item.traceName = trace.rawName;
          }
          available.push(item);
        }
      });
    });
    unavailableSources.forEach((src) => {
      if (selectedSet.has(src.key)) {
        const item = { win: src.win, traceIdx: src.traceIdx };
        if (src.traceName) {
          item.traceName = src.traceName;
        }
        available.push(item);
      }
    });
    return available;
  }, [plotGroups, unavailableSources, selectedSet]);

  const exceedsLimit = orderedSelectedSources.length > MAX_COMPARE_SOURCES;
  const canSubmit =
    canWrite &&
    !submitting &&
    orderedSelectedSources.length >= 2 &&
    !exceedsLimit;

  const finishSubmit = (sent) => {
    setSubmitting(false);
    if (sent === false) {
      setSubmitError(
        'Failed to send compare request. Check your connection and try again.'
      );
      return;
    }
    onModalClose();
  };

  const handleConfirm = () => {
    if (!canSubmit) return;
    setSubmitError('');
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
  const hintText =
    selectedCount < 2
      ? `Select at least 2 traces (${selectedCount} selected)`
      : exceedsLimit
        ? `Select at most ${MAX_COMPARE_SOURCES} traces ` +
          `(${selectedCount} selected)`
        : `${selectedCount} traces selected`;

  return (
    <ReactModal
      isOpen={show}
      onRequestClose={onModalClose}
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
        {filteredGroups.length === 0 && filteredUnavailable.length === 0 ? (
          <div className="compare-modal-empty">
            {plotGroups.length === 0 && unavailableSources.length === 0
              ? 'No plot panes with traces found in this environment.'
              : 'No plots match your filter.'}
          </div>
        ) : (
          <>
            {filteredGroups.map((group) => {
              const allGroupSelected = group.traces.every((t) =>
                selectedSet.has(sourceKey(t.win, t.traceIdx))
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
                    const key = sourceKey(trace.win, trace.traceIdx);
                    return (
                      <label key={key} className="compare-modal-trace">
                        <input
                          type="checkbox"
                          checked={selectedSet.has(key)}
                          onChange={() => toggleKey(key)}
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
                      checked={selectedSet.has(src.key)}
                      onChange={() => toggleKey(src.key)}
                    />
                    <span>{src.label}</span>
                    <span className="compare-modal-trace-type">
                      (saved snapshot)
                    </span>
                  </label>
                ))}
              </div>
            )}
          </>
        )}
      </div>

      {submitError && (
        <div className="compare-modal-error" role="alert">
          {submitError}
        </div>
      )}

      <div className="compare-modal-footer">
        <span className="compare-modal-hint">{hintText}</span>
        <div className="compare-modal-actions">
          <button
            type="button"
            className="btn btn-default"
            onClick={onModalClose}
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
