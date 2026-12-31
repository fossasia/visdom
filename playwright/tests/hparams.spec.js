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
  let additionalEnvs;

  test.beforeEach(async ({ page, request }) => {
    eid = 'hparams-' + Date.now();
    envs = RUNS.map((_, i) => `${eid}-run${i}`);
    additionalEnvs = [];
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
    for (const env of [eid, ...(envs || []), ...(additionalEnvs || [])]) {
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
    const wideEid = `${eid}-wide`;
    const wideValues = [
      -8.694736519645389e307, 0.5, 1.4348491582197345e308, 0.75, -0.25,
    ];
    const wideEnvs = wideValues.map((_, index) => `${wideEid}-run${index}`);
    additionalEnvs = [wideEid, ...wideEnvs];
    const wideIntegerValues = [-1e308, 0, 1e308, 2e307, -2e307];
    const ordinaryLargeValues = [1e16, 1e16 + 2, 1e16 + 4, 1e16 + 6, 1e16 + 8];
    const learningRates = [2e-5, 3e-5, 5e-5, 4e-5, 2.5e-5];
    const integerOffsetValues = [4, 8, 12, 16, 20].map(
      (offset) => 2 ** 54 + offset
    );
    for (const [index, env] of wideEnvs.entries()) {
      const response = await request.post('/experiments/log', {
        data: {
          eid: env,
          params: {
            wide_range: wideValues[index],
            wide_integer_range: wideIntegerValues[index],
            ordinary_large_range: ordinaryLargeValues[index],
            learning_rate: learningRates[index],
            integer_offset_range: integerOffsetValues[index],
          },
        },
      });
      expect(response.ok()).toBeTruthy();
    }
    const response = await request.post('/experiments/hparams', {
      data: { eid: wideEid, env_ids: wideEnvs },
    });
    expect(response.ok()).toBeTruthy();
    await page.goto(`/env/${wideEid}`);

    for (const label of ['wide_range', 'wide_integer_range']) {
      const filter = page
        .locator('.hparams-filter-row')
        .filter({ hasText: label });
      const handles = filter.locator('.rc-slider-handle');
      const integerRange = label === 'wide_integer_range';
      const min = integerRange ? -1e308 : wideValues[0];
      const max = integerRange ? 1e308 : wideValues[2];
      const sliderMin = '0';
      const sliderMax = '100';
      await expect(handles).toHaveCount(2);
      await expect(handles.first()).toHaveAttribute('aria-valuemin', sliderMin);
      await expect(handles.first()).toHaveAttribute('aria-valuemax', sliderMax);
      await expect(handles.first()).toHaveAttribute('aria-valuenow', sliderMin);
      await expect(handles.first()).toHaveAttribute(
        'aria-valuetext',
        String(min)
      );
      await expect(handles.last()).toHaveAttribute(
        'aria-valuetext',
        String(max)
      );

      if (integerRange) {
        await handles.first().focus();
        await page.keyboard.press('ArrowRight');
        await expect(handles.first()).toHaveAttribute('aria-valuenow', '1');
        await expect(
          filter.locator('.hparams-filter-bounds span').first()
        ).toHaveText('-9.8e+307');
        await expect(
          filter.locator('.hparams-filter-bounds span').last()
        ).toHaveText('1e+308');
      } else {
        await handles.last().focus();
        await page.keyboard.press('ArrowLeft');
        await expect(handles.last()).toHaveAttribute('aria-valuenow', '99');
        await expect(page.getByLabel('Select ' + wideEnvs[0])).toHaveCount(1);
        await expect(page.getByLabel('Select ' + wideEnvs[2])).toHaveCount(0);
        await expect(
          filter.locator('.hparams-filter-bounds span').first()
        ).toHaveText(String(min));
      }
    }

    const learningRateFilter = page
      .locator('.hparams-filter-row')
      .filter({ hasText: 'learning_rate' });
    const learningRateHandles = learningRateFilter.locator('.rc-slider-handle');
    await expect(learningRateHandles.first()).toHaveAttribute(
      'aria-valuemin',
      '0'
    );
    await expect(learningRateHandles.first()).toHaveAttribute(
      'aria-valuemax',
      '100'
    );
    await learningRateHandles.first().focus();
    await page.keyboard.press('ArrowRight');
    await expect(learningRateHandles.first()).toHaveAttribute(
      'aria-valuenow',
      '1'
    );
    await expect(learningRateHandles.first()).toHaveAttribute(
      'aria-valuetext',
      '2.030e-5'
    );
    await expect(page.getByLabel('Select ' + wideEnvs[1])).toHaveCount(1);

    const ordinaryFilter = page
      .locator('.hparams-filter-row')
      .filter({ hasText: 'ordinary_large_range' });
    const ordinaryHandles = ordinaryFilter.locator('.rc-slider-handle');
    await expect(ordinaryHandles.first()).toHaveAttribute(
      'aria-valuenow',
      '10000000000000000'
    );
    await ordinaryHandles.first().focus();
    await page.keyboard.press('ArrowRight');
    await expect(ordinaryHandles.first()).toHaveAttribute(
      'aria-valuenow',
      '10000000000000002'
    );
    await expect(page.getByLabel('Select ' + wideEnvs[0])).toHaveCount(0);
    await expect(page.getByLabel('Select ' + wideEnvs[1])).toHaveCount(1);
    await expect(page.getByLabel('Select ' + wideEnvs[4])).toHaveCount(1);
    await page.keyboard.press('End');
    await expect(ordinaryHandles.first()).toHaveAttribute(
      'aria-valuenow',
      '10000000000000008'
    );
    await expect(page.getByLabel('Select ' + wideEnvs[3])).toHaveCount(0);
    await expect(page.getByLabel('Select ' + wideEnvs[4])).toHaveCount(1);

    const integerOffsetFilter = page
      .locator('.hparams-filter-row')
      .filter({ hasText: 'integer_offset_range' });
    const integerOffsetHandles =
      integerOffsetFilter.locator('.rc-slider-handle');
    await expect(integerOffsetHandles.first()).toHaveAttribute(
      'aria-valuemin',
      String(integerOffsetValues[0])
    );
    await expect(integerOffsetHandles.first()).toHaveAttribute(
      'aria-valuemax',
      String(integerOffsetValues[4])
    );
    await expect(integerOffsetHandles.first()).toHaveAttribute(
      'aria-valuenow',
      String(integerOffsetValues[0])
    );
    await integerOffsetHandles.first().focus();
    await page.keyboard.press('ArrowRight');
    await expect(integerOffsetHandles.first()).toHaveAttribute(
      'aria-valuenow',
      String(integerOffsetValues[1])
    );
    await expect(page.getByLabel('Select ' + wideEnvs[0])).toHaveCount(0);
    await expect(page.getByLabel('Select ' + wideEnvs[1])).toHaveCount(1);
    await expect(page.getByLabel('Select ' + wideEnvs[4])).toHaveCount(1);
    await page.keyboard.press('ArrowRight');
    await expect(integerOffsetHandles.first()).toHaveAttribute(
      'aria-valuenow',
      String(integerOffsetValues[2])
    );
    await expect(page.getByLabel('Select ' + wideEnvs[1])).toHaveCount(0);
    await expect(page.getByLabel('Select ' + wideEnvs[2])).toHaveCount(1);
    await expect(page.getByLabel('Select ' + wideEnvs[4])).toHaveCount(1);
  });

  test('range filters preserve close high-magnitude fractional values', async ({
    page,
    request,
  }) => {
    const precisionEid = `${eid}-precision`;
    const values = [
      1e14 + 0.25,
      1e14 + 0.75,
      1e14 + 1.25,
      1e14 + 1.75,
      1e14 + 2.25,
    ];
    const precisionEnvs = values.map(
      (_, index) => `${precisionEid}-run${index}`
    );
    additionalEnvs = [precisionEid, ...precisionEnvs];
    for (const [index, env] of precisionEnvs.entries()) {
      const response = await request.post('/experiments/log', {
        data: {
          eid: env,
          params: {
            precise_range: values[index],
          },
        },
      });
      expect(response.ok()).toBeTruthy();
    }
    const response = await request.post('/experiments/hparams', {
      data: { eid: precisionEid, env_ids: precisionEnvs },
    });
    expect(response.ok()).toBeTruthy();
    await page.goto(`/env/${precisionEid}`);

    const filter = page
      .locator('.hparams-filter-row')
      .filter({ hasText: 'precise_range' });
    const handles = filter.locator('.rc-slider-handle');
    const shown = page.locator('.hparams-filters-count');
    await expect(handles).toHaveCount(2);
    await expect(handles.first()).toHaveAttribute('aria-valuemin', '0');
    await expect(handles.first()).toHaveAttribute('aria-valuemax', '100');

    await handles.first().focus();
    await page.keyboard.press('ArrowRight');
    await expect(shown).toHaveText('showing 4 of 5 runs');
    await expect(page.getByLabel('Select ' + precisionEnvs[0])).toHaveCount(0);
    await expect(page.getByLabel('Select ' + precisionEnvs[4])).toHaveCount(1);
    const lowSliderValue = Number(
      await handles.first().getAttribute('aria-valuenow')
    );
    expect(lowSliderValue).toBeGreaterThan(0);
    expect(lowSliderValue).toBeLessThan(2);

    await handles.last().focus();
    await page.keyboard.press('ArrowLeft');
    await expect(shown).toHaveText('showing 3 of 5 runs');
    await expect(page.getByLabel('Select ' + precisionEnvs[4])).toHaveCount(0);
    await expect(page.getByLabel('Select ' + precisionEnvs[2])).toHaveCount(1);
    const highSliderValue = Number(
      await handles.last().getAttribute('aria-valuenow')
    );
    expect(highSliderValue).toBeLessThan(100);
    expect(highSliderValue).toBeGreaterThan(98);
  });
});
