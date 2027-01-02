/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');

const envmodal = '[role="dialog"][aria-labelledby="env-manager-title"] ';
const envbutton = 'button[title="Manage Environments"] ';

async function openAlerts(page) {
  await page.locator(envbutton).click();
  await page
    .locator(envmodal)
    .getByRole('button', { name: 'Alerts', exact: true })
    .click();
}

test.describe('Manage Alerts in the Env Modal', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/');
  });

  test('adds, validates and removes a metric alert rule', async ({ page }) => {
    const metric = 'alert_loss_' + Math.floor(Math.random() * 1e6);
    const modal = page.locator(envmodal);

    await openAlerts(page);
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

    // An integer a double cannot hold is shown as it was entered, both in the
    // reply to the write and when the rules are read again.
    await modal.getByLabel('Alert condition').selectOption('==');
    await modal.getByLabel('Alert threshold').fill('9007199254740993');
    await modal.getByRole('button', { name: 'Add Alert' }).click();
    const exact = modal.locator('.alerts-rule', { hasText: `${metric} ==` });
    await expect(exact).toContainText('== 9007199254740993');
    await page.reload();
    await openAlerts(page);
    await expect(exact).toContainText('== 9007199254740993');
    await modal
      .getByRole('button', { name: `Remove alert ${metric} ==` })
      .click();
    await expect(exact).toHaveCount(0);

    await modal
      .getByRole('button', { name: `Remove alert ${metric} >` })
      .click();
    await expect(rule).toHaveCount(0);
  });

  test('asks before replacing a webhook rule', async ({ page }) => {
    const webhook = {
      metric: 'loss',
      condition: '>',
      threshold: 2,
      for_steps: 1,
      action: 'webhook',
      url: 'https://hooks.example.com/***',
      fire_count: 0,
      streak: 0,
    };
    const sent = [];
    await page.route('**/experiments/alerts*', (route) => {
      if (route.request().method() === 'POST') {
        sent.push(route.request().postDataJSON().alert);
      }
      return route.fulfill({ json: [webhook] });
    });
    const modal = page.locator(envmodal);
    await openAlerts(page);
    await expect(modal.locator('.alerts-rule')).toContainText(
      'webhook https://hooks.example.com/***'
    );

    const answers = [false, true];
    const questions = [];
    page.on('dialog', (dialog) => {
      questions.push(dialog.message());
      return answers.shift() ? dialog.accept() : dialog.dismiss();
    });
    const add = async (metric) => {
      await modal.getByLabel('Alert metric').fill(metric);
      await modal.getByLabel('Alert threshold').fill('5');
      await modal.getByRole('button', { name: 'Add Alert' }).click();
    };
    await add('loss');
    expect(questions).toHaveLength(1);
    expect(sent).toEqual([]);

    await add('loss');
    await expect.poll(() => sent.length).toBe(1);
    expect(questions).toHaveLength(2);

    // a rule on another metric replaces nothing
    await add('accuracy');
    await expect.poll(() => sent.length).toBe(2);
    expect(questions).toHaveLength(2);
  });

  test('leaves an environment that was deleted', async ({ page, request }) => {
    const eid = 'alertgone' + Math.floor(Math.random() * 1e6);
    const created = await request.post('/events', {
      data: { eid, data: [{ type: 'text', content: 'x' }], opts: {} },
    });
    expect(created.ok()).toBeTruthy();
    const modal = page.locator(envmodal);
    await page.reload();
    await openAlerts(page);
    const picker = modal.getByLabel('Alert environment');
    await picker.selectOption(eid);
    await expect(picker).toHaveValue(eid);

    await request.post('/delete_env', { data: { eid } });
    await expect(picker.locator(`option[value="${eid}"]`)).toHaveCount(0);
    await expect(picker).toHaveValue('main');
    await modal.getByLabel('Alert metric').fill('gone_' + eid);
    await modal.getByLabel('Alert threshold').fill('5');
    const write = page.waitForRequest(
      (req) => req.method() === 'POST' && /experiments.alerts/.test(req.url())
    );
    await modal.getByRole('button', { name: 'Add Alert' }).click();
    expect((await write).postDataJSON().eid).toBe('main');
  });
});
