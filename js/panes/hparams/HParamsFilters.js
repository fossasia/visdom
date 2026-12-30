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

const RangeFilter = ({ spec, entry, onChange }) => {
  const scale = spec.scale || 1;
  const bounds = [entry ? entry.lo : spec.min, entry ? entry.hi : spec.max];
  const normalizedMin = spec.min / scale;
  const normalizedSpan = spec.max / scale - normalizedMin;
  const sliderMin = scale > 1 ? 0 : spec.min;
  const sliderMax = scale > 1 ? 100 : spec.max;
  const toSliderValue = (value) =>
    scale > 1
      ? ((value / scale - normalizedMin) / normalizedSpan) * 100
      : value;
  const fromSliderValue = (value) => {
    if (scale <= 1) return value;
    if (value <= sliderMin) return spec.min;
    if (value >= sliderMax) return spec.max;
    return (normalizedMin + (value / 100) * normalizedSpan) * scale;
  };
  const [dragging, setDragging] = useState(null);
  const sliderValue = dragging || bounds.map(toSliderValue);
  const displayValue = sliderValue.map(fromSliderValue);

  useEffect(() => {
    setDragging(null);
  }, [entry, spec.min, spec.max]);

  const commit = (next) => {
    const toOriginalValue = (value, index) => {
      if (scale <= 1) return value;
      const current = toSliderValue(bounds[index]);
      const tolerance = Number.EPSILON * Math.max(1, Math.abs(current)) * 4;
      if (Math.abs(value - current) <= tolerance) return bounds[index];
      return fromSliderValue(value);
    };
    setDragging(null);
    onChange(spec.id, {
      ...entryFor(spec, entry),
      lo: toOriginalValue(next[0], 0),
      hi: toOriginalValue(next[1], 1),
    });
  };

  return (
    <div className="hparams-filter-range">
      <div className="hparams-filter-bounds">
        <span>{formatValue(displayValue[0])}</span>
        <span>{formatValue(displayValue[1])}</span>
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
        ariaValueTextFormatterForHandle={(value) =>
          formatValue(fromSliderValue(value))
        }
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
