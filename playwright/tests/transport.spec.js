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
      ws.send(JSON.stringify({ command: 'tags_update', data: null }));
      ws.send(JSON.stringify({ command: 'tags_update', data: [] }));
      ws.send(
        JSON.stringify({ command: 'tags_update', data: { eid, tags: [] } })
      );
      ws.send(JSON.stringify({ command: 'tags_update' }));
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
    await expect
      .poll(
        () =>
          consoleErrors.filter((text) =>
            text.includes('Ignoring malformed tags_update message:')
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
      page
        .locator('.layout .window', { hasText: 'After malformed' })
        .locator('.content')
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
  const sendRequestsWithValidSid = [];
  const consoleErrors = [];
  let holdHandshake = true;
  let releaseHandshake;
  const handshakeHeld = new Promise((resolve) => {
    releaseHandshake = resolve;
  });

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
    const sendRequestsWithMissingSid = [];

    await page.route('**/socket_wrap', async (route) => {
      const req = route.request();
      if (req.method() === 'GET' && holdHandshake) {
        await handshakeHeld;
        await route.continue();
        return;
      }
      if (req.method() === 'POST') {
        try {
          const body = req.postDataJSON();
          if (body && body.message_type === 'send') {
            if (body.sid) {
              sendRequestsWithValidSid.push(body);
            } else {
              sendRequestsWithMissingSid.push(body);
            }
          }
        } catch (_err) {
          // ignore non-JSON test payloads
        }
      }
      await route.continue();
    });

    await page.goto(`/env/${eid}`);
    const offlineButton = page.getByText('offline').first();
    await expect(offlineButton).toBeVisible();
    const saveAllButton = page.locator('button[title="Save All Environments"]');
    await expect(saveAllButton).toBeDisabled();

    // Invoke sendSocketMessage directly while the Poller handshake is still pending
    // (so _socket.current is the live Poller with readyState === undefined and no sid).
    await saveAllButton.evaluate((btn) => {
      const propsKey = Object.keys(btn).find((k) =>
        k.startsWith('__reactProps$')
      );
      btn[propsKey].onClick();
    });
    await expect
      .poll(() =>
        consoleErrors.some((text) =>
          text.includes('Cannot send message: WebSocket is not connected.')
        )
      )
      .toBe(true);
    expect(sendRequestsWithMissingSid).toHaveLength(0);

    // Release the handshake with a valid SID and confirm sending now posts normally.
    holdHandshake = false;
    releaseHandshake();
    await expect(page.getByText('online').first()).toBeVisible();
    await expect(saveAllButton).toBeEnabled();
    await saveAllButton.click();
    await expect.poll(() => sendRequestsWithValidSid.length).toBeGreaterThan(0);
    expect(sendRequestsWithMissingSid).toHaveLength(0);
  } finally {
    holdHandshake = false;
    releaseHandshake();
    await page.unrouteAll({ behavior: 'wait' });
    await request.post('/delete_env', { data: { eid } });
  }
});

test('rejects an empty SID polling handshake and stays offline', async ({
  page,
}, testInfo) => {
  test.skip(
    testInfo.config.metadata.transport !== 'polling',
    'Polling transport only'
  );
  const consoleErrors = [];
  let returnEmptySid = true;

  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });

  try {
    await page.route('**/socket_wrap', async (route) => {
      if (route.request().method() === 'GET' && returnEmptySid) {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ success: true, sid: '' }),
        });
        return;
      }
      await route.continue();
    });

    await page.goto('/');
    const offlineButton = page.getByText('offline').first();
    await expect(offlineButton).toBeVisible();
    await expect
      .poll(() =>
        consoleErrors.some((text) =>
          text.includes(
            'Polling handshake failed: missing or unsuccessful session ID.'
          )
        )
      )
      .toBe(true);

    // Reconnecting once the server returns a real SID must succeed without reloading.
    returnEmptySid = false;
    await offlineButton.click();
    await expect(page.getByText('online').first()).toBeVisible();
  } finally {
    returnEmptySid = false;
    await page.unrouteAll({ behavior: 'wait' });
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

test('recovers when the initial Poller handshake times out', async ({
  page,
}, testInfo) => {
  test.skip(
    testInfo.config.metadata.transport !== 'polling',
    'Polling transport only'
  );
  const pageErrors = [];
  const consoleErrors = [];
  let stallInitialHandshake = true;
  let handshakeAttempts = 0;
  let releaseStalled;
  const stalledRequest = new Promise((resolve) => {
    releaseStalled = resolve;
  });

  page.on('pageerror', (err) => pageErrors.push(err.message));
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });

  await page.clock.install();

  try {
    await page.route('**/socket_wrap', async (route) => {
      if (route.request().method() === 'GET') {
        handshakeAttempts += 1;
        if (stallInitialHandshake) {
          // Leave the initial handshake pending so only the timeout can close it.
          await stalledRequest;
          await route.abort('aborted').catch(() => {});
          return;
        }
      }
      await route.continue();
    });

    await page.goto('/');
    await expect.poll(() => handshakeAttempts).toBe(1);

    await page.clock.fastForward(10001);

    const offlineButton = page.getByText('offline').first();
    await expect(offlineButton).toBeVisible();
    await expect
      .poll(() =>
        consoleErrors.some((text) =>
          text.includes('Polling handshake timed out.')
        )
      )
      .toBe(true);
    expect(pageErrors).toHaveLength(0);

    // Reconnecting without reloading must start a new handshake and go online.
    stallInitialHandshake = false;
    await offlineButton.click();
    await expect.poll(() => handshakeAttempts).toBe(2);
    await expect(page.getByText('online').first()).toBeVisible();
    expect(pageErrors).toHaveLength(0);
  } finally {
    stallInitialHandshake = false;
    releaseStalled();
    await page.unrouteAll({ behavior: 'wait' });
  }
});
