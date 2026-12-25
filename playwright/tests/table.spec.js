/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const fs = require('fs');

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

  test('CSV export keeps signed numbers and quotes formulas', async ({
    page,
  }) => {
    await runDemo(page, 'table_csv');

    const downloadPromise = page.waitForEvent('download');
    await page
      .locator('.layout .react-grid-item')
      .first()
      .locator('button[title="save"]')
      .click();
    const download = await downloadPromise;

    expect(download.suggestedFilename()).toBe('visdom_table.csv');
    const csv = fs.readFileSync(await download.path(), 'utf8');
    expect(csv).toBe(
      [
        '"Run","Delta","Note"',
        '"alpha","-0.25","\'=1+1"',
        '"beta","+3","\'-1+2"',
        '"gamma","-1e-3","\'@sum"',
        '"delta","7.","\'\n=1+1"',
      ].join('\n')
    );
  });
});
