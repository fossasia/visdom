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

  async function openPane({ page, request }, runs = RUNS) {
    eid = 'hparams-' + Date.now();
    envs = runs.map((_, i) => `${eid}-run${i}`);
    const post = async (route, data) => {
      const response = await request.post(route, { data });
      expect(response.ok()).toBeTruthy();
    };
    for (const [i, params] of runs.entries()) {
      await post('/experiments/log', { eid: envs[i], params });
    }
    await post('/experiments/hparams', { eid, env_ids: envs });
    await page.goto(`/env/${eid}`);
    await expect(page.locator('.content-hparams')).toBeVisible();
  }

  test.afterEach(async ({ request }) => {
    if (!envs) return;
    for (const env of [eid, ...envs]) {
      await request.post('/delete_env', { data: { eid: env } });
    }
    envs = null;
  });

  test('compare treats equal list params as identical', async ({
    page,
    request,
  }) => {
    await openPane({ page, request });
    for (const env of envs.slice(0, 3)) {
      await page.getByLabel(`Select ${env}`).check();
    }
    await page.getByRole('tab', { name: 'Compare' }).click();

    await expect(page.locator('.hparams-compare-lead')).toHaveText(
      'Comparing 3 runs — 1 differ, 1 identical'
    );
  });

  test('filters match list and dict params by content', async ({
    page,
    request,
  }) => {
    await openPane({ page, request });
    const shown = page.locator('.hparams-filters-count');

    await page.getByLabel('[64,64]').check();
    await expect(shown).toHaveText('showing 3 of 5 runs');

    await page.getByLabel('"adam"').check();
    await expect(shown).toHaveText('showing 2 of 5 runs');
  });

  test('search and labels use the text of nested params', async ({
    page,
    request,
  }) => {
    await openPane({ page, request });
    const shown = page.locator('.hparams-filters-count');
    const labels = page.locator('.hparams-filter-check');
    await expect(labels.getByText('[{"width":64}]')).toBeVisible();
    await expect(labels.getByText('[{"width":128}]')).toBeVisible();

    await page.getByLabel('Search runs').fill('adam');
    await expect(shown).toHaveText('showing 2 of 5 runs');
  });

  async function openRange(page, request, values) {
    await openPane(
      { page, request },
      values.map((value) => ({ rate: value }))
    );
    const lower = page.getByRole('slider', { name: 'rate minimum' });
    const upper = page.getByRole('slider', { name: 'rate maximum' });
    const labels = page.locator('.hparams-filter-bounds span');
    const expectRuns = async (...indices) => {
      await expect(page.locator('.hparams-filters-count')).toHaveText(
        `showing ${indices.length} of ${values.length} runs`
      );
      for (const index of indices) {
        await expect(
          page.getByLabel('Select ' + envs[index], { exact: true })
        ).toHaveCount(1);
      }
    };
    await expect(lower).toBeVisible();
    return { lower, upper, labels, expectRuns };
  }

  test('an overflowing integer span uses percentage steps', async ({
    page,
    request,
  }) => {
    const { lower, upper, labels, expectRuns } = await openRange(
      page,
      request,
      [-1e308, 0, 1e308]
    );
    await expect(lower).toHaveAttribute('aria-valuemin', '0');
    await expect(lower).toHaveAttribute('aria-valuemax', '100');
    await expect(lower).toHaveAttribute('aria-valuetext', '-1e+308');
    await expect(upper).toHaveAttribute('aria-valuetext', '1e+308');
    await lower.press('ArrowRight');
    await expect(lower).toHaveAttribute('aria-valuenow', '1');
    await expect(labels).toHaveText(['-9.8e+307', '1e+308']);
    await expectRuns(1, 2);
  });

  test('moving the upper bound preserves an asymmetric minimum', async ({
    page,
    request,
  }) => {
    const min = -8.694736519645389e307;
    const max = 1.4348491582197345e308;
    const { lower, upper, labels, expectRuns } = await openRange(
      page,
      request,
      [min, 0.5, max]
    );
    await expect(lower).toHaveAttribute('aria-valuetext', String(min));
    await expect(upper).toHaveAttribute('aria-valuetext', String(max));
    await upper.press('ArrowLeft');
    await expect(upper).toHaveAttribute('aria-valuenow', '99');
    await expect(labels.first()).toHaveText(String(min));
    await expectRuns(0, 1);
  });

  test('small learning rates advance by one percent', async ({
    page,
    request,
  }) => {
    const { lower, expectRuns } = await openRange(
      page,
      request,
      [2e-5, 3e-5, 5e-5]
    );
    await lower.press('ArrowRight');
    await expect(lower).toHaveAttribute('aria-valuenow', '1');
    await expect(lower).toHaveAttribute('aria-valuetext', '2.030e-5');
    await expectRuns(1, 2);
  });

  test('a rounded fractional minimum includes the exact match', async ({
    page,
    request,
  }) => {
    const { lower, upper, labels, expectRuns } = await openRange(
      page,
      request,
      [0, 0.7, 70]
    );
    await lower.press('ArrowRight');
    await expect(labels.first()).toHaveText('0.7');
    await expect(lower).toHaveAttribute('aria-valuetext', '0.7');
    await expectRuns(1, 2);
    await upper.press('ArrowLeft');
    await expectRuns(1);
  });

  for (const [base, step] of [
    [0, 1],
    [1e16, 2],
    [2 ** 54 - 8, 2],
    [2 ** 54 + 4, 4],
    [-(2 ** 54) - 20, 4],
  ]) {
    test(`integer steps advance twice from ${base}`, async ({
      page,
      request,
    }) => {
      const values = [0, 1, 2, 3, 4].map((i) => base + i * step);
      const { lower, expectRuns } = await openRange(page, request, values);
      await expect(lower).toHaveAttribute('aria-valuemin', String(values[0]));
      await expect(lower).toHaveAttribute('aria-valuemax', String(values[4]));
      await lower.press('ArrowRight');
      await expect(lower).toHaveAttribute('aria-valuenow', String(values[1]));
      await expectRuns(1, 2, 3, 4);
      await lower.press('ArrowRight');
      await expect(lower).toHaveAttribute('aria-valuenow', String(values[2]));
      await expectRuns(2, 3, 4);
      await lower.press('End');
      await expect(lower).toHaveAttribute('aria-valuenow', String(values[4]));
      await expectRuns(4);
    });
  }

  test('steps advance between sparse integer observations', async ({
    page,
    request,
  }) => {
    const base = 2 ** 54;
    const { lower, upper, expectRuns } = await openRange(
      page,
      request,
      [4, 12, 20].map((offset) => base + offset)
    );
    await lower.press('ArrowRight');
    await expect(lower).toHaveAttribute('aria-valuenow', String(base + 8));
    await lower.press('ArrowRight');
    await expect(lower).toHaveAttribute('aria-valuenow', String(base + 12));
    await expectRuns(1, 2);
    await upper.press('ArrowLeft');
    await upper.press('ArrowLeft');
    await expect(upper).toHaveAttribute('aria-valuenow', String(base + 12));
    await expectRuns(1);
  });

  test('close fractional bounds retain their precision', async ({
    page,
    request,
  }) => {
    const values = [0.25, 0.75, 1.25, 1.75, 2.25].map(
      (offset) => 1e14 + offset
    );
    const { lower, upper, labels, expectRuns } = await openRange(
      page,
      request,
      values
    );
    await lower.press('ArrowRight');
    await expect(lower).toHaveAttribute('aria-valuenow', '1');
    await expectRuns(1, 2, 3, 4);
    await upper.press('ArrowLeft');
    await expect(upper).toHaveAttribute('aria-valuenow', '99');
    await expectRuns(1, 2, 3);
    await expect(labels).toHaveText([
      String(values[0] + 0.02),
      String(values[4] - 0.02),
    ]);
    await expect(lower).toHaveAttribute(
      'aria-valuetext',
      String(values[0] + 0.02)
    );
  });

  test('subnormal steps can reach the other endpoint without stalling', async ({
    page,
    request,
  }) => {
    const { lower, expectRuns } = await openRange(page, request, [
      0,
      3 * Number.MIN_VALUE,
      6 * Number.MIN_VALUE,
    ]);
    await lower.press('ArrowRight');
    await expectRuns(1, 2);
    await lower.press('ArrowRight');
    await expectRuns(2);
  });

  test('fractional ticks advance when one percent is below the spacing', async ({
    page,
    request,
  }) => {
    const values = [0.25, 0.5, 0.75].map((offset) => 1e14 + offset);
    const { lower, upper, expectRuns } = await openRange(page, request, values);
    await lower.press('ArrowRight');
    await expectRuns(1, 2);
    await lower.press('ArrowRight');
    await expect(lower).toHaveAttribute('aria-valuenow', '8');
    await expect(lower).toHaveAttribute(
      'aria-valuetext',
      String(values[0] + 0.08 * (values[2] - values[0]))
    );
    await upper.press('ArrowLeft');
    await expectRuns(1);
    await lower.press('Home');
    await upper.press('End');
    await expectRuns(0, 1, 2);
  });
});
