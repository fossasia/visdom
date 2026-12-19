/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

/**
 * Turn a history pane's stored `selected` into the index of a frame that
 * exists.
 *
 * The server validates slider updates, but `selected` can still arrive
 * unchecked: from an env saved before that validation existed, from an
 * uploaded dashboard, or from an env file edited by hand. Indexing the frame
 * list with such a value yields `undefined`, and reading the frame then throws
 * while rendering, which takes the whole dashboard down.
 *
 * - A missing or non-integer value shows the newest frame, which is what the
 *   server selects whenever a frame is appended.
 * - An out-of-range integer is clamped to the nearest end, as the server does.
 */
export const clampFrame = (selected, length) => {
  const last = Math.max(length - 1, 0);
  if (!Number.isInteger(selected)) return last;
  return Math.min(Math.max(selected, 0), last);
};
