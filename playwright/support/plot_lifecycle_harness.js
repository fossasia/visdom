/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import React from 'react';
import { flushSync } from 'react-dom';
import { createRoot } from 'react-dom/client';

import ApiContext from '../../js/api/ApiContext';
import PlotPane from '../../js/panes/PlotPane';

const root = createRoot(document.getElementById('root'));
window.renderPlots = ({
  revision = 1,
  temporary = true,
  strict = false,
  readonly = true,
  traceType = 'scatter',
} = {}) => {
  const panes = ['anchor', ...(temporary ? ['temporary'] : [])].map((id) =>
    React.createElement(PlotPane, {
      key: id,
      id,
      envID: 'main',
      contentID: id === 'anchor' ? id : `${id}-${revision}`,
      type: 'plot',
      version: revision,
      content: {
        data: [
          {
            type: traceType,
            mode: 'markers',
            x: [0, 1],
            y: [0, 1],
            ...(traceType === 'scatter3d' ? { z: [0, 1] } : {}),
          },
        ],
        layout: { width: 400, height: 300 },
      },
    })
  );
  const provider = React.createElement(
    ApiContext.Provider,
    {
      value: {
        sessionInfo: { readonly },
        sendPlotLayoutUpdate: () => {},
      },
    },
    panes
  );
  flushSync(() =>
    root.render(
      strict ? React.createElement(React.StrictMode, null, provider) : provider
    )
  );
};
