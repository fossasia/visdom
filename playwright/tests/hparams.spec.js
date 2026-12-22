/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');

const RUNS = [
  { layers: [64, 64], optim: { name: 'adam', eps: 1 } },
  { layers: [64, 64], optim: { eps: 1, name: 'adam' } },
  { layers: [64, 64], optim: { name: 'sgd' } },
];

test.describe('HParams Pane', () => {
  let eid;
  let envs;

  test.beforeEach(async ({ page, request }) => {
    eid = 'hparams-' + Date.now();
    envs = RUNS.map((_, i) => `${eid}-run${i}`);
    const post = async (route, data) => {
      const response = await request.post(route, { data });
      expect(response.ok()).toBeTruthy();
    };
    for (const [i, params] of RUNS.entries()) {
      await post('/experiments/log', { eid: envs[i], params });
    }
    await post('/experiments/hparams', { eid, env_ids: envs });
    await page.goto(`/env/${eid}`);
    await expect(page.locator('.content-hparams')).toBeVisible();
  });

  test.afterEach(async ({ request }) => {
    for (const env of [eid, ...envs]) {
      await request.post('/delete_env', { data: { eid: env } });
    }
  });

  test('compare treats equal list params as identical', async ({ page }) => {
    await page.getByLabel('Select all runs').check();
    await page.getByRole('tab', { name: 'Compare' }).click();

    await expect(page.locator('.hparams-compare-lead')).toHaveText(
      'Comparing 3 runs — 1 differ, 1 identical'
    );
  });

  test('filters match list and dict params by content', async ({ page }) => {
    const shown = page.locator('.hparams-filters-count');

    await page.getByLabel('64,64').check();
    await expect(shown).toHaveText('showing 3 of 3 runs');

    await page.getByLabel('"adam"').check();
    await expect(shown).toHaveText('showing 2 of 3 runs');
  });
});
