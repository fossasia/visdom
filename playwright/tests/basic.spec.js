/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');
const { readFile } = require('fs/promises');

test.describe('Test Setup', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/');
  });

  test('successfully loads', async ({ page }) => {
    await expect(page).toHaveTitle(/Visdom/i);
  });

  test('server is online', async ({ page }) => {
    await expect(page.locator('text=online').first()).toBeVisible();
  });

  test('manual server reconnect', async ({ page }) => {
    await expect(page.locator('text=online').first()).toBeVisible();
    const onlineIndicator = page.locator('text=online').first();
    const offlineIndicator = page.locator('text=offline').first();

    await onlineIndicator.click();
    await expect(offlineIndicator).toBeVisible();

    await offlineIndicator.click();
    await expect(onlineIndicator).toBeVisible();

    await onlineIndicator.click();
    await expect(offlineIndicator).toBeVisible();

    await offlineIndicator.click();
    await expect(onlineIndicator).toBeVisible();

    await onlineIndicator.click();
    await expect(offlineIndicator).toBeVisible();

    await offlineIndicator.click();
    await expect(onlineIndicator).toBeVisible();
  });

  test('tree selection opens & shows main', async ({ page }) => {
    await page.locator('.rc-tree-select').click();
    const tree = page.locator('.rc-tree-select-tree');
    await expect(tree.locator('text=main').first()).toBeVisible();
  });

  test('downloads the selected environment as JSON', async ({ page }) => {
    const button = page.getByRole('button', {
      name: 'Download Environment JSON',
    });
    await expect(button).toBeEnabled();
    const pending = page.waitForEvent('download');
    await button.click();
    const download = await pending;
    expect(download.suggestedFilename()).toBe('visdom-main.json');
    const dashboard = JSON.parse(await readFile(await download.path(), 'utf8'));
    expect(Object.keys(dashboard).sort()).toEqual(['jsons', 'reload']);

    await page.locator('.rc-tree-select-clear').first().click({ force: true });
    await expect(button).toBeDisabled();
  });

  test('environment downloads keep the base and workspace path', async ({
    page,
  }) => {
    const button = page.getByRole('button', {
      name: 'Download Environment JSON',
    });
    await expect(button).toBeEnabled();
    // Simulate a prefixed deployment without moving the running test server.
    await page.evaluate(() => {
      window.history.replaceState(null, '', '/foo/w/team/env/main');
    });
    let requestedUrl = null;
    await page.route('**/download_env?*', (route) => {
      requestedUrl = route.request().url();
      return route.fulfill({ json: {} });
    });
    const pending = page.waitForEvent('download');
    await button.click();
    const download = await pending;
    expect(requestedUrl).toBe(
      new URL('/foo/w/team/download_env?eid=main', page.url()).href
    );
    expect(download.suggestedFilename()).toBe('visdom-main.json');
  });

  test('warns the user when an environment download exceeds the size limit', async ({
    page,
  }) => {
    const button = page.getByRole('button', {
      name: 'Download Environment JSON',
    });
    await expect(button).toBeEnabled();
    await page.route('**/download_env?*', (route) =>
      route.fulfill({
        status: 413,
        contentType: 'application/json',
        body: JSON.stringify({
          success: false,
          error: 'Environment JSON is too large to restore via upload. Max 100MB',
        }),
      })
    );
    let downloaded = false;
    page.on('download', () => {
      downloaded = true;
    });
    await button.click();
    await expect(
      page.getByText('Environment JSON is too large to restore via upload. Max 100MB')
    ).toBeVisible();
    expect(downloaded).toBe(false);
  });

  test('env selection works', async ({ page }) => {
    const mainTitle = page.locator('.rc-tree-select [title="main"]').first();
    await expect(mainTitle).toBeVisible();

    const mainSelection = page
      .locator('.rc-tree-select')
      .getByText('main')
      .first();
    await mainSelection.hover();

    const removeBtn = page
      .locator('.rc-tree-select .rc-tree-select-selection-item-remove')
      .first();
    await removeBtn.click({ force: true });
    await expect(mainTitle).not.toBeVisible();

    await page.locator('.rc-tree-select').click();
    const tree = page.locator('.rc-tree-select-tree');
    await tree.locator('text=main').first().click();
    await expect(mainTitle).toBeVisible();

    const clearBtn = page.locator('.rc-tree-select-clear').first();
    await clearBtn.click({ force: true });
    await expect(mainTitle).not.toBeVisible();
  });
});

test.describe('Read-only server', () => {
  const prefix = 'arrows_' + Math.floor(Math.random() * 1e6);
  const first = prefix + '_a';
  const second = prefix + '_b';

  test.afterEach(async ({ request }) => {
    for (const eid of [first, second]) {
      await request.post('/delete_env', { data: { eid } });
    }
  });

  test('environment arrows work on a read-only server', async ({
    page,
    request,
  }) => {
    for (const eid of [first, second]) {
      const response = await request.post('/events', {
        data: { eid, data: [{ type: 'text', content: `pane of ${eid}` }] },
      });
      expect(response.ok()).toBe(true);
    }

    // The test server accepts writes, so make it introduce itself as read-only.
    // Polling sends this message inside JSON, with a backslash before the quote.
    const asReadOnly = (message) =>
      String(message).replace(/(readonly\\?": )false/, '$1true');
    await page.routeWebSocket('**/socket', (socket) => {
      const server = socket.connectToServer();
      server.onMessage((message) => socket.send(asReadOnly(message)));
    });
    await page.route('**/socket_wrap', async (route) => {
      const response = await route.fetch();
      await route.fulfill({
        response,
        body: asReadOnly(await response.text()),
      });
    });
    await page.goto(`/env/${first}`);
    await expect(page.getByTitle('Read-only connection')).toBeVisible();
    // The page knows by now, so let the polling requests through again.
    await page.unrouteAll({ behavior: 'ignoreErrors' });
    await expect(page.getByText(`pane of ${first}`)).toBeVisible();

    const next = page.getByTitle('Next Environment');
    await expect(next).toBeEnabled();
    await next.click();
    await expect(page.getByText(`pane of ${second}`)).toBeVisible();

    const previous = page.getByTitle('Previous Environment');
    await expect(previous).toBeEnabled();
    await previous.click();
    await expect(page.getByText(`pane of ${first}`)).toBeVisible();
  });
});
