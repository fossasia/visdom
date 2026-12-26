/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import { Pencil } from 'lucide-react';
import React, { useContext, useEffect, useRef, useState } from 'react';

import ApiContext from '../api/ApiContext';
import EventSystem from '../EventSystem';
import { showToast } from '../toasts/toastEvents';
import Pane from './Pane';
import PropertyItem from './PropertyItem';
import { copyLatexTableToClipboard } from './utils/LatexExport';

const DEFAULT_COL_WIDTH = 120;
const DEFAULT_ROW_HEIGHT = 28;
const MIN_COL_WIDTH = 40;
const MIN_ROW_HEIGHT = 18;

// React renders nothing for a boolean child, so a read-only `true` or
// `false` cell would show up blank. Spell it out the way the editable
// input and the CSV export already do.
const formatCell = (value) =>
  typeof value === 'boolean' ? String(value) : value;

// A cell starting with one of these is read as a formula by spreadsheets,
// so the CSV export prefixes it with a quote. A plain number such as -0.5
// or +3 is not a formula and must stay a number. The integer and fraction
// parts are split on a required dot so a long run of digits cannot backtrack.
const FORMULA_START = /^[=+\-@\t\r\n]/;
const NUMERIC = /^[-+]?(\d+(\.\d*)?|\.\d+)([eE][-+]?\d+)?$/;

const escapeCsvCell = (value) => {
  let s = String(value);
  if (FORMULA_START.test(s) && !NUMERIC.test(s)) {
    s = `'${s}`;
  }
  return `"${s.replace(/"/g, '""')}"`;
};

export const isTableEditTargetPresent = (op, data, pane) => {
  if (op !== 'edit_cell' && op !== 'edit_header') {
    return false;
  }
  const content = pane?.content;
  const headers = content?.headers;
  const rows = content?.rows;
  if (!Array.isArray(headers) || !Array.isArray(rows) || !data) {
    return false;
  }
  const col = data.col;
  if (!Number.isInteger(col) || col < 0 || col >= headers.length) {
    return false;
  }
  if (op === 'edit_header') {
    return true;
  }
  const row = data.row;
  return (
    Number.isInteger(row) &&
    row >= 0 &&
    row < rows.length &&
    Array.isArray(rows[row]) &&
    col < rows[row].length
  );
};

export const shouldKeepTableEditDraft = (op, data, pane) => {
  if (!isTableEditTargetPresent(op, data, pane)) {
    return false;
  }
  if (!Object.prototype.hasOwnProperty.call(data, 'value')) {
    return false;
  }
  const content = pane.content;
  const serverValue =
    op === 'edit_header'
      ? content.headers[data.col]
      : content.rows[data.row][data.col];
  return !Object.is(serverValue, data.value);
};

const getDraftKey = (op, row, col) =>
  op === 'edit_header' ? `header:${col}` : `cell:${row}:${col}`;

const formatConflictTitle = (serverValue) =>
  `Unsent edit (server value: ${formatCell(serverValue)}). ` +
  'Press Enter to save or Escape to discard.';

