/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');

const envmodal = 'div[aria-label="Environment Management Modal"] ';
const envbutton = 'button[title="Manage Environments"] ';

test.describe('Manage Alerts in the Env Modal', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/');
  });

  test('adds, validates and removes a metric alert rule', async ({ page }) => {
    const metric = 'alert_loss_' + Math.floor(Math.random() * 1e6);
    const modal = page.locator(envmodal);

    await page.locator(envbutton).click();
    await expect(modal).toBeVisible();

    // A threshold comparison needs a number before anything is sent.
    await modal.getByLabel('Alert metric').fill(metric);
    await modal.getByLabel('Alert threshold').fill('two');
    await modal.getByRole('button', { name: 'Add Alert' }).click();
    await expect(
      modal.getByText('Give the threshold as a number.')
    ).toBeVisible();

    await modal.getByLabel('Alert threshold').fill('2');
    await modal.getByRole('button', { name: 'Add Alert' }).click();
    const rule = modal.locator('.alerts-rule', { hasText: metric });
    await expect(rule).toContainText('> 2');
    await expect(rule).toContainText('fired 0x');

    await modal
      .getByRole('button', { name: `Remove alert ${metric} >` })
      .click();
    await expect(rule).toHaveCount(0);
  });
});
