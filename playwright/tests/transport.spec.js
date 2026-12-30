/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');

function isSocketPath(url, suffix) {
  return new URL(url).pathname.endsWith(suffix);
}

function isPollingQuery(request) {
  if (
    request.method() !== 'POST' ||
    !isSocketPath(request.url(), '/socket_wrap')
  ) {
    return false;
  }

  try {
    return request.postDataJSON().message_type === 'query';
  } catch (_error) {
    return false;
  }
}

test('uses the configured frontend transport', async ({ page }, testInfo) => {
  const expectedTransport = testInfo.config.metadata.transport;
  const socketWrapRequests = [];
  const webSocketURLs = [];

  page.on('request', (request) => {
    if (isSocketPath(request.url(), '/socket_wrap')) {
      socketWrapRequests.push(request);
    }
  });
  page.on('websocket', (webSocket) => {
    webSocketURLs.push(webSocket.url());
  });

  await page.goto('/');
  await expect(page.getByText('online').first()).toBeVisible();

  const usePolling = await page.evaluate(() => window.USE_POLLING);
  expect(usePolling).toBe(expectedTransport === 'polling');

  if (expectedTransport === 'polling') {
    await expect
      .poll(() =>
        socketWrapRequests.some((request) => request.method() === 'GET')
      )
      .toBe(true);
    await expect.poll(() => socketWrapRequests.some(isPollingQuery)).toBe(true);
    expect(webSocketURLs.some((url) => isSocketPath(url, '/socket'))).toBe(
      false
    );
  } else {
    await expect
      .poll(() => webSocketURLs.some((url) => isSocketPath(url, '/socket')))
      .toBe(true);
    expect(socketWrapRequests).toHaveLength(0);
  }
});

test('preserves literal NaN and Infinity text and window IDs', async ({
  page,
  request,
}) => {
  const eid = `transport-strings-${Date.now()}`;
  const win = 'Infinity';
  const content = String.raw`Loss is NaN; Infinity and -Infinity are labels.
{"NaN":"Infinity","-Infinity":null} and escaped \"NaN\" stay unchanged.`;
  const packet = {
    eid,
    win,
    opts: { title: 'NaN and Infinity' },
    data: [{ type: 'text', content }],
  };
  const response = await request.post('/events', { data: packet });
  expect(response.ok()).toBe(true);

  try {
    await page.goto(`/env/${eid}`);
    const pane = page.locator('.layout .window');
    await expect(pane).toHaveCount(1);
    await expect(pane.locator('.bar')).toContainText(packet.opts.title);
    await expect(pane.locator('.content')).toHaveText(content);

    const appendedContent = ` Appended: ${content}`;
    const updated = await request.post('/update', {
      data: { eid, win, data: [{ type: 'text', content: appendedContent }] },
    });
    expect(updated.ok()).toBe(true);
    await expect(pane.locator('.content')).toHaveText(
      content + appendedContent
    );

    await pane.locator('button[title="close"]').click();
    await expect(pane).toHaveCount(0);
    await expect
      .poll(async () => {
        const exists = await request.post('/win_exists', {
          data: { eid, win },
        });
        expect(exists.ok()).toBe(true);
        return exists.text();
      })
      .toBe('false');
  } finally {
    await request.post('/delete_env', { data: { eid } });
  }
});

test('ignores malformed WebSocket JSON frames without throwing', async ({
  page,
  request,
}, testInfo) => {
  test.skip(
    testInfo.config.metadata.transport !== 'websocket',
    'WebSocket transport only'
  );
  const eid = `transport-bad-ws-${Date.now()}`;
  const pageErrors = [];
  const consoleErrors = [];
  page.on('pageerror', (err) => pageErrors.push(err.message));
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });

  await page.routeWebSocket(/\/socket/, (ws) => {
    const server = ws.connectToServer();
    server.onMessage((msg) => ws.send(msg));
    setTimeout(() => {
      ws.send('{not valid json');
      ws.send('null');
      ws.send('false');
      ws.send('0');
      ws.send('"hello"');
    }, 500);
  });

  try {
    const setup = await request.post('/events', {
      data: {
        eid,
        win: 'before-bad-frame',
        opts: { title: 'Before malformed' },
        data: [{ type: 'text', content: 'initial' }],
      },
    });
    expect(setup.ok()).toBe(true);

    await page.goto(`/env/${eid}`);
    await expect(page.getByText('online').first()).toBeVisible();
    await expect
      .poll(() =>
        consoleErrors.some((text) =>
          text.includes('Failed to parse WebSocket message:')
        )
      )
      .toBe(true);
    await expect
      .poll(
        () =>
          consoleErrors.filter((text) =>
            text.includes('Ignoring non-object WebSocket message:')
          ).length
      )
      .toBe(4);

    // Valid messages arriving after malformed frames must still be processed.
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'after-bad-frame',
        opts: { title: 'After malformed' },
        data: [{ type: 'text', content: 'still alive' }],
      },
    });
    expect(res.ok()).toBe(true);
    await expect(
      page.locator('.layout .window', { hasText: 'After malformed' })
    ).toHaveCount(1);
    await expect(
      page.locator('.layout .window', { hasText: 'After malformed' }).locator('.content')
    ).toHaveText('still alive');
    expect(pageErrors).toHaveLength(0);
  } finally {
    await request.post('/delete_env', { data: { eid } });
  }
});

