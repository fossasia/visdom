/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

/* eslint-env node */

const fs = require('fs');
const http = require('http');
const path = require('path');
const { test, expect } = require('@playwright/test');

// Exercise the production module in a browser without the dashboard bundle.
// Hold response bodies independently of fetch completion to model slow reads.
test.beforeEach(async ({ page }) => {
  const source = fs.readFileSync(
    path.join(__dirname, '../../js/api/Legacy.js'),
    'utf8'
  );
  await page.route('**/polling-harness', (route) =>
    route.fulfill({ contentType: 'text/html', body: '<!doctype html>' })
  );
  await page.route('**/polling-harness/Legacy.js', (route) =>
    route.fulfill({ contentType: 'text/javascript', body: source })
  );
  await page.route('**/settings.js', (route) =>
    route.fulfill({
      contentType: 'text/javascript',
      body: 'export const POLLING_INTERVAL = 500;',
    })
  );
  await page.goto('/polling-harness');
  await page.clock.install({ time: new Date('2026-01-01T00:00:00Z') });
  await page.clock.pauseAt(new Date('2026-01-01T00:00:01Z'));
  await page.evaluate(async () => {
    const { default: Poller } = await import('/polling-harness/Legacy.js');
    window.queries = [];
    window.messages = [];
    window.heartbeats = [];
    window.setups = [];
    window.sends = [];
    window.disconnects = 0;
    let session = 0;
    window.fetch = async (_url, options) => {
      const request = options?.body
        ? JSON.parse(options.body)
        : { message_type: 'setup' };
      const query = { signal: options.signal };
      const body = new Promise((resolve, reject) => {
        query.resolve = resolve;
        query.reject = reject;
      });
      const headers = new Promise((resolve, reject) => {
        query.resolveHeaders = () => resolve({ json: () => body });
        query.rejectHeaders = reject;
      });
      // Tests can also simulate a response that arrives despite cancellation.
      options.signal?.addEventListener('abort', () => {
        if (!window.ignoreAbort) {
          query.reject(new DOMException('aborted', 'AbortError'));
          query.rejectHeaders(new DOMException('aborted', 'AbortError'));
        }
      });
      // Both promises can be rejected on abort, even before json() is called.
      body.catch(() => {});
      headers.catch(() => {});
      if (request.message_type === 'setup') {
        window.setups.push(query);
        if (window.stallSetup === 'headers') return headers;
        if (window.stallSetup === 'body') return { json: () => body };
        return { json: async () => ({ sid: `test-session-${++session}` }) };
      }
      if (request.message_type === 'send') {
        window.sends.push(query);
        if (window.stallSend === 'headers') return headers;
        if (window.stallSend === 'body') return { json: () => body };
        return { json: async () => ({ success: true }) };
      }
      if (request.message_type === 'heartbeat') {
        window.heartbeats.push(query);
        if (window.slowHeartbeatBody) return { json: () => body };
        if (window.stallHeartbeat) return headers;
        return { json: async () => ({ success: !window.refuseHeartbeat }) };
      }
      window.queries.push(query);
      if (window.failFetch) throw new TypeError('network error');
      if (window.stallFetch) return headers;
      return { json: () => body };
    };
    window.connect = () =>
      new Promise((resolve) => {
        window.poller = new Poller(
          () => '/',
          (event) => window.messages.push(JSON.parse(event.data)),
          () => {
            window.online = true;
            resolve();
          },
          () => {
            window.online = false;
            window.disconnects++;
          }
        );
      });
    await window.connect();
  });
});

