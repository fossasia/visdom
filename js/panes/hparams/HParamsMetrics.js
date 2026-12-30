/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import React, { useEffect, useMemo, useRef } from 'react';

import {
  buildGroupedMetricSeries,
  HParamsMessage,
  plotAxisStyle,
  plotBaseLayout,
  plotRevision,
  renderPlot,
  runColor,
  selectMetricSeries,
  useExperimentMetrics,
  usePlotResize,
} from './hparamsUtils';

const MAX_MISSING_NAMED = 3;

function missingNote(missing, metric) {
  if (missing.length === 0) return null;
  const named = missing.slice(0, MAX_MISSING_NAMED).join(', ');
  const rest = missing.length - MAX_MISSING_NAMED;
  const who = rest > 0 ? named + ' +' + rest + ' more' : named;
  return 'no ' + metric + ' logged by ' + who;
}

function groupedTraces(groups, metric) {
  return groups.flatMap((group) => {
    const color = runColor(group.colorIndex);
    const rgb = color
      .slice(1)
      .match(/../g)
      .map((channel) => parseInt(channel, 16));
    const band = {
      type: 'scatter',
      mode: 'lines',
      line: { color, width: 0 },
      legendgroup: group.key,
      showlegend: false,
      hoverinfo: 'skip',
      connectgaps: false,
    };

    // Plotly's tonexty fill can bridge null gaps, even with connectgaps off.
    // Give each contiguous range of populated steps its own fill pair.
    const bands = [];
    let start = 0;
    for (let end = 0; end <= group.x.length; end++) {
      if (end < group.x.length && group.count[end] > 0) continue;
      if (start < end) {
        const x = group.x.slice(start, end);
        bands.push(
          { ...band, x, y: group.lower.slice(start, end) },
          {
            ...band,
            x,
            y: group.upper.slice(start, end),
            fill: 'tonexty',
            fillcolor: 'rgba(' + rgb.join(',') + ',0.18)',
          }
        );
      }
      start = end + 1;
    }

    return [
      ...bands,
      {
        type: 'scatter',
        mode: 'lines+markers',
        name: group.label,
        legendgroup: group.key,
        x: group.x,
        y: group.median,
        customdata: group.count,
        connectgaps: false,
        line: { color, width: 2 },
        marker: { color, size: 4 },
        hovertemplate:
          '%{fullData.name}<br>step %{x}<br>' +
          metric +
          ' median %{y}<br>runs %{customdata}<extra></extra>',
      },
    ];
  });
}

