/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { spawnSync } = require('child_process');
const fs = require('fs');

const { test, expect } = require('@playwright/test');

const { getPythonExecutable, runDemo } = require('../support/helpers');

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

    // Third click clears sort and restores inline editing & original order
    await scoreHeader.locator('.table-sort-btn').click();
    await expect(scoreHeader).toHaveAttribute('aria-sort', 'none');
    await expect(pane.locator('.table-add-row')).toBeVisible();
    await expect(
      pane.locator('tbody tr:not(:last-child) td:nth-child(1) input')
    ).toHaveCount(3);
    await expect(
      pane.locator('tbody tr:nth-child(1) td:nth-child(1) input')
    ).toHaveValue('alpha');
    await expect(
      pane.locator('tbody tr:nth-child(2) td:nth-child(1) input')
    ).toHaveValue('beta');
    await expect(
      pane.locator('tbody tr:nth-child(3) td:nth-child(1) input')
    ).toHaveValue('charlie');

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

  test('adding and deleting rows refreshes immediately with accurate indices', async ({
    page,
  }) => {
    await runDemo(page, 'table');

    const pane = page.locator('.layout .react-grid-item').first();
    const firstColInputs = pane.locator(
      'tbody tr:not(:last-child) td:nth-child(1) input'
    );

    await expect(firstColInputs).toHaveCount(3);

    // Add a row and verify it renders immediately
    await pane.locator('.table-add-row button').click();
    await expect(firstColInputs).toHaveCount(4);

    // Delete the first row (alpha)
    await pane
      .locator('tbody tr')
      .nth(0)
      .locator('.table-delete-row')
      .click({ force: true });
    await expect(firstColInputs).toHaveCount(3);
    await expect(firstColInputs.nth(0)).toHaveValue('beta');
    await expect(firstColInputs.nth(1)).toHaveValue('charlie');

    // Delete the new first row (beta) — verifies server index is not stale
    await pane
      .locator('tbody tr')
      .nth(0)
      .locator('.table-delete-row')
      .click({ force: true });
    await expect(firstColInputs).toHaveCount(2);
    await expect(firstColInputs.nth(0)).toHaveValue('charlie');
  });

  test('preserves active sort and search when table is updated in place', async ({
    page,
  }) => {
    const env = `table_live_${Date.now()}`;
    const py = getPythonExecutable();
    const pushTable = (rows) => {
      const script = [
        'import json, sys, visdom',
        'viz = visdom.Visdom(port=8098, env=sys.argv[1])',
        'viz.table(data=json.loads(sys.argv[2]), headers=["Model", "Score", "Status"], win="live_tbl", env=sys.argv[1], opts={"title": "Live metrics"})',
      ].join('\n');
      const res = spawnSync(py, ['-c', script, env, JSON.stringify(rows)], {
        encoding: 'utf8',
      });
      expect(res.status, res.stderr).toBe(0);
    };

    pushTable([
      ['resnet50', 92, 'ok'],
      ['vit-base', 95, 'ok'],
      ['resnet18', 84, 'fail'],
    ]);

    await page.goto(`/env/${env}`);
    const pane = page.locator('.layout .react-grid-item').first();
    await expect(pane.locator('.content-table')).toBeVisible();

    const scoreHeader = pane.locator('th.table-header-cell').nth(1);
    const searchInput = pane.getByLabel('Search rows');

    await searchInput.fill('ok');
    await scoreHeader.locator('.table-sort-btn').click(); // ascending
    await expect(scoreHeader).toHaveAttribute('aria-sort', 'ascending');
    await expect(pane.locator('tbody tr td:nth-child(1)')).toHaveText([
      'resnet50',
      'vit-base',
    ]);

    // Update the same window with new rows via viz.table(win=...)
    pushTable([
      ['resnet50', 92, 'ok'],
      ['vit-base', 95, 'ok'],
      ['convnext', 93, 'ok'],
      ['resnet18', 84, 'fail'],
    ]);

    // Search filter and sort order must remain active and include the new row
    await expect(searchInput).toHaveValue('ok');
    await expect(scoreHeader).toHaveAttribute('aria-sort', 'ascending');
    await expect(pane.locator('.table-toolbar-count')).toHaveText(
      '3 of 4 rows'
    );
    await expect(pane.locator('tbody tr td:nth-child(1)')).toHaveText([
      'resnet50',
      'convnext',
      'vit-base',
    ]);
  });
});