for (const stage of ['headers', 'body']) {
  test(`setup timeout at ${stage} allows a fresh connection`, async ({
    page,
  }) => {
    await page.evaluate((stage) => {
      window.poller.close();
      window.ignoreAbort = true;
      window.stallSetup = stage;
      window.connect();
    }, stage);
    await page.clock.runFor(30000);
    expect(await page.evaluate(() => window.setups[1].signal.aborted)).toBe(
      true
    );
    expect(await page.evaluate(() => window.online)).toBe(false);
    await page.evaluate(async () => {
      window.stallSetup = null;
      await window.connect();
      window.setups[1].resolveHeaders();
      window.setups[1].resolve({ sid: 'late-setup' });
    });
    expect(await page.evaluate(() => window.online)).toBe(true);
    await page.clock.runFor(1000);
    expect(await page.evaluate(() => window.queries.length)).toBe(1);
    expect(await page.evaluate(() => window.setups.length)).toBe(3);
  });

  test(`send timeout at ${stage} never retries the command`, async ({
    page,
  }) => {
    await page.evaluate((stage) => {
      window.ignoreAbort = true;
      window.stallSend = stage;
      window.poller.send('delete command');
    }, stage);
    await page.clock.runFor(60000);
    expect(await page.evaluate(() => window.sends[0].signal.aborted)).toBe(
      true
    );
    expect(await page.evaluate(() => window.online)).toBe(false);
    await page.clock.runFor(120000);
    expect(await page.evaluate(() => window.sends.length)).toBe(1);
    await page.evaluate(async () => {
      window.stallSend = null;
      await window.connect();
      window.sends[0].resolveHeaders();
      window.sends[0].resolve({ success: true });
    });
    await page.clock.runFor(1000);
    expect(await page.evaluate(() => window.sends.length)).toBe(1);
    expect(await page.evaluate(() => window.queries.length)).toBe(2);
    expect(await page.evaluate(() => window.online)).toBe(true);
  });
}

test('serializes timer and send-triggered queries through body dispatch', async ({
  page,
}) => {
  await page.clock.runFor(500);
  await expect.poll(() => page.evaluate(() => window.queries.length)).toBe(1);
  // Headers have arrived, but the first response body is still pending.
  await page.evaluate(() => {
    window.poller.send('command');
    window.poller.send('another command');
  });
  await page.clock.runFor(1500);
  expect(await page.evaluate(() => window.queries.length)).toBe(1);

  await page.evaluate(() => {
    window.queries[0].resolve({
      success: true,
      messages: [JSON.stringify({ content: 'older' })],
    });
  });
  await expect
    .poll(() => page.evaluate(() => window.messages))
    .toEqual([{ content: 'older' }]);
  // No timer tick is needed: the send acknowledgment queued a follow-up.
  await expect.poll(() => page.evaluate(() => window.queries.length)).toBe(2);
  await page.evaluate(() => {
    window.queries[1].resolve({
      success: true,
      messages: [JSON.stringify({ content: 'newer' })],
    });
  });
  await expect
    .poll(() => page.evaluate(() => window.messages))
    .toEqual([{ content: 'older' }, { content: 'newer' }]);
  expect(await page.evaluate(() => window.queries.length)).toBe(2);
});

test('timer ticks renew the lease without draining a slow response', async ({
  page,
}) => {
  await page.clock.runFor(20500);
  expect(await page.evaluate(() => window.queries.length)).toBe(1);
  expect(await page.evaluate(() => window.heartbeats.length)).toBeGreaterThan(
    2
  );
  expect(await page.evaluate(() => window.online)).toBe(true);
  await page.evaluate(() => {
    window.queries[0].resolve({
      success: true,
      messages: [JSON.stringify({ content: 'slow but successful' })],
    });
  });
  await expect
    .poll(() => page.evaluate(() => window.messages))
    .toEqual([{ content: 'slow but successful' }]);
  await page.clock.runFor(500);
  expect(await page.evaluate(() => window.queries.length)).toBe(2);
  // The completed first query's deadline must not close the next slow query.
  await page.clock.runFor(45000);
  expect(await page.evaluate(() => window.online)).toBe(true);
  expect(await page.evaluate(() => window.disconnects)).toBe(0);
});

