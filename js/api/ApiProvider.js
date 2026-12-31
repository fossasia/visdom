import $ from 'jquery';
import React, { useCallback, useEffect, useRef, useState } from 'react';

import { showToast } from '../toasts/toastEvents';
import ApiContext from './ApiContext';
import Poller from './Legacy';
import serverPath from './serverPath';

const CONNECT_TIMEOUT_MS = 15000;

const ApiProvider = ({ children }) => {
  // null = initial connection attempt pending ("connecting")
  // true = online / connected
  // false = offline / disconnected / connection failed
  const [connected, setConnected] = useState(null);
  const [sessionInfo, setSessionInfo] = useState({ id: null, readonly: false });
  const _socket = useRef(null);
  const apiHandlers = useRef(null);
  const _connectTimer = useRef(null);
  const pendingTagSync = useRef(null);

  // ---------------- //
  // helper functions //
  // ---------------- //
  const correctPathname = serverPath;

  const clearConnectTimer = () => {
    if (_connectTimer.current) {
      clearTimeout(_connectTimer.current);
      _connectTimer.current = null;
    }
  };

  // Detach handlers so late events can't touch a newer socket, then close
  const detachAndClose = (sock) => {
    sock.onopen = null;
    sock.onmessage = null;
    sock.onerror = null;
    sock.onclose = null;
    try {
      sock.close();
    } catch (e) {
      // eslint-disable-next-line no-console
      console.error('[Visdom API] Error while closing socket:', e);
    }
  };

  const startConnectTimer = (instance) => {
    clearConnectTimer();
    _connectTimer.current = setTimeout(() => {
      _connectTimer.current = null;
      if (_socket.current !== instance) {
        return;
      }
      // eslint-disable-next-line no-console
      console.error('[Visdom API] Connection timed out');
      _socket.current = null;
      detachAndClose(instance);
      setConnected(false);
    }, CONNECT_TIMEOUT_MS);
  };

  // ------------------- //
  // basic communication //
  // ------------------- //

  // Send a low-level message to the server
  const sendSocketMessage = useCallback((data) => {
    const socket = _socket.current;
    if (
      !socket ||
      (socket.readyState !== undefined && socket.readyState !== WebSocket.OPEN)
    ) {
      // eslint-disable-next-line no-console
      console.error(
        '[Visdom API] Cannot send message: WebSocket is not connected.',
        data
      );
      return false;
    }

    let msg = null;
    try {
      msg = JSON.stringify(data);
    } catch (e) {
      // eslint-disable-next-line no-console
      console.error('[Visdom API] Failed to serialize message:', e, data);
      return false;
    }

    try {
      socket.send(msg);
      return true;
    } catch (e) {
      // WebSocket may be CLOSING or CLOSED state
      // eslint-disable-next-line no-console
      console.error('[Visdom API] Failed to send message:', e, data);
      return false;
    }
  }, []);

  // Establish a connection to the server
  const connect = () => {
    if (_socket.current) {
      return;
    }
    setConnected(null); // show "connecting" on (re)connect too

    const _onConnect = (instance) => {
      // Ignore connects from sockets that were closed or superseded
      if (_socket.current !== instance) {
        return;
      }
      clearConnectTimer();
      setConnected(true);
    };

    const _onDisconnect = (instance) => {
      // Only the active socket may mark us offline
      if (_socket.current !== instance) {
        return;
      }
      clearConnectTimer();
      _socket.current = null;
      pendingTagSync.current = null;
      // Update the indicator first so a failing handler can't leave it stall 

      setConnected(false);
      try {
        apiHandlers.current?.onDisconnect(_socket);
      } catch (e) {
        // eslint-disable-next-line no-console
        console.error('[Visdom API] onDisconnect handler failed:', e);
      }
    };

    // eslint-disable-next-line no-undef
    if (USE_POLLING){
      let pollerInstance;
      try {
        pollerInstance = new Poller(
          correctPathname,
          handleMessage,
          () => _onConnect(pollerInstance),
          () => _onDisconnect(pollerInstance)
        );
      } catch (e) {
        // eslint-disable-next-line no-console
        console.error('[Visdom API] Failed to start poller:', e);
        setConnected(false);
        return;
      }
      _socket.current = pollerInstance;
      startConnectTimer(pollerInstance);
      return;
    }

    var url = window.location;
    var ws_protocol = null;
    if (url.protocol == 'https:') {
      ws_protocol = 'wss';
    } else {
      ws_protocol = 'ws';
    }

    const wsUrl = ws_protocol + '://' + url.host + correctPathname() + 'socket';


    let socket;
    try {
      socket = new WebSocket(wsUrl);
    } catch (e) {
      // eslint-disable-next-line no-console
      console.error('[Visdom API] Failed to create WebSocket:', e);
      setConnected(false);
      return;
    }
    socket.onmessage = handleMessage;
    socket.onopen = () => _onConnect(socket);
    socket.onerror = (event) => {
      // eslint-disable-next-line no-console
      console.error(
        '[Visdom API] WebSocket error - the socket will likely close next',
        event
      );
    };
    socket.onclose = (event) => {
      if (_socket.current !== socket) {
        return;
      }
      if (!event.wasClean) {
        // eslint-disable-next-line no-console
        console.warn(
          '[Visdom API] WebSocket closed unexpectedly.',
          `Code: ${event.code}`,
          `Reason: ${event.reason || '(no reason provided)'}`
        );
      }
      _onDisconnect(socket);
    };

    _socket.current = socket;
    startConnectTimer(socket);
  };

  // Close the server connection and reset the _socket ref
  const disconnect = () => {
    clearConnectTimer(); // also runs on unmount, even with no socket
    pendingTagSync.current = null;
    const socketToClose = _socket.current;
    if (!socketToClose) {
      return;
    }
    _socket.current = null;
    detachAndClose(socketToClose);
    setConnected(false);
  };

   

  // -------------------//
  // API receive events //
  // -------------------//

  // Process messages received from the server by
  // implicitly defining event handlers for
  // different types of server-commands
  const syncTags = (envList = []) => {
    const sync = {
      updates: new Map(),
      envs: new Set(envList),
      removed: new Set(),
    };
    pendingTagSync.current = sync;
    $.ajax({
      url: correctPathname() + 'experiments/tags',
      method: 'GET',
      dataType: 'json',
      global: false,
    })
      .done((tags) => {
        if (pendingTagSync.current !== sync) {
          return;
        }
        const snapshot = { ...tags };
        // A recreated ID must not inherit tags from its deleted incarnation.
        sync.removed.forEach((eid) => delete snapshot[eid]);
        apiHandlers.current.onTagsSync(snapshot);
        // Replay complete per-environment updates, including empty-map deletes.
        sync.updates.forEach((update) =>
          apiHandlers.current.onTagsUpdate(update)
        );
      })
      .fail(() => {
        if (pendingTagSync.current === sync) {
          showToast('Unable to load environment tags.', 'error');
        }
      })
      .always(() => {
        if (pendingTagSync.current === sync) {
          pendingTagSync.current = null;
        }
      });
  };

  const handleMessage = (evt) => {
    var cmd = JSON.parse(evt.data);
    switch (cmd.command) {
      case 'register':
        setSessionInfo((prev) => ({
          ...prev,
          id: cmd.data,
          readonly: cmd.readonly,
        }));
        if (cmd.envList) {
          apiHandlers.current.onEnvUpdate(cmd.envList);
        }
        syncTags(cmd.envList);
        break;
      case 'pane':
      case 'window':
      case 'window_update':
        apiHandlers.current.onWindowMessage({
          cmd: cmd,
          update: cmd.command === 'window_update',
        });
        break;
      case 'reload':
        apiHandlers.current.onReloadMessage(cmd.data);
        break;
      case 'close':
        apiHandlers.current.onCloseMessage(cmd.data);
        break;
      case 'layout':
      case 'layout_update':
        apiHandlers.current.onLayoutMessage({
          data: cmd.data,
          update: cmd.command === 'layout_update',
        });
        break;
      case 'env_update': {
        const sync = pendingTagSync.current;
        if (sync) {
          const envs = new Set(cmd.data);
          sync.envs.forEach((eid) => {
            if (!envs.has(eid)) {
              sync.removed.add(eid);
              sync.updates.delete(eid);
            }
          });
          sync.envs = envs;
        }
        apiHandlers.current.onEnvUpdate(cmd.data);
        break;
      }
      case 'tags_update': {
        const { eid, tags } = cmd.data;
        if (pendingTagSync.current && eid && tags && typeof tags === 'object') {
          pendingTagSync.current.updates.set(eid, cmd.data);
        }
        apiHandlers.current.onTagsUpdate(cmd.data);
        break;
      }
      case 'undo_state':
        apiHandlers.current.onUndoState(cmd);
        break;
      case 'notification':
        showToast(cmd.data.message, cmd.data.type, {
          duration: cmd.data.duration,
        });
        break;

      default:
        // eslint-disable-next-line no-console
        console.error('unrecognized command', cmd);
    }
  };

  // Refresh the callback's state without dropping its connection ownership.
  const currentTransport = _socket.current;
  if (currentTransport) {
    currentTransport.onmessage = (event) => {
      if (_socket.current === currentTransport) handleMessage(event);
    };
  }

  // --------------- //
  // API send events //
  // ----------------//

  // Request environment data from the server
  const sendEnvQuery = (envIDs, showAll) => {
    // This kicks off a new stream of events from the socket so there's nothing
    // to handle here. We might want to surface the error state.
    if (!sessionInfo.id) {
      return;
    }
    if (envIDs.length == 1) {
      $.post(
        correctPathname() + 'env/' + envIDs[0],
        JSON.stringify({
          sid: sessionInfo.id,
        })
      ).fail((xhr) => {
        document.open();
        document.write(xhr.responseText);
        document.close();
      });
    } else if (envIDs.length > 1) {
      $.post(
        correctPathname() + 'compare/' + envIDs.join('+'),
        JSON.stringify({
          sid: sessionInfo.id,
          show_all: !!showAll,
        })
      ).fail((xhr) => {
        document.open();
        document.write(xhr.responseText);
        document.close();
      });
    }
  };

  // Toggle connection state between online and offline
  const toggleOnlineState = () => {
    if (connected) {
      disconnect();
    } else {
      connect();
    }
  };

  // Send message to server backend for a specific pane and environment.
  const sendPaneMessage = useCallback(
    (data, targetPaneID, targetEnvID) => {
      if (targetPaneID === null || sessionInfo.readonly) {
        return;
      }
      let finalData = {
        target: targetPaneID,
        eid: targetEnvID,
      };
      $.extend(finalData, data);
      sendSocketMessage({
        cmd: 'forward_to_vis',
        data: finalData,
      });
    },
    [sessionInfo.readonly, sendSocketMessage]
  );

  // Send request to revert to the previous set of embeddings in the given pane
  const sendEmbeddingPop = (data, targetPaneID, targetEnvID) => {
    if (targetPaneID === null || sessionInfo.readonly) {
      return;
    }
    let finalData = {
      target: targetPaneID,
      eid: targetEnvID,
    };
    $.extend(finalData, data);
    sendSocketMessage({
      cmd: 'pop_embeddings_pane',
      data: finalData,
    });
  };

  // Send request to close a specific pane
  const sendPaneClose = (paneID, envID) => {
    sendSocketMessage({
      cmd: 'close',
      data: paneID,
      eid: envID,
    });
  };

  const sendUndo = (envID) => {
    sendSocketMessage({
      cmd: 'undo',
      eid: envID,
    });
  };

  // Send request to delete an environment
  const sendEnvDelete = (envID, previousEnv) => {
    return sendSocketMessage({
      cmd: 'delete_env',
      prev_eid: previousEnv,
      eid: envID,
    });
  };

  // Send request to save the current environment
  const sendEnvSave = (envID, prev_envID, data) => {
    sendSocketMessage({
      cmd: 'save',
      data: data,
      prev_eid: prev_envID,
      eid: envID,
    });
  };

  // Replace or append key/value tags for one environment.
  const sendTagsUpdate = (envID, tags, append = false) => {
    return $.ajax({
      url: correctPathname() + 'experiments/tags',
      method: 'POST',
      contentType: 'application/json; charset=utf-8',
      dataType: 'json',
      data: JSON.stringify({
        action: 'set',
        eid: envID,
        tags: tags,
        append: append,
      }),
      global: false,
    });
  };

  const sendSaveAll = () => {
    sendSocketMessage({
      cmd: 'save_all',
    });
  };

  // Update the pane layout item in the backend.
  const sendPaneLayoutUpdate = (
    envID,
    { i, h, w, x, y, moved, static: staticBool }
  ) => {
    sendSocketMessage({
      cmd: 'layout_item_update',
      eid: envID,
      win: i,
      data: { i, h, w, x, y, moved, static: staticBool },
    });
  };

  const sendPlotLayoutUpdate = (envID, win, layoutPatch, frame) => {
    sendSocketMessage({
      cmd: 'update_plot_layout',
      eid: envID,
      win: win,
      data: layoutPatch,
      frame: frame,
    });
  };

  const sendCommentUpdate = (envID, win, comment) => {
    if (win === null || sessionInfo.readonly) {
      return;
    }
    sendSocketMessage({
      cmd: 'update_comment',
      eid: envID,
      win: win,
      data: comment,
    });
  };

  const sendTableEdit = (envID, win, op, data) => {
    if (win === null || sessionInfo.readonly) {
      return;
    }
    sendSocketMessage({
      cmd: 'table_edit',
      eid: envID,
      win: win,
      op: op,
      data: data,
    });
  };

  // Save layout lists to the server
  const sendLayoutsSave = (layoutLists) => {
    // pushes layouts to the server
    let objForm = {};
    for (let [envName, layoutList] of layoutLists) {
      objForm[envName] = {};
      for (let [layoutName, layoutMap] of layoutList) {
        objForm[envName][layoutName] = {};
        for (let [contentID, contentLoc] of layoutMap) {
          objForm[envName][layoutName][contentID] = contentLoc;
        }
      }
    }
    let exportForm = JSON.stringify(objForm);
    sendSocketMessage({
      cmd: 'save_layouts',
      data: exportForm,
    });
  };

  // ------- //
  // Effects //
  // ------- //

  // Redirect for POST request errors
  useEffect(() => {
    $(document).on('ajaxError', () => {
      window.location.href = correctPathname() + 'error/500';
    });

    return () => {
      $(document).off('ajaxError');
    };
  }, []);

  // connect on mount, disconnect on unmount
  useEffect(() => {
    connect();
    return () => {
      disconnect();
    };
  }, []);

  // -------------- //
  // Define Context //
  // -------------- //
  return (
    <ApiContext.Provider
      value={{
        apiHandlers,
        connected,
        sendCommentUpdate,
        sendEmbeddingPop,
        sendEnvDelete,
        sendEnvQuery,
        sendEnvSave,
        sendLayoutsSave,
        sendTagsUpdate,
        sendPaneClose,
        sendPaneLayoutUpdate,
        sendPlotLayoutUpdate,
        sendPaneMessage,
        sendSaveAll,
        sendTableEdit,
        sendUndo,
        sessionInfo,
        setConnected,
        toggleOnlineState,
      }}
    >
      {children}
    </ApiContext.Provider>
  );
};

export default ApiProvider;
