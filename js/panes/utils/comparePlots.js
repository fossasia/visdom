/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const copyTrace = (trace) => {
  const copy = Object.assign({}, trace);
  delete copy.xaxis;
  delete copy.yaxis;
  if (copy.marker && typeof copy.marker === 'object') {
    copy.marker = Object.assign({}, copy.marker);
    if (copy.marker.line && typeof copy.marker.line === 'object') {
      copy.marker.line = Object.assign({}, copy.marker.line);
    }
  }
  return copy;
};

const getRawTraceName = (trace) => {
  const rawName = trace?.name;
  return typeof rawName === 'string'
    ? rawName.trim()
    : rawName == null
      ? ''
      : String(rawName).trim();
};

const getTraceDisplayName = (trace, traceIdx) =>
  getRawTraceName(trace) || `trace ${traceIdx}`;

const formatCompareTraceName = (
  paneLabel,
  rawName,
  traceIdx,
  duplicateNames
) => {
  const trimmed =
    typeof rawName === 'string'
      ? rawName.trim()
      : rawName == null
        ? ''
        : String(rawName).trim();
  if (!trimmed) {
    return paneLabel ? `${paneLabel} (trace ${traceIdx})` : `trace ${traceIdx}`;
  }
  if (/^\d+$/.test(trimmed)) {
    return paneLabel ? `${paneLabel} (${trimmed})` : trimmed;
  }
  if (duplicateNames.has(trimmed) && paneLabel) {
    return `${paneLabel}: ${trimmed}`;
  }
  return trimmed;
};

const resolveSourceTrace = (data, src) => {
  if (!Array.isArray(data) || !src) {
    return { trace: null, resolvedIdx: src?.traceIdx ?? -1 };
  }
  const traceIdx = src.traceIdx;
  const targetName =
    typeof src.traceName === 'string' ? src.traceName.trim() : '';

  if (targetName) {
    const candidate = data[traceIdx];
    if (
      candidate &&
      typeof candidate === 'object' &&
      getRawTraceName(candidate) === targetName
    ) {
      return { trace: candidate, resolvedIdx: traceIdx };
    }
    const matchedIdx = data.findIndex(
      (item) =>
        item && typeof item === 'object' && getRawTraceName(item) === targetName
    );
    if (matchedIdx !== -1) {
      return { trace: data[matchedIdx], resolvedIdx: matchedIdx };
    }
    return { trace: null, resolvedIdx: traceIdx };
  }

  const fallbackCandidate = data[traceIdx];
  return fallbackCandidate && typeof fallbackCandidate === 'object'
    ? { trace: fallbackCandidate, resolvedIdx: traceIdx }
    : { trace: null, resolvedIdx: traceIdx };
};

const getComparablePlots = (panes) => {
  if (!panes || typeof panes !== 'object') {
    return [];
  }
  return Object.values(panes)
    .filter(
      (pane) =>
        pane &&
        pane.type === 'plot' &&
        pane.content &&
        Array.isArray(pane.content.data) &&
        pane.content.data.length > 0
    )
    .sort((a, b) => (a.i ?? 0) - (b.i ?? 0))
    .map((pane) => {
      const title =
        typeof pane.title === 'string' && pane.title.trim()
          ? pane.title.trim()
          : pane.id;
      return {
        win: pane.id,
        title,
        traces: pane.content.data.map((trace, traceIdx) => ({
          win: pane.id,
          traceIdx,
          rawName: getRawTraceName(trace),
          name: getTraceDisplayName(trace, traceIdx),
          type: trace?.type || 'plot',
        })),
      };
    });
};

const resolveComparePane = (pane, panes) => {
  if (!pane || pane.type !== 'compare_plot') {
    return pane;
  }
  const sources = Array.isArray(pane.sources) ? pane.sources : [];
  if (sources.length === 0) {
    return pane;
  }

  const fallbackData = Array.isArray(pane.content?.data)
    ? pane.content.data
    : [];
  const entries = [];
  const sourceContentIDs = [];
  const sourceVersions = [];

  sources.forEach((src, idx) => {
    if (!src || typeof src.win !== 'string') {
      return;
    }
    const srcPane = panes?.[src.win];
    const resolved =
      srcPane && srcPane.type === 'plot' && Array.isArray(srcPane.content?.data)
        ? resolveSourceTrace(srcPane.content.data, src)
        : { trace: null, resolvedIdx: src.traceIdx };

    if (resolved.trace) {
      const paneLabel =
        typeof srcPane.title === 'string' && srcPane.title.trim()
          ? srcPane.title.trim()
          : src.win;
      sourceContentIDs.push(srcPane.contentID || '');
      sourceVersions.push(String(srcPane.version ?? 1));
      entries.push({
        paneLabel,
        traceIdx: resolved.resolvedIdx,
        trace: resolved.trace,
        fromSnapshot: false,
      });
    } else if (fallbackData[idx] && typeof fallbackData[idx] === 'object') {
      sourceContentIDs.push('snapshot');
      sourceVersions.push('s');
      entries.push({
        paneLabel: src.win,
        traceIdx: src.traceIdx,
        trace: fallbackData[idx],
        fromSnapshot: true,
      });
    }
  });

  if (entries.length === 0) {
    return pane;
  }

  const nameCounts = new Map();
  entries.forEach(({ trace, fromSnapshot }) => {
    if (fromSnapshot) return;
    const trimmed = getRawTraceName(trace);
    if (trimmed) {
      nameCounts.set(trimmed, (nameCounts.get(trimmed) || 0) + 1);
    }
  });
  const duplicateNames = new Set(
    Array.from(nameCounts.entries())
      .filter(([, count]) => count > 1)
      .map(([name]) => name)
  );

  const mergedData = entries.map(
    ({ paneLabel, traceIdx, trace, fromSnapshot }) => {
      const cloned = copyTrace(trace);
      if (!fromSnapshot) {
        cloned.name = formatCompareTraceName(
          paneLabel,
          trace.name,
          traceIdx,
          duplicateNames
        );
      }
      return cloned;
    }
  );

  const baseLayout =
    pane.content?.layout && typeof pane.content.layout === 'object'
      ? Object.assign({}, pane.content.layout)
      : {};
  baseLayout.showlegend = true;

  return {
    ...pane,
    contentID: `${pane.contentID || pane.id}:${sourceContentIDs.join('|')}`,
    datarevision: `${pane.version ?? 1}:${sourceVersions.join('|')}`,
    content: {
      ...(pane.content || {}),
      data: mergedData,
      layout: baseLayout,
    },
  };
};

export {
  formatCompareTraceName,
  getComparablePlots,
  resolveComparePane,
  resolveSourceTrace,
};
