/**
 * SPDX-License-Identifier: Apache-2.0
 * https://www.apache.org/licenses/LICENSE-2.0
 */

import './ScalarHistory.css';

import { History } from 'lucide-react';
import React, { useEffect, useRef, useState } from 'react';
import ReactModal from 'react-modal';

import serverPath from '../api/serverPath';
import { MODAL_STYLE } from '../settings';

const PAGE_SIZE = 1000;
const isCoordinate = (value) => value === null || Number.isFinite(value);
const describePoint = ({ x, y }) =>
  x === null || y === null ? 'gap' : `(${x}, ${y})`;

class ArchiveChanged extends Error {}

async function readPage(eid, win, historyID, offset, signal) {
  const response = await fetch(serverPath() + 'win_data', {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      eid,
      win,
      history: { history_id: historyID, offset, limit: PAGE_SIZE },
    }),
    signal,
  });
  if (response.status === 409) throw new ArchiveChanged();
  if (!response.ok) throw new Error('History unavailable');
  const page = await response.json();
  // Older servers ignore history_id. Don't display a page whose source
  // cannot be verified against the live pane.
  if (page?.history_id !== historyID) throw new ArchiveChanged();
  if (
    page.offset !== offset ||
    typeof page.has_more !== 'boolean' ||
    !Array.isArray(page.points) ||
    page.points.length > PAGE_SIZE ||
    !page.points.every((p) => isCoordinate(p?.x) && isCoordinate(p?.y))
  ) {
    throw new Error('Invalid history page');
  }
  return page;
}

// Keep Plotly's mutable data and layout separate from the live pane. Only the
// coordinates are archived, so live marker arrays and edits do not apply here.
function HistoryPlot({ points, content, contentID, dialog, onRetry }) {
  // Ranges and tick arrays belong to the live suffix, not the archived page.
  const source = content.data?.[0];
  const mode = source?.mode;
  const axis = (name) => {
    // Plotly refers to layout.yaxis2 as "y2" on the trace.
    const id = source?.[name];
    const suffix = typeof id === 'string' ? id.slice(1) : '';
    return content.layout?.[name + suffix];
  };
  const x = axis('xaxis');
  const y = axis('yaxis');
  const xType = x?.type;
  const yType = y?.type;
  const xTitle = x?.title?.text ?? x?.title;
  const yTitle = y?.title?.text ?? y?.title;
  const graph = useRef(null);
  const retry = useRef(null);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const first = points[0];
  const last = points[points.length - 1];

  // Earlier pages don't grow. Retry a failed draw from the cached points on
  // the next live update without redrawing healthy charts for every sample.
  useEffect(() => {
    if (failed) setAttempt((n) => n + 1);
  }, [contentID]);

  useEffect(() => {
    const node = graph.current;
    const visible = (p) => p && p.x !== null && p.y !== null;
    const isolated = points.some(
      (p, i) => visible(p) && !visible(points[i - 1]) && !visible(points[i + 1])
    );
    const trace = {
      type: 'scatter',
      // Text labels are not archived. Show the coordinates as markers
      // when the live trace would otherwise draw nothing.
      mode:
        points.length === 1 || mode === 'text' || mode === 'none'
          ? 'markers'
          : isolated && !mode?.includes('markers')
            ? 'lines+markers'
            : mode,
      x: points.map((p) => p.x),
      y: points.map((p) => p.y),
    };
    let active = true;
    async function draw() {
      try {
        await Plotly.newPlot(
          node,
          [trace],
          {
            margin: { t: 15, r: 25, b: 45, l: 60 },
            xaxis: { type: xType, title: { text: xTitle }, automargin: true },
            yaxis: { type: yType, title: { text: yTitle }, automargin: true },
          },
          { displayModeBar: false, responsive: true }
        );
        if (!active) return;
        // A live update can remove the focused Retry button. Keep Escape
        // and Tab working without stealing focus from other controls.
        if (retry.current === document.activeElement) dialog.current.focus();
        setFailed(false);
      } catch {
        if (active) setFailed(true);
      }
    }
    draw();
    return () => {
      active = false;
      Plotly.purge(node);
    };
  }, [points, mode, xType, xTitle, yType, yTitle, attempt, dialog]);

  // Keep a measurable target for the next draw, even after a failed one.
  return (
    <>
      <div
        ref={graph}
        role="img"
        aria-label={
          points.length === 1
            ? `Archived point ${describePoint(first)}`
            : `Archived plot of ${points.length} points ` +
              `from ${describePoint(first)} to ${describePoint(last)}`
        }
        style={{
          height: '100%',
          width: '100%',
          visibility: failed ? 'hidden' : undefined,
        }}
      />
      {failed && (
        <div role="alert">
          Could not draw this page.{' '}
          <button
            ref={retry}
            className="btn btn-default btn-sm"
            onClick={onRetry}
          >
            Retry
          </button>
        </div>
      )}
    </>
  );
}

