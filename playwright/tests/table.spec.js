/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');

const { runDemo } = require('../support/helpers');

test.describe('Table Pane', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/');
  });

  test('read-only table shows boolean cells', async ({ page }) => {
    await runDemo(page, 'table_readonly');

    const cells = page.locator('.layout .react-grid-item .table-cell-readonly');

    await expect(cells).toHaveText([
      'alpha',
      'true',
      'false',
      'beta',
      'false',
      'true',
    ]);
  });
});
