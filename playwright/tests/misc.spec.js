/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { spawnSync } = require('child_process');
const { randomUUID } = require('node:crypto');
const path = require('path');
const { test, expect } = require('@playwright/test');
const { getPythonExecutable, runDemo } = require('../support/helpers');

test.describe('Misc Tests', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/');
  });

  test('plot_special_graph', async ({ page }) => {
    await runDemo(page, 'plot_special_graph');

    const chart = page.locator('.content').first();

    await expect(chart.locator('svg .link')).toHaveCount(6);
    await expect(chart.locator('svg .edgepath')).toHaveCount(6);
    await expect(chart.locator('svg text')).toHaveCount(12);
    await expect(chart.locator('svg g')).toHaveCount(6);
  });

  test('an env whose name contains + opens on its own', async ({ page }) => {
    // '+' joins envs only on a /compare/ page; on /env/ it is part of the name.
    const env = `train+val_${Math.floor(Math.random() * 1e6)}`;
    await runDemo(page, 'plot_line_basic', { env, open: false });

    await page.goto(`/env/${encodeURIComponent(env)}`);

    await expect(page.locator('.react-grid-item')).toHaveCount(1);
  });

  const postPane = async (request, data) => {
    const response = await request.post('/events', { data });
    expect(response.ok()).toBe(true);
  };

  for (const name of ['run#1', 'what?x=1', 'a%20b', 'x%23y']) {
    test(`an env named ${name} opens with its own pane`, async ({
      page,
      request,
    }) => {
      const id = randomUUID().slice(0, 8);
      const env = `${name}_${id}`;
      const marker = `url-env-pane-${id}`;
      try {
        await postPane(request, {
          eid: env,
          win: 'marker',
          data: [{ type: 'text', content: marker }],
        });
        await page.goto(`/env/${encodeURIComponent(env)}`);

        const panes = page.locator('.layout .react-grid-item');
        await expect(panes).toHaveCount(1);
        await expect(panes).toContainText(marker);
      } finally {
        // Soft, so a failed cleanup does not hide why the test failed.
        const deleted = await request.post('/delete_env', {
          data: { eid: env },
        });
        expect.soft(deleted.ok()).toBe(true);
      }
    });
  }

  test('comparing an env whose name contains # merges its plot', async ({
    page,
    request,
  }) => {
    // Keep env names within 25 characters: past that, the server labels
    // merged traces by number instead of by env name.
    const id = randomUUID().slice(0, 8);
    const normal = `normal-env_${id}`;
    const special = `run#1_${id}`;
    const envs = [normal, special];
    try {
      for (const [eid, name, y] of [
        [normal, 'normal-loss', [1, 2]],
        [special, 'run-loss', [3, 4]],
      ]) {
        await postPane(request, {
          eid,
          win: 'loss',
          opts: { title: 'shared loss' },
          data: [{ type: 'scatter', mode: 'lines', name, x: [1, 2], y }],
          layout: {},
        });
      }
      await page.goto(`/compare/${envs.map(encodeURIComponent).join('+')}`);

      const plot = page.locator('.layout .js-plotly-plot');
      await expect(plot).toHaveCount(1);
      await expect
        .poll(() => plot.evaluate((el) => el.data?.map((t) => t.name)))
        .toEqual([`${normal}_normal-loss`, `${special}_run-loss`]);
    } finally {
      for (const eid of envs) {
        const deleted = await request.post('/delete_env', { data: { eid } });
        expect.soft(deleted.ok()).toBe(true);
      }
    }
  });

  const createSavedTextPane = (env, marker) => {
    const pythonBin = getPythonExecutable();
    const pyRoot = path.join(__dirname, '..', '..', 'py');
    const script = [
      'import visdom',
      `env = ${JSON.stringify(env)}`,
      'viz = visdom.Visdom(port=8098, env=env)',
      'viz.close(env=env)',
      `viz.text(${JSON.stringify(marker)}, env=env)`,
      'viz.save([env])',
    ].join('; ');

    const result = spawnSync(pythonBin, ['-c', script], {
      stdio: 'pipe',
      encoding: 'utf-8',
      env: {
        ...process.env,
        PYTHONPATH: process.env.PYTHONPATH
          ? `${pyRoot}${path.delimiter}${process.env.PYTHONPATH}`
          : pyRoot,
      },
    });
    if (result.status !== 0) {
      throw new Error(
        `Failed to create env '${env}'. Exit code: ${result.status}.\nStderr: ${result.stderr}\nStdout: ${result.stdout}`
      );
    }
  };

  test('encoded env URL /env/a%2Fb loads saved pane in browser', async ({
    page,
  }) => {
    const marker = `encoded-env-pane-${Date.now()}`;
    createSavedTextPane('a/b', marker);

    await page.goto('/env/a%2Fb');
    await expect(page.locator('text=online').first()).toBeVisible();
    const encodedPane = page.locator('.layout .react-grid-item').first();
    await expect(encodedPane).toBeVisible();
    await expect(encodedPane).toContainText(marker);

    await page.goto('/env/a_b');
    await expect(page.locator('text=online').first()).toBeVisible();
    const canonicalPane = page.locator('.layout .react-grid-item').first();
    await expect(canonicalPane).toBeVisible();
    await expect(canonicalPane).toContainText(marker);
  });

  test('env URL with U+FEFF preserves BOM and loads saved pane', async ({
    page,
  }) => {
    const marker = `bom-env-pane-${Date.now()}`;
    createSavedTextPane('\ufeffabc', marker);

    await page.goto('/env/%EF%BB%BFabc');
    await expect(page.locator('text=online').first()).toBeVisible();
    const pane = page.locator('.layout .react-grid-item').first();
    await expect(pane).toBeVisible();
    await expect(pane).toContainText(marker);
  });
});