var TablePane = function (props) {
  const { sendTableEdit, sessionInfo } = useContext(ApiContext);
  const { envID, id, contentID, content } = props;
  const paneVersion = props.version ?? 1;
  const { headers = [], rows = [] } = content || {};
  const canEdit = props.editable !== false && !sessionInfo?.readonly;
  const [locked, setLocked] = useState(false);
  const [drafts, setDrafts] = useState({});
  const editable = canEdit && !locked;

  const [colWidths, setColWidths] = useState(() =>
    headers.map(() => DEFAULT_COL_WIDTH)
  );
  const [rowHeights, setRowHeights] = useState(() =>
    rows.map(() => DEFAULT_ROW_HEIGHT)
  );
  const dragState = useRef(null);
  const tableRef = useRef(null);
  const editBaseVersions = useRef({});
  const paneVersionRef = useRef(paneVersion);
  paneVersionRef.current = paneVersion;

  useEffect(() => {
    setColWidths((w) => headers.map((_, i) => w[i] ?? DEFAULT_COL_WIDTH));
  }, [headers.length]);

  useEffect(() => {
    setRowHeights((h) => rows.map((_, i) => h[i] ?? DEFAULT_ROW_HEIGHT));
  }, [rows.length]);

  useEffect(() => {
    setDrafts((prev) => {
      const next = {};
      let changed = false;
      Object.entries(prev).forEach(([key, val]) => {
        if (key.startsWith('header:')) {
          const c = Number(key.slice('header:'.length));
          if (Number.isInteger(c) && c >= 0 && c < headers.length) {
            next[key] = val;
          } else {
            changed = true;
          }
        } else if (key.startsWith('cell:')) {
          const [, rStr, cStr] = key.split(':');
          const r = Number(rStr);
          const c = Number(cStr);
          if (
            Number.isInteger(r) &&
            Number.isInteger(c) &&
            r >= 0 &&
            r < rows.length &&
            c >= 0 &&
            c < headers.length
          ) {
            next[key] = val;
          } else {
            changed = true;
          }
        }
      });
      return changed ? next : prev;
    });
  }, [headers.length, rows.length]);

  useEffect(() => {
    setDrafts({});
    editBaseVersions.current = {};
  }, [envID, id]);

  useEffect(() => {
    const handleConflict = (cmd) => {
      if (!cmd || cmd.win !== id) return;
      if (cmd.eid !== undefined && cmd.eid !== envID) return;
      if (shouldKeepTableEditDraft(cmd.op, cmd.data, cmd.pane)) {
        const key = getDraftKey(cmd.op, cmd.data.row, cmd.data.col);
        setDrafts((prev) => ({ ...prev, [key]: cmd.data.value }));
      }
    };
    EventSystem.subscribe('table-edit-conflict', handleConflict);
    return () => {
      EventSystem.unsubscribe('table-edit-conflict', handleConflict);
    };
  }, [envID, id]);

  useEffect(() => {
    return () => {
      if (dragState.current) {
        document.removeEventListener('mousemove', dragState.current.onMove);
        document.removeEventListener('mouseup', dragState.current.onUp);
        dragState.current = null;
      }
    };
  }, []);

  // private events
  // --------------

  const clearDraft = (key) => {
    setDrafts((prev) => {
      if (!Object.prototype.hasOwnProperty.call(prev, key)) return prev;
      const next = { ...prev };
      delete next[key];
      return next;
    });
  };

  const recordEditStart = (key) => {
    if (!Object.prototype.hasOwnProperty.call(editBaseVersions.current, key)) {
      editBaseVersions.current[key] = paneVersionRef.current;
    }
  };

  const cancelEdit = (key) => {
    delete editBaseVersions.current[key];
    clearDraft(key);
  };

  const submitTextEdit = (key, op, data, serverValue, value, label) => {
    if (!canEdit) {
      delete editBaseVersions.current[key];
      return false;
    }
    const version = editBaseVersions.current[key] ?? paneVersionRef.current;
    delete editBaseVersions.current[key];
    const hasDraft = Object.prototype.hasOwnProperty.call(drafts, key);
    if (Object.is(value, serverValue)) {
      if (hasDraft) {
        clearDraft(key);
      }
      return true;
    }
    const sent = sendTableEdit(envID, id, op, data, version);
    if (sent === false) {
      setDrafts((prev) => ({ ...prev, [key]: value }));
      showToast(
        `Not connected — your edit was kept in the ${label}.`,
        'warning',
        { duration: 4000 }
      );
      return true;
    }
    if (hasDraft) {
      clearDraft(key);
    }
    return true;
  };

  const editCell = (r, c, value, serverValue) =>
    submitTextEdit(
      getDraftKey('edit_cell', r, c),
      'edit_cell',
      { row: r, col: c, value },
      serverValue,
      value,
      'cell'
    );
  const editHeader = (c, value, serverValue) =>
    submitTextEdit(
      getDraftKey('edit_header', null, c),
      'edit_header',
      { col: c, value },
      serverValue,
      value,
      'header'
    );
  const addRow = () =>
    sendTableEdit(
      envID,
      id,
      'add_row',
      { values: headers.map(() => '') },
      paneVersionRef.current
    );
  const deleteRow = (r) =>
    sendTableEdit(envID, id, 'delete_row', { row: r }, paneVersionRef.current);
  const addCol = () =>
    sendTableEdit(
      envID,
      id,
      'add_col',
      {
        name: `Column ${headers.length + 1}`,
      },
      paneVersionRef.current
    );
  const deleteCol = (c) =>
    sendTableEdit(envID, id, 'delete_col', { col: c }, paneVersionRef.current);

  const startResize = (kind, idx, ev) => {
    ev.preventDefault();
    ev.stopPropagation();
    const startPos = kind === 'col' ? ev.clientX : ev.clientY;
    const startSize =
      kind === 'col'
        ? (colWidths[idx] ?? DEFAULT_COL_WIDTH)
        : (rowHeights[idx] ?? DEFAULT_ROW_HEIGHT);
    const minSize = kind === 'col' ? MIN_COL_WIDTH : MIN_ROW_HEIGHT;

    const onMove = (moveEv) => {
      const pos = kind === 'col' ? moveEv.clientX : moveEv.clientY;
      const delta = pos - startPos;
      const newSize = Math.max(minSize, startSize + delta);
      if (kind === 'col') {
        setColWidths((w) => {
          const next = [...w];
          next[idx] = newSize;
          return next;
        });
      } else {
        setRowHeights((h) => {
          const next = [...h];
          next[idx] = newSize;
          return next;
        });
      }
    };
    const onUp = () => {
      document.removeEventListener('mousemove', onMove);
      document.removeEventListener('mouseup', onUp);
      dragState.current = null;
    };
    dragState.current = { onMove, onUp };
    document.addEventListener('mousemove', onMove);
    document.addEventListener('mouseup', onUp);
  };

  const handleDownload = () => {
    const csv = [headers, ...rows]
      .map((r) => r.map(escapeCsvCell).join(','))
      .join('\n');
    const blob = new Blob([csv], { type: 'text/csv' });
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.download = 'visdom_table.csv';
    link.href = url;
    link.click();
    setTimeout(() => window.URL.revokeObjectURL(url), 1000);
  };

  const handleLatexExport = (style) => {
    if (headers.length === 0) {
      showToast('This Table has no columns to export', 'error', {
        position: 'bottom-center',
        shape: 'pill',
        duration: 1500,
      });
      return;
    }
    copyLatexTableToClipboard(style, {
      contentID,
      id,
      caption: props.title,
      headers,
      rows,
    })
      .then(() =>
        showToast('Copied!', 'success', {
          position: 'bottom-center',
          shape: 'pill',
          duration: 1500,
        })
      )
      .catch((err) => {
        // eslint-disable-next-line no-console
        console.error('TablePane LaTeX export failed:', err);
        showToast('Failed to Copy', 'error', {
          position: 'bottom-center',
          shape: 'pill',
          duration: 1500,
        });
      });
  };

  // rendering
  // ---------

  const totalWidth =
    colWidths.reduce((sum, w) => sum + w, 0) + (editable ? 24 : 0);

  const editToggleButton = canEdit ? (
    <button
      key="table-edit-toggle-button"
      title={
        editable
          ? 'Lock editing for yourself'
          : 'Editing is locked for yourself -- click to unlock'
      }
      aria-pressed={editable}
      onClick={() => {
        const active = document.activeElement;
        if (
          tableRef.current &&
          active &&
          tableRef.current.contains(active) &&
          typeof active.blur === 'function'
        ) {
          active.blur();
        }
        setLocked((v) => !v);
      }}
      className={
        editable
          ? 'table-edit-toggle pull-right active'
          : 'table-edit-toggle pull-right'
      }
    >
      <Pencil size={11} />
    </button>
  ) : (
    ''
  );

  return (
    <Pane
      {...props}
      handleDownload={handleDownload}
      handleLatexExport={handleLatexExport}
      barwidgets={[editToggleButton]}
    >
      <div className="content-table" ref={tableRef}>
        <table
          className="table-native"
          style={{ tableLayout: 'fixed', width: totalWidth }}
        >
          <colgroup>
            {colWidths.map((w, i) => (
              <col key={i} style={{ width: w }} />
            ))}
            {editable && <col style={{ width: 24 }} />}
          </colgroup>
          <thead>
            <tr>
              {headers.map((h, c) => {
                const headerKey = getDraftKey('edit_header', null, c);
                const hasHeaderDraft = Object.prototype.hasOwnProperty.call(
                  drafts,
                  headerKey
                );
                return (
                  <th key={c} className="table-header-cell">
                    <div className="table-header-inner">
                      {editable ? (
                        <PropertyItem
                          type="text"
                          value={hasHeaderDraft ? drafts[headerKey] : h}
                          propId={c}
                          onStartEdit={() => recordEditStart(headerKey)}
                          onCancel={() => cancelEdit(headerKey)}
                          updateValue={(_, value) => editHeader(c, value, h)}
                          hasConflict={hasHeaderDraft}
                          inputTitle={
                            hasHeaderDraft ? formatConflictTitle(h) : undefined
                          }
                          blurStopPropagation={true}
                        />
                      ) : (
                        <span className="table-header-text">
                          {formatCell(h)}
                        </span>
                      )}
                      {editable && (
                        <button
                          type="button"
                          className="table-delete-col"
                          title="Delete column"
                          onClick={() => deleteCol(c)}
                        >
                          ×
                        </button>
                      )}
                    </div>
                    {editable && (
                      <div
                        className="col-resize-handle"
                        aria-hidden="true"
                        onMouseDown={(ev) => startResize('col', c, ev)}
                      />
                    )}
                  </th>
                );
              })}
              {editable && (
                <th className="table-add-col">
                  <button type="button" title="Add column" onClick={addCol}>
                    +
                  </button>
                </th>
              )}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, r) => {
              const cells =
                row.length === headers.length
                  ? row
                  : headers.map((_, i) => row[i] ?? '');
              return (
                <tr key={r} style={{ height: rowHeights[r] }}>
                  {cells.map((cell, c) => {
                    const isFirst = c === 0;
                    if (!editable) {
                      return (
                        <td key={c} className="table-cell table-cell-readonly">
                          {formatCell(cell)}
                        </td>
                      );
                    }
                    const cellKey = getDraftKey('edit_cell', r, c);
                    const hasCellDraft = Object.prototype.hasOwnProperty.call(
                      drafts,
                      cellKey
                    );
                    return (
                      <td
                        key={c}
                        className={
                          isFirst ? 'table-cell table-cell-first' : 'table-cell'
                        }
                      >
                        <div className="table-cell-inner">
                          <PropertyItem
                            type="text"
                            value={hasCellDraft ? drafts[cellKey] : cell}
                            propId={c}
                            onStartEdit={() => recordEditStart(cellKey)}
                            onCancel={() => cancelEdit(cellKey)}
                            updateValue={(_, value) =>
                              editCell(r, c, value, cell)
                            }
                            hasConflict={hasCellDraft}
                            inputTitle={
                              hasCellDraft
                                ? formatConflictTitle(cell)
                                : undefined
                            }
                            blurStopPropagation={true}
                          />
                          {isFirst && (
                            <button
                              type="button"
                              className="table-delete-row"
                              title="Delete row"
                              onClick={() => deleteRow(r)}
                            >
                              ×
                            </button>
                          )}
                        </div>
                        {isFirst && (
                          <div
                            className="row-resize-handle"
                            aria-hidden="true"
                            onMouseDown={(ev) => startResize('row', r, ev)}
                          />
                        )}
                      </td>
                    );
                  })}
                  {editable && <td />}
                </tr>
              );
            })}
            {editable && (
              <tr>
                <td colSpan={headers.length + 1} className="table-add-row">
                  <button type="button" onClick={addRow}>
                    + Add row
                  </button>
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </Pane>
  );
};

TablePane = React.memo(TablePane, (props, nextProps) => {
  if (props.contentID !== nextProps.contentID) return false;
  else if (props.content !== nextProps.content) return false;
  else if (props.version !== nextProps.version) return false;
  else if (props.title !== nextProps.title) return false;
  else if (props.comment !== nextProps.comment) return false;
  else if (props.h !== nextProps.h || props.w !== nextProps.w) return false;
  else if (props.editable !== nextProps.editable) return false;
  else if (
    Math.round(props.width) !== Math.round(nextProps.width) ||
    Math.round(props.height) !== Math.round(nextProps.height)
  )
    return false;
  else if (props.isFocused !== nextProps.isFocused) return false;
  return true;
});

export default TablePane;
