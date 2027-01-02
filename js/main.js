/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

/* global ACTIVE_ENV Bin */

'use strict';

import 'fetch';
import 'rc-slider/assets/index.css';
import 'rc-tree-select/assets/index.less';

import React, {
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { createRoot } from 'react-dom/client';
import ReactGridLayout, {
  getLayoutItem,
  sortLayoutItemsByRowCol as sortLayout,
} from 'react-grid-layout';
import { useResizeDetector } from 'react-resize-detector';

import ApiContext from './api/ApiContext';
import ApiProvider from './api/ApiProvider';
import EventSystem from './EventSystem';
import EnvModal from './modals/EnvModal';
import TextPane from './panes/TextPane';
import {
  DEFAULT_LAYOUT,
  MARGIN,
  PANE_SIZE,
  PANE_TITLE_BAR_HEIGHT,
  PANES,
  ROW_HEIGHT,
} from './settings';
import buildExportHtml from './template/exportTemplate';
import ToastContainer from './toasts/ToastContainer';
import { showToast } from './toasts/toastEvents';
import ConnectionIndicator from './topbar/ConnectionIndicator';
import EnvControls from './topbar/EnvControls';
import FilterControls, { parseFilterRegex } from './topbar/FilterControls';
import ViewControls from './topbar/ViewControls';
import WorkspaceBadge from './topbar/WorkspaceBadge';
import WidthProvider from './Width';

const jsonpatch = require('fast-json-patch');
const GridLayout = WidthProvider(ReactGridLayout);

let recoveredInvalidStateAtStartup = false;

const safeJsonParse = (raw, fallback, onError) => {
  if (raw == null || raw === '') return fallback;

  try {
    return JSON.parse(raw);
  } catch (e) {
    if (onError) onError(e);
    return fallback;
  }
};

// Only a /compare/ page joins several envs with '+'; an env name may contain
// it too. The route is whichever of /env/ and /compare/ comes first.
const isComparePage = () => {
  const path = window.location.pathname || '';
  const env = path.indexOf('/env/');
  const compare = path.indexOf('/compare/');
  return compare !== -1 && (env === -1 || compare < env);
};

var use_envs = null;
if (ACTIVE_ENV !== '') {
  if (isComparePage()) {
    // Compare case
    use_envs = ACTIVE_ENV.split('+');
  } else {
    // not compare case
    use_envs = [ACTIVE_ENV];
  }
} else {
  let storedEnvIDs = safeJsonParse(localStorage.getItem('envIDs'), null, () => {
    localStorage.removeItem('envIDs');
    recoveredInvalidStateAtStartup = true;
  });
  use_envs = Array.isArray(storedEnvIDs) ? storedEnvIDs : ['main'];
}

const PaneWrapper = React.memo(
  function PaneWrapper({
    Comp,
    pane,
    panelayout,
    envID,
    onClose,
    onFocus,
    isFocused,
    defaultWidth,
    defaultHeight,
  }) {
    const { width, height, ref } = useResizeDetector();

    const finalWidth =
      width !== undefined && width > 0 ? width - 2 : defaultWidth;
    const finalHeight =
      (height !== undefined && height > 0 ? height - 2 : defaultHeight) -
      PANE_TITLE_BAR_HEIGHT;

    return (
      <div ref={ref} style={{ width: '100%', height: '100%' }}>
        <Comp
          key={pane.id}
          {...pane}
          envID={envID}
          onClose={onClose}
          onFocus={onFocus}
          isFocused={isFocused}
          w={panelayout.w}
          h={panelayout.h}
          width={finalWidth}
          height={finalHeight}
          _width={finalWidth}
          _height={finalHeight}
        />
      </div>
    );
  },
  (props, nextProps) => {
    if (props.Comp !== nextProps.Comp) return false;
    else if (props.pane !== nextProps.pane) return false;
    else if (
      props.panelayout.w !== nextProps.panelayout.w ||
      props.panelayout.h !== nextProps.panelayout.h
    )
      return false;
    else if (props.envID !== nextProps.envID) return false;
    else if (props.isFocused !== nextProps.isFocused) return false;
    else if (props.defaultWidth !== nextProps.defaultWidth) return false;
    else if (props.defaultHeight !== nextProps.defaultHeight) return false;
    return true;
  }
);

const MAX_PENDING_RESIZES_PER_WIN = 32;

const App = () => {
  // -------------- //
  // state variables //
  // -------------- //

  // api variables & functions
  const {
    apiHandlers,
    connected,
    sendEnvDelete,
    sendEnvQuery,
    sendEnvSave,
    sendLayoutsSave,
    sendTagsUpdate,
    sendPaneClose,
    sendUndo,
    sendPaneLayoutUpdate,
    sessionInfo,
    toggleOnlineState,
  } = useContext(ApiContext);

  // internal variables
  const mounted = useRef(false);
  const windowSize = useRef({
    width: 1280,
    cols: 100,
  });

  // data stores
  const [storeMeta, setStoreMeta] = useState({
    envList: [],
    tagsByEnv: {},
    layoutLists: new Map([['main', new Map([[DEFAULT_LAYOUT, new Map()]])]]),
  });
  const [storeData, setStoreData] = useState({
    panes: {},
    layout: [],
  });

  const [undoCounts, setUndoCounts] = useState({});

  // user-changeable
  const [envTask, setEnvTask] = useState(null);
  const [focusedPaneID, setFocusedPaneID] = useState(null);
  const [selection, setSelection] = useState({
    envIDs: use_envs,
    layoutID: DEFAULT_LAYOUT,
    // Bad form... make a copy of the global var we generated in python.
  });
  const [filterString, setFilterString] = useState(
    localStorage.getItem('filter') || ''
  );
  const [showAllEnvWindows, setShowAllEnvWindows] = useState(
    localStorage.getItem('showAllEnvWindows') === 'true'
  );

  // non-triggering state variables
  const _bin = useRef(null);
  const _timeoutID = useRef(null);
  const _pendingPanes = useRef([]);
  const _pendingPanesVersions = useRef({});
  const _envReloadInFlight = useRef(false);
  const tagsSaveVersionRef = useRef({});
  const pendingResizesRef = useRef(new Map());
  const maxAcceptedResizeSeqRef = useRef(new Map());
  const resizeSeqRef = useRef(0);
  const pendingEnvSavesRef = useRef(new Map());
  const refusedEnvSavesRef = useRef(new Map());
  const optimisticEnvSaveRef = useRef(null);
  const pendingEnvReloadRef = useRef(null);
  const envReloadScheduledRef = useRef(false);
  const pendingLayoutIdRef = useRef(null);
  const restoreLayoutIdRef = useRef(null);
  const localStorageTimer = useRef(null);
  const savedStateRecoveryToastShown = useRef(false);
  const serverLayoutErrorToastShown = useRef(false);
  const latestRef = useRef({});
  latestRef.current = {
    selection,
    sessionInfo,
    filterString,
    focusedPaneID,
    storeData,
    storeMeta,
    showAllEnvWindows,
  };

  // --------------------- //
  // grid helper functions //
  // --------------------- //

  // calculate number of columns based on window width
  const colWidth = () =>
    (windowSize.current.width -
      MARGIN * (windowSize.current.cols - 1) -
      MARGIN * 2) /
    windowSize.current.cols;

  // translate pixels -> RGL grid coordinates
  const p2w = (w) => (w + MARGIN) / (colWidth() + MARGIN);
  const p2h = (h) => (h + MARGIN) / (ROW_HEIGHT + MARGIN);

  // translate RGL grid width to pixels
  const w2p = (p) => p * (colWidth() + MARGIN) - MARGIN;
  const h2p = (p) => p * (ROW_HEIGHT + MARGIN) - MARGIN;

  // ---------------- //
  // helper functions //
  // ---------------- //

  // append env to pane id for localStorage key
  const keyLS = (key, envID = selection.envIDs[0]) => envID + '_' + key;

  // Ensure the regex filter is valid
  const getValidFilter = (filter) => parseFilterRegex(filter).regex;

  const filterValidation = useMemo(
    () => parseFilterRegex(filterString),
    [filterString]
  );

  const showSavedStateRecoveryToast = () => {
    if (savedStateRecoveryToastShown.current) return;

    savedStateRecoveryToastShown.current = true;
    showToast(
      'Invalid saved UI data was detected and reset to defaults.',
      'warning',
      { duration: 6000 }
    );
  };

  const showServerLayoutErrorToast = () => {
    if (serverLayoutErrorToastShown.current) return;

    serverLayoutErrorToastShown.current = true;
    showToast(
      'Saved views could not be loaded because the server returned invalid layout data.',
      'error',
      { duration: 6000 }
    );
  };

  // ------------------ //
  // batched processing //
  // ------------------ //

  // store pane to be processed
  const addPaneBatched = (pane) => {
    if (!_timeoutID.current) {
      _timeoutID.current = setTimeout(processBatchedPanes, 100);
    }
    _pendingPanes.current.push(pane);
    _pendingPanesVersions.current[
      Object.prototype.hasOwnProperty.call(pane, 'win') ? pane.win : pane.id
    ] = pane.version;
  };

  // Forget what is queued for a pane, or for all of them. A queued patch has
  // nothing to apply to once its pane is gone, and would fail the whole batch.
  const dropPendingPanes = (paneID = null) => {
    if (paneID === null) {
      _pendingPanes.current = [];
      _pendingPanesVersions.current = {};
      return;
    }
    _pendingPanes.current = _pendingPanes.current.filter(
      (pane) => (pane.win ?? pane.id) !== paneID
    );
    delete _pendingPanesVersions.current[paneID];
  };

  // run processing on queue
  const processBatchedPanes = () => {
    // wait until app is mounted
    if (!mounted.current) {
      _timeoutID.current = setTimeout(processBatchedPanes, 100);
      return;
    }
    let base = latestRef.current.storeData;
    let newPanes = Object.assign({}, base.panes);
    let newLayout = base.layout.slice();

    let pendingPanes = _pendingPanes.current;
    _pendingPanesVersions.current = {};
    _pendingPanes.current = [];
    _timeoutID.current = null;

    let layoutChanged = false;
    pendingPanes.forEach((pane) => {
      if (processPane(pane, newPanes, newLayout)) layoutChanged = true;
    });

    let nextStoreData = {
      ...base,
      panes: newPanes,
      layout: layoutChanged ? newLayout : base.layout,
    };
    latestRef.current.storeData = nextStoreData;
    setStoreData(nextStoreData);
  };

  // process single pane
  const processPane = (newPane, newPanes, newLayout) => {
    if (newPane.command == 'window_update') {
      // the pane was closed after this patch was queued
      if (!(newPane.win in newPanes)) return false;
      let mutated = jsonpatch.applyPatch(
        newPanes[newPane.win],
        newPane.content,
        false,
        true
      ).newDocument;

      let contentCopy = mutated.content;
      if (contentCopy !== null && typeof contentCopy === 'object') {
        contentCopy = Array.isArray(contentCopy)
          ? contentCopy.slice()
          : Object.assign({}, contentCopy);
      }
      newPane = Object.assign({}, mutated, { content: contentCopy });
    }

    let exists = newPane.id in newPanes;
    let prevPane = exists ? newPanes[newPane.id] : null;
    newPanes[newPane.id] = newPane;

    if (!exists) {
      let layoutKey = keyLS(newPane.id);
      let stored = safeJsonParse(localStorage.getItem(layoutKey), null, () => {
        localStorage.removeItem(layoutKey);
        showSavedStateRecoveryToast();
      });
      if (_bin.current == null) {
        _bin.current = createBin(newLayout, windowSize.current.cols);
      }
      let paneLayout;
      if (stored) {
        paneLayout = stored;
        _bin.current.content.push(paneLayout);
      } else {
        let w = PANE_SIZE[newPane.type][0],
          h = PANE_SIZE[newPane.type][1];

        if (newPane.width) w = p2w(newPane.width);
        if (newPane.height)
          h = Math.ceil(p2h(newPane.height + PANE_TITLE_BAR_HEIGHT));
        if (newPane.content && newPane.content.caption) h += 1;

        _bin.current.content.push({
          width: w,
          height: h,
        });

        let pos = _bin.current.position(
          newLayout.length,
          windowSize.current.cols
        );

        paneLayout = {
          i: newPane.id,
          w: w,
          h: h,
          width: w,
          height: h,
          x: pos.x,
          y: pos.y,
          static: false,
        };
      }

      newLayout.push(paneLayout);
      return true;
    }

    let currLayout = getLayoutItem(newLayout, newPane.id);
    if (!currLayout) return false;

    let prev = prevPane || {};
    let hadCaption = Boolean(prev.content && prev.content.caption);
    let hasCaption = Boolean(newPane.content && newPane.content.caption);

    let w =
      newPane.width && newPane.width !== prev.width
        ? p2w(newPane.width)
        : currLayout.w;
    let h = currLayout.h;
    if (
      newPane.height &&
      (newPane.height !== prev.height || hasCaption !== hadCaption)
    ) {
      h = Math.ceil(p2h(newPane.height + PANE_TITLE_BAR_HEIGHT));
      if (hasCaption) h += 1;
    }
    if (w === currLayout.w && h === currLayout.h) return false;

    newLayout[newLayout.indexOf(currLayout)] = { ...currLayout, w: w, h: h };
    return true;
  };

  // Apply patch or queries window depending on if we know of the window
  // to be processed soon and matching the expected version.
  const updateWindow = (cmd) => {
    let knownPanes = latestRef.current.storeData.panes;
    if (
      (cmd.win in knownPanes &&
        cmd.version == knownPanes[cmd.win].version + 1) ||
      (cmd.win in _pendingPanesVersions.current &&
        cmd.version == _pendingPanesVersions.current[cmd.win] + 1)
    ) {
      addPaneBatched(cmd);
    } else if (!_envReloadInFlight.current) {
      _envReloadInFlight.current = true;
      sendEnvQuery(selection.envIDs);
    }
  };

  const onWindowMessage = ({ cmd, update }) => {
    if (
      selection.envIDs.length === 1 &&
      cmd.eid !== undefined &&
      cmd.eid !== selection.envIDs[0]
    ) {
      return;
    }

    // If we're in compare mode and receive an update to an environment
    // that is selected that isn't from the compare output, we need to
    // reload the compare output
    if (selection.envIDs.length > 1 && cmd.has_compare !== true) {
      sendEnvQuery(selection.envIDs, showAllEnvWindows);
    } else if (update) {
      updateWindow(cmd);
    } else {
      _envReloadInFlight.current = false;
      addPaneBatched(cmd);
    }
  };

  const onReloadMessage = (cmd) => {
    for (var it in cmd.data) {
      localStorage.setItem(keyLS(it), JSON.stringify(cmd.data[it]));
    }
  };

  const onLayoutMessage = ({ data, update }) => {
    if (update) parseLayoutsFromServer(data);
    else relayout();
  };

  const onUndoState = ({ eid, count }) => {
    setUndoCounts((prev) => ({ ...prev, [eid]: count }));
  };

  const onEnvUpdate = (data) => {
    data.forEach((env) => {
      refusedEnvSavesRef.current.delete(env);
    });
    setStoreMeta((prev) => {
      const layoutLists = new Map(prev.layoutLists);
      const tagsByEnv = {};
      data.forEach((env) => {
        if (!layoutLists.has(env)) {
          layoutLists.set(env, new Map([[DEFAULT_LAYOUT, new Map()]]));
        }
        if (prev.tagsByEnv[env]) {
          tagsByEnv[env] = prev.tagsByEnv[env];
        }
      });
      return {
        ...prev,
        envList: data,
        tagsByEnv: tagsByEnv,
        layoutLists: layoutLists,
      };
    });
  };

  const onTagsSync = (tagsByEnv) => {
    setStoreMeta((prev) => ({
      ...prev,
      tagsByEnv: tagsByEnv && typeof tagsByEnv === 'object' ? tagsByEnv : {},
    }));
  };

  const onTagsUpdate = ({ eid, tags }) => {
    if (!eid || !tags || typeof tags !== 'object') {
      return;
    }
    setStoreMeta((prev) => {
      const nextTagsByEnv = { ...prev.tagsByEnv };
      if (Object.keys(tags).length === 0) {
        delete nextTagsByEnv[eid];
      } else {
        nextTagsByEnv[eid] = tags;
      }
      return { ...prev, tagsByEnv: nextTagsByEnv };
    });
  };

  // remove paneID from pane list
  // (also tell server, unless it is the one that closed the pane)
  const closePane = (
    paneID,
    keepPosition = false,
    setState = true,
    tellServer = true
  ) => {
    if (latestRef.current.sessionInfo.readonly) {
      return;
    }
    dropPendingPanes(paneID);
    if (!keepPosition) {
      localStorage.removeItem(keyLS(paneID));
      pendingResizesRef.current.delete(paneID);
      if (tellServer) {
        sendPaneClose(paneID, latestRef.current.selection.envIDs[0]);
      }
    }

    if (setState) {
      setStoreData((prev) => {
        let newPanes = Object.assign({}, prev.panes);
        delete newPanes[paneID];
        let newLayout = prev.layout.filter(
          (paneLayout) => paneLayout.i !== paneID
        );
        return { ...prev, panes: newPanes, layout: newLayout };
      });
      setFocusedPaneID((currentFocusedPaneID) =>
        currentFocusedPaneID === paneID ? null : currentFocusedPaneID
      );
      relayout();
    }
  };

  const closeAllPanes = () => {
    if (sessionInfo.readonly) {
      return;
    }
    // include new panes that are queued but not shown yet
    const paneIDs = new Set([
      ...Object.keys(storeData.panes),
      ...Object.keys(_pendingPanesVersions.current),
    ]);
    paneIDs.forEach((paneID) => {
      closePane(paneID, false, false);
    });
    setStoreData((prev) => ({
      ...prev,
      layout: [],
      panes: {},
    }));
    setFocusedPaneID(null);
  };

  const supersedePendingResizes = () => {
    pendingResizesRef.current.forEach((queue) => {
      queue.forEach((entry) => {
        entry.superseded = true;
      });
    });
  };

  const onEnvSelect = (selectedNodes, { deferQuery = false } = {}) => {
    optimisticEnvSaveRef.current = null;
    const currSelection = latestRef.current.selection;
    const currStoreData = latestRef.current.storeData;
    const currFocusedPaneID = latestRef.current.focusedPaneID;
    var isSameEnv = selectedNodes.length == currSelection.envIDs.length;
    if (isSameEnv) {
      for (var i = 0; i < selectedNodes.length; i++) {
        if (selectedNodes[i] != currSelection.envIDs[i]) {
          isSameEnv = false;
          break;
        }
      }
    }
    if (!isSameEnv) {
      dropPendingPanes();
      supersedePendingResizes();
    }
    const nextLayoutID =
      selectedNodes[0] !== currSelection.envIDs[0]
        ? DEFAULT_LAYOUT
        : currSelection.layoutID;
    latestRef.current.selection = {
      ...currSelection,
      envIDs: selectedNodes,
      layoutID: nextLayoutID,
    };
    setSelection((prev) => ({
      ...prev,
      envIDs: selectedNodes,
      layoutID:
        selectedNodes[0] !== prev.envIDs[0] ? DEFAULT_LAYOUT : prev.layoutID,
    }));
    const nextStoreData = {
      ...currStoreData,
      panes: isSameEnv ? currStoreData.panes : {},
      layout: isSameEnv ? currStoreData.layout : [],
    };
    latestRef.current.storeData = nextStoreData;
    setStoreData((prev) => ({
      ...prev,
      panes: isSameEnv ? prev.panes : {},
      layout: isSameEnv ? prev.layout : [],
    }));
    const nextFocusedPaneID = isSameEnv ? currFocusedPaneID : null;
    latestRef.current.focusedPaneID = nextFocusedPaneID;
    setFocusedPaneID(nextFocusedPaneID);
    localStorage.setItem('envIDs', JSON.stringify(selectedNodes));
    if (deferQuery) {
      pendingEnvReloadRef.current = selectedNodes;
      if (!envReloadScheduledRef.current) {
        envReloadScheduledRef.current = true;
        queueMicrotask(() => {
          envReloadScheduledRef.current = false;
          const target = pendingEnvReloadRef.current;
          pendingEnvReloadRef.current = null;
          if (!target) return;
          const liveIDs = latestRef.current.selection.envIDs;
          const matches =
            target.length === liveIDs.length &&
            target.every((id, idx) => id === liveIDs[idx]);
          if (matches) {
            sendEnvQuery(target, latestRef.current.showAllEnvWindows);
          }
        });
      }
    } else {
      pendingEnvReloadRef.current = null;
      sendEnvQuery(selectedNodes, latestRef.current.showAllEnvWindows);
    }
  };
  const onEnvDelete = (envsToDelete, previousEnv) => {
    const fallbackEnv =
      selection.envIDs.find((env) => !envsToDelete.includes(env)) || 'main';
    const sentEnvs = envsToDelete.filter((env) =>
      sendEnvDelete(env, env === previousEnv ? fallbackEnv : previousEnv)
    );
    if (sentEnvs.length === 0) {
      return [];
    }

    const deletedEnvs = new Set(sentEnvs);
    const remainingEnvIDs = selection.envIDs.filter(
      (env) => !deletedEnvs.has(env)
    );
    const nextEnvIDs = remainingEnvIDs.length > 0 ? remainingEnvIDs : ['main'];
    const selectionChanged = remainingEnvIDs.length !== selection.envIDs.length;

    if (selectionChanged) {
      optimisticEnvSaveRef.current = null;
      dropPendingPanes();
      setSelection((prev) => ({
        ...prev,
        envIDs: nextEnvIDs,
        layoutID: deletedEnvs.has(prev.envIDs[0])
          ? DEFAULT_LAYOUT
          : prev.layoutID,
      }));
      localStorage.setItem('envIDs', JSON.stringify(nextEnvIDs));
    }

    setStoreMeta((prev) => {
      const layoutLists = new Map(prev.layoutLists);
      const tagsByEnv = { ...prev.tagsByEnv };
      deletedEnvs.forEach((env) => {
        layoutLists.delete(env);
        delete tagsByEnv[env];
      });
      return {
        ...prev,
        envList: prev.envList.filter((env) => !deletedEnvs.has(env)),
        layoutLists: layoutLists,
        tagsByEnv: tagsByEnv,
      };
    });

    if (selectionChanged) {
      setStoreData((prev) => ({
        ...prev,
        panes: {},
        layout: [],
      }));
      setFocusedPaneID(null);
    }

    if (selectionChanged) {
      sendEnvQuery(nextEnvIDs, showAllEnvWindows);
    }
    return sentEnvs;
  };

  const onTagsSave = (env, tags) => {
    const version = (tagsSaveVersionRef.current[env] || 0) + 1;
    tagsSaveVersionRef.current[env] = version;
    return sendTagsUpdate(env, tags).done((savedTags) => {
      if (tagsSaveVersionRef.current[env] === version) {
        onTagsUpdate({ eid: env, tags: savedTags });
      }
    });
  };

  const onEnvSave = (env) => {
    if (!connected) {
      return;
    }

    updateLayout(storeData.layout);

    const prevSelection = latestRef.current.selection;
    const prevMeta = latestRef.current.storeMeta;
    const prevEid = prevSelection.envIDs[0];
    let payload = {};
    Object.keys(storeData.panes).map((paneID) => {
      let layoutKey = keyLS(paneID, prevEid);
      let storedLayout = safeJsonParse(
        localStorage.getItem(layoutKey),
        null,
        () => {
          localStorage.removeItem(layoutKey);
          showSavedStateRecoveryToast();
        }
      );
      payload[paneID] =
        storedLayout || getLayoutItem(storeData.layout, paneID) || null;
    });

    sendEnvSave(env, prevEid, payload);

    let newEnvList = [...prevMeta.envList];
    const addedEnv = newEnvList.indexOf(env) === -1;
    if (addedEnv) {
      newEnvList.push(env);
    }
    let layoutLists = new Map(prevMeta.layoutLists);

    for (var envIdx in newEnvList) {
      if (!layoutLists.has(newEnvList[envIdx])) {
        layoutLists.set(
          newEnvList[envIdx],
          new Map([[DEFAULT_LAYOUT, new Map()]])
        );
      }
    }
    refusedEnvSavesRef.current.delete(env);
    if (!pendingEnvSavesRef.current.has(env)) {
      pendingEnvSavesRef.current.set(env, {
        eid: env,
        prevEid,
        addedEnv,
      });
    }
    latestRef.current.storeMeta = {
      ...prevMeta,
      envList: newEnvList,
      layoutLists: layoutLists,
    };
    setStoreMeta((prev) => ({
      ...prev,
      envList: newEnvList,
      layoutLists: layoutLists,
    }));
    if (env !== prevEid) {
      optimisticEnvSaveRef.current = { eid: env, prevEid };
    }
    latestRef.current.selection = {
      ...prevSelection,
      envIDs: [env],
      layoutID: env !== prevEid ? DEFAULT_LAYOUT : prevSelection.layoutID,
    };
    setSelection((prev) => ({
      ...prev,
      envIDs: [env],
      layoutID: env !== prev.envIDs[0] ? DEFAULT_LAYOUT : prev.layoutID,
    }));
  };

  const focusPane = (paneID, callback) => {
    if (latestRef.current.focusedPaneID != paneID) {
      setFocusedPaneID(paneID);
      if (callback) callbacks.current.push(callback);
    } else if (callback) callback();
  };

  const blurPane = () => {
    if (latestRef.current.focusedPaneID != null) setFocusedPaneID(null);
  };

  const recordPendingResize = (envID, win, baseline, target) => {
    const seq = ++resizeSeqRef.current;
    const queue = pendingResizesRef.current.get(win) || [];
    const last = queue[queue.length - 1];
    const targetDims =
      target && typeof target.w === 'number' && typeof target.h === 'number'
        ? { w: target.w, h: target.h }
        : null;
    if (last && last.eid === envID && !last.superseded) {
      queue.push({
        eid: envID,
        seq,
        item: last.item,
        layoutID: last.layoutID,
        hadAcceptedResize: Boolean(last.hadAcceptedResize),
        target: targetDims,
        superseded: false,
      });
    } else {
      let inheritedLayoutID = latestRef.current.selection.layoutID;
      let inheritedHadAcceptedResize = false;
      pendingResizesRef.current.forEach((otherQueue) => {
        otherQueue.forEach((entry) => {
          if (entry.eid !== envID || entry.superseded) return;
          if (entry.hadAcceptedResize) {
            inheritedHadAcceptedResize = true;
          }
          if (
            inheritedLayoutID === DEFAULT_LAYOUT &&
            entry.layoutID &&
            entry.layoutID !== DEFAULT_LAYOUT
          ) {
            inheritedLayoutID = entry.layoutID;
          }
        });
      });
      queue.push({
        eid: envID,
        seq,
        item: { ...baseline },
        layoutID: inheritedLayoutID,
        hadAcceptedResize: inheritedHadAcceptedResize,
        target: targetDims,
        superseded: false,
      });
    }
    if (queue.length > MAX_PENDING_RESIZES_PER_WIN) {
      queue.splice(0, queue.length - MAX_PENDING_RESIZES_PER_WIN);
    }
    pendingResizesRef.current.set(win, queue);
    return seq;
  };

  const resizePane = (layout, oldLayoutItem, layoutItem) => {
    const envID = latestRef.current.selection.envIDs[0];
    const seq = recordPendingResize(
      envID,
      layoutItem.i,
      oldLayoutItem,
      layoutItem
    );
    // update layout according to user interaction
    latestRef.current.selection = {
      ...latestRef.current.selection,
      layoutID: DEFAULT_LAYOUT,
    };
    setSelection((prev) => ({
      ...prev,
      layoutID: DEFAULT_LAYOUT,
    }));
    focusPane(layoutItem.i);
    updateLayout(layout);
    sendPaneLayoutUpdate(envID, layoutItem, seq);
  };

  const handlePaneDoubleClick = (e, panelayout) => {
    if (
      e.target.className &&
      typeof e.target.className === 'string' &&
      e.target.className.includes('react-resizable-handle')
    ) {
      const envID = latestRef.current.selection.envIDs[0];
      let pane = storeData.panes[panelayout.i];

      // resets to default layout (same as during pane creation)
      const defaultW = pane.width ? p2w(pane.width) : PANE_SIZE[pane.type][0];
      let defaultH = pane.height
        ? Math.ceil(p2h(pane.height + PANE_TITLE_BAR_HEIGHT))
        : PANE_SIZE[pane.type][1];
      if (pane.content && pane.content.caption) defaultH += 1;

      const currentStoreData = latestRef.current.storeData;
      let baselineItem;
      let updatedItem;
      const updatedLayout = currentStoreData.layout.map((item) => {
        if (item.i === panelayout.i) {
          baselineItem = item;
          updatedItem = { ...item, w: defaultW, h: defaultH };
          return updatedItem;
        }
        return item;
      });
      if (!updatedItem) {
        return;
      }
      const seq = recordPendingResize(
        envID,
        panelayout.i,
        baselineItem,
        updatedItem
      );
      latestRef.current.storeData = {
        ...currentStoreData,
        layout: updatedLayout,
      };

      latestRef.current.selection = {
        ...latestRef.current.selection,
        layoutID: DEFAULT_LAYOUT,
      };
      setSelection((prev) => ({
        ...prev,
        layoutID: DEFAULT_LAYOUT,
      }));
      focusPane(panelayout.i);
      updateLayout(updatedLayout);
      sendPaneLayoutUpdate(envID, updatedItem, seq);
    }
  };

  const movePane = (layout) => {
    latestRef.current.selection = {
      ...latestRef.current.selection,
      layoutID: DEFAULT_LAYOUT,
    };
    setSelection((prev) => ({
      ...prev,
      layoutID: DEFAULT_LAYOUT,
    }));
    updateLayout(layout);
  };

  const applySavedLayout = (layout, layoutID, layoutMap) => {
    if (layoutID !== DEFAULT_LAYOUT) {
      return layout.map((paneLayout) => {
        if (layoutMap.has(paneLayout.i)) {
          let storedVals = layoutMap.get(paneLayout.i);
          return {
            ...paneLayout,
            h: storedVals[1],
            height: storedVals[1],
            w: storedVals[2],
            width: storedVals[2],
          };
        }
        return paneLayout;
      });
    }

    return layout;
  };

  const createBin = (layout, cols) => {
    let contents = layout.map((paneLayout) => {
      return {
        width: paneLayout.w,
        height: paneLayout.h,
      };
    });

    return new Bin.ShelfFirst(contents, cols);
  };

  const getCurrLayoutList = () => {
    if (storeMeta.layoutLists.has(selection.envIDs[0])) {
      return storeMeta.layoutLists.get(selection.envIDs[0]);
    } else {
      return new Map();
    }
  };

  const relayout = ({
    layoutID = latestRef.current.selection.layoutID,
    filterString: nextFilterString = latestRef.current.filterString,
  } = {}) => {
    let envLayoutList = getCurrLayoutList();
    let filter = getValidFilter(nextFilterString);
    let cols = windowSize.current.cols;

    setStoreData((prev) => {
      let layoutMap = envLayoutList.get(layoutID);
      let sorted = sortLayout(prev.layout);
      let newPanes = Object.assign({}, prev.panes);

      // Sort out things that were filtered away
      sorted = sorted.sort(function (a, b) {
        let diff =
          (newPanes[a.i].title.match(filter) != null) -
          (newPanes[b.i].title.match(filter) != null);
        if (diff != 0) {
          return -diff;
        } else if (layoutID !== DEFAULT_LAYOUT) {
          let aVal = layoutMap.has(a.i) ? -layoutMap.get(a.i)[0] : 1;
          let bVal = layoutMap.has(b.i) ? -layoutMap.get(b.i)[0] : 1;
          let diff = bVal - aVal;
          if (diff != 0) {
            // At least one of the two was in the layout map.
            return diff;
          }
        }
        return 0; // Stable sort preserves the existing order for ties.
      });

      // The bin packer indexes its dimensions by pane order, so initialize it
      // only after the final filtered/saved-view order has been determined.
      sorted = applySavedLayout(sorted, layoutID, layoutMap);
      let bin = createBin(sorted, cols);

      let newLayout = sorted.map((paneLayout, idx) => {
        let pos = bin.position(idx, cols);

        if (!newPanes[paneLayout.i] || newPanes[paneLayout.i].i !== idx) {
          newPanes[paneLayout.i] = {
            ...newPanes[paneLayout.i],
            i: idx,
          };
        }

        return Object.assign({}, paneLayout, pos);
      });

      return {
        ...prev,
        panes: newPanes,
        layout: newLayout,
      };
    });
  };

  const updateLayout = (layout) => {
    setStoreData((prev) => ({ ...prev, layout: layout }));
  };
  const resizePaneLive = () => {};

  useLayoutEffect(() => {
    _bin.current = createBin(storeData.layout, windowSize.current.cols);
  }, [storeData.layout]);

  useEffect(() => {
    clearTimeout(localStorageTimer.current);
    localStorageTimer.current = setTimeout(() => {
      storeData.layout.forEach((playout) => {
        localStorage.setItem(keyLS(playout.i), JSON.stringify(playout));
      });
    }, 300);

    return () => {
      clearTimeout(localStorageTimer.current);
    };
  }, [storeData.layout, selection.envIDs[0]]);

  const updateToLayout = (newLayoutID) => {
    if (newLayoutID !== latestRef.current.selection.layoutID) {
      supersedePendingResizes();
    }
    latestRef.current.selection = {
      ...latestRef.current.selection,
      layoutID: newLayoutID,
    };
    setSelection((prev) => ({
      ...prev,
      layoutID: newLayoutID,
    }));
    if (newLayoutID !== DEFAULT_LAYOUT) {
      relayout({ layoutID: newLayoutID });
    }
  };

  const parseLayoutsFromServer = (layoutJSON) => {
    // Handles syncing layout state from the server
    if (layoutJSON.length == 0) {
      return; // Skip totally blank updates, these are empty inits
    }
    let layoutsObj = safeJsonParse(
      layoutJSON,
      null,
      showServerLayoutErrorToast
    );
    if (!layoutsObj) {
      return;
    }
    let layoutLists = new Map();
    for (let envName of Object.keys(layoutsObj)) {
      let layoutList = new Map([[DEFAULT_LAYOUT, new Map()]]);
      for (let layoutName of Object.keys(layoutsObj[envName])) {
        let layoutMap = new Map();
        for (let contentID of Object.keys(layoutsObj[envName][layoutName])) {
          layoutMap.set(contentID, layoutsObj[envName][layoutName][contentID]);
        }
        layoutList.set(layoutName, layoutMap);
      }
      layoutLists.set(envName, layoutList);
    }
    for (let envName of latestRef.current.storeMeta.envList) {
      if (!layoutLists.has(envName)) {
        layoutLists.set(envName, new Map([[DEFAULT_LAYOUT, new Map()]]));
      }
    }
    const liveSelection = latestRef.current.selection;
    let currList = layoutLists.get(liveSelection.envIDs[0]);
    const restore = restoreLayoutIdRef.current;
    restoreLayoutIdRef.current = null;
    const currentEnvKey = liveSelection.envIDs.join('\0');
    const restoreId =
      restore &&
      restore.envKey === currentEnvKey &&
      liveSelection.layoutID === restore.expectedLayoutID
        ? restore.layoutID
        : null;
    let layoutID =
      restoreId && currList && currList.has(restoreId)
        ? restoreId
        : liveSelection.layoutID;
    if (!currList || !currList.has(layoutID)) {
      // If the current view was deleted by someone else (eek)
      layoutID = DEFAULT_LAYOUT;
    }
    setStoreMeta((prev) => {
      const merged = new Map(layoutLists);
      for (let envName of prev.envList) {
        if (!merged.has(envName)) {
          merged.set(envName, new Map([[DEFAULT_LAYOUT, new Map()]]));
        }
      }
      return {
        ...prev,
        layoutLists: merged,
      };
    });
    latestRef.current.selection = {
      ...liveSelection,
      layoutID: layoutID,
    };
    setSelection((prev) => ({
      ...prev,
      layoutID: layoutID,
    }));
  };

  const publishEvent = (event) => {
    EventSystem.publish('global.event', event);
  };

  const onLayoutSave = (layoutName) => {
    // Saves the current view as a new layout, pushes to the server
    const prevSelection = latestRef.current.selection;
    const prevMeta = latestRef.current.storeMeta;
    let sorted = sortLayout(storeData.layout);
    let layoutMap = new Map();
    for (var idx = 0; idx < sorted.length; idx++) {
      let pane = storeData.panes[sorted[idx].i];
      let currLayout = getLayoutItem(storeData.layout, pane.id);
      layoutMap.set(sorted[idx].i, [idx, currLayout.h, currLayout.w]);
    }
    let layoutLists = new Map(prevMeta.layoutLists);
    let envLayouts = new Map(layoutLists.get(prevSelection.envIDs[0]) || []);
    envLayouts.set(layoutName, layoutMap);
    layoutLists.set(prevSelection.envIDs[0], envLayouts);
    pendingLayoutIdRef.current = {
      envKey: prevSelection.envIDs.join('\0'),
      layoutID: prevSelection.layoutID,
      expectedLayoutID: layoutName,
    };
    supersedePendingResizes();
    sendLayoutsSave(layoutLists);
    latestRef.current.storeMeta = {
      ...prevMeta,
      layoutLists: layoutLists,
    };
    setStoreMeta((prev) => ({
      ...prev,
      layoutLists: layoutLists,
    }));
    latestRef.current.selection = {
      ...prevSelection,
      layoutID: layoutName,
    };
    setSelection((prev) => ({
      ...prev,
      layoutID: layoutName,
    }));
  };

  const onLayoutDelete = (name) => {
    const prevSelection = latestRef.current.selection;
    const prevMeta = latestRef.current.storeMeta;
    const layoutLists = new Map(prevMeta.layoutLists);
    const env = prevSelection.envIDs[0];
    const views = new Map(layoutLists.get(env) || []);
    if (name === DEFAULT_LAYOUT || !views.delete(name)) return;
    layoutLists.set(env, views);
    const nextLayoutID = !views.has(prevSelection.layoutID)
      ? DEFAULT_LAYOUT
      : prevSelection.layoutID;
    pendingLayoutIdRef.current = {
      envKey: prevSelection.envIDs.join('\0'),
      layoutID: prevSelection.layoutID,
      expectedLayoutID: nextLayoutID,
    };
    supersedePendingResizes();
    sendLayoutsSave(layoutLists);
    latestRef.current.storeMeta = {
      ...prevMeta,
      layoutLists,
    };
    setStoreMeta((prev) => ({ ...prev, layoutLists }));
    if (nextLayoutID !== prevSelection.layoutID) {
      latestRef.current.selection = {
        ...prevSelection,
        layoutID: nextLayoutID,
      };
      setSelection((prev) => ({ ...prev, layoutID: nextLayoutID }));
    }
  };

  // -------
  // effects
  // -------

  useEffect(() => {
    if (recoveredInvalidStateAtStartup) {
      showSavedStateRecoveryToast();
    }
  }, []);

  // Run callbacks after state updates have been committed.
  const callbacks = useRef([]);
  useEffect(() => {
    let pendingCallbacks = callbacks.current;
    callbacks.current = [];
    pendingCallbacks.forEach((cb) => cb());
  });

  // ask server for envs after registration succeeded
  useEffect(() => {
    sendEnvQuery(selection.envIDs, showAllEnvWindows);
  }, [sessionInfo]);

  //componentDidUpdate
  useEffect(() => {
    if (mounted.current) {
      if (selection.envIDs.length > 0) {
        sendEnvQuery(selection.envIDs, showAllEnvWindows);
      } else {
        optimisticEnvSaveRef.current = null;
        setSelection((prev) => ({
          ...prev,
          envIDs: ['main'],
        }));
        sendEnvQuery(['main'], showAllEnvWindows);
      }
    }
  }, [mounted.current]);

  // define what mounted means for this app:
  // 1. WidthProvider knows the correct windowSize
  // 2. We have a connection to the server
  useEffect(() => {
    if (windowSize.current.width <= 0 && windowSize.current.cols <= 0) return;
    if (!sessionInfo.id) return;
    mounted.current = true;
    relayout();
  }, [windowSize.current, sessionInfo]);

  // on filter change, ping all panes to force redraw
  useEffect(() => {
    Object.keys(storeData.panes).map((paneID) => {
      focusPane(paneID);
    });
    localStorage.setItem('filter', filterString);
  }, [filterString]);

  const onWidthChange = (width, cols) => {
    windowSize.current.cols = cols;
    windowSize.current.width = width;
    // repack panes that were placed against the previous width
    if (mounted.current) relayout();
  };

  let panes = useMemo(() => {
    let layoutById = new Map();
    for (let i = 0; i < storeData.layout.length; i++) {
      let item = storeData.layout[i];
      if (item !== undefined) layoutById.set(item.i, item);
    }

    let filter = filterValidation.regex;

    return Object.keys(storeData.panes).map((id) => {
      let pane = storeData.panes[id];

      try {
        let Comp = PANES[pane.type];
        if (!Comp) {
          throw new Error('unrecognized pane type: ' + pane);
        }
        let panelayout = layoutById.get(id);
        let isVisible = pane.title.match(filter);

        var _height = Math.round(h2p(panelayout.h));
        var _width = Math.round(w2p(panelayout.w));

        return (
          <div
            key={pane.id}
            className={isVisible ? '' : 'hidden-window'}
            onDoubleClick={(e) => handlePaneDoubleClick(e, panelayout)}
          >
            <PaneWrapper
              Comp={Comp}
              pane={pane}
              panelayout={panelayout}
              envID={selection.envIDs[0]}
              onClose={closePane}
              onFocus={focusPane}
              isFocused={pane.id === focusedPaneID}
              defaultWidth={_width}
              defaultHeight={_height}
            />
          </div>
        );
      } catch (err) {
        return (
          <div key={pane.id}>
            <TextPane
              content={
                'Error: ' +
                (err.message ||
                  JSON.stringify(err, Object.getOwnPropertyNames(err)))
              }
              envID={selection.envIDs[0]}
              id={pane.id}
              key={pane.id}
              onClose={closePane}
              onFocus={focusPane}
              isFocused={pane.id === focusedPaneID}
              w={300}
              h={300}
            />
          </div>
        );
      }
    });
  }, [
    storeData.panes,
    storeData.layout,
    filterValidation,
    focusedPaneID,
    selection.envIDs,
  ]);
  const escapeHtml = (str) => {
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  };
  const exportCurrentEnvToHtml = () => {
    if (!storeData.panes || Object.keys(storeData.panes).length === 0) {
      showToast('No panes available to export.', 'error', { duration: 4000 });
      return;
    }

    const safeTs = new Date()
      .toISOString()
      .slice(0, 16)
      .replace('T', '_')
      .replace(':', '-');
    const rawTitle = `Visdom – ${selection.envIDs.join('+')} – ${safeTs}`;
    const title = escapeHtml(rawTitle);

    const layoutMap = new Map(storeData.layout.map((l) => [l.i, l]));

    const sortedIds = Object.keys(storeData.panes).sort((a, b) => {
      const la = layoutMap.get(a);
      const lb = layoutMap.get(b);
      if (!la && !lb) return a.localeCompare(b);
      if (!la) return 1;
      if (!lb) return -1;
      if (la.y !== lb.y) return la.y - lb.y;
      if (la.x !== lb.x) return la.x - lb.x;
      return a.localeCompare(b);
    });

    const paneData = {};
    sortedIds.forEach((id) => {
      const pane = storeData.panes[id];
      const li = layoutMap.get(id);
      if (!li) return;
      paneData[id] = {
        type: pane.type,
        title: pane.title || pane.type,
        content: pane.content,
        selected: pane.selected,
        initW: Math.max(280, Math.round(w2p(li.w))),
        initH: Math.max(200, Math.round(h2p(li.h))),
      };
    });

    const validIds = sortedIds.filter((id) => paneData[id]);

    const html = buildExportHtml(title, paneData, validIds);

    const blob = new Blob([html], { type: 'text/html' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `visdom_${selection.envIDs
      .map((id) => String(id).replace(/[^a-zA-Z0-9._-]/g, '_'))
      .join('_')}_${safeTs}.html`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const envModal = (
    <EnvModal
      activeEnv={selection.envIDs[0]}
      envList={storeMeta.envList}
      onEnvDelete={onEnvDelete}
      onEnvSave={onEnvSave}
      onTagsSave={onTagsSave}
      tags={storeMeta.tagsByEnv}
      task={envTask}
      onTaskChange={setEnvTask}
      onModalClose={() => setEnvTask(null)}
      activeLayout={selection.layoutID}
      layoutList={getCurrLayoutList()}
      onLayoutDelete={onLayoutDelete}
      onLayoutSave={onLayoutSave}
    />
  );

  let envControls = (
    <EnvControls
      envIDs={selection.envIDs}
      envList={storeMeta.envList}
      tags={storeMeta.tagsByEnv}
      envSelectorStyle={{
        width: Math.max(window.innerWidth / 3, 50),
        wordBreak: 'break-all',
      }}
      onEnvClear={closeAllPanes}
      onEnvManageButton={() => setEnvTask('General')}
      onEnvSelect={onEnvSelect}
      showAllEnvWindows={showAllEnvWindows}
      onToggleShowAll={() => {
        const newVal = !showAllEnvWindows;
        setShowAllEnvWindows(newVal);
        localStorage.setItem('showAllEnvWindows', newVal.toString());
        if (selection.envIDs.length > 1) {
          dropPendingPanes();
          setStoreData((prev) => ({ ...prev, panes: {}, layout: [] }));
          sendEnvQuery(selection.envIDs, newVal);
        }
      }}
    />
  );
  let viewControls = (
    <ViewControls
      activeLayout={selection.layoutID}
      envIDs={selection.envIDs}
      layoutList={getCurrLayoutList()}
      onRepackButton={() => {
        relayout();
      }}
      onViewChange={updateToLayout}
      onViewManageButton={() => setEnvTask('Views')}
      canUndo={
        selection.envIDs.length === 1 &&
        (undoCounts[selection.envIDs[0]] || 0) > 0
      }
      onUndoButton={() => sendUndo(selection.envIDs[0])}
      onEnvSelect={onEnvSelect}
      onExportHtml={exportCurrentEnvToHtml}
    />
  );
  let filterControl = (
    <FilterControls
      filter={filterString}
      error={filterValidation.error}
      onFilterChange={(ev) => {
        let nextFilterString = ev.target.value;
        setFilterString(nextFilterString);
        relayout({ filterString: nextFilterString });
      }}
      onFilterClear={() => {
        setFilterString('');
        relayout({ filterString: '' });
      }}
    />
  );
  let connectionIndicator = <ConnectionIndicator onClick={toggleOnlineState} />;

  const onStorageRefused = (data) => {
    if (!data || typeof data !== 'object') return;
    const { cmd, eid, win, op, row, col, item, prev_eid: prevEid, seq } = data;
    const activeSelection = latestRef.current.selection;

    if (cmd === 'save') {
      const { env_exists: envExists, canonical_eid: canonicalEid } = data;
      const pending = pendingEnvSavesRef.current.get(eid);
      pendingEnvSavesRef.current.delete(eid);
      if (envExists === true) {
        refusedEnvSavesRef.current.delete(eid);
      }
      const isRawAlias =
        canonicalEid != null && eid != null && canonicalEid !== eid;
      const shouldRemove =
        envExists === true && !isRawAlias
          ? false
          : envExists === false
            ? eid != null
            : isRawAlias
              ? true
              : Boolean(pending && pending.addedEnv);
      const parentEid =
        envExists === true
          ? prevEid || null
          : (pending && pending.prevEid) || prevEid || null;
      const shouldRestoreSelection =
        shouldRemove || (parentEid != null && parentEid !== eid);
      if (shouldRemove && eid != null) {
        refusedEnvSavesRef.current.set(eid, parentEid);
      }
      const currStoreMeta = latestRef.current.storeMeta;
      const currEnvList = currStoreMeta.envList;
      const nextEnvList = shouldRemove
        ? currEnvList.filter((name) => name !== eid)
        : currEnvList;
      if (shouldRemove) {
        const nextLayoutLists = new Map(currStoreMeta.layoutLists);
        nextLayoutLists.delete(eid);
        latestRef.current.storeMeta = {
          ...currStoreMeta,
          envList: nextEnvList,
          layoutLists: nextLayoutLists,
        };
        setStoreMeta((prev) => {
          const layoutLists = new Map(prev.layoutLists);
          layoutLists.delete(eid);
          return {
            ...prev,
            envList: prev.envList.filter((name) => name !== eid),
            layoutLists,
          };
        });
      }
      let candidate = parentEid;
      const seen = new Set([eid]);
      while (
        candidate &&
        !seen.has(candidate) &&
        (refusedEnvSavesRef.current.has(candidate) ||
          !nextEnvList.includes(candidate))
      ) {
        seen.add(candidate);
        const parent = pendingEnvSavesRef.current.get(candidate);
        candidate = parent
          ? parent.prevEid
          : refusedEnvSavesRef.current.get(candidate) || null;
      }
      const fallbackEid =
        candidate && nextEnvList.includes(candidate)
          ? candidate
          : nextEnvList.includes('main')
            ? 'main'
            : nextEnvList[0];
      const optimisticSave = optimisticEnvSaveRef.current;
      const ownsOptimisticSelection = Boolean(
        optimisticSave &&
          optimisticSave.eid === eid &&
          optimisticSave.prevEid === parentEid
      );
      const isActiveTarget = shouldRemove
        ? activeSelection.envIDs.includes(eid)
        : ownsOptimisticSelection &&
          activeSelection.envIDs.length === 1 &&
          activeSelection.envIDs[0] === eid;
      if (shouldRestoreSelection && isActiveTarget) {
        optimisticEnvSaveRef.current = null;
        const remaining = activeSelection.envIDs.filter((name) => name !== eid);
        const nextSelected =
          remaining.length > 0
            ? remaining
            : fallbackEid && fallbackEid !== eid
              ? [fallbackEid]
              : [];
        if (nextSelected.length > 0) {
          onEnvSelect(nextSelected, { deferQuery: true });
        }
      }
      return;
    }

    if (cmd === 'save_layouts') {
      const pending = pendingLayoutIdRef.current;
      pendingLayoutIdRef.current = null;
      const liveEnvKey = activeSelection.envIDs.join('\0');
      if (
        pending &&
        pending.envKey === liveEnvKey &&
        activeSelection.layoutID === pending.expectedLayoutID
      ) {
        restoreLayoutIdRef.current = pending;
      } else {
        restoreLayoutIdRef.current = null;
      }
      return;
    }

    if (eid != null && !activeSelection.envIDs.includes(eid)) {
      return;
    }

    if (cmd === 'layout_item_update' && win !== undefined) {
      const hasValidDims = (obj) =>
        Boolean(
          obj && typeof obj.w === 'number' && typeof obj.h === 'number'
        );
      const serverItem = item && typeof item === 'object' ? item : null;
      const validServerItem = hasValidDims(serverItem) ? serverItem : null;
      const normalizedSeq =
        typeof seq === 'number' && Number.isInteger(seq) ? seq : null;
      const resizeKey = `${eid}\0${win}`;
      const maxAcceptedSeq =
        maxAcceptedResizeSeqRef.current.get(resizeKey) || 0;
      if (normalizedSeq !== null && normalizedSeq <= maxAcceptedSeq) {
        return;
      }
      const queue = pendingResizesRef.current.get(win);
      let matchingPending = null;
      let acceptedPriorResize = false;
      let matchIdx = -1;
      if (queue) {
        if (normalizedSeq !== null) {
          matchIdx = queue.findIndex(
            (entry) => entry.eid === eid && entry.seq === normalizedSeq
          );
        } else {
          matchIdx = queue.findIndex(
            (entry) => entry.eid === eid && !entry.superseded
          );
          if (matchIdx === -1) {
            matchIdx = queue.findIndex((entry) => entry.eid === eid);
          }
        }
        let scanFromIdx = matchIdx;
        if (normalizedSeq === null) {
          scanFromIdx = -1;
          for (let i = queue.length - 1; i >= 0; i--) {
            if (queue[i].eid === eid && !queue[i].superseded) {
              scanFromIdx = i;
              break;
            }
          }
        }
        if (
          scanFromIdx !== -1 &&
          !queue[scanFromIdx].superseded &&
          validServerItem
        ) {
          let acceptedIdx = -1;
          for (let i = scanFromIdx - 1; i >= 0; i--) {
            const entry = queue[i];
            if (
              entry.eid === eid &&
              !entry.superseded &&
              entry.target &&
              entry.target.w === validServerItem.w &&
              entry.target.h === validServerItem.h &&
              !(
                entry.item &&
                entry.item.w === entry.target.w &&
                entry.item.h === entry.target.h
              )
            ) {
              acceptedIdx = i;
              break;
            }
          }
          if (acceptedIdx !== -1) {
            acceptedPriorResize = true;
            if (queue[acceptedIdx].seq > maxAcceptedSeq) {
              maxAcceptedResizeSeqRef.current.set(
                resizeKey,
                queue[acceptedIdx].seq
              );
            }
            const matchedEntry = matchIdx !== -1 ? queue[matchIdx] : null;
            for (let i = acceptedIdx; i >= 0; i--) {
              if (queue[i].eid === eid && !queue[i].superseded) {
                queue.splice(i, 1);
              }
            }
            pendingResizesRef.current.forEach((otherQueue) => {
              otherQueue.forEach((entry) => {
                if (entry.eid === eid && !entry.superseded) {
                  if (otherQueue === queue) {
                    entry.layoutID = DEFAULT_LAYOUT;
                    entry.item = { ...validServerItem };
                  } else {
                    entry.hadAcceptedResize = true;
                  }
                }
              });
            });
            matchIdx =
              normalizedSeq !== null && matchedEntry
                ? queue.indexOf(matchedEntry)
                : queue.findIndex(
                    (entry) => entry.eid === eid && !entry.superseded
                  );
          }
        }
        if (matchIdx !== -1) {
          matchingPending = queue.splice(matchIdx, 1)[0];
          if (queue.length === 0) {
            pendingResizesRef.current.delete(win);
          }
        }
      }
      const hasNewerOwner = Boolean(
        queue &&
          queue.some(
            (entry) =>
              entry.eid === eid &&
              !entry.superseded &&
              (matchingPending == null || entry.seq > matchingPending.seq)
          )
      );
      if (normalizedSeq !== null && hasNewerOwner) {
        return;
      }
      if (matchingPending && matchingPending.superseded) {
        if (hasNewerOwner || !validServerItem) {
          return;
        }
      }
      let hasOtherActiveResize = false;
      pendingResizesRef.current.forEach((otherQueue) => {
        otherQueue.forEach((entry) => {
          if (entry.eid === eid && !entry.superseded) {
            hasOtherActiveResize = true;
          }
        });
      });
      let originSavedView = false;
      let nextLayoutID = null;
      if (
        matchingPending &&
        !matchingPending.superseded &&
        matchingPending.layoutID
      ) {
        if (acceptedPriorResize) {
          nextLayoutID = DEFAULT_LAYOUT;
        } else {
          const envLayouts = latestRef.current.storeMeta.layoutLists.get(eid);
          const originLayoutID =
            matchingPending.layoutID === DEFAULT_LAYOUT ||
            (envLayouts && envLayouts.has(matchingPending.layoutID))
              ? matchingPending.layoutID
              : DEFAULT_LAYOUT;
          originSavedView = originLayoutID !== DEFAULT_LAYOUT;
          nextLayoutID =
            hasOtherActiveResize || matchingPending.hadAcceptedResize
              ? DEFAULT_LAYOUT
              : originLayoutID;
        }
      }
      let source = null;
      if (originSavedView && hasValidDims(matchingPending.item)) {
        source = matchingPending.item;
      } else {
        source =
          validServerItem ||
          (matchingPending && hasValidDims(matchingPending.item)
            ? matchingPending.item
            : null);
        if (originSavedView && !hasValidDims(matchingPending.item)) {
          nextLayoutID = DEFAULT_LAYOUT;
        }
      }
      if (hasValidDims(source)) {
        const storageKey = keyLS(
          win,
          eid != null ? eid : activeSelection.envIDs[0]
        );
        const shouldUpdateVisibleLayout =
          activeSelection.layoutID === DEFAULT_LAYOUT ||
          (matchingPending && !matchingPending.superseded);
        if (shouldUpdateVisibleLayout) {
          setStoreData((prev) => ({
            ...prev,
            layout: prev.layout.map((entry) => {
              if (entry.i !== win) return entry;
              const restored = { ...entry, w: source.w, h: source.h };
              localStorage.setItem(storageKey, JSON.stringify(restored));
              return restored;
            }),
          }));
        } else {
          const existing = safeJsonParse(
            localStorage.getItem(storageKey),
            null
          );
          if (existing && typeof existing === 'object') {
            localStorage.setItem(
              storageKey,
              JSON.stringify({ ...existing, w: source.w, h: source.h })
            );
          }
        }
        if (nextLayoutID) {
          latestRef.current.selection = {
            ...latestRef.current.selection,
            layoutID: nextLayoutID,
          };
          setSelection((prev) => ({ ...prev, layoutID: nextLayoutID }));
        }
      }
      return;
    }

    const resetKeyByCmd = {
      table_edit: '_tableResetKey',
      update_comment: '_commentResetKey',
      update_plot_layout: '_plotResetKey',
    };
    const resetField = resetKeyByCmd[cmd];
    if (resetField && win !== undefined) {
      const normalizedSeq =
        typeof seq === 'number' && Number.isInteger(seq) ? seq : null;
      setStoreData((prev) => {
        const pane = prev.panes[win];
        if (!pane) return prev;
        const nextPane = {
          ...pane,
          [resetField]: (pane[resetField] || 0) + 1,
        };
        if (cmd === 'update_comment') {
          nextPane._commentResetSeq = normalizedSeq;
        }
        if (cmd === 'update_plot_layout') {
          const prevEvents = Array.isArray(pane._plotResetEvents)
            ? pane._plotResetEvents
            : [];
          nextPane._plotResetEvents = [
            ...prevEvents.slice(-31),
            { key: nextPane[resetField], seq: normalizedSeq },
          ];
        }
        if (cmd === 'table_edit') {
          let cellKey = null;
          if (op === 'edit_header' && typeof col === 'number') {
            cellKey = `header:${col}`;
          } else if (
            op === 'edit_cell' &&
            typeof row === 'number' &&
            typeof col === 'number'
          ) {
            cellKey = `cell:${row}:${col}`;
          }
          if (cellKey) {
            const prevKeys = pane._tableResetKeys || {};
            const prevEntry = prevKeys[cellKey];
            const prevCount =
              prevEntry && typeof prevEntry === 'object'
                ? prevEntry.key || 0
                : prevEntry || 0;
            nextPane._tableResetKeys = {
              ...prevKeys,
              [cellKey]: { key: prevCount + 1, seq: normalizedSeq },
            };
          }
        }
        return {
          ...prev,
          panes: {
            ...prev.panes,
            [win]: nextPane,
          },
        };
      });
    }
  };

  // Sending the close back would delete a pane that a script has already
  // created again under the same id.
  const onCloseMessage = (paneID) => closePane(paneID, false, true, false);
  apiHandlers.current = {
    onWindowMessage,
    onLayoutMessage,
    onReloadMessage,
    onEnvUpdate,
    onTagsUpdate,
    onTagsSync,
    onCloseMessage,
    onUndoState,
    onStorageRefused,
  };

  return (
    <div>
      <ToastContainer />
      {envModal}
      <div className="navbar-form navbar-default">
        <span className="navbar-brand visdom-title">visdom</span>
        <span className="topbar-divider" />
        {envControls}
        <span className="topbar-divider" />
        {viewControls}
        <span className="topbar-spacer" />
        {filterControl}
        <span className="topbar-divider" />
        {window.VISDOM_CLOUD ? (
          <>
            <WorkspaceBadge slug={window.VISDOM_CLOUD.slug} />
            <span className="topbar-divider" />
          </>
        ) : null}
        {connectionIndicator}
      </div>
      <div
        tabIndex="-1"
        role="presentation"
        className="no-focus"
        onBlur={blurPane}
        onClick={publishEvent}
        onKeyUp={publishEvent}
        onKeyDown={publishEvent}
        onKeyPress={publishEvent}
      >
        <GridLayout
          className="layout"
          rowHeight={ROW_HEIGHT}
          autoSize={false}
          margin={[MARGIN, MARGIN]}
          layout={storeData.layout}
          draggableHandle={'.bar'}
          onWidthChange={onWidthChange}
          onResizeStop={resizePane}
          onResize={resizePaneLive}
          onDragStop={movePane}
        >
          {panes}
        </GridLayout>
      </div>
    </div>
  );
};

function AppWithApi() {
  return (
    <ApiProvider>
      <App />
    </ApiProvider>
  );
}

function load() {
  const root = createRoot(document.getElementById('app'));
  root.render(<AppWithApi />);
  document.removeEventListener('DOMContentLoaded', load);
}

document.addEventListener('DOMContentLoaded', load);
