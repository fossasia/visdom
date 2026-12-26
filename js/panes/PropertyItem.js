/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import React, { useEffect, useRef, useState } from 'react';

import { typesetMathJax } from './utils/mathjaxHelpers';

const LATEX_PATTERN = /\$[^$]+\$|\\\([^)]+\\\)/;

// What a number field accepts while it is being typed: a sign, a decimal
// point and an exponent may each still be waiting for their digits.
const NUMBER_PARTIAL = /^[-+]?([0-9]+(\.[0-9]*)?|\.[0-9]*)?([eE][-+]?[0-9]*)?$/;
// What a number field submits: a complete signed decimal, in a form that
// Python's float() also parses.
// Fraction digits only follow a point, so a long digit run cannot backtrack.
const NUMBER_FULL = /^[-+]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][-+]?[0-9]+)?$/;

function EditablePropertyText(props) {
  const {
    value,
    validateHandler,
    submitHandler,
    blurStopPropagation,
    onStartEdit,
    onCancel,
    hasConflict,
    inputTitle,
  } = props;

  // state varibles
  // --------------
  const textInput = useRef();
  const previewRef = useRef();
  const cancelledRef = useRef(false);
  const [actualValue, setActualValue] = useState(value);
  const [isEdited, setIsEdited] = useState(false);

  const hasLatex =
    typeof actualValue === 'string' && LATEX_PATTERN.test(actualValue);
  const conflictStyle = hasConflict
    ? {
        boxShadow: 'inset 0 0 0 1px #d97706',
        backgroundColor: 'rgba(217, 119, 6, 0.08)',
      }
    : undefined;
  const conflictClass = hasConflict ? 'table-edit-conflict' : undefined;

  // private events
  // --------------

  // update the state to current input value
  // (rejects events based on validateHandler)
  const handleChange = (event) => {
    let newValue = event.target.value;
    if (validateHandler && !validateHandler(newValue)) event.preventDefault();
    else setActualValue(newValue);
  };

  // focus / blur toggles edit mode & blur saves the state
  const onFocus = () => {
    cancelledRef.current = false;
    setIsEdited(true);
    if (onStartEdit) onStartEdit();
  };
  const onBlur = (event) => {
    const cancelled = cancelledRef.current;
    cancelledRef.current = false;
    setIsEdited(false);
    if (!cancelled && submitHandler && submitHandler(actualValue) === false)
      setActualValue(value);

    // prevents the pane to drop focus
    // otherwise the sendPaneMessage-API does not work
    if (blurStopPropagation) event.stopPropagation();
  };

  const handlePreviewClick = () => {
    cancelledRef.current = false;
    setIsEdited(true);
    if (onStartEdit) onStartEdit();
  };

  const handlePreviewKeyDown = (event) => {
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      cancelledRef.current = false;
      setIsEdited(true);
      if (onStartEdit) onStartEdit();
    }
  };

  // Enter invokes blur and thus submits the change; Escape reverts locally
  const handleKeyDown = (event) => {
    if (event.key === 'Enter') {
      textInput.current?.blur();
    } else if (event.key === 'Escape') {
      cancelledRef.current = true;
      setIsEdited(false);
      setActualValue(value);
      if (onCancel) onCancel();
      textInput.current?.blur();
    }
  };

  // effects
  // -------

  // save value if props changed & we are not in edit mode
  useEffect(() => {
    if (!isEdited) setActualValue(value);
  }, [value]);

  useEffect(() => {
    if (isEdited) textInput.current?.focus();
  }, [isEdited]);

  useEffect(() => {
    if (isEdited || !hasLatex) return;
    let cancelled = false;
    typesetMathJax(previewRef.current, () => cancelled);
    return () => {
      cancelled = true;
    };
  }, [isEdited, hasLatex, actualValue]);

  // rendering
  // ---------

  if (!isEdited && hasLatex) {
    return (
      <span
        ref={previewRef}
        role="textbox"
        tabIndex={0}
        className={conflictClass}
        aria-invalid={hasConflict || undefined}
        title={inputTitle}
        style={{ cursor: 'text', ...conflictStyle }}
        onClick={handlePreviewClick}
        onFocus={handlePreviewClick}
        onKeyDown={handlePreviewKeyDown}
      >
        {actualValue}
      </span>
    );
  }

  return (
    <input
      type="text"
      ref={textInput}
      value={actualValue}
      className={conflictClass}
      aria-invalid={hasConflict || undefined}
      title={inputTitle}
      style={conflictStyle}
      onChange={handleChange}
      onKeyDown={handleKeyDown}
      onBlur={onBlur}
      onFocus={onFocus}
    />
  );
}

// this component abstracts several types of inputs
// (text, number, button, checkbox, select) to a common API
function PropertyItem(props) {
  const {
    propId,
    type,
    value,
    values,
    blurStopPropagation,
    onStartEdit,
    onCancel,
    hasConflict,
    inputTitle,
  } = props;

  // by default, this item has no real function & needs to be replaced when used
  const updateValue = props.updateValue || (() => {});

  // rendering
  // ---------
  switch (type) {
    case 'text':
      return (
        <EditablePropertyText
          value={value}
          submitHandler={(value) => updateValue(propId, value)}
          blurStopPropagation={blurStopPropagation}
          onStartEdit={onStartEdit}
          onCancel={onCancel}
          hasConflict={hasConflict}
          inputTitle={inputTitle}
        />
      );
    case 'number':
      return (
        <EditablePropertyText
          value={value}
          submitHandler={(value) => {
            // an incomplete or overflowing number is not sent; the field
            // reverts instead, as it does when updateValue rejects a value
            if (!NUMBER_FULL.test(value) || !Number.isFinite(Number(value)))
              return false;
            return updateValue(propId, value);
          }}
          validateHandler={(value) => NUMBER_PARTIAL.test(value)}
          blurStopPropagation={blurStopPropagation}
        />
      );
    case 'button':
      return (
        <button
          className="btn btn-sm"
          onClick={() => updateValue(propId, 'clicked')}
        >
          {value}
        </button>
      );
    case 'checkbox':
      return (
        <label
          className="checkbox-inline"
          aria-label={props.name ? `Toggle ${props.name}` : 'Toggle checkbox'}
        >
          <input
            type="checkbox"
            checked={value}
            onChange={() => updateValue(propId, !value)}
          />
          &nbsp;
        </label>
      );
    case 'select':
      return (
        <select
          className="form-control"
          onChange={(event) => updateValue(propId, event.target.value)}
          value={value}
        >
          {values.map((name, id) => (
            <option key={id} value={id}>
              {name}
            </option>
          ))}
        </select>
      );
  }
}

export default PropertyItem;
