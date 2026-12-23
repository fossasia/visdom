/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import React, { useContext, useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';

import ApiContext from '../../js/api/ApiContext';
import ApiProvider from '../../js/api/ApiProvider';

function Connection() {
  const api = useContext(ApiContext);
  window.currentSession = api.sessionInfo.id;
  const [panes, setPanes] = useState({});
  useEffect(() => {
    if (api.sessionInfo.id) api.sendEnvQuery(['main']);
  }, [api.sessionInfo.id]);
  // Before registration, the dashboard has no mounted cleanup callback.
  api.apiHandlers.current = {
    onDisconnect: () => {},
    onRegister: () => setPanes({}),
    onEnvUpdate: () => {},
    onTagsSync: () => {},
    onWindowMessage: ({ cmd }) =>
      setPanes((previous) => ({ ...previous, [cmd.id]: cmd.content })),
    onCloseMessage: (id) =>
      setPanes((previous) => {
        const next = { ...previous };
        delete next[id];
        return next;
      }),
  };
  return React.createElement(
    'div',
    null,
    React.createElement(
      'button',
      { onClick: api.toggleOnlineState },
      api.connected ? 'online' : 'offline'
    ),
    React.createElement('pre', { id: 'panes' }, JSON.stringify(panes))
  );
}

createRoot(document.getElementById('root')).render(
  React.createElement(ApiProvider, null, React.createElement(Connection))
);