test('slow heartbeat bodies do not postpone the next heartbeat', async ({
  page,
}) => {
  await page.evaluate(() => {
    window.slowHeartbeatBody = true;
  });
  await page.clock.runFor(5500);
  expect(await page.evaluate(() => window.heartbeats.length)).toBe(1);
  await page.clock.runFor(5000);
  expect(await page.evaluate(() => window.heartbeats.length)).toBe(2);
  expect(await page.evaluate(() => window.poller.heartbeatsPending)).toBe(2);
  await page.clock.runFor(4000);
  await page.evaluate(() => {
    window.heartbeats[0].resolve({ success: true });
  });
  await expect
    .poll(() => page.evaluate(() => window.poller.heartbeatsPending))
    .toBe(1);
  await page.clock.runFor(1000);
  expect(await page.evaluate(() => window.heartbeats.length)).toBe(3);
  expect(await page.evaluate(() => window.queries.length)).toBe(1);
  await page.evaluate(() => {
    window.heartbeats[1].resolve({ success: true });
    window.heartbeats[2].resolve({ success: true });
    window.queries[0].resolve({
      success: true,
      messages: [JSON.stringify({ content: 'slow query survived' })],
    });
  });
  await expect
    .poll(() => page.evaluate(() => window.messages))
    .toEqual([{ content: 'slow query survived' }]);
  expect(await page.evaluate(() => window.disconnects)).toBe(0);
});

for (const stage of ['headers', 'body']) {
  test(`times out ${stage}; reconnect ignores late replies`, async ({
    page,
  }) => {
    await page.evaluate((stage) => {
      window.stallFetch = stage === 'headers';
      window.ignoreAbort = true;
    }, stage);
    await page.clock.runFor(500);
    // 120 more interval ticks cannot create concurrent draining queries.
    await page.evaluate(() => window.poller.send('command'));
    await page.clock.runFor(60000);
    expect(await page.evaluate(() => window.queries.length)).toBe(1);
    expect(await page.evaluate(() => window.online)).toBe(false);
    expect(await page.evaluate(() => window.queries[0].signal?.aborted)).toBe(
      true
    );
    expect(await page.evaluate(() => window.online)).toBe(false);
    expect(await page.evaluate(() => window.disconnects)).toBe(1);
    await page.evaluate(async () => {
      window.stallFetch = false;
      await window.connect();
      window.poller.send('new command');
    });
    await expect.poll(() => page.evaluate(() => window.queries.length)).toBe(2);
    await page.evaluate(() => {
      window.queries[1].resolve({
        success: true,
        messages: [JSON.stringify({ content: 'new session' })],
      });
    });
    await expect
      .poll(() => page.evaluate(() => window.messages))
      .toEqual([{ content: 'new session' }]);
    await page.evaluate(async () => {
      window.queries[0].resolveHeaders();
      window.queries[0].resolve({
        success: true,
        messages: [JSON.stringify({ content: 'late old session' })],
      });
      // Allow both parsing and cleanup of the old request to settle.
      await new Promise((resolve) => queueMicrotask(resolve));
    });
    expect(await page.evaluate(() => window.messages)).toEqual([
      { content: 'new session' },
    ]);
    expect(await page.evaluate(() => window.online)).toBe(true);
    expect(await page.evaluate(() => window.disconnects)).toBe(1);
  });
}