function HistoryDialog({
  eid,
  win,
  historyID,
  title,
  content,
  contentID,
  onClose,
}) {
  const dialog = useRef(null);
  const [request, setRequest] = useState({ offset: 0 });
  const [page, setPage] = useState(null);
  const [failed, setFailed] = useState(null);
  const { offset } = request;

  useEffect(() => {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 30000);
    let active = true;
    readPage(eid, win, historyID, offset, controller.signal)
      .then((result) => {
        if (active) setPage({ ...result, contentID });
      })
      .catch((error) => {
        if (active) setFailed(error);
      })
      .finally(() => clearTimeout(timeout));
    return () => {
      active = false;
      clearTimeout(timeout);
      controller.abort();
    };
  }, [eid, win, historyID, request]);

  // Only the last page can grow. Coalesce live updates without restarting
  // the timer on every sample or cancelling a slow read mid-flight.
  const stale = page && !page.has_more && page.contentID !== contentID;
  useEffect(() => {
    if (!stale || failed) return;
    const timer = setTimeout(() => setRequest({ offset }), 500);
    return () => clearTimeout(timer);
  }, [stale, page, failed, offset]);

  const load = (offset) => {
    // The clicked control disappears or becomes disabled while loading.
    // Keep focus in the dialog so Escape and Tab continue to work.
    dialog.current.focus();
    setFailed(null);
    setPage(null);
    setRequest({ offset });
  };
  const count = page?.points.length;
  return (
    <ReactModal
      isOpen
      appElement={document.getElementById('app')}
      contentRef={(node) => {
        dialog.current = node;
      }}
      contentLabel="Plot history"
      onRequestClose={onClose}
      style={{
        overlay: { zIndex: 1050 },
        content: {
          ...MODAL_STYLE.content,
          width: 'min(840px, 94vw)',
          maxHeight: '94vh',
        },
      }}
    >
      <div className="scalar-history-row">
        <h2>Plot history · {title || win}</h2>
        <button className="btn btn-primary btn-sm" onClick={onClose}>
          Back to live
        </button>
      </div>
      <div className="scalar-history-chart">
        {failed instanceof ArchiveChanged ? (
          <div role="alert">
            The archive changed or could not be verified. Reconnect or reload
            the page before reopening history.
          </div>
        ) : failed ? (
          <div role="alert">
            Could not load the archived points.{' '}
            <button
              className="btn btn-default btn-sm"
              onClick={() => load(offset)}
            >
              Retry
            </button>
          </div>
        ) : page ? (
          count ? (
            <HistoryPlot
              points={page.points}
              dialog={dialog}
              content={content}
              contentID={page.has_more ? contentID : undefined}
              onRetry={() => load(offset)}
            />
          ) : (
            <p role="status">No archived points on this page.</p>
          )
        ) : (
          <p role="status">Loading history…</p>
        )}
      </div>
      <div className="scalar-history-row">
        <button
          className="btn btn-default btn-sm"
          disabled={
            offset === 0 ||
            failed instanceof ArchiveChanged ||
            (!page && !failed)
          }
          onClick={() => load(offset - PAGE_SIZE)}
        >
          Previous
        </button>
        <span role="status">
          {count === 1 && `Point ${offset + 1}`}
          {count > 1 && `Points ${offset + 1}–${offset + count}`}
        </span>
        <button
          className="btn btn-default btn-sm"
          disabled={!page?.has_more}
          onClick={() => load(offset + PAGE_SIZE)}
        >
          Next
        </button>
      </div>
    </ReactModal>
  );
}

export default function ScalarHistory(props) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button
        className="pull-right"
        title="View plot history"
        aria-label="View plot history"
        aria-haspopup="dialog"
        onClick={() => setOpen(true)}
      >
        <History size={12} aria-hidden="true" />
      </button>
      {open && <HistoryDialog {...props} onClose={() => setOpen(false)} />}
    </>
  );
}
