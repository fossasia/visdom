/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import './EnvModal.css';

import { Folder, LayoutGrid, Tags, Trash2 } from 'lucide-react';
import React, { useContext, useEffect, useRef, useState } from 'react';
import ReactModal from 'react-modal';

import ApiContext from '../api/ApiContext';
import { showToast } from '../toasts/toastEvents';
import EnvDeleteList from './EnvDeleteList';
import ViewSection from './ViewSection';

const TASKS = [
  { label: 'General', Icon: Folder },
  { label: 'Tags', Icon: Tags },
  { label: 'Delete', Icon: Trash2 },
  { label: 'Views', Icon: LayoutGrid },
];

const MAX_TAG_NAME_LENGTH = 50;
const MAX_TAGS_PER_ENV = 20;
let nextTagRowID = 0;
const createTagRow = (name = '', value = '') => ({
  id: `environment-tag-${nextTagRowID++}`,
  name: name,
  value: value,
});

const rowsFromTags = (tags) =>
  Object.entries(tags || {}).map(([name, value]) => createTagRow(name, value));

function EnvModal(props) {
  const { connected, sessionInfo } = useContext(ApiContext);
  const {
    activeEnv,
    envList,
    onModalClose,
    onEnvSave,
    onEnvDelete,
    onTagsSave,
    tags = {},
    task,
    onTaskChange,
    activeLayout,
    layoutList,
    onLayoutDelete,
    onLayoutSave,
  } = props;
  const canWrite = connected && !sessionInfo.readonly;

  // effects
  // -------

  // change input / select value when activeEnv changes
  const show = task !== null;
  const [inputText, setInputText] = useState(activeEnv);
  const [confirmingEnv, setConfirmingEnv] = useState(null);
  const [tagEnv, setTagEnv] = useState(activeEnv);
  const [tagRows, setTagRows] = useState([]);
  const [tagSaveStatus, setTagSaveStatus] = useState('idle');
  const [tagSaveError, setTagSaveError] = useState('');
  const [selectedEnvs, setSelectedEnvs] = useState([]);
  const tagSaveRequestRef = useRef(0);
  const tagDraftDirtyRef = useRef(false);
  const tagBaseSnapshotRef = useRef({});
  const prevTagContextRef = useRef({ tagEnv, show });
  useEffect(() => {
    tagSaveRequestRef.current += 1;
    setInputText(activeEnv);
    setConfirmingEnv(null);
    setTagEnv(activeEnv || envList[0] || '');
    setTagSaveStatus('idle');
    setTagSaveError('');
  }, [activeEnv, show]);

  useEffect(() => {
    setSelectedEnvs([]);
  }, [show]);

  // The server saves the env under this form of the name.
  const envName = (inputText || '').trim().replace(/[/\\]/g, '_');
  const replacesEnv = envName !== activeEnv && envList.includes(envName);
  const confirmingReplace = replacesEnv && confirmingEnv === envName;
  let saveLabel = 'Fork';
  if (envName === activeEnv) saveLabel = 'Save';
  else if (replacesEnv) saveLabel = 'Replace';

  const activeTagValues = tags[tagEnv];
  useEffect(() => {
    const contextChanged =
      prevTagContextRef.current.tagEnv !== tagEnv ||
      prevTagContextRef.current.show !== show;
    prevTagContextRef.current = { tagEnv, show };
    if (contextChanged) {
      tagDraftDirtyRef.current = false;
    }
    if (contextChanged || !tagDraftDirtyRef.current) {
      tagBaseSnapshotRef.current = { ...(activeTagValues || {}) };
      setTagRows(rowsFromTags(activeTagValues));
    }
  }, [tagEnv, activeTagValues, show]);

  const updateTagRow = (id, field, value) => {
    tagDraftDirtyRef.current = true;
    setTagSaveStatus('idle');
    setTagSaveError('');
    setTagRows((prev) =>
      prev.map((row) => (row.id === id ? { ...row, [field]: value } : row))
    );
  };

  const removeTagRow = (id) => {
    tagDraftDirtyRef.current = true;
    setTagSaveStatus('idle');
    setTagSaveError('');
    setTagRows((prev) => prev.filter((row) => row.id !== id));
  };

  const normalizedNames = tagRows
    .map((row) => row.name.trim())
    .filter((name) => name.length > 0);
  const duplicateNames = new Set(
    normalizedNames.filter(
      (name, index) => normalizedNames.indexOf(name) !== index
    )
  );
  const hasUnnamedValue = tagRows.some(
    (row) => row.name.trim().length === 0 && row.value.length > 0
  );
  const hasLongName = normalizedNames.some(
    (name) => name.length > MAX_TAG_NAME_LENGTH
  );
  const hasTooManyTags = normalizedNames.length > MAX_TAGS_PER_ENV;
  const hasInvalidTags =
    hasUnnamedValue || hasLongName || hasTooManyTags || duplicateNames.size > 0;

  const handleTagsSave = () => {
    if (hasInvalidTags) return;

    const draftTags = {};
    tagRows.forEach((row) => {
      const name = row.name.trim();
      if (name.length > 0) {
        draftTags[name] = row.value;
      }
    });

    // Preserve concurrent updates from other users to tags we did not edit.
    const targetEnv = tagEnv;
    const baseTags = tagBaseSnapshotRef.current;
    const latestTags = tags[targetEnv] || {};
    const nextTags = { ...latestTags };
    const hasOwn = Object.prototype.hasOwnProperty;
    Object.keys(baseTags).forEach((name) => {
      if (
        !hasOwn.call(draftTags, name) &&
        hasOwn.call(latestTags, name) &&
        latestTags[name] === baseTags[name]
      ) {
        delete nextTags[name];
      }
    });
    Object.keys(draftTags).forEach((name) => {
      if (!hasOwn.call(baseTags, name) || draftTags[name] !== baseTags[name]) {
        nextTags[name] = draftTags[name];
      }
    });

    const mergedTagCount = Object.keys(nextTags).length;
    if (mergedTagCount > MAX_TAGS_PER_ENV) {
      setTagSaveStatus('error');
      setTagSaveError(
        `Saving with concurrent tag updates would result in ` +
          `${mergedTagCount} tags (maximum is ${MAX_TAGS_PER_ENV}). ` +
          `Please remove a tag before saving.`
      );
      return;
    }

    const requestID = ++tagSaveRequestRef.current;
    setTagSaveStatus('saving');
    setTagSaveError('');
    onTagsSave(targetEnv, nextTags)
      .done(() => {
        if (tagSaveRequestRef.current === requestID) {
          tagDraftDirtyRef.current = false;
          tagBaseSnapshotRef.current = { ...nextTags };
          setTagSaveStatus('saved');
        }
      })
      .fail((xhr) => {
        const message =
          xhr.statusText || 'The server rejected the environment tags.';
        if (tagSaveRequestRef.current === requestID) {
          setTagSaveStatus('error');
          setTagSaveError(message);
        } else {
          showToast(
            `Unable to update tags for "${targetEnv}": ${message}`,
            'error'
          );
        }
      });
  };

  // rendering
  // ---------

  const selectedEnvsSet = new Set(selectedEnvs);
  return (
    <ReactModal
      isOpen={show}
      onRequestClose={onModalClose}
      aria={{ labelledby: 'env-manager-title' }}
      ariaHideApp={false}
      className="env-manager"
      overlayClassName="env-manager-overlay"
    >
      <header className="env-manager-header">
        <h2 id="env-manager-title">
          {task === 'Views' ? 'Manage Views' : 'Manage Environments'}
        </h2>
        <button
          className="env-close"
          type="button"
          aria-label="Close dialog"
          onClick={onModalClose}
        >
          ×
        </button>
      </header>
      <div className="env-manager-body">
        <nav className="env-task-nav" aria-label="Environment tasks">
          {TASKS.map(({ label, Icon }) => (
            <button
              key={label}
              type="button"
              aria-current={task === label ? 'page' : undefined}
              onClick={() => onTaskChange(label)}
            >
              <Icon size={16} aria-hidden="true" />
              {label}
            </button>
          ))}
        </nav>
        <section hidden={task !== 'General'}>
          <h3>Save or fork</h3>
          <div className="env-save-row">
            <label htmlFor="env-save-name">Environment name</label>
            <input
              id="env-save-name"
              className="form-control"
              type="text"
              value={inputText}
              onChange={(ev) => {
                setInputText(ev.target.value);
                setConfirmingEnv(null);
              }}
            />
            <button
              className="btn btn-primary"
              disabled={!canWrite || !envName || confirmingReplace}
              onClick={() =>
                replacesEnv ? setConfirmingEnv(envName) : onEnvSave(envName)
              }
            >
              {saveLabel}
            </button>
          </div>
          {confirmingReplace && (
            <div className="env-replace-confirm" role="alert">
              <p>
                Environment &quot;{envName}&quot; already exists. Replacing it
                permanently deletes its current panes.
              </p>
              <button
                className="btn btn-default"
                onClick={() => setConfirmingEnv(null)}
                type="button"
              >
                Cancel
              </button>
              <button
                className="btn btn-danger"
                disabled={!canWrite}
                onClick={() => {
                  setConfirmingEnv(null);
                  onEnvSave(envName);
                }}
                type="button"
              >
                Replace environment
              </button>
            </div>
          )}
          <p className="env-field-hint">
            Enter a new name to fork the current environment.
          </p>
        </section>
        <section hidden={task !== 'Tags'} className="env-tags-section">
          <h3>Environment tags</h3>
          <div className="env-tag-target">
            <label htmlFor="env-tags-target">Environment</label>
            <select
              id="env-tags-target"
              aria-label="Tag environment"
              className="form-control"
              disabled={!connected || tagSaveStatus === 'saving'}
              value={tagEnv || ''}
              onChange={(ev) => {
                tagSaveRequestRef.current += 1;
                setTagEnv(ev.target.value);
                setTagSaveStatus('idle');
                setTagSaveError('');
              }}
            >
              {envList.map((env) => (
                <option key={env} value={env}>
                  {env}
                </option>
              ))}
            </select>
          </div>

          <div className="env-tag-editor">
            <div className="env-tag-toolbar">
              <strong>
                Tags{' '}
                <span>
                  ({tagRows.length}/{MAX_TAGS_PER_ENV})
                </span>
              </strong>
              <button
                className="btn btn-default"
                disabled={
                  !canWrite ||
                  tagSaveStatus === 'saving' ||
                  tagRows.length >= MAX_TAGS_PER_ENV
                }
                onClick={() => {
                  tagDraftDirtyRef.current = true;
                  setTagRows((prev) => [...prev, createTagRow()]);
                  setTagSaveStatus('idle');
                  setTagSaveError('');
                }}
                type="button"
              >
                Add Tag
              </button>
            </div>
            <div className="env-tag-list">
              {tagRows.length === 0 && (
                <p className="env-empty-tags">No tags yet</p>
              )}
              {tagRows.map((row, index) => (
                <div className="env-tag-row" key={row.id}>
                  <label className="env-tag-field">
                    <span>Tag name</span>
                    <input
                      aria-label={`Tag name ${index + 1}`}
                      className="form-control"
                      disabled={!canWrite || tagSaveStatus === 'saving'}
                      onChange={(ev) =>
                        updateTagRow(row.id, 'name', ev.target.value)
                      }
                      placeholder="Tag name"
                      aria-invalid={
                        (!row.name.trim() && !!row.value) ||
                        duplicateNames.has(row.name.trim()) ||
                        row.name.trim().length > MAX_TAG_NAME_LENGTH
                      }
                      type="text"
                      value={row.name}
                    />
                  </label>
                  <label className="env-tag-field">
                    <span>Value (optional)</span>
                    <input
                      aria-label={`Tag value ${index + 1}`}
                      className="form-control"
                      disabled={!canWrite || tagSaveStatus === 'saving'}
                      onChange={(ev) =>
                        updateTagRow(row.id, 'value', ev.target.value)
                      }
                      placeholder="Value (optional)"
                      type="text"
                      value={row.value}
                    />
                  </label>
                  <button
                    title="Remove tag"
                    aria-label={`Remove tag ${index + 1}`}
                    className="btn btn-default"
                    disabled={!canWrite || tagSaveStatus === 'saving'}
                    onClick={() => removeTagRow(row.id)}
                    type="button"
                  >
                    <Trash2 size={16} aria-hidden="true" />
                  </button>
                </div>
              ))}
            </div>
          </div>
          {hasUnnamedValue && (
            <div className="env-tag-error" role="alert">
              A tag value cannot be saved without a tag name.
            </div>
          )}
          {hasLongName && (
            <div className="env-tag-error" role="alert">
              Tag names must not exceed {MAX_TAG_NAME_LENGTH} characters.
            </div>
          )}
          {hasTooManyTags && (
            <div className="env-tag-error" role="alert">
              Environments may have at most {MAX_TAGS_PER_ENV} tags.
            </div>
          )}
          {duplicateNames.size > 0 && (
            <div className="env-tag-error" role="alert">
              Tag names must be unique: {Array.from(duplicateNames).join(', ')}.
            </div>
          )}
          {tagSaveError && (
            <div className="env-tag-error" role="alert">
              Unable to update tags: {tagSaveError}
            </div>
          )}
          <div className="env-tag-actions">
            <button
              className={
                tagSaveStatus === 'saved'
                  ? 'btn btn-success'
                  : tagSaveStatus === 'error'
                    ? 'btn btn-danger'
                    : 'btn btn-primary'
              }
              disabled={
                !canWrite ||
                !tagEnv ||
                tagSaveStatus === 'saving' ||
                hasInvalidTags
              }
              onClick={handleTagsSave}
              type="button"
            >
              {tagSaveStatus === 'saving'
                ? 'Saving...'
                : tagSaveStatus === 'saved'
                  ? 'Saved!'
                  : tagSaveStatus === 'error'
                    ? 'Retry Save'
                    : 'Update Tags'}
            </button>
          </div>
        </section>
        {task === 'Views' && (
          <ViewSection
            key={activeEnv}
            activeLayout={activeLayout}
            layoutList={layoutList}
            canWrite={canWrite && !!activeEnv && layoutList.size > 0}
            onLayoutSave={onLayoutSave}
            onLayoutDelete={onLayoutDelete}
          />
        )}
        <section hidden={task !== 'Delete'} className="env-delete-section">
          <h3>Delete environments</h3>
          <EnvDeleteList
            activeEnv={activeEnv}
            disabled={!canWrite}
            envList={envList}
            onChange={setSelectedEnvs}
            selectedEnvs={selectedEnvs}
          >
            <button
              className="btn btn-danger"
              disabled={
                !canWrite ||
                selectedEnvs.length === 0 ||
                selectedEnvsSet.has('main')
              }
              onClick={() => {
                const deletedEnvs = [...selectedEnvs];
                // push active env at last to prevent breaking the queue
                let sortedEnvs = deletedEnvs.filter((env) => env !== activeEnv);
                if (selectedEnvsSet.has(activeEnv)) {
                  sortedEnvs.push(activeEnv);
                }
                const requestedDeletions = onEnvDelete(sortedEnvs, activeEnv);
                if (requestedDeletions.length === 0) {
                  showToast(
                    'Unable to delete environments because the server connection is unavailable.',
                    'error'
                  );
                  return;
                }
                const requestedDeletionSet = new Set(requestedDeletions);
                const failedDeletions = deletedEnvs.filter(
                  (env) => !requestedDeletionSet.has(env)
                );
                if (
                  requestedDeletionSet.has(tagEnv) &&
                  !requestedDeletionSet.has(activeEnv)
                ) {
                  tagSaveRequestRef.current += 1;
                  setTagEnv(activeEnv || 'main');
                  setTagSaveStatus('idle');
                  setTagSaveError('');
                }
                setSelectedEnvs(failedDeletions);
                if (failedDeletions.length > 0) {
                  showToast(
                    'Some environment deletion requests could not be sent.',
                    'error'
                  );
                  return;
                }
                const count = deletedEnvs.length;
                showToast(
                  count === 1
                    ? `Successfully deleted environment "${deletedEnvs[0]}".`
                    : `Successfully deleted ${count} environments.`,
                  'success'
                );
              }}
              type="button"
            >
              Delete Selected
            </button>
          </EnvDeleteList>
        </section>
      </div>
    </ReactModal>
  );
}

export default EnvModal;
