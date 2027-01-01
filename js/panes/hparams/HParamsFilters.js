/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import Slider from 'rc-slider';
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';

import {
  COLUMN_GROUPS,
  formatValue,
  keepsMissing,
  sameValue,
} from './hparamsUtils';

const entryFor = (spec, entry) =>
  entry ||
  (spec.kind === 'range'
    ? { lo: spec.min, hi: spec.max, includeMissing: true }
    : { values: [], includeMissing: true });

function formatBound(value) {
  const label = formatValue(value);
  return Number(label) === value ? label : String(value);
}

const RangeFilter = ({ spec, entry, onChange }) => {
  const normalized = spec.normalized;
  const bounds = [entry ? entry.lo : spec.min, entry ? entry.hi : spec.max];
  const span = spec.max - spec.min;
  const halfSpan = spec.max / 2 - spec.min / 2;
  const sliderMin = normalized ? 0 : spec.min;
  const sliderMax = normalized ? 100 : spec.max;
  const toSliderValue = (value) => {
    if (!normalized) return value;
    const ratio = Number.isFinite(span)
      ? (value - spec.min) / span
      : (value / 2 - spec.min / 2) / halfSpan;
    return Math.round((ratio * 100) / spec.step) * spec.step;
  };
  const fromSliderValue = (value) => {
    if (!normalized) return value;
    if (value <= sliderMin) return spec.min;
    if (value >= sliderMax) return spec.max;
    const proportion = value / 100;
    const raw = Number.isFinite(span)
      ? spec.min + proportion * span
      : spec.min * (1 - proportion) + spec.max * proportion;
    const interpolated = Math.min(spec.max, Math.max(spec.min, raw));
    const rounded = Number(interpolated.toPrecision(15));
    const stepSize = Number.isFinite(span) ? span / 100 : halfSpan / 50;
    if (
      Number.isFinite(rounded) &&
      rounded >= spec.min &&
      rounded <= spec.max &&
      Math.abs(rounded - interpolated) <= stepSize * 1e-12
    ) {
      return rounded;
    }
    return interpolated;
  };
  const [dragging, setDragging] = useState(null);
  const positions = bounds.map(toSliderValue);
  const toBound = (value, index) =>
    value === positions[index] ? bounds[index] : fromSliderValue(value);
  const sliderValue = dragging || positions;
  const labels = sliderValue.map(toBound).map(formatBound);

  useEffect(() => {
    setDragging(null);
  }, [entry, spec.min, spec.max, spec.normalized]);

  const commit = (next) => {
    setDragging(null);
    onChange(spec.id, {
      ...entryFor(spec, entry),
      lo: toBound(next[0], 0),
      hi: toBound(next[1], 1),
    });
  };

  return (
    <div className="hparams-filter-range">
      <div className="hparams-filter-bounds">
        <span>{labels[0]}</span>
        <span>{labels[1]}</span>
      </div>
      <Slider
        range
        min={sliderMin}
        max={sliderMax}
        step={spec.step}
        value={sliderValue}
        allowCross={false}
        onChange={(next) => setDragging(next)}
        onChangeComplete={commit}
        ariaLabelForHandle={[spec.label + ' minimum', spec.label + ' maximum']}
        ariaValueTextFormatterForHandle={[() => labels[0], () => labels[1]]}
      />
    </div>
  );
};

const CategoryFilter = ({ spec, entry, onChange }) => {
  const selected = (entry && entry.values) || [];
  const toggle = (value) => {
    const next = selected.slice();
    const at = next.findIndex((picked) => sameValue(picked, value));
    if (at === -1) next.push(value);
    else next.splice(at, 1);
    onChange(spec.id, { ...entryFor(spec, entry), values: next });
  };

  return (
    <div className="hparams-filter-categories">
      {spec.values.map((value, index) => (
        <label className="hparams-filter-check" key={index}>
          <input
            type="checkbox"
            checked={selected.some((picked) => sameValue(picked, value))}
            onChange={() => toggle(value)}
          />
          <span>{formatValue(value)}</span>
        </label>
      ))}
    </div>
  );
};

