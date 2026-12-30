/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import { useEffect, useRef } from 'react';

// custom hook to get previous value of a variable
function usePrevious(value) {
  const ref = useRef();
  useEffect(() => {
    ref.current = value;
  });
  return ref.current;
}

const sameView = (a, b) => {
  if (!a || !b) return !a && !b;
  return (
    a.size === b.size &&
    [...a].every(([id, at]) => JSON.stringify(b.get(id)) === JSON.stringify(at))
  );
};

const isObject = (value) =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

const isPosition = (value) =>
  Array.isArray(value) && value.length >= 3 && value.every(Number.isFinite);

// Builds env -> view name -> pane -> position maps from the server's layouts,
// leaving out whatever is malformed. Returns null if there is nothing to read.
function readLayouts(layouts, defaultName) {
  if (!isObject(layouts)) return null;
  const layoutLists = new Map();
  for (const [env, views] of Object.entries(layouts)) {
    if (!isObject(views)) continue;
    const layoutList = new Map([[defaultName, new Map()]]);
    for (const [name, view] of Object.entries(views)) {
      if (!isObject(view)) continue;
      const panes = Object.entries(view).filter(([, at]) => isPosition(at));
      layoutList.set(name, new Map(panes));
    }
    layoutLists.set(env, layoutList);
  }
  return layoutLists;
}

// Remembers a save (view) or deletion (null) until the server confirms it.
// `before` is what the change replaced, as this tab knew it.
function rememberChange(unsaved, env, name, view, before) {
  const key = JSON.stringify([env, name]);
  const last = unsaved.get(key);
  const known = last ? [...last.known, last.view].slice(-65) : [before];
  unsaved.set(key, { env, name, view, known });
}

// Reapplies unconfirmed changes to the lists the server sent. If someone else
// has changed the same view meanwhile, theirs is kept: our version is listed
// under a new name, and our deletion is dropped.
function keepUnsavedViews(layoutLists, unsaved, defaultName) {
  for (const [key, change] of [...unsaved]) {
    const { env, name, view, known } = change;
    const stored = layoutLists.get(env)?.get(name);
    if (sameView(stored, view)) {
      unsaved.delete(key);
      continue;
    }
    const expected = known.some((old) => sameView(stored, old));
    if (!view) {
      if (expected) layoutLists.get(env).delete(name);
      else unsaved.delete(key);
      continue;
    }
    if (!layoutLists.has(env)) {
      layoutLists.set(env, new Map([[defaultName, new Map()]]));
    }
    const layoutList = layoutLists.get(env);
    if (!stored || expected) {
      layoutList.set(name, view);
      continue;
    }
    let copy = `${name} (unsaved)`;
    for (let n = 2; layoutList.has(copy); n++) copy = `${name} (unsaved ${n})`;
    layoutList.set(copy, view);
    unsaved.delete(key);
    rememberChange(unsaved, env, copy, view, undefined);
  }
}

export { keepUnsavedViews, readLayouts, rememberChange, usePrevious };
