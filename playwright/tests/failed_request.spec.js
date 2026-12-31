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
    await expect(page.locator('.visdom-toast').first()).toContainText(message);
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
