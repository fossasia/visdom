/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');

test('a pane closed while the page was offline is gone after reconnecting', async ({
  page,
  request,
}) => {
  const eid = 'reconnect-' + Date.now();
  const post = async (route, data) => {
    const response = await request.post(route, { data: { eid, ...data } });
    expect(response.ok()).toBeTruthy();
  };
  const addPane = (win, content = win) =>
    post('/events', {
      win,
      opts: { title: win },
      data: [{ type: 'text', content }],
    });
  const titles = async () =>
    (
      await page
        .locator('.layout .window .bar > div.pull-right')
        .allInnerTexts()
    )
      .map((title) => title.trim())
      .sort();

  await addPane('kept');
  await addPane('closed');
  await page.goto('/env/' + eid);
  await expect.poll(titles).toEqual(['closed', 'kept']);
  // a pane that still exists is updated in place, so it keeps its position
  const kept = page.locator('.layout .react-grid-item', { hasText: 'kept' });
  const position = await kept.boundingBox();

  await page.getByText('online', { exact: true }).click();
  await expect(page.getByText('offline', { exact: true })).toBeVisible();
  await post('/close', { win: 'closed' });
  await addPane('kept', 'kept, new text');
  await addPane('added');

  await page.getByText('offline', { exact: true }).click();
  await expect(page.getByText('kept, new text')).toBeVisible();
  await expect.poll(titles).toEqual(['added', 'kept']);
  expect(await kept.boundingBox()).toEqual(position);
});
