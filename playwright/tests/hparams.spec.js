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
  { layers: [128], optim: { name: 'sgd' }, blocks: [{ width: 64 }] },
  { layers: [128], optim: { name: 'sgd' }, blocks: [{ width: 128 }] },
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
    for (const env of envs.slice(0, 3)) {
      await page.getByLabel(`Select ${env}`).check();
    }
    await page.getByRole('tab', { name: 'Compare' }).click();

    await expect(page.locator('.hparams-compare-lead')).toHaveText(
      'Comparing 3 runs — 1 differ, 1 identical'
    );
  });

  test('filters match list and dict params by content', async ({ page }) => {
    const shown = page.locator('.hparams-filters-count');

    await page.getByLabel('[64,64]').check();
    await expect(shown).toHaveText('showing 3 of 5 runs');

    await page.getByLabel('"adam"').check();
    await expect(shown).toHaveText('showing 2 of 5 runs');
  });

  test('search and labels use the text of nested params', async ({ page }) => {
    const shown = page.locator('.hparams-filters-count');
    const labels = page.locator('.hparams-filter-check');
    await expect(labels.getByText('[{"width":64}]')).toBeVisible();
    await expect(labels.getByText('[{"width":128}]')).toBeVisible();

    await page.getByLabel('Search runs').fill('adam');
    await expect(shown).toHaveText('showing 2 of 5 runs');
  });

  test('range filters normalize very wide finite values for the slider', async ({
    page,
    request,
  }) => {
    const wideValues = [-1e308, 0.5, 1e308, 0.75, -0.25];
    for (const [index, env] of envs.entries()) {
      const response = await request.post('/experiments/log', {
        data: { eid: env, params: { wide_range: wideValues[index] } },
      });
      expect(response.ok()).toBeTruthy();
    }
    const response = await request.post('/experiments/hparams', {
      data: { eid, env_ids: envs },
    });
    expect(response.ok()).toBeTruthy();
    await page.goto(`/env/${eid}`);

    const handles = page.locator('.hparams-filter-range .rc-slider-handle');
    await expect(handles).toHaveCount(2);
    await expect(handles.first()).toHaveAttribute('aria-valuemin', '-1');
    await expect(handles.first()).toHaveAttribute('aria-valuemax', '1');
    await expect(handles.first()).toHaveAttribute('aria-valuenow', '-1');

    await handles.first().focus();
    await page.keyboard.press('ArrowRight');
    await expect(handles.first()).toHaveAttribute('aria-valuenow', '-0.98');
    await expect(
      page.locator('.hparams-filter-bounds span').first()
    ).toContainText('-9.8e307');
  });
});
