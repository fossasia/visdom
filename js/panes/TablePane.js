/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import './TablePane.css';

import { Pencil, Search, X } from 'lucide-react';
import React, { useContext, useEffect, useMemo, useRef, useState } from 'react';

import ApiContext from '../api/ApiContext';
import { showToast } from '../toasts/toastEvents';
import Pane from './Pane';
import PropertyItem from './PropertyItem';
import { copyLatexTableToClipboard } from './utils/LatexExport';

const DEFAULT_COL_WIDTH = 120;
const DEFAULT_ROW_HEIGHT = 28;
const MIN_COL_WIDTH = 40;
const MIN_ROW_HEIGHT = 18;
const NO_SORT = { col: null, dir: null, headerKey: null };

// React renders nothing for a boolean child, so a read-only `true` or
// `false` cell would show up blank. Spell it out the way the editable
// input and the CSV export already do.
const formatCell = (value) =>
  typeof value === 'boolean' ? String(value) : value;

const headerText = (value) => String(formatCell(value ?? ''));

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

const sortGlyph = (dir) => {
  if (dir === 'asc') return '▲';
  if (dir === 'desc') return '▼';
  return '⇅';
};

const nextSort = (current, col, key) => {
  if (current.col !== col) return { col, dir: 'asc', headerKey: key };
  if (current.dir === 'asc') return { col, dir: 'desc', headerKey: key };
  return NO_SORT;
};

const ariaSort = (sort, col) => {
  if (sort.col !== col) return 'none';
  return sort.dir === 'asc' ? 'ascending' : 'descending';
};

const isMissingCell = (value) =>
  value === null ||
  value === undefined ||
  (typeof value === 'number' && Number.isNaN(value)) ||
  (typeof value === 'string' && value.trim() === '');

const parseExactNumeric = (value) => {
  let raw = null;
  if (typeof value === 'number' && Number.isFinite(value)) {
    raw = String(value);
  } else if (typeof value === 'string') {
    const trimmed = value.trim();
    if (trimmed !== '' && NUMERIC.test(trimmed)) {
      raw = trimmed;
    }
  }
  if (raw === null) return null;

  let negative = false;
  let body = raw;
  if (body[0] === '-') {
    negative = true;
    body = body.slice(1);
  } else if (body[0] === '+') {
    body = body.slice(1);
  }

  let exp = 0;
  const eIdx = body.search(/[eE]/);
  if (eIdx !== -1) {
    exp = parseInt(body.slice(eIdx + 1), 10);
    body = body.slice(0, eIdx);
  }

  const dotIdx = body.indexOf('.');
  let intPart = dotIdx === -1 ? body : body.slice(0, dotIdx);
  let fracPart = dotIdx === -1 ? '' : body.slice(dotIdx + 1);

  const combined = intPart + fracPart;
  const firstNonZero = combined.search(/[1-9]/);
  if (firstNonZero === -1) {
    return { zero: true, negative: false, digits: '0', exponent: 0 };
  }

  const exponent = intPart.length - firstNonZero - 1 + exp;
  const digits = combined.slice(firstNonZero).replace(/0+$/, '');
  return { zero: false, negative, digits, exponent };
};

const compareExactNumbers = (a, b) => {
  if (a.zero && b.zero) return 0;
  if (a.zero) return b.negative ? 1 : -1;
  if (b.zero) return a.negative ? -1 : 1;
  if (a.negative !== b.negative) return a.negative ? -1 : 1;

  let magCmp = 0;
  if (a.exponent !== b.exponent) {
    magCmp = a.exponent < b.exponent ? -1 : 1;
  } else if (a.digits !== b.digits) {
    magCmp = a.digits < b.digits ? -1 : 1;
  }
  return a.negative ? -magCmp : magCmp;
};

