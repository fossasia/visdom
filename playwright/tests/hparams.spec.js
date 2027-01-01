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
});

const LINK = 'https://example.com/model_v1?tags=a|b&q=ready?';
const NOTE_LINK = 'see (www.example.com/*v1*).';

test.describe('HParams Pane export', () => {
  let eid;
  let envs;

  test.beforeEach(async ({ page, request }) => {
    eid = 'hparams-md-' + Date.now();
    envs = [`${eid}-a`, `${eid}-b`];
    const post = async (route, data) => {
      const response = await request.post(route, { data });
      expect(response.ok()).toBeTruthy();
    };
    await post('/experiments/log', {
      eid: envs[0],
      name: 'run_a',
      params: {
        lr: 0.001,
        note: 'a|b',
        link: LINK,
      },
    });
    await post('/experiments/log', {
      eid: envs[0],
      action: 'metrics',
      metrics: { acc: 0.98765 },
    });
    await post('/experiments/log', {
      eid: envs[1],
      params: { lr: 0.0123456, note: '*bold*\nline', link: NOTE_LINK },
    });
    await post('/experiments/hparams', { eid, env_ids: envs });
    await page.goto(`/env/${eid}`);
    await expect(page.locator('.content-hparams')).toBeVisible();
  });

  test.afterEach(async ({ request }) => {
    for (const env of [eid, ...envs]) {
      await request.post('/delete_env', { data: { eid: env } });
    }
  });

  test('Markdown export escapes cells but keeps URLs intact', async ({
    page,
  }) => {
    const downloadPromise = page.waitForEvent('download');
    await page.getByRole('button', { name: 'Markdown' }).click();
    const download = await downloadPromise;

    expect(download.suggestedFilename()).toBe('visdom_hparams.md');
    const md = fs.readFileSync(await download.path(), 'utf8');
    const header = [
      'run',
      'env\\_id',
      'status',
      'param.link',
      'param.lr',
      'param.note',
      'metric.acc',
    ];
    const rows = [
      header,
      header.map(() => '---'),
      [
        'run\\_a',
        envs[0],
        'running',
        '[https://example.com/model\\_v1?tags=a\\|b\\&q=ready?]' +
          '(<https://example.com/model_v1?tags=a%7Cb&q=ready?>)',
        '0.001',
        'a\\|b',
        '0.9877',
      ],
      [
        envs[1],
        envs[1],
        'running',
        'see ([www.example.com/\\*v1\\*](<http://www.example.com/*v1*>)).',
        '0.01235',
        '\\*bold\\* line',
        '—',
      ],
    ];
    expect(md).toBe(
      rows.map((cells) => '| ' + cells.join(' | ') + ' |\n').join('')
    );
  });

  test('export buttons stay inside a narrow pane', async ({ page }) => {
    await page.setViewportSize({ width: 600, height: 700 });
    await page.reload();
    await expect(page.locator('.content-hparams')).toBeVisible();
    const pane = await page.locator('.window-hparams').boundingBox();
    for (const name of ['CSV', 'JSON', 'Markdown']) {
      const button = await page
        .locator('.hparams-export')
        .getByRole('button', { name, exact: true })
        .boundingBox();
      expect(button.x).toBeGreaterThanOrEqual(pane.x);
      expect(button.x + button.width).toBeLessThanOrEqual(pane.x + pane.width);
    }
  });
});
