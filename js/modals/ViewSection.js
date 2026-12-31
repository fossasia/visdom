/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import React, { useEffect, useState } from 'react';

import { DEFAULT_LAYOUT } from '../settings';

function ViewSection({
  activeLayout,
  layoutList,
  canWrite,
  onLayoutSave,
  onLayoutDelete,
}) {
  const [name, setName] = useState(activeLayout);
  const [selected, setSelected] = useState(activeLayout);
  useEffect(() => {
    setName(activeLayout);
    setSelected(activeLayout);
  }, [activeLayout]);

  return (
    <section aria-label="Views">
      <h3>Save or fork a view</h3>
      <div className="env-save-row">
        <label htmlFor="view-name">View name</label>
        <input
          id="view-name"
          className="form-control"
          value={name || ''}
          onChange={(ev) => setName(ev.target.value)}
        />
        <button
          className="btn btn-primary"
          disabled={!canWrite || !name?.trim() || name === DEFAULT_LAYOUT}
          onClick={() => onLayoutSave(name)}
        >
          {layoutList.has(name) ? 'Save' : 'Fork'}
        </button>
      </div>
      <h3 className="view-delete-heading">Delete a view</h3>
      <div className="env-save-row">
        <label htmlFor="view-delete">Saved view</label>
        <select
          id="view-delete"
          className="form-control"
          value={selected || ''}
          onChange={(ev) => setSelected(ev.target.value)}
        >
          {Array.from(layoutList.keys(), (view) => (
            <option key={view} value={view}>
              {view}
            </option>
          ))}
        </select>
        <button
          className="btn btn-danger"
          disabled={
            !canWrite ||
            selected === DEFAULT_LAYOUT ||
            !layoutList.has(selected)
          }
          onClick={() => {
            if (onLayoutDelete(selected) !== false) {
              setSelected(DEFAULT_LAYOUT);
            }
          }}
          type="button"
        >
          Delete view
        </button>
      </div>
    </section>
  );
}

export default ViewSection;
