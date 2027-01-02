/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import './FilterControls.css';

import { AlertCircle, Eraser } from 'lucide-react';
import React from 'react';

const FILTER_ERROR_ID = 'filter-regex-error';

export function parseFilterRegex(filter) {
  try {
    return { regex: new RegExp(filter || '', 'i'), error: null };
  } catch (e) {
    const message = e instanceof Error ? e.message : String(e);
    const error = /^Invalid regular expression/i.test(message)
      ? message
      : `Invalid regular expression: ${message}`;
    return { regex: new RegExp('', 'i'), error };
  }
}

function FilterControls(props) {
  const { error, filter, onFilterChange, onFilterClear } = props;
  const resolvedError =
    error !== undefined ? error : parseFilterRegex(filter).error;
  const isInvalid = Boolean(resolvedError);

  return (
    <span className="filter-controls">
      <div
        className={`input-group navbar-btn${
          isInvalid ? ' filter-controls-invalid' : ''
        }`}
      >
        <input
          type="text"
          className="form-control"
          data-cy="filter"
          placeholder="Filter text"
          aria-label="Filter text"
          aria-invalid={isInvalid}
          aria-describedby={isInvalid ? FILTER_ERROR_ID : undefined}
          title={isInvalid ? resolvedError : undefined}
          onChange={onFilterChange}
          value={filter}
        />
        <span className="input-group-btn">
          <button
            title="Clear filter"
            type="button"
            className="btn btn-default"
            onClick={onFilterClear}
          >
            <Eraser size={14} />
          </button>
        </span>
      </div>
      {isInvalid && (
        <div id={FILTER_ERROR_ID} className="filter-error-tooltip" role="alert">
          <AlertCircle size={13} aria-hidden="true" />
          <span>{resolvedError}</span>
        </div>
      )}
    </span>
  );
}

export default FilterControls;