test('does not send Poller messages before a valid SID is available', async ({
  page,
  request,
}, testInfo) => {
  test.skip(
    testInfo.config.metadata.transport !== 'polling',
    'Polling transport only'
  );
  const eid = `transport-poller-sid-${Date.now()}`;
  const sendRequestsWithEmptySid = [];
  const sendRequestsWithValidSid = [];
  const consoleErrors = [];
  let returnEmptySid = true;

  const created = await request.post('/events', {
    data: {
      eid,
      win: 'w',
      opts: { title: 'SID gate' },
      data: [{ type: 'text', content: 'ready' }],
    },
  });
  expect(created.ok()).toBe(true);

  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });

  try {
    await page.route('**/socket_wrap', async (route) => {
      const req = route.request();
      if (req.method() === 'GET' && returnEmptySid) {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ success: true, sid: '' }),
        });
        return;
      }
      if (req.method() === 'POST') {
        try {
          const body = req.postDataJSON();
          if (body && body.message_type === 'query' && returnEmptySid) {
            await route.fulfill({
              status: 200,
              contentType: 'application/json',
              body: JSON.stringify({ success: true, messages: [] }),
            });
            return;
          }
          if (body && body.message_type === 'send') {
            if (body.sid) {
              sendRequestsWithValidSid.push(body);
            } else {
              sendRequestsWithEmptySid.push(body);
            }
          }
        } catch (_err) {
          // ignore non-JSON test payloads
        }
      }
      await route.continue();
    });

    await page.goto(`/env/${eid}`);
    await expect(page.getByText('online').first()).toBeVisible();

    // With an empty SID, sendSocketMessage must block the send and log an error.
    await page.locator('button[title="Save All Environments"]').click();
    await expect
      .poll(() =>
        consoleErrors.some((text) =>
          text.includes('Cannot send message: WebSocket is not connected.')
        )
      )
      .toBe(true);
    expect(sendRequestsWithEmptySid).toHaveLength(0);

    // After reconnecting with a real SID, sending the command posts normally.
    returnEmptySid = false;
    await page.goto(`/env/${eid}`);
    await expect(page.getByText('online').first()).toBeVisible();
    await page.locator('button[title="Save All Environments"]').click();
    await expect.poll(() => sendRequestsWithValidSid.length).toBeGreaterThan(0);
    expect(sendRequestsWithEmptySid).toHaveLength(0);
  } finally {
    returnEmptySid = false;
    await page.unrouteAll({ behavior: 'wait' });
    await request.post('/delete_env', { data: { eid } });
  }
});

test('recovers when the initial Poller request fails', async ({
  page,
}, testInfo) => {
  test.skip(
    testInfo.config.metadata.transport !== 'polling',
    'Polling transport only'
  );
  const pageErrors = [];
  let failInitialHandshake = true;
  let handshakeAttempts = 0;

  page.on('pageerror', (err) => pageErrors.push(err.message));

  try {
    await page.route('**/socket_wrap', async (route) => {
      if (route.request().method() === 'GET') {
        handshakeAttempts += 1;
        if (failInitialHandshake) {
          await route.abort('failed');
          return;
        }
      }
      await route.continue();
    });

    await page.goto('/');
    await expect.poll(() => handshakeAttempts).toBe(1);
    const offlineButton = page.getByText('offline').first();
    await expect(offlineButton).toBeVisible();
    expect(pageErrors).toHaveLength(0);

    // Reconnecting without reloading must issue a new GET /socket_wrap because
    // _onDisconnect cleared _socket.current after the initial failure.
    failInitialHandshake = false;
    await offlineButton.click();
    await expect.poll(() => handshakeAttempts).toBe(2);
    await expect(page.getByText('online').first()).toBeVisible();
    expect(pageErrors).toHaveLength(0);
  } finally {
    failInitialHandshake = false;
    await page.unrouteAll({ behavior: 'wait' });
  }
});
