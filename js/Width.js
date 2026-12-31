/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

/* Notes:
 * Width requires to know the DOM-Element of the Grid it wraps.
 * While this works in the current setup, for a refactored version
 * of main.js's App that uses function-components this function may break.
 * Also, eslint requires a displayName for every component that cannot be
 * inferred automatically in this cane, and also not set by hand.
 * Thus, we ignore these eslint-errors here for now.
 */

/* eslint-disable react/no-find-dom-node, react/display-name */

import React, { useEffect, useLayoutEffect, useRef, useState } from 'react';

const INITIAL_WIDTH = 1280;
const INITIAL_COLS = 100;
const RESIZE_DEBOUNCE_MS = 200;

var Width = (ComposedComponent) => (props) => {
  const { onWidthChange } = props;

  // state variables
  // ---------------
  const [size, setSize] = useState({
    width: INITIAL_WIDTH,
    cols: INITIAL_COLS,
  });
  const containerRef = useRef();
  const resizeTimerRef = useRef(null);

  // private events
  // --------------

  // when resizing finished, save dimensions & trigger onWidthChange
  const onWindowResizeStop = () => {
    resizeTimerRef.current = null;

    // get new dimensions; ignore zero-width measurements (e.g. hidden tab or
    // collapsed container) so cols cannot become 0 and later divide into NaN
    const node = containerRef.current;
    if (!node || node.offsetWidth <= 0) {
      return;
    }
    const nextWidth = node.offsetWidth;
    setSize((prev) => {
      if (prev.width === nextWidth && prev.cols > 0) {
        return prev;
      }
      const nextCols =
        prev.width > 0 && prev.cols > 0
          ? (nextWidth / prev.width) * prev.cols
          : (nextWidth / INITIAL_WIDTH) * INITIAL_COLS;
      return { width: nextWidth, cols: nextCols };
    });
  };

  // when resizing, debounce the call to onWindowResizeStop
  const onWindowResize = () => {
    if (resizeTimerRef.current !== null) {
      clearTimeout(resizeTimerRef.current);
    }
    resizeTimerRef.current = setTimeout(onWindowResizeStop, RESIZE_DEBOUNCE_MS);
  };

  // effects
  // -------

  // actual onWidthChange occurs only when the state variables change
  useEffect(() => {
    onWidthChange(size.width, size.cols);
  }, [size.width, size.cols]);

  // ensure that resizing callbacks are only called when mounted
  useEffect(() => {
    window.addEventListener('resize', onWindowResize);
    return function cleanup() {
      window.removeEventListener('resize', onWindowResize);
      if (resizeTimerRef.current !== null) {
        clearTimeout(resizeTimerRef.current);
        resizeTimerRef.current = null;
      }
    };
  }, []);

  // measure initial dimensions before the first paint, so panes arriving
  // right after page load are not packed against the 1280px default
  useLayoutEffect(() => {
    onWindowResizeStop();
  }, []);

  // rendering
  // ---------

  const {
    // eslint-disable-next-line no-unused-vars
    cols: propCols,
    rowHeight,
    margin,
    containerPadding,
    maxRows,
    useCSSTransforms,

    isDraggable,
    draggableHandle,
    dragBounded,
    draggableCancel,
    dragThreshold,

    isResizable,
    resizeHandles,

    ...restProps
  } = props;

  const gridConfig = {
    cols: size.cols,
    rowHeight: rowHeight !== undefined ? rowHeight : 150,
    margin: margin !== undefined ? margin : [10, 10],
    containerPadding: containerPadding !== undefined ? containerPadding : null,
    maxRows: maxRows !== undefined ? maxRows : Infinity,
    useCSSTransforms: useCSSTransforms !== undefined ? useCSSTransforms : true,
  };

  const dragConfig = {
    enabled: isDraggable !== false,
    handle: draggableHandle,
    cancel: draggableCancel,
    bounded: dragBounded !== undefined ? dragBounded : false,
    threshold: dragThreshold !== undefined ? dragThreshold : 3,
  };

  const resizeConfig = {
    enabled: isResizable !== false,
    handles: resizeHandles !== undefined ? resizeHandles : ['se'],
  };

  return (
    <div ref={containerRef} style={{ width: '100%' }}>
      <ComposedComponent
        {...restProps}
        width={size.width}
        gridConfig={gridConfig}
        dragConfig={dragConfig}
        resizeConfig={resizeConfig}
      />
    </div>
  );
};

export default Width;
