/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const isPlainObject = (val) =>
  Boolean(val) &&
  typeof val === 'object' &&
  !Array.isArray(val) &&
  !ArrayBuffer.isView(val);

const cloneEditableFields = (obj, seen = new WeakMap()) => {
  if (!isPlainObject(obj)) {
    return obj;
  }
  if (seen.has(obj)) {
    return seen.get(obj);
  }
  const cloned = {};
  seen.set(obj, cloned);
  Object.keys(obj).forEach((key) => {
    cloned[key] = cloneEditableFields(obj[key], seen);
  });
  return cloned;
};

const copyTrace = (trace) => {
  const copy = cloneEditableFields(trace);
  delete copy.xaxis;
  delete copy.yaxis;
  return copy;
};

const normalizeTraceName = (rawName) => {
  if (typeof rawName === 'string') {
    return rawName.trim();
  }
  if (rawName == null) {
    return '';
  }
  if (typeof rawName === 'number') {
    return Number.isFinite(rawName) ? String(rawName) : '';
  }
  return String(rawName).trim();
};

const getRawTraceName = (trace) => normalizeTraceName(trace?.name);

const getTraceDisplayName = (trace, traceIdx) =>
  getRawTraceName(trace) || `trace ${traceIdx}`;

const formatCompareTraceName = (
  paneLabel,
  rawName,
  traceIdx,
  duplicateNames
) => {
  const trimmed = normalizeTraceName(rawName);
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
  const targetName = normalizeTraceName(src.traceName);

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

  const unnamedIdx = src.unnamedIdx;
  if (Number.isInteger(unnamedIdx) && unnamedIdx >= 0) {
    let seenUnnamed = 0;
    for (let i = 0; i < data.length; i += 1) {
      const candidate = data[i];
      if (
        candidate &&
        typeof candidate === 'object' &&
        getRawTraceName(candidate) === ''
      ) {
        if (seenUnnamed === unnamedIdx) {
          return { trace: candidate, resolvedIdx: i };
        }
        seenUnnamed += 1;
      }
    }
    return { trace: null, resolvedIdx: traceIdx };
  }

  const fallbackCandidate = data[traceIdx];
  return fallbackCandidate && typeof fallbackCandidate === 'object'
    ? { trace: fallbackCandidate, resolvedIdx: traceIdx }
    : { trace: null, resolvedIdx: traceIdx };
};

const resolvePaneSource = (panes, src) => {
  const srcPane = src && typeof src.win === 'string' ? panes?.[src.win] : null;
  if (
    srcPane &&
    srcPane.type === 'plot' &&
    Array.isArray(srcPane.content?.data)
  ) {
    return {
      srcPane,
      ...resolveSourceTrace(srcPane.content.data, src),
    };
  }
  return { srcPane: null, trace: null, resolvedIdx: src?.traceIdx ?? -1 };
};

const getComparablePlots = (panes) => {
  if (!panes || typeof panes !== 'object') {
    return [];
  }
  const plotPanes = Object.values(panes)
    .filter(
      (pane) =>
        pane &&
        pane.type === 'plot' &&
        pane.content &&
        Array.isArray(pane.content.data) &&
        pane.content.data.length > 0
    )
    .sort((a, b) => (a.i ?? 0) - (b.i ?? 0));

  const titleCounts = new Map();
  plotPanes.forEach((pane) => {
    const rawTitle =
      typeof pane.title === 'string' && pane.title.trim()
        ? pane.title.trim()
        : pane.id;
    titleCounts.set(rawTitle, (titleCounts.get(rawTitle) || 0) + 1);
  });

  return plotPanes.map((pane) => {
    const rawTitle =
      typeof pane.title === 'string' && pane.title.trim()
        ? pane.title.trim()
        : pane.id;
    const title =
      titleCounts.get(rawTitle) > 1 ? `${rawTitle} [${pane.id}]` : rawTitle;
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
    const { srcPane, trace, resolvedIdx } = resolvePaneSource(panes, src);

    if (trace) {
      const rawTitle =
        typeof srcPane.title === 'string' && srcPane.title.trim()
          ? srcPane.title.trim()
          : src.win;
      sourceContentIDs.push(srcPane.contentID || '');
      sourceVersions.push(String(srcPane.version ?? 1));
      entries.push({
        win: src.win,
        rawTitle,
        origName: getRawTraceName(trace),
        traceIdx: resolvedIdx,
        trace,
        fromSnapshot: false,
      });
    } else if (fallbackData[idx] && typeof fallbackData[idx] === 'object') {
      sourceContentIDs.push('snapshot');
      sourceVersions.push('s');
      entries.push({
        win: src.win,
        rawTitle: src.win,
        origName: normalizeTraceName(src.traceName),
        traceIdx: src.traceIdx,
        trace: fallbackData[idx],
        fromSnapshot: true,
      });
    }
  });

  if (entries.length === 0) {
    return pane;
  }

  const winTitles = new Map();
  entries.forEach(({ win, rawTitle, fromSnapshot }) => {
    if (!fromSnapshot && !winTitles.has(win)) {
      winTitles.set(win, rawTitle);
    }
  });
  const titleCounts = new Map();
  winTitles.forEach((rawTitle) => {
    titleCounts.set(rawTitle, (titleCounts.get(rawTitle) || 0) + 1);
  });

  const nameCounts = new Map();
  entries.forEach(({ origName }) => {
    if (origName) {
      nameCounts.set(origName, (nameCounts.get(origName) || 0) + 1);
    }
  });
  const duplicateNames = new Set(
    Array.from(nameCounts.entries())
      .filter(([, count]) => count > 1)
      .map(([name]) => name)
  );

  const mergedData = entries.map(
    ({ win, rawTitle, traceIdx, trace, fromSnapshot }) => {
      const paneLabel =
        !fromSnapshot && titleCounts.get(rawTitle) > 1
          ? `${rawTitle} [${win}]`
          : rawTitle;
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
  getRawTraceName,
  normalizeTraceName,
  resolveComparePane,
  resolvePaneSource,
  resolveSourceTrace,
};
