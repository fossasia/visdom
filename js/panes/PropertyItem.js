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
    resetKey,
    resetSeq,
  } = props;

  // state varibles
  // --------------
  const textInput = useRef();
  const previewRef = useRef();
  const editSeqRef = useRef(0);
  const [actualValue, setActualValue] = useState(value);
  const [isEdited, setIsEdited] = useState(false);

  const hasLatex =
    typeof actualValue === 'string' && LATEX_PATTERN.test(actualValue);

  // private events
  // --------------

  // update the state to current input value
  // (rejects events based on validateHandler)
  const handleChange = (event) => {
    let newValue = event.target.value;
    if (validateHandler && !validateHandler(newValue)) event.preventDefault();
    else {
      editSeqRef.current += 1;
      setActualValue(newValue);
    }
  };

  // focus / blur toggles edit mode & blur saves the state
  const onFocus = () => {
    setIsEdited(true);
  };
  const onBlur = (event) => {
    setIsEdited(false);
    if (
      submitHandler &&
      submitHandler(actualValue, editSeqRef.current) === false
    )
      setActualValue(value);

    // prevents the pane to drop focus
    // otherwise the sendPaneMessage-API does not work
    if (blurStopPropagation) event.stopPropagation();
  };

  const handlePreviewClick = () => {
    setIsEdited(true);
  };

  const handlePreviewKeyDown = (event) => {
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      setIsEdited(true);
    }
  };

  // Enter invokes blur and thus submits the change
  const handleKeyPress = (event) => {
    if (event.key === 'Enter') textInput.current.blur();
  };

  // effects
  // -------

  // save value if props changed & we are not in edit mode
  useEffect(() => {
    if (!isEdited) setActualValue(value);
  }, [value]);

  useEffect(() => {
    if (!resetKey) return;
    if (resetSeq != null && resetSeq !== editSeqRef.current) return;
    setActualValue(value);
    setIsEdited(document.activeElement === textInput.current);
  }, [resetKey]);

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
        style={{ cursor: 'text' }}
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
      onChange={handleChange}
      onKeyPress={handleKeyPress}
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
    resetKey,
    resetSeq,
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
          submitHandler={(value, seq) => updateValue(propId, value, seq)}
          blurStopPropagation={blurStopPropagation}
          resetKey={resetKey}
          resetSeq={resetSeq}
        />
      );
    case 'number':
      return (
        <EditablePropertyText
          value={value}
          submitHandler={(value, seq) => {
            // an incomplete or overflowing number is not sent; the field
            // reverts instead, as it does when updateValue rejects a value
            if (!NUMBER_FULL.test(value) || !Number.isFinite(Number(value)))
              return false;
            return updateValue(propId, value, seq);
          }}
          validateHandler={(value) => NUMBER_PARTIAL.test(value)}
          blurStopPropagation={blurStopPropagation}
          resetKey={resetKey}
          resetSeq={resetSeq}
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
