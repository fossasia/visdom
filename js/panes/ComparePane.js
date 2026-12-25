/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import { GitCompareArrows } from 'lucide-react';
import React, { useContext, useMemo, useRef } from 'react';

import ApiContext from '../api/ApiContext';
import PlotPane from './PlotPane';

var ComparePane = (props) => {
  const { sessionInfo } = useContext(ApiContext);
  const { onEditCompare, ...rest } = props;
  const latestPropsRef = useRef(props);
  latestPropsRef.current = props;

  const canEdit = !sessionInfo?.readonly && typeof onEditCompare === 'function';
  const extraBarWidgets = useMemo(
    () =>
      canEdit
        ? [
            <button
              key="edit-compare-button"
              title="edit compared plots"
              aria-label="edit compared plots"
              onClick={(ev) => {
                ev.stopPropagation();
                latestPropsRef.current.onEditCompare(latestPropsRef.current);
              }}
              className="pull-right"
            >
              <GitCompareArrows size={12} />
            </button>,
          ]
        : null,
    [canEdit]
  );

  return <PlotPane {...rest} extraBarWidgets={extraBarWidgets} />;
};

ComparePane = React.memo(ComparePane, (props, nextProps) => {
  if (props.contentID !== nextProps.contentID) return false;
  else if (props.datarevision !== nextProps.datarevision) return false;
  else if (props.title !== nextProps.title) return false;
  else if (props.h !== nextProps.h || props.w !== nextProps.w) return false;
  else if (props.comment !== nextProps.comment) return false;
  else if (props.isFocused !== nextProps.isFocused) return false;
  else if (props.sources !== nextProps.sources) return false;
  else if (props.onEditCompare !== nextProps.onEditCompare) return false;
  return true;
});

export default ComparePane;