const compareCells = (a, b, dir) => {
  const ma = isMissingCell(a);
  const mb = isMissingCell(b);
  if (ma && mb) return 0;
  if (ma) return 1;
  if (mb) return -1;

  const na = parseExactNumeric(a);
  const nb = parseExactNumeric(b);
  let cmp = 0;
  if (na !== null && nb !== null) {
    cmp = compareExactNumbers(na, nb);
  } else if (na !== null) {
    cmp = -1;
  } else if (nb !== null) {
    cmp = 1;
  } else {
    const sa = String(formatCell(a));
    const sb = String(formatCell(b));
    cmp = sa.localeCompare(sb, undefined, { sensitivity: 'base' });
    if (cmp === 0) {
      cmp = sa < sb ? -1 : sa > sb ? 1 : 0;
    }
  }
  return dir === 'desc' ? -cmp : cmp;
};

const rowMatchesQuery = (cells, normalizedQuery) =>
  cells.some(
    (cell) =>
      cell !== null &&
      cell !== undefined &&
      String(formatCell(cell)).toLowerCase().includes(normalizedQuery)
  );

var TablePane = function (props) {
  const { sendTableEdit, sessionInfo } = useContext(ApiContext);
  const { envID, id, contentID, content } = props;
  const { headers = [], rows = [] } = content || {};
  const canEdit = props.editable !== false && !sessionInfo?.readonly;
  const [locked, setLocked] = useState(false);
  const [searchQuery, setSearchQuery] = useState('');
  const [sort, setSort] = useState(NO_SORT);
  const pendingFocusColRef = useRef(null);

  const headersKey = headers.map(headerText).join('\0');

  useEffect(() => {
    setSearchQuery('');
    setSort(NO_SORT);
  }, [id, contentID]);

  useEffect(() => {
    setSort((prev) => {
      if (prev.col === null) return prev;
      if (
        prev.col >= 0 &&
        prev.col < headers.length &&
        headerText(headers[prev.col]) === prev.headerKey
      ) {
        return prev;
      }
      const matches = [];
      for (let i = 0; i < headers.length; i++) {
        if (headerText(headers[i]) === prev.headerKey) {
          matches.push(i);
        }
      }
      if (matches.length === 1) {
        return { ...prev, col: matches[0] };
      }
      return NO_SORT;
    });
  }, [headersKey]);

  const activeSort =
    sort.col !== null && sort.col >= 0 && sort.col < headers.length
      ? sort
      : NO_SORT;
  const normalizedQuery = searchQuery.trim().toLowerCase();
  const isFiltered = normalizedQuery.length > 0;
  const isSorted = activeSort.col !== null;
  const isViewModified = isFiltered || isSorted;
  const editable = canEdit && !locked && !isViewModified;

  const [colWidths, setColWidths] = useState(() =>
    headers.map(() => DEFAULT_COL_WIDTH)
  );
  const [rowHeights, setRowHeights] = useState(() =>
    rows.map(() => DEFAULT_ROW_HEIGHT)
  );
  const dragState = useRef(null);
  const tableRef = useRef(null);

  useEffect(() => {
    setColWidths((w) => headers.map((_, i) => w[i] ?? DEFAULT_COL_WIDTH));
  }, [headers.length]);

  useEffect(() => {
    setRowHeights((h) => rows.map((_, i) => h[i] ?? DEFAULT_ROW_HEIGHT));
  }, [rows.length]);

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

  const editCell = (r, c, value) =>
    sendTableEdit(envID, id, 'edit_cell', { row: r, col: c, value });
  const editHeader = (c, value) =>
    sendTableEdit(envID, id, 'edit_header', { col: c, value });
  const addRow = () =>
    sendTableEdit(envID, id, 'add_row', { values: headers.map(() => '') });
  const deleteRow = (r) => sendTableEdit(envID, id, 'delete_row', { row: r });
  const addCol = () =>
    sendTableEdit(envID, id, 'add_col', {
      name: `Column ${headers.length + 1}`,
    });
  const deleteCol = (c) => sendTableEdit(envID, id, 'delete_col', { col: c });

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

  // sorting & filtering
  // -------------------

  const blurActiveCell = () => {
    const active = document.activeElement;
    if (
      tableRef.current &&
      active &&
      active.tagName === 'INPUT' &&
      !active.classList.contains('table-search-input') &&
      tableRef.current.contains(active) &&
      typeof active.blur === 'function'
    ) {
      active.blur();
    }
  };

  useEffect(() => {
    const colToFocus = pendingFocusColRef.current;
    if (colToFocus === null || !tableRef.current) return;
    pendingFocusColRef.current = null;
    const btn = tableRef.current.querySelector(
      `th.table-header-cell[data-col-index="${colToFocus}"] .table-sort-btn`
    );
    if (btn && typeof btn.focus === 'function') {
      btn.focus();
    }
  }, [editable, activeSort.col, activeSort.dir]);

  const handleSort = (col) => {
    const active = document.activeElement;
    const sortBtnWasFocused = Boolean(
      tableRef.current &&
      active &&
      tableRef.current.contains(active) &&
      active.classList.contains('table-sort-btn')
    );
    blurActiveCell();
    if (sortBtnWasFocused) {
      pendingFocusColRef.current = col;
    }
    const key = headerText(headers[col]);
    setSort((prev) => {
      const current =
        prev.col !== null && prev.col >= 0 && prev.col < headers.length
          ? prev
          : NO_SORT;
      return nextSort(current, col, key);
    });
  };

  const handleResetView = () => {
    setSearchQuery('');
    setSort(NO_SORT);
  };

  const displayRows = useMemo(() => {
    const indexed = rows.map((row, originalIndex) => {
      const cells =
        row.length === headers.length
          ? row
          : headers.map((_, i) => row[i] ?? '');
      return { cells, originalIndex };
    });
    const filtered = isFiltered
      ? indexed.filter(({ cells }) => rowMatchesQuery(cells, normalizedQuery))
      : indexed;
    if (!isSorted) return filtered;
    return filtered.slice().sort((a, b) => {
      const cmp = compareCells(
        a.cells[activeSort.col],
        b.cells[activeSort.col],
        activeSort.dir
      );
      return cmp !== 0 ? cmp : a.originalIndex - b.originalIndex;
    });
  }, [
    content,
    contentID,
    rows,
    headers,
    isFiltered,
    normalizedQuery,
    isSorted,
    activeSort,
  ]);

  // rendering
  // ---------

  const totalWidth =
    colWidths.reduce((sum, w) => sum + w, 0) + (editable ? 24 : 0);

  const editToggleButton = canEdit ? (
    <button
      key="table-edit-toggle-button"
      title={
        isViewModified
          ? 'Clear sort and search to edit'
          : editable
            ? 'Lock editing for yourself'
            : 'Editing is locked for yourself -- click to unlock'
      }
      aria-pressed={editable}
      disabled={isViewModified}
      onClick={() => {
        blurActiveCell();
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

  const showToolbar = headers.length > 0 || rows.length > 0;

  return (
    <Pane
      {...props}
      handleDownload={handleDownload}
      handleLatexExport={handleLatexExport}
      barwidgets={[editToggleButton]}
    >
      <div className="content-table" ref={tableRef}>
        {showToolbar && (
          <div className="table-toolbar">
            <div className="table-search-wrap">
              <Search
                size={12}
                className="table-search-icon"
                aria-hidden="true"
              />
              <input
                type="text"
                className="table-search-input"
                value={searchQuery}
                onChange={(ev) => setSearchQuery(ev.target.value)}
                placeholder="Search rows..."
                aria-label="Search rows"
              />
              {searchQuery && (
                <button
                  type="button"
                  className="table-search-clear"
                  aria-label="Clear search"
                  title="Clear search"
                  onClick={() => setSearchQuery('')}
                >
                  <X size={11} />
                </button>
              )}
            </div>
            {isFiltered && (
              <span className="table-toolbar-count">
                {displayRows.length} of {rows.length}{' '}
                {rows.length === 1 ? 'row' : 'rows'}
              </span>
            )}
            {isViewModified && canEdit && !locked && (
              <span className="table-toolbar-notice">
                Editing paused while sorted/filtered
              </span>
            )}
            {isViewModified && (
              <button
                type="button"
                className="table-toolbar-reset"
                onClick={handleResetView}
              >
                Reset
              </button>
            )}
          </div>
        )}
        <div className="table-scroll">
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
                  const headerLabel = String(formatCell(h ?? ''));
                  const isColSorted = activeSort.col === c;
                  const columnTitle = headerLabel || `column ${c + 1}`;
                  const sortLabel = `Sort by ${columnTitle}`;
                  return (
                    <th
                      key={c}
                      scope="col"
                      data-col-index={c}
                      aria-sort={ariaSort(activeSort, c)}
                      className={
                        isColSorted
                          ? 'table-header-cell table-header-sorted'
                          : 'table-header-cell'
                      }
                    >
                      <div className="table-header-inner">
                        {editable ? (
                          <>
                            <PropertyItem
                              type="text"
                              value={h}
                              propId={c}
                              updateValue={(_, value) => editHeader(c, value)}
                              blurStopPropagation={true}
                            />
                            <button
                              type="button"
                              className="table-sort-btn"
                              title={sortLabel}
                              aria-label={sortLabel}
                              onClick={() => handleSort(c)}
                            >
                              <span
                                className="table-sort-caret table-sort-caret-idle"
                                aria-hidden="true"
                              >
                                {sortGlyph(null)}
                              </span>
                            </button>
                            <button
                              type="button"
                              className="table-delete-col"
                              title="Delete column"
                              onClick={() => deleteCol(c)}
                            >
                              ×
                            </button>
                          </>
                        ) : (
                          <button
                            type="button"
                            className="table-sort-btn table-sort-btn-full"
                            title={sortLabel}
                            onClick={() => handleSort(c)}
                          >
                            <span className="table-header-text">
                              {formatCell(h)}
                            </span>
                            <span
                              className={
                                'table-sort-caret ' +
                                (isColSorted
                                  ? 'table-sort-caret-active'
                                  : 'table-sort-caret-idle')
                              }
                              aria-hidden="true"
                            >
                              {sortGlyph(isColSorted ? activeSort.dir : null)}
                            </span>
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
              {isFiltered && displayRows.length === 0 ? (
                <tr>
                  <td
                    colSpan={Math.max(headers.length, 1)}
                    className="table-no-matches"
                  >
                    No matching rows.
                  </td>
                </tr>
              ) : (
                displayRows.map(({ cells, originalIndex }) => (
                  <tr
                    key={originalIndex}
                    style={{ height: rowHeights[originalIndex] }}
                  >
                    {cells.map((cell, c) => {
                      const isFirst = c === 0;
                      if (!editable) {
                        return (
                          <td
                            key={c}
                            className="table-cell table-cell-readonly"
                          >
                            {formatCell(cell)}
                          </td>
                        );
                      }
                      return (
                        <td
                          key={c}
                          className={
                            isFirst
                              ? 'table-cell table-cell-first'
                              : 'table-cell'
                          }
                        >
                          <div className="table-cell-inner">
                            <PropertyItem
                              type="text"
                              value={cell}
                              propId={c}
                              updateValue={(_, value) =>
                                editCell(originalIndex, c, value)
                              }
                              blurStopPropagation={true}
                            />
                            {isFirst && (
                              <button
                                type="button"
                                className="table-delete-row"
                                title="Delete row"
                                onClick={() => deleteRow(originalIndex)}
                              >
                                ×
                              </button>
                            )}
                          </div>
                          {isFirst && (
                            <div
                              className="row-resize-handle"
                              aria-hidden="true"
                              onMouseDown={(ev) =>
                                startResize('row', originalIndex, ev)
                              }
                            />
                          )}
                        </td>
                      );
                    })}
                    {editable && <td />}
                  </tr>
                ))
              )}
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
      </div>
    </Pane>
  );
};

TablePane = React.memo(TablePane, (props, nextProps) => {
  if (props.contentID !== nextProps.contentID) return false;
  else if (props.content !== nextProps.content) return false;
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