const FilterSection = React.memo(function FilterSection({
  spec,
  entry,
  onChange,
}) {
  const toggleMissing = () => {
    onChange(spec.id, {
      ...entryFor(spec, entry),
      includeMissing: !keepsMissing(entry),
    });
  };

  return (
    <div className="hparams-filter-row">
      <div className="hparams-filter-label" title={spec.label}>
        {spec.label}
      </div>
      {spec.kind === 'range' ? (
        <RangeFilter spec={spec} entry={entry} onChange={onChange} />
      ) : (
        <CategoryFilter spec={spec} entry={entry} onChange={onChange} />
      )}
      <label
        className="hparams-filter-check hparams-filter-missing"
        title={
          spec.missing === 0
            ? 'Every run has a value for ' + spec.label
            : spec.missing + ' run(s) have no value for ' + spec.label
        }
      >
        <input
          type="checkbox"
          checked={keepsMissing(entry)}
          onChange={toggleMissing}
        />
        <span>include missing ({spec.missing})</span>
      </label>
    </div>
  );
});

const HParamsFilters = ({
  specs,
  statuses,
  filters,
  setFilters,
  setSearch,
  onClose,
  visibleCount,
  totalCount,
}) => {
  const setColumn = useCallback(
    (id, entry) => {
      setFilters((prev) => ({
        ...prev,
        columns: { ...prev.columns, [id]: entry },
      }));
    },
    [setFilters]
  );

  const toggleStatus = useCallback(
    (status) => {
      setFilters((prev) => {
        const next = (prev.statuses || []).slice();
        const at = next.indexOf(status);
        if (at === -1) next.push(status);
        else next.splice(at, 1);
        return { ...prev, statuses: next };
      });
    },
    [setFilters]
  );

  const clearAll = useCallback(() => {
    setFilters({ statuses: [], columns: {} });
    setSearch('');
  }, [setFilters, setSearch]);

  const groups = useMemo(
    () =>
      COLUMN_GROUPS.map((group) => ({
        ...group,
        specs: specs.filter((spec) => spec.group === group.key),
      })).filter((group) => group.specs.length > 0),
    [specs]
  );

  const rootRef = useRef(null);

  useEffect(() => {
    const el = rootRef.current;
    if (!el) return undefined;
    const onKeyDown = (e) => {
      if (e.key !== 'Escape') return;
      e.stopPropagation();
      onClose();
    };
    el.addEventListener('keydown', onKeyDown);
    return () => el.removeEventListener('keydown', onKeyDown);
  }, [onClose]);

  return (
    <div className="hparams-filters" ref={rootRef}>
      <div className="hparams-filters-head">
        <span className="hparams-filters-title">Filters</span>
        <button
          type="button"
          className="hparams-filters-close"
          onClick={onClose}
          aria-label="Close filters"
          title="Close filters"
        >
          ✕
        </button>
      </div>

      <div className="hparams-filters-body">
        {statuses.length > 0 ? (
          <div className="hparams-filter-group">
            <div className="hparams-filter-eyebrow">status</div>
            <div className="hparams-filter-categories">
              {statuses.map((status) => (
                <label className="hparams-filter-check" key={status}>
                  <input
                    type="checkbox"
                    checked={(filters.statuses || []).indexOf(status) !== -1}
                    onChange={() => toggleStatus(status)}
                  />
                  <span>{status}</span>
                </label>
              ))}
            </div>
          </div>
        ) : null}

        {groups.map((group) => (
          <div className="hparams-filter-group" key={group.key}>
            <div className="hparams-filter-eyebrow">{group.label}</div>
            {group.specs.map((spec) => (
              <FilterSection
                key={spec.id}
                spec={spec}
                entry={filters.columns[spec.id]}
                onChange={setColumn}
              />
            ))}
          </div>
        ))}

        {groups.length === 0 ? (
          <div className="hparams-filter-none">
            No params or metrics can be filtered on.
          </div>
        ) : null}
      </div>

      <div className="hparams-filters-foot">
        <span className="hparams-filters-count">
          showing <b>{visibleCount}</b> of {totalCount} runs
        </span>
        <button
          type="button"
          className="hparams-dir-btn"
          onClick={clearAll}
          title="Clear every filter"
        >
          clear all
        </button>
      </div>
    </div>
  );
};

export default React.memo(HParamsFilters);
