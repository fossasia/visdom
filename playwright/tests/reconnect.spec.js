/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');

function addPane(request, eid, win, content = win) {
  return post(request, '/events', {
    eid,
    win,
    opts: { title: win },
    data: [{ type: 'text', content }],
  });
}

async function post(request, route, data) {
  const response = await request.post(route, { data });
  expect(response.ok()).toBeTruthy();
}

async function titles(page) {
  const found = await page
    .locator('.layout .window .bar > div.pull-right')
    .allInnerTexts();
  return found.map((title) => title.trim()).sort();
}

const goOffline = async (page) => {
  await page.getByText('online', { exact: true }).click();
  await expect(page.getByText('offline', { exact: true })).toBeVisible();
};

const goOnline = async (page) => {
  await page.getByText('offline', { exact: true }).click();
  await expect(page.getByText('online', { exact: true })).toBeVisible();
};

test('a pane closed while the page was offline is gone after reconnecting', async ({
  page,
  request,
}) => {
  const eid = 'reconnect-' + Date.now();
  await addPane(request, eid, 'kept');
  await addPane(request, eid, 'closed');
  await page.goto('/env/' + eid);
  await expect.poll(() => titles(page)).toEqual(['closed', 'kept']);
  // a pane that still exists is updated in place, so it keeps its position
  const kept = page.locator('.layout .react-grid-item', { hasText: 'kept' });
  const position = await kept.boundingBox();

  await goOffline(page);
  await post(request, '/close', { eid, win: 'closed' });
  await addPane(request, eid, 'kept', 'kept, new text');
  await addPane(request, eid, 'added');

  await goOnline(page);
  await expect(page.getByText('kept, new text')).toBeVisible();
  await expect.poll(() => titles(page)).toEqual(['added', 'kept']);
  expect(await kept.boundingBox()).toEqual(position);
});

test('an update queued before the page went offline does not bring a closed pane back', async ({
  page,
  request,
}) => {
  const eid = 'reconnect-queued-' + Date.now();
  await addPane(request, eid, 'kept');
  await addPane(request, eid, 'closed');
  await page.goto('/env/' + eid);
  await expect.poll(() => titles(page)).toEqual(['closed', 'kept']);

  // keep updates queued: a batch is processed after 100 ms
  await page.evaluate(() => {
    const original = window.setTimeout;
    const held = [];
    window.setTimeout = (callback, delay, ...args) =>
      delay === 100
        ? held.push(() => callback(...args))
        : original(callback, delay, ...args);
    window.heldBatches = () => held.length;
    window.releaseBatch = () => {
      window.setTimeout = original;
      held.forEach((run) => run());
    };
  });
  await addPane(request, eid, 'closed', 'closed, new text');
  await expect.poll(() => page.evaluate(() => window.heldBatches())).toBe(1);

  await goOffline(page);
  await post(request, '/close', { eid, win: 'closed' });
  await addPane(request, eid, 'kept', 'kept, new text');
  await goOnline(page);
  await expect.poll(() => titles(page)).toEqual(['kept']);

  await page.evaluate(() => window.releaseBatch());
  await expect(page.getByText('kept, new text')).toBeVisible();
  expect(await titles(page)).toEqual(['kept']);
});

test('a comparison drops only the panes closed while it was offline', async ({
  page,
  request,
}) => {
  const eids = ['a', 'b'].map((name) => `reconnect-${name}-${Date.now()}`);
  const plot = (eid, title) =>
    post(request, '/events', {
      eid,
      win: title,
      opts: { title },
      layout: {},
      data: [{ type: 'scatter', name: 'line', x: [1, 2], y: [1, 2] }],
    });
  for (const eid of eids) {
    await plot(eid, 'kept');
    await plot(eid, 'closed');
  }
  await page.goto('/compare/' + eids.join('+'));
  await expect
    .poll(() => titles(page))
    .toEqual(['closed', 'compare_legend', 'kept']);

  await goOffline(page);
  await post(request, '/close', { eid: eids[1], win: 'closed' });
  await goOnline(page);
  await expect.poll(() => titles(page)).toEqual(['compare_legend', 'kept']);
  await expect(
    page
      .locator('.layout .window', { hasText: 'kept' })
      .locator('.scatterlayer .trace')
  ).toHaveCount(2);
});
