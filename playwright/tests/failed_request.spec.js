/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');

const failures = [
  {
    name: 'the server cannot be reached',
    fail: (route) => route.abort('connectionrefused'),
    message: 'Unable to reach the server.',
  },
  {
    name: 'the server returns an error',
    fail: (route) => route.fulfill({ status: 500, body: 'error' }),
    message: 'Unable to load the environment.',
  },
];

for (const { name, fail, message } of failures) {
  test(`the dashboard stays open when ${name}`, async ({ page }) => {
    let failing = true;
    await page.route('**/env/main', (route) =>
      failing && route.request().method() === 'POST'
        ? fail(route)
        : route.continue()
    );

    await page.goto('/');
    await expect(page.locator('.visdom-toast')).toContainText(message);
    await expect(page.getByText('online')).toBeVisible();
    await expect(page).not.toHaveURL(/error\/500/);

    failing = false;
    const loaded = page.waitForResponse(
      (response) =>
        response.url().endsWith('/env/main') &&
        response.request().method() === 'POST'
    );
    await page.reload();
    expect((await loaded).status()).toBe(200);
  });
}

test('a pane recovers after a failed reload', async ({
  page,
  request,
}, testInfo) => {
  test.skip(
    testInfo.config.metadata.transport === 'polling',
    'The lost update is simulated on the WebSocket.'
  );

  const eid = `failed-reload-${Date.now()}`;
  const win = 'recovering_pane';
  const setTitle = async (title) => {
    const response = await request.post('/update', {
      data: { eid, win, opts: { title } },
    });
    expect(response.ok()).toBeTruthy();
  };

  // Lose one update on its way to the browser to leave a version gap.
  let dropUpdate = false;
  await page.routeWebSocket(/\/socket$/, (ws) => {
    const server = ws.connectToServer();
    server.onMessage((message) => {
      if (dropUpdate && JSON.parse(message).command === 'window_update') {
        dropUpdate = false;
        return;
      }
      ws.send(message);
    });
  });

  let failing = false;
  await page.route(`**/env/${eid}`, (route) =>
    failing && route.request().method() === 'POST'
      ? route.abort('connectionrefused')
      : route.continue()
  );

  try {
    // Enough points that the server sends a patch and not the whole pane.
    const points = Array.from({ length: 500 }, (_, i) => i);
    const created = await request.post('/events', {
      data: {
        eid,
        win,
        data: [{ type: 'scatter', mode: 'lines', x: points, y: points }],
        layout: {},
        opts: { title: 'first' },
      },
    });
    expect(created.ok()).toBeTruthy();
    await page.goto(`/env/${eid}`);
    const bar = page.locator('.window .bar');
    await expect(bar).toContainText('first');

    dropUpdate = true;
    await setTitle('second');
    await expect.poll(() => dropUpdate).toBe(false);

    failing = true;
    await setTitle('third');
    await expect(page.locator('.visdom-toast')).toContainText(
      'Unable to reach the server.'
    );
    await expect(bar).toContainText('first');

    failing = false;
    await setTitle('fourth');
    await expect(bar).toContainText('fourth');
  } finally {
    await request.post('/delete_env', { data: { eid } });
  }
});

test('a new failure replaces the previous toast', async ({ page }) => {
  let failLater;
  const firstToastSeen = new Promise((resolve) => {
    failLater = resolve;
  });
  let queries = 0;
  await page.route('**/env/main', async (route) => {
    if (route.request().method() !== 'POST') return route.continue();
    queries += 1;
    if (queries === 1) return route.abort('connectionrefused');
    await firstToastSeen;
    return route.fulfill({ status: 500, body: 'error' });
  });

  // The dashboard queries its environment twice while it starts.
  await page.goto('/');
  const toasts = page.locator('.visdom-toast');
  await expect(toasts).toContainText('Unable to reach the server.');

  failLater();
  await expect(
    toasts.filter({ hasText: 'Unable to load the environment.' })
  ).toBeVisible();
  await expect(toasts).toHaveCount(1, { timeout: 1000 });
});
