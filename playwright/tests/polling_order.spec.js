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
  await page.clock.install();
  await page.evaluate(async () => {
    const { default: Poller } = await import('/polling-harness/Legacy.js');
    window.queries = [];
    window.messages = [];
    window.disconnects = 0;
    window.fetch = async (_url, options) => {
      if (!options) return { json: async () => ({ sid: 'test-session' }) };
      const request = JSON.parse(options.body);
      if (request.message_type === 'send') {
        return { json: async () => ({ success: true }) };
      }
      const query = {};
      const body = new Promise((resolve, reject) => {
        query.resolve = resolve;
        query.reject = reject;
      });
      window.queries.push(query);
      if (window.failFetch) throw new TypeError('network error');
      return { json: () => body };
    };
    await new Promise((resolve) => {
      window.poller = new Poller(
        () => '/',
        (event) => window.messages.push(JSON.parse(event.data)),
        resolve,
        () => window.disconnects++
      );
    });
  });
});

test('serializes timer and send-triggered queries through body dispatch', async ({
  page,
}) => {
  await page.clock.runFor(500);
  await expect.poll(() => page.evaluate(() => window.queries.length)).toBe(1);
  // Headers have arrived, but the first response body is still pending.
  await page.evaluate(() => window.poller.send('command'));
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
  await page.clock.runFor(500);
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
});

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
    window.queries[0].resolve({ success: true, messages: [] });
  });
  await expect
    .poll(() => page.evaluate(() => window.poller.queryPending))
    .toBe(false);
  await page.clock.runFor(1500);
  expect(await page.evaluate(() => window.queries.length)).toBe(1);
});
