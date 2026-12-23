/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import serverPath from './serverPath';

async function readBoundedJson(response, maxBytes) {
  const tooLarge = () =>
    new Error('History response is too large. Select fewer runs.');
  if (Number(response.headers.get('content-length')) > maxBytes) {
    if (response.body) await response.body.cancel().catch(() => {});
    throw tooLarge();
  }
  if (!response.body) throw new Error('Could not read metric history.');
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  const parts = [];
  let size = 0;
  try {
    let complete = false;
    while (!complete) {
      const { done, value } = await reader.read();
      complete = done;
      if (complete) continue;
      size += value.byteLength;
      if (size > maxBytes) throw tooLarge();
      parts.push(decoder.decode(value, { stream: true }));
    }
    parts.push(decoder.decode());
    return JSON.parse(parts.join(''));
  } finally {
    await reader.cancel().catch(() => {});
  }
}

export function fetchExperimentComparison(envIds, signal, maxBytes) {
  const ids = (envIds || []).filter((id) => typeof id === 'string');
  if (ids.length === 0) {
    return Promise.reject(new Error('No runs to load.'));
  }
  return window
    .fetch(serverPath() + 'experiments/compare', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'same-origin',
      body: JSON.stringify({ env_ids: ids }),
      signal,
    })
    .catch((err) => {
      if (err && err.name === 'AbortError') throw err;
      throw new Error('Could not reach the server.');
    })
    .then((res) => {
      if (!res.ok) {
        const reason = res.statusText || 'request failed';
        throw new Error('Could not load metric history (' + reason + ').');
      }
      return maxBytes ? readBoundedJson(res, maxBytes) : res.json();
    });
}

export default fetchExperimentComparison;
