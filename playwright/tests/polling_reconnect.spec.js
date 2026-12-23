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
const webpack = require('webpack');
const { test, expect } = require('@playwright/test');

let bundle;
// Playwright requires destructuring even when only testInfo is needed.
// eslint-disable-next-line no-empty-pattern
test.beforeAll(async ({}, testInfo) => {
  const directory = testInfo.outputPath('provider-bundle');
  fs.mkdirSync(directory, { recursive: true });
  const settings = path.join(directory, 'settings.js');
  fs.writeFileSync(settings, 'export const POLLING_INTERVAL = 500;');
  const compiler = webpack({
    mode: 'development',
    devtool: false,
    entry: path.join(__dirname, '../support/polling_provider_harness.js'),
    output: { path: directory, filename: 'provider.js' },
    resolve: {
      modules: [
        path.dirname(path.dirname(require.resolve('react/package.json'))),
        'node_modules',
      ],
      alias: { [path.resolve(__dirname, '../../js/settings.js')]: settings },
    },
    module: {
      rules: [
        {
          test: /\.js$/,
          exclude: /node_modules/,
          use: {
            loader: require.resolve('babel-loader'),
            options: {
              babelrc: false,
              configFile: false,
              presets: [require.resolve('@babel/preset-react')],
            },
          },
        },
      ],
    },
  });
  await new Promise((resolve, reject) => {
    compiler.run((error, stats) => {
      compiler.close(() => {
        if (error) reject(error);
        else if (stats.hasErrors()) reject(new Error(stats.toString()));
        else resolve();
      });
    });
  });
  bundle = fs.readFileSync(path.join(directory, 'provider.js'), 'utf8');
});

async function openProvider(page, polling = true) {
  await page.route('**/provider-harness', (route) =>
    route.fulfill({
      contentType: 'text/html',
      body: `<div id="root"></div><script>window.USE_POLLING=${polling}</script>
        <script src="/provider.js"></script>`,
    })
  );
  await page.route('**/provider.js', (route) =>
    route.fulfill({ contentType: 'text/javascript', body: bundle })
  );
  await page.clock.install({ time: new Date('2026-01-01T00:00:00Z') });
  await page.clock.pauseAt(new Date('2026-01-01T00:00:01Z'));
  await page.goto('/provider-harness');
}

for (const failure of ['rejection', 'timeout']) {
  test(`reconnect after setup ${failure} before registration`, async ({
    page,
  }) => {
    await page.addInitScript((failure) => {
      window.setupCount = 0;
      window.fetch = async (_url, options) => {
        if (options?.body) {
          return { json: async () => ({ success: true, messages: [] }) };
        }
        if (++window.setupCount === 1) {
          if (failure === 'rejection') throw new Error('setup failed');
          window.setupSignal = options.signal;
          return new Promise((resolve) => {
            window.finishOldSetup = () =>
              resolve({ json: async () => ({ sid: 'old-session' }) });
          });
        }
        return { json: async () => ({ sid: 'new-session' }) };
      };
    }, failure);
    await openProvider(page);
    await expect.poll(() => page.evaluate(() => window.setupCount)).toBe(1);
    if (failure === 'timeout') {
      await page.clock.runFor(30000);
      expect(await page.evaluate(() => window.setupSignal.aborted)).toBe(true);
    }
    await page.getByRole('button', { name: 'offline', exact: true }).click();
    await expect(
      page.getByRole('button', { name: 'online', exact: true })
    ).toBeVisible();
    expect(await page.evaluate(() => window.setupCount)).toBe(2);
    if (failure === 'timeout') {
      await page.evaluate(() => window.finishOldSetup());
      await page.clock.runFor(1000);
      await expect(
        page.getByRole('button', { name: 'online', exact: true })
      ).toBeVisible();
    }
  });
}

test('late WebSocket callbacks cannot clear a replacement connection', async ({
  page,
}) => {
  await page.addInitScript(() => {
    window.sockets = [];
    window.WebSocket = class {
      static OPEN = 1;
      constructor() {
        window.sockets.push(this);
        queueMicrotask(() => this.onopen());
      }
      close() {
        this.onclose({ wasClean: true });
      }
    };
  });
  await openProvider(page, false);
  await expect(
    page.getByRole('button', { name: 'online', exact: true })
  ).toBeVisible();
  await page.evaluate(() => window.sockets[0].onclose({ wasClean: true }));
  await page.getByRole('button', { name: 'offline', exact: true }).click();
  await expect.poll(() => page.evaluate(() => window.sockets.length)).toBe(2);
  await page.evaluate(() => {
    window.sockets[0].onclose({ wasClean: true });
    window.sockets[0].onopen();
  });
  await expect(
    page.getByRole('button', { name: 'online', exact: true })
  ).toBeVisible();
  await page.getByRole('button', { name: 'online', exact: true }).click();
  await page.getByRole('button', { name: 'offline', exact: true }).click();
  await expect.poll(() => page.evaluate(() => window.sockets.length)).toBe(3);
});
