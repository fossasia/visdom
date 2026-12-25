/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 */

const { test, expect } = require('@playwright/test');

const { runDemo } = require('../support/helpers');

test.describe('Properties Pane', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/');
  });

  test('check download button', async ({ page }) => {
    await runDemo(page, 'properties_basic');

    const downloadPromise = page.waitForEvent('download');

    await page
      .locator('.layout .react-grid-item')
      .first()
      .locator('button[title="save"]')
      .click();

    const download = await downloadPromise;

    expect(download.suggestedFilename()).toBe('visdom_properties.json');
  });

  test('properties_callbacks', async ({ page }) => {
    await runDemo(page, 'properties_callbacks', { asyncrun: true });

    await page.locator('input[value="initial"]').first().fill('changed');

    await page.keyboard.press('Enter');

    await expect(
      page.locator('.layout .react-grid-item .content-text').first()
    ).toContainText('Updated: Text input => changed');

    await expect(page.locator('input[value="changed_updated"]')).toBeVisible();

    await page.locator('input[value="12"]').first().fill('42');

    await page.keyboard.press('Enter');

    await expect(
      page.locator('.layout .react-grid-item .content-text').first()
    ).toContainText('Updated: Number input => 42');

    await expect(page.locator('input[value="420"]')).toBeVisible();

    // a negative decimal can be typed and is sent as it was typed
    await page.locator('input[value="420"]').first().fill('-4.5');

    await page.keyboard.press('Enter');

    await expect(
      page.locator('.layout .react-grid-item .content-text').first()
    ).toContainText(/Updated: Number input => -4\.5(?!\d)/);

    await expect(page.locator('input[value="-4.50"]')).toBeVisible();

    // an incomplete number is not sent, and the field reverts
    const numberInput = page
      .locator('.table-properties tr', { hasText: 'Number input' })
      .locator('input');
    await numberInput.fill('-');
    await expect(numberInput).toHaveValue('-');

    await page.keyboard.press('Enter');

    await expect(numberInput).toHaveValue('-4.50');

    // a number too large to be finite is not sent either
    await numberInput.fill('1e999');
    await page.keyboard.press('Enter');

    await expect(numberInput).toHaveValue('-4.50');

    await page.getByText('Start').click();

    const log = page.locator('.layout .react-grid-item .content-text').first();
    await expect(log).toContainText('Updated: Button => clicked');

    // by the time a later event is logged, the reverted values were not sent
    const numberUpdates = (await log.textContent()).match(
      /Updated: Number input => /g
    );
    expect(numberUpdates).toHaveLength(2);

    const checkbox = page.locator('input[type="checkbox"]').first();

    await expect(checkbox).toBeChecked();
    await checkbox.click();

    await expect(
      page.locator('.layout .react-grid-item .content-text').first()
    ).toContainText('Updated: Checkbox => False');

    await expect(checkbox).not.toBeChecked();

    const select = page.locator('select').first();

    await expect(select).toHaveValue('1');

    await select.selectOption('Red');

    await expect(
      page.locator('.layout .react-grid-item .content-text').first()
    ).toContainText('Updated: Select => 0');

    await expect(select).toHaveValue('0');

    await select.selectOption('Blue');

    await expect(
      page.locator('.layout .react-grid-item .content-text').first()
    ).toContainText('Updated: Select => 2');

    await expect(select).toHaveValue('2');
  });
});
