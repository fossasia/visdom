/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import {
  ChevronDown,
  ChevronRight,
  ChevronUp,
  Download,
  Eraser,
  Eye,
  File,
  Folder,
  FolderOpen,
  Save,
} from 'lucide-react';
import TreeSelect, { SHOW_CHILD } from 'rc-tree-select';
import React, { useContext, useState } from 'react';

import ApiContext from '../api/ApiContext';
import serverPath from '../api/serverPath';
import { showToast } from '../toasts/toastEvents';

const isGroupNode = (nodeProps) =>
  typeof nodeProps.eventKey === 'string' &&
  nodeProps.eventKey.startsWith('__group__');

const formatEnvironmentLabel = (env, tags) => {
  const tagLabels = Object.entries(tags || {}).map(([name, value]) =>
    value === '' ? name : `${name}=${value}`
  );
  return tagLabels.length > 0 ? `${env} [${tagLabels.join(', ')}]` : env;
};

function EnvControls(props) {
  const { connected, sessionInfo, sendSaveAll } = useContext(ApiContext);
  const readonly = sessionInfo.readonly;
  const {
    envList,
    envIDs,
    tags = {},
    envSelectorStyle,
    onEnvSelect,
    onEnvClear,
    onEnvManageButton,
    showAllEnvWindows,
    onToggleShowAll,
  } = props;
  const [confirmClear, setConfirmClear] = useState(false);

  // tree select setup
  // -------
  var slist = envList.slice();
  slist.sort();

  var childrenByPrefix = {};
  slist.forEach((env) => {
    var idx = env.indexOf('_');
    if (idx > 0) {
      var prefix = env.substring(0, idx);
      if (!childrenByPrefix[prefix]) childrenByPrefix[prefix] = [];
      childrenByPrefix[prefix].push(env);
    }
  });

  var env_options2 = [];
  var parentKeys = {};

  Object.keys(childrenByPrefix)
    .sort()
    .forEach((prefix) => {
      parentKeys[prefix] = '__group__' + prefix;
      env_options2.push({
        key: '__group__' + prefix,
        pId: 0,
        label: prefix,
        title: prefix,
        value: '__group__' + prefix,
      });
    });

  slist.forEach((env) => {
    var idx = env.indexOf('_');
    var prefix = idx > 0 ? env.substring(0, idx) : null;
    var parentKey = 0;

    if (prefix && parentKeys[prefix] !== undefined) {
      parentKey = parentKeys[prefix];
    } else if (parentKeys[env] !== undefined) {
      parentKey = parentKeys[env];
    }

    const label = formatEnvironmentLabel(env, tags[env]);
    env_options2.push({
      key: env,
      pId: parentKey,
      label: label,
      title: label,
      value: env,
    });
  });

  const validEnvIDs = envIDs.filter((env) => slist.indexOf(env) !== -1);
  const currentIdx = envIDs.length > 0 ? slist.indexOf(envIDs[0]) : -1;
  const hasSingleSelectedEnv = envIDs.length === 1 && currentIdx !== -1;
  const onDownloadEnv = async () => {
    const eid = envIDs[0];
    const url = `${serverPath()}download_env?eid=${encodeURIComponent(eid)}`;
    try {
      const res = await fetch(url);
      if (!res.ok) {
        let message = `Download failed (${res.status}).`;
        try {
          const payload = await res.json();
          if (payload && payload.error) {
            message = payload.error;
          }
        } catch (_err) {
          // Non-JSON error body; keep status fallback.
        }
        showToast(message, res.status === 413 ? 'warning' : 'error', {
          duration: 4000,
        });
        return;
      }
      const disposition = res.headers.get('Content-Disposition') || '';
      const match = disposition.match(/filename="([^"]+)"/);
      const safeEid = eid.replace(/[^a-zA-Z0-9_-]/g, '_').slice(0, 200);
      const filename = match ? match[1] : `visdom-${safeEid}.json`;
      const blob = await res.blob();
      const objectUrl = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = objectUrl;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      URL.revokeObjectURL(objectUrl);
    } catch (err) {
      showToast(`Download failed: ${err.message}`, 'error', {
        duration: 4000,
      });
    }
  };
  const onPrevEnv = () => {
    if (hasSingleSelectedEnv && currentIdx > 0) {
      onEnvSelect([slist[currentIdx - 1]]);
    }
  };
  const onNextEnv = () => {
    if (hasSingleSelectedEnv && currentIdx < slist.length - 1) {
      onEnvSelect([slist[currentIdx + 1]]);
    }
  };
  const isDisabled = !connected || readonly || !hasSingleSelectedEnv;
  const isAtStart = isDisabled || currentIdx <= 0;
  const isAtEnd = isDisabled || currentIdx >= slist.length - 1;

  // rendering
  // ---------
  return (
    <span>
      <span className="topbar-label">Environment</span>
      <div
        className="btn-group navbar-btn"
        role="group"
        aria-label="Environment:"
      >
        <div className="btn-group" role="group">
          <TreeSelect
            style={envSelectorStyle}
            allowClear={true}
            dropdownStyle={{
              maxHeight: 'calc(100vh - 200px)',
              overflow: 'auto',
              wordBreak: 'break-all',
            }}
            placeholder={<i>Select environment(s)</i>}
            treeLine
            switcherIcon={(nodeProps) =>
              isGroupNode(nodeProps) ? <ChevronRight size={12} /> : null
            }
            treeIcon={(nodeProps) => {
              if (!isGroupNode(nodeProps)) return <File size={14} />;
              return nodeProps.expanded ? (
                <FolderOpen size={14} />
              ) : (
                <Folder size={14} />
              );
            }}
            maxTagTextLength={1000}
            value={validEnvIDs}
            treeData={env_options2}
            treeNodeFilterProp="label"
            treeNodeLabelProp="value"
            treeDataSimpleMode={{ id: 'key', rootPId: 0 }}
            treeCheckable
            showCheckedStrategy={SHOW_CHILD}
            listHeight={2000}
            dropdownMatchSelectWidth={false}
            onChange={onEnvSelect}
            treeDefaultExpandedKeys={[]}
          />
          {slist.length > 1 && (
            <div className="env-arrow-wrapper">
              <button
                aria-label="Previous Environment"
                className="env-arrow-btn"
                title="Previous Environment"
                disabled={isAtStart}
                onClick={onPrevEnv}
              >
                <ChevronUp size={12} />
              </button>
              <button
                aria-label="Next Environment"
                className="env-arrow-btn"
                title="Next Environment"
                disabled={isAtEnd}
                onClick={onNextEnv}
              >
                <ChevronDown size={12} />
              </button>
            </div>
          )}
        </div>
        <button
          id="clear-button"
          title={confirmClear ? 'Are you sure?' : 'Clear Current Environment'}
          className={
            confirmClear ? 'btn btn-warning btn-sm' : 'btn btn-default btn-sm'
          }
          disabled={!(connected && envIDs.length > 0 && !readonly)}
          onClick={() => {
            if (confirmClear) {
              onEnvClear();
              setConfirmClear(false);
            } else setConfirmClear(true);
          }}
          onBlur={() => setConfirmClear(false)}
        >
          <Eraser size={14} />
        </button>
        <button
          title="Save All Environments"
          className="btn btn-default btn-sm"
          disabled={!(connected && !readonly)}
          onClick={sendSaveAll}
        >
          <Save size={14} />
        </button>
        <button
          type="button"
          title="Download Environment JSON"
          aria-label="Download Environment JSON"
          className="btn btn-default btn-sm"
          disabled={!connected || !hasSingleSelectedEnv}
          onClick={onDownloadEnv}
        >
          <Download size={14} />
        </button>
        <button
          title="Manage Environments"
          className="btn btn-default btn-sm"
          disabled={!(connected && envIDs.length > 0 && !readonly)}
          onClick={onEnvManageButton}
        >
          <FolderOpen size={14} />
        </button>
        {envIDs.length > 1 && (
          <button
            title="Show All Windows from All Environments"
            className={
              showAllEnvWindows
                ? 'btn btn-primary btn-sm'
                : 'btn btn-default btn-sm'
            }
            onClick={onToggleShowAll}
          >
            <Eye size={14} />
          </button>
        )}
      </div>
    </span>
  );
}

export default EnvControls;
