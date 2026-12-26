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

const { closeEnvs, openEnv, runDemo } = require('../support/helpers');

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
    await expect(
      page.locator('.layout .react-grid-item .table-native input')
    ).toHaveCount(0);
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

  test('stale edit shows conflict toast, preserves local draft, and retries cleanly', async ({
    browser,
    page,
  }) => {
    const envName = await runDemo(page, 'table');
    const contextB = await browser.newContext();
    const pageB = await contextB.newPage();

    try {
      await pageB.goto('/');
      await closeEnvs(pageB);
      await openEnv(pageB, envName);

      const cellA = page
        .locator('.layout .react-grid-item tbody tr')
        .first()
        .locator('input')
        .first();
      const cellB = pageB
        .locator('.layout .react-grid-item tbody tr')
        .first()
        .locator('input')
        .first();

      await expect(cellA).toHaveValue('alpha');
      await expect(cellB).toHaveValue('alpha');

      // Viewer A begins editing against version 1.
      await cellA.click();
      await cellA.fill('alpha-a');

      // Viewer B commits first, advancing the table to version 2.
      await cellB.click();
      await cellB.fill('alpha-b');
      await cellB.press('Enter');
      await expect(cellB).toHaveValue('alpha-b');

      // Viewer A submits its stale edit; server rejects it and preserves B's edit.
      await cellA.press('Enter');

      await expect(page.locator('.visdom-toast')).toContainText(
        /unsent edit was kept/i
      );
      await expect(cellA).toHaveValue('alpha-a');
      await expect(cellA).toHaveAttribute('aria-invalid', 'true');
      await expect(cellB).toHaveValue('alpha-b');

      // Retrying from A now uses version 2 and converges both viewers.
      await cellA.click();
      await cellA.press('Enter');
      await expect(cellB).toHaveValue('alpha-a');
      await expect(cellA).not.toHaveAttribute('aria-invalid', 'true');
    } finally {
      await contextB.close();
    }
  });

  test('pressing Escape discards preserved conflict draft and shows server value', async ({
    browser,
    page,
  }) => {
    const envName = await runDemo(page, 'table');
    const contextB = await browser.newContext();
    const pageB = await contextB.newPage();

    try {
      await pageB.goto('/');
      await closeEnvs(pageB);
      await openEnv(pageB, envName);

      const cellA = page
        .locator('.layout .react-grid-item tbody tr')
        .first()
        .locator('input')
        .first();
      const cellB = pageB
        .locator('.layout .react-grid-item tbody tr')
        .first()
        .locator('input')
        .first();

      await expect(cellA).toHaveValue('alpha');
      await expect(cellB).toHaveValue('alpha');

      await cellA.click();
      await cellA.fill('draft-a');

      await cellB.click();
      await cellB.fill('winner-b');
      await cellB.press('Enter');
      await expect(cellB).toHaveValue('winner-b');

      await cellA.press('Enter');
      await expect(cellA).toHaveValue('draft-a');
      await expect(cellA).toHaveAttribute('aria-invalid', 'true');

      await cellA.click();
      await cellA.press('Escape');
      await expect(cellA).toHaveValue('winner-b');
      await expect(cellA).not.toHaveAttribute('aria-invalid', 'true');
    } finally {
      await contextB.close();
    }
  });

  test('reconnect handles edits made while disconnected without overwriting', async ({
    browser,
    page,
  }) => {
    const envName = await runDemo(page, 'table');
    const contextB = await browser.newContext();
    const pageB = await contextB.newPage();

    try {
      await pageB.goto('/');
      await closeEnvs(pageB);
      await openEnv(pageB, envName);

      const cellA = page
        .locator('.layout .react-grid-item tbody tr')
        .first()
        .locator('input')
        .first();
      const cellB = pageB
        .locator('.layout .react-grid-item tbody tr')
        .first()
        .locator('input')
        .first();

      await expect(cellA).toHaveValue('alpha');
      await expect(cellB).toHaveValue('alpha');

      // Disconnect viewer A.
      await page.locator('.topbar-conn').click();
      await expect(page.locator('.topbar-conn')).toContainText('offline');

      // Editing while offline keeps the input locally instead of dropping it.
      await cellA.click();
      await cellA.fill('offline-a');
      await cellA.press('Enter');
      await expect(page.locator('.visdom-toast').last()).toContainText(
        /not connected/i
      );
      await expect(cellA).toHaveValue('offline-a');

      // Viewer B advances the table while A is offline.
      await cellB.click();
      await cellB.fill('online-b');
      await cellB.press('Enter');
      await expect(cellB).toHaveValue('online-b');

      // Reconnect viewer A and submit the stale edit; B's edit wins and A refreshes.
      await page.locator('.topbar-conn').click();
      await expect(page.locator('.topbar-conn')).toContainText('online');

      await cellA.click();
      await cellA.press('Enter');
      await expect(page.locator('.visdom-toast').last()).toContainText(
        /unsent edit was kept/i
      );
      await expect(cellA).toHaveValue('offline-a');
      await expect(cellA).toHaveAttribute('aria-invalid', 'true');
      await expect(cellB).toHaveValue('online-b');
    } finally {
      await contextB.close();
    }
  });
});
