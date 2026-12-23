/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import React, { useContext } from 'react';
import { createRoot } from 'react-dom/client';

import ApiContext from '../../js/api/ApiContext';
import ApiProvider from '../../js/api/ApiProvider';

function Connection() {
  const api = useContext(ApiContext);
  // Before registration, the dashboard has no mounted cleanup callback.
  api.apiHandlers.current = { onDisconnect: () => {} };
  return React.createElement(
    'button',
    { onClick: api.toggleOnlineState },
    api.connected ? 'online' : 'offline'
  );
}

createRoot(document.getElementById('root')).render(
  React.createElement(ApiProvider, null, React.createElement(Connection))
);