for (const stage of ['headers', 'body']) {
  test(`aborts a native fetch stalled at ${stage}`, async ({ page }) => {
    let received = false;
    let connectionClosed = false;
    const server = http.createServer((request, response) => {
      if (request.method === 'GET') {
        response.setHeader('Content-Type', 'application/json');
        response.end(JSON.stringify({ sid: 'native-session' }));
        return;
      }
      response.on('close', () => {
        connectionClosed = true;
      });
      if (stage === 'body') {
        response.writeHead(200, { 'Content-Type': 'application/json' });
        response.write('{"success":true,"messages":[');
      }
      received = true;
    });
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    try {
      await page.goto(
        `http://127.0.0.1:${server.address().port}/polling-harness`
      );
      await page.evaluate(async () => {
        const { default: Poller } = await import('/polling-harness/Legacy.js');
        window.messages = [];
        window.disconnects = 0;
        await new Promise((resolve) => {
          window.poller = new Poller(
            () => '/',
            (event) => window.messages.push(JSON.parse(event.data)),
            () => {
              window.online = true;
              resolve();
            },
            () => {
              window.online = false;
              window.disconnects++;
            }
          );
        });
        // Isolate the query deadline from periodic liveness requests.
        window.clearInterval(window.poller.poller_id);
        window.poller.poll();
      });
      await expect.poll(() => received).toBe(true);
      await page.clock.runFor(60000);
      await expect.poll(() => page.evaluate(() => window.online)).toBe(false);
      await expect.poll(() => connectionClosed).toBe(true);
      expect(await page.evaluate(() => window.disconnects)).toBe(1);
      expect(await page.evaluate(() => window.messages)).toEqual([]);
    } finally {
      server.closeAllConnections();
      await new Promise((resolve) => server.close(resolve));
    }
  });
}

for (const failure of ['refusal', 'timeout']) {
  test(`closes when a heartbeat fails with ${failure}`, async ({ page }) => {
    await page.evaluate((failure) => {
      window.refuseHeartbeat = failure === 'refusal';
      window.stallHeartbeat = failure === 'timeout';
    }, failure);
    await page.clock.runFor(15500);
    expect(await page.evaluate(() => window.disconnects)).toBe(1);
    expect(await page.evaluate(() => window.online)).toBe(false);
    expect(await page.evaluate(() => window.queries[0].signal.aborted)).toBe(
      true
    );
    const count = await page.evaluate(() => window.heartbeats.length);
    await page.clock.runFor(60000);
    expect(await page.evaluate(() => window.heartbeats.length)).toBe(count);
    expect(await page.evaluate(() => window.disconnects)).toBe(1);
  });
}

test('a successful send polls immediately when no query is pending', async ({
  page,
}) => {
  await page.evaluate(() => window.poller.send('command'));
  await expect.poll(() => page.evaluate(() => window.queries.length)).toBe(1);
});

for (const failure of ['fetch rejection', 'body rejection', 'server refusal']) {
  test(`closes and releases the pending query after ${failure}`, async ({
    page,
  }) => {
    if (failure === 'fetch rejection') {
      await page.evaluate(() => {
        window.failFetch = true;
      });
    }
    await page.clock.runFor(500);
    await page.evaluate((failure) => {
      if (failure === 'body rejection') {
        window.queries[0].reject(new SyntaxError('invalid JSON'));
      } else if (failure === 'server refusal') {
        window.queries[0].resolve({ success: false });
      }
    }, failure);
    await expect.poll(() => page.evaluate(() => window.disconnects)).toBe(1);
    await expect
      .poll(() => page.evaluate(() => window.poller.queryPending))
      .toBe(false);
    await page.clock.runFor(1500);
    expect(await page.evaluate(() => window.queries.length)).toBe(1);
  });
}

test('closing during a query stops further timer queries', async ({ page }) => {
  await page.clock.runFor(500);
  await page.evaluate(() => window.poller.close());
  await page.clock.runFor(1500);
  expect(await page.evaluate(() => window.queries.length)).toBe(1);
  await page.evaluate(() => {
    window.queries[0].resolve({
      success: true,
      messages: [JSON.stringify({ content: 'late after close' })],
    });
  });
  await expect
    .poll(() => page.evaluate(() => window.poller.queryPending))
    .toBe(false);
  await page.clock.runFor(1500);
  expect(await page.evaluate(() => window.queries.length)).toBe(1);
  expect(await page.evaluate(() => window.messages)).toEqual([]);
});
