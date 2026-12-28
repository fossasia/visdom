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

  test('sorts columns ascending, descending, and back to unsorted', async ({
    page,
  }) => {
    await runDemo(page, 'table');

    const pane = page.locator('.layout .react-grid-item').first();
    const scoreHeader = pane.locator('th.table-header-cell').nth(1);
    const cityHeader = pane.locator('th.table-header-cell').nth(2);

    // Editable by default
    await expect(pane.locator('.table-add-row')).toBeVisible();
    await expect(scoreHeader).toHaveAttribute('aria-sort', 'none');

    // Sort Score ascending (78, 85, 92)
    await scoreHeader.locator('.table-sort-btn').click();
    await expect(scoreHeader).toHaveAttribute('aria-sort', 'ascending');
    await expect(pane.locator('.table-toolbar-notice')).toContainText(
      'Editing paused while sorted/filtered'
    );
    await expect(pane.locator('.table-add-row')).toHaveCount(0);
    await expect(pane.locator('tbody tr td:nth-child(1)')).toHaveText([
      'charlie',
      'beta',
      'alpha',
    ]);
    await expect(pane.locator('tbody tr td:nth-child(2)')).toHaveText([
      '78',
      '85',
      '92',
    ]);

    // Sort Score descending (92, 85, 78)
    await scoreHeader.locator('.table-sort-btn').click();
    await expect(scoreHeader).toHaveAttribute('aria-sort', 'descending');
    await expect(pane.locator('tbody tr td:nth-child(1)')).toHaveText([
      'alpha',
      'beta',
      'charlie',
    ]);

    // Third click clears sort and restores inline editing
    await scoreHeader.locator('.table-sort-btn').click();
    await expect(scoreHeader).toHaveAttribute('aria-sort', 'none');
    await expect(pane.locator('.table-add-row')).toBeVisible();

    // Sort City lexicographically (asc then desc)
    await cityHeader.locator('.table-sort-btn').click();
    await expect(cityHeader).toHaveAttribute('aria-sort', 'ascending');
    await expect(pane.locator('tbody tr td:nth-child(3)')).toHaveText([
      'Delhi',
      'Mumbai',
      'Pune',
    ]);

    await cityHeader.locator('.table-sort-btn').click();
    await expect(cityHeader).toHaveAttribute('aria-sort', 'descending');
    await expect(pane.locator('tbody tr td:nth-child(3)')).toHaveText([
      'Pune',
      'Mumbai',
      'Delhi',
    ]);
  });

  test('filters rows by text, shows empty state, and resets view', async ({
    page,
  }) => {
    await runDemo(page, 'table');

    const pane = page.locator('.layout .react-grid-item').first();
    const searchInput = pane.getByLabel('Search rows');

    await searchInput.fill('pune');
    await expect(pane.locator('.table-toolbar-count')).toHaveText(
      '1 of 3 rows'
    );
    await expect(pane.locator('tbody tr')).toHaveCount(1);
    await expect(pane.locator('tbody tr td')).toHaveText([
      'charlie',
      '78',
      'Pune',
    ]);
    await expect(pane.locator('.table-add-row')).toHaveCount(0);

    // No matches state
    await searchInput.fill('nonexistent');
    await expect(pane.locator('.table-toolbar-count')).toHaveText(
      '0 of 3 rows'
    );
    await expect(pane.locator('.table-no-matches')).toHaveText(
      'No matching rows.'
    );

    // Reset clears search and restores editing
    await pane.getByRole('button', { name: 'Reset' }).click();
    await expect(searchInput).toHaveValue('');
    await expect(pane.locator('.table-add-row')).toBeVisible();
    await expect(pane.locator('tbody tr')).toHaveCount(4); // 3 data rows + add-row
  });

  test('numeric string sorting and non-destructive CSV export while sorted and filtered', async ({
    page,
  }) => {
    await runDemo(page, 'table_csv');

    const pane = page.locator('.layout .react-grid-item').first();
    const deltaHeader = pane.locator('th.table-header-cell').nth(1);

    // Numeric sort on signed & scientific string values: -0.25, -1e-3, +3, 7.
    await deltaHeader.locator('.table-sort-btn').click();
    await expect(pane.locator('tbody tr td:nth-child(1)')).toHaveText([
      'alpha',
      'gamma',
      'beta',
      'delta',
    ]);

    // Also filter down to a single row
    await pane.getByLabel('Search rows').fill('gamma');
    await expect(pane.locator('tbody tr')).toHaveCount(1);

    // CSV export must still export all 4 underlying rows in original order
    const downloadPromise = page.waitForEvent('download');
    await pane.locator('button[title="save"]').click();
    const download = await downloadPromise;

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