var HParamsMetrics = (props) => {
  const {
    records,
    columnRecords,
    metric,
    onMetric,
    cacheRef,
    paramKeys,
    groupBy,
    onGroupBy,
  } = props;
  const plotRef = useRef(null);
  const { status, error, runs, experiments, metricKeys, refresh } =
    useExperimentMetrics(records, cacheRef);

  const colorIndex = useMemo(() => {
    const index = new Map();
    (columnRecords || []).forEach((record, i) => {
      if (record && record.env_id) index.set(record.env_id, i);
    });
    return index;
  }, [columnRecords]);

  const activeMetric = useMemo(() => {
    if (metric && metricKeys.indexOf(metric) > -1) return metric;
    return metricKeys.length > 0 ? metricKeys[0] : null;
  }, [metric, metricKeys]);

  const { plotted, missing } = useMemo(
    () => selectMetricSeries(runs, activeMetric, colorIndex),
    [runs, activeMetric, colorIndex]
  );

  const activeGroup = (paramKeys || []).includes(groupBy) ? groupBy : '';
  const {
    groups,
    included,
    excluded,
    missing: groupedMissing,
  } = useMemo(
    () =>
      activeGroup
        ? buildGroupedMetricSeries(
            experiments,
            records,
            activeGroup,
            activeMetric
          )
        : { groups: [], included: 0, excluded: 0, missing: [] },
    [experiments, records, activeGroup, activeMetric]
  );
  const hasData = activeGroup ? groups.length > 0 : plotted.length > 0;

  const xLabel = useMemo(() => {
    if (activeGroup || plotted.length === 0) return 'step';
    const indexed = plotted.filter((run) => run.usesIndex).length;
    if (indexed === 0) return 'step';
    return indexed === plotted.length ? 'observation' : 'step / observation';
  }, [plotted, activeGroup]);

  usePlotResize(plotRef);

  useEffect(() => {
    const el = plotRef.current;
    if (!el || !window.Plotly) return;
    if (!hasData || !activeMetric) {
      window.Plotly.purge(el);
      return;
    }

    const data = activeGroup
      ? groupedTraces(groups, activeMetric)
      : plotted.map((run) => ({
          type: 'scatter',
          mode: 'lines+markers',
          name: run.label,
          x: run.x,
          y: run.y,
          connectgaps: false,
          line: { color: runColor(run.colorIndex), width: 1.6 },
          marker: { color: runColor(run.colorIndex), size: 4 },
          hovertemplate:
            '%{fullData.name}<br>' +
            xLabel +
            ' %{x}<br>' +
            activeMetric +
            ' %{y}<extra></extra>',
        }));

    const visibleSeries = activeGroup ? groups : plotted;
    const points = visibleSeries.reduce(
      (total, series) => total + series.x.length,
      0
    );
    const layout = {
      ...plotBaseLayout(),
      margin: { l: 56, r: 16, t: 12, b: 44 },
      xaxis: {
        ...plotAxisStyle(),
        title: { text: xLabel, font: { size: 11 } },
      },
      yaxis: {
        ...plotAxisStyle(),
        title: { text: activeMetric, font: { size: 11 } },
      },
      showlegend: true,
      legend: { font: { size: 10 } },
      hovermode: 'closest',
      datarevision: plotRevision(
        activeMetric,
        activeGroup,
        visibleSeries.map((series) => series.key || series.env_id).join('|'),
        points
      ),
    };

    renderPlot(el, data, layout, 'hparams_metrics.png');
  }, [plotted, groups, activeGroup, hasData, activeMetric, xLabel]);

  if (records.length === 0) {
    return (
      <HParamsMessage wrapClass="hparams-metrics-wrap">
        Pick one or more runs in the table to plot their metric history.
      </HParamsMessage>
    );
  }

  if (status === 'error') {
    return (
      <HParamsMessage wrapClass="hparams-metrics-wrap" tone="error">
        {error}{' '}
        <button type="button" className="hparams-link-btn" onClick={refresh}>
          Retry
        </button>
      </HParamsMessage>
    );
  }

  if (status === 'ready' && metricKeys.length === 0) {
    return (
      <HParamsMessage wrapClass="hparams-metrics-wrap">
        None of these runs logged any metrics.
      </HParamsMessage>
    );
  }

  const note = missingNote(
    activeGroup ? groupedMissing : missing,
    activeMetric
  );

  return (
    <div className="hparams-metrics-wrap">
      <div className="hparams-toolbar">
        <label className="hparams-colorby">
          metric
          <select
            className="hparams-metric-select"
            value={activeMetric || ''}
            onChange={(e) => onMetric(e.target.value)}
            disabled={metricKeys.length === 0}
            aria-label="Metric to plot"
          >
            {metricKeys.map((key) => (
              <option key={key} value={key}>
                {key}
              </option>
            ))}
          </select>
        </label>
        <label className="hparams-colorby">
          group by
          <select
            className="hparams-metric-select"
            value={activeGroup}
            onChange={(e) => onGroupBy(e.target.value)}
            disabled={!paramKeys || paramKeys.length === 0}
            aria-label="Group metrics by parameter"
          >
            <option value="">Individual runs</option>
            {(paramKeys || []).map((key) => (
              <option key={key} value={key}>
                {key}
              </option>
            ))}
          </select>
        </label>
        <span className="hparams-plot-note">
          {activeGroup
            ? groups.length + ' groups, ' + included
            : plotted.length}{' '}
          of {records.length} {records.length === 1 ? 'run' : 'runs'}
          {activeGroup ? ' (median and middle 50%)' : ''}
          {activeGroup && excluded > 0
            ? ' (' + excluded + ' without parameter or logged steps)'
            : ''}
          {note ? ' · ' + note : ''}
        </span>
        <button type="button" className="hparams-link-btn" onClick={refresh}>
          Refresh
        </button>
      </div>
      <div className="hparams-metrics-plot" ref={plotRef} />
      {status === 'loading' ? (
        <div className="hparams-plot-overlay">Loading metric history…</div>
      ) : !hasData && activeMetric ? (
        <div className="hparams-plot-overlay">
          {activeGroup
            ? 'No selected runs have this parameter and logged steps.'
            : 'No run logged ' + activeMetric + ' yet.'}
        </div>
      ) : null}
    </div>
  );
};

export default React.memo(HParamsMetrics);
