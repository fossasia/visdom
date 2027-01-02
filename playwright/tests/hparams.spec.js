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
  test('groups metric histories by parameter at exact logged steps', async ({
    page,
    request,
  }) => {
    const histories = [
      [
        [1, 2],
        [2, 4],
        [3, null],
        [4, 8],
        [5, 10],
      ],
      [[1, 4]],
      [
        [1, 6],
        [2, 8],
        [3, null],
        [4, 16],
        [5, 20],
      ],
      [
        [1, 10],
        [3, 6],
      ],
      [[undefined, 99]],
    ];
    for (const [i, history] of histories.entries()) {
      for (const [step, value] of history) {
        const response = await request.post('/experiments/log', {
          data: {
            eid: envs[i],
            action: 'metrics',
            step,
            metrics: { loss: value },
          },
        });
        expect(response.ok()).toBeTruthy();
      }
    }

    // Select the complete fixture only after all metric logs are written.
    await page.reload();
    await expect(page.locator('.content-hparams')).toBeVisible();
    await page.getByLabel('Select all runs').check();
    await page.getByRole('tab', { name: 'Metrics' }).click();
    const chart = page.locator('.hparams-metrics-plot');
    const groupBy = page.getByLabel('Group metrics by parameter');
    const traces = () =>
      chart.evaluate((el) =>
        (el.data || []).map((trace) => ({
          x: Array.from(trace.x),
          y: Array.from(trace.y),
          count: trace.customdata ? Array.from(trace.customdata) : [],
          fill: trace.fill || '',
        }))
      );

    await expect(groupBy).toHaveValue('');
    await expect.poll(async () => (await traces()).length).toBe(5);
    await groupBy.selectOption('layers');

    await expect.poll(async () => (await traces()).length).toBe(8);
    expect(await traces()).toEqual([
      { x: [1, 2], y: [3, 5], count: [], fill: '' },
      { x: [1, 2], y: [5, 7], count: [], fill: 'tonexty' },
      { x: [4, 5], y: [10, 12.5], count: [], fill: '' },
      { x: [4, 5], y: [14, 17.5], count: [], fill: 'tonexty' },
      {
        x: [1, 2, 3, 4, 5],
        y: [4, 6, null, 12, 15],
        count: [3, 2, 0, 2, 2],
        fill: '',
      },
      { x: [1, 3], y: [10, 6], count: [], fill: '' },
      { x: [1, 3], y: [10, 6], count: [], fill: 'tonexty' },
      { x: [1, 3], y: [10, 6], count: [1, 1], fill: '' },
    ]);
    // Inspect the actual SVG fill paths, not just the Plotly trace arrays:
    // both segments for the first group must stop short of the NaN step.
    await expect
      .poll(() =>
        chart.evaluate((el) => {
          const fills = Array.from(
            el.querySelectorAll('.scatterlayer .js-fill')
          );
          if (!fills.length) return false;
          const color = fills[0].style.fill;
          const boxes = fills
            .filter((path) => path.style.fill === color)
            .map((path) => path.getBBox());
          const gapX = el._fullLayout.xaxis.d2p(3);
          return (
            boxes.length === 2 &&
            boxes.every((box) => box.width > 0) &&
            boxes.some((box) => box.x + box.width < gapX) &&
            boxes.some((box) => box.x > gapX)
          );
        })
      )
      .toBe(true);
    await expect(page.locator('.hparams-plot-note')).toContainText(
      '1 without parameter or logged steps'
    );

    await page.getByRole('tab', { name: 'Table' }).click();
    await page.getByRole('tab', { name: 'Metrics' }).click();
    await expect(groupBy).toHaveValue('layers');
    await expect.poll(async () => (await traces()).length).toBe(8);

    await groupBy.selectOption('');
    await expect.poll(async () => (await traces()).length).toBe(5);
  });
});

test('group colors use the group order rather than run positions', async ({
  page,
  request,
}) => {
  const eid = 'hparams-colors-' + Date.now();
  const envs = Array.from({ length: 11 }, (_, i) => eid + '-run' + i);
  const post = async (route, data) => {
    const response = await request.post(route, { data });
    expect(response.ok()).toBeTruthy();
  };
  try {
    // The two groups start at run indices 0 and 10, which previously
    // selected the same color from the ten-color run palette.
    for (const [i, env] of envs.entries()) {
      await post('/experiments/log', {
        eid: env,
        params: { lr: i < 10 ? 0.01 : 0.1 },
      });
      await post('/experiments/log', {
        eid: env,
        action: 'metrics',
        step: 1,
        metrics: { loss: i + 1 },
      });
    }
    await post('/experiments/hparams', { eid, env_ids: envs });
    await page.goto('/env/' + eid);
    await expect(page.locator('.content-hparams')).toBeVisible();
    await page.getByLabel('Select all runs').check();
    await page.getByRole('tab', { name: 'Metrics' }).click();
    await page.getByLabel('Group metrics by parameter').selectOption('lr');
    const colors = () =>
      page
        .locator('.hparams-metrics-plot')
        .evaluate((el) =>
          (el.data || [])
            .filter((trace) => trace.customdata)
            .map((trace) => trace.line.color)
        );
    await expect.poll(async () => (await colors()).length).toBe(2);
    expect(new Set(await colors()).size).toBe(2);
  } finally {
    for (const env of [eid, ...envs]) {
      await request.post('/delete_env', { data: { eid: env } });
    }
  }
});

const GROUPING_EDGE_CASES = [
  {
    name: 'keeps steps from runs with only null metric values',
    param: 'lr',
    runs: [
      {
        params: { lr: 0.1 },
        history: [
          [1, 10],
          [3, 30],
        ],
      },
      { params: { lr: 0.1 }, history: [[2, null]] },
    ],
    expected: [{ x: [1, 2, 3], y: [10, null, 30], count: [1, 0, 1] }],
    note: '1 groups, 2 of 2 runs',
  },
  {
    name: 'keeps numbered observations from mixed-step runs',
    param: 'lr',
    runs: [
      {
        params: { lr: 0.1 },
        history: [
          [2, 10],
          [4, 30],
        ],
      },
      {
        params: { lr: 0.1 },
        history: [
          [2, 20],
          [undefined, 99],
          [4, 50],
        ],
      },
    ],
    expected: [{ x: [2, 4], y: [15, 40], count: [2, 2] }],
    note: '1 groups, 2 of 2 runs',
  },
  {
    name: 'does not group missing parameters by inherited constructor',
    param: 'constructor',
    runs: [
      { params: { constructor: 'chosen' }, history: [[1, 10]] },
      { params: { lr: 0.1 }, history: [[1, 50]] },
    ],
    expected: [{ x: [1], y: [10], count: [1] }],
    note: '1 without parameter or logged steps',
  },
];

for (const edge of GROUPING_EDGE_CASES) {
  test(edge.name, async ({ page, request }) => {
    const eid = 'hparams-edge-' + Date.now();
    const envs = edge.runs.map((_, i) => eid + '-run' + i);
    const post = async (route, data) => {
      const response = await request.post(route, { data });
      expect(response.ok()).toBeTruthy();
    };
    try {
      for (const [i, run] of edge.runs.entries()) {
        await post('/experiments/log', { eid: envs[i], params: run.params });
        for (const [step, value] of run.history) {
          await post('/experiments/log', {
            eid: envs[i],
            action: 'metrics',
            step,
            metrics: { loss: value },
          });
        }
      }
      await post('/experiments/hparams', { eid, env_ids: envs });
      await page.goto('/env/' + eid);
      await expect(page.locator('.content-hparams')).toBeVisible();
      await page.getByLabel('Select all runs').check();
      await page.getByRole('tab', { name: 'Metrics' }).click();
      await page
        .getByLabel('Group metrics by parameter')
        .selectOption(edge.param);
      const chart = page.locator('.hparams-metrics-plot');
      const medians = () =>
        chart.evaluate((el) =>
          (el.data || [])
            .filter((trace) => trace.customdata)
            .map((trace) => ({
              x: Array.from(trace.x),
              y: Array.from(trace.y),
              count: Array.from(trace.customdata),
            }))
        );
      await expect.poll(medians).toEqual(edge.expected);
      await expect(page.locator('.hparams-plot-note')).toContainText(edge.note);
    } finally {
      for (const env of [eid, ...envs]) {
        await request.post('/delete_env', { data: { eid: env } });
      }
    }
  });
}

test.describe('Grouped metric chart updates', () => {
  let eid;
  let envs;
  const medians = (chart) =>
    chart.evaluate((el) =>
      (el.calcdata || [])
        .filter((points) => points[0] && points[0].trace.customdata)
        .map((points) => points.map((point) => point.y))
    );

  const bands = (chart) =>
    chart.evaluate((el) =>
      (el.calcdata || [])
        .filter((points) => points[0] && !points[0].trace.customdata)
        .map((points) => points.map((point) => point.y))
    );

  const logLoss = async (request, env, step, value) => {
    const response = await request.post('/experiments/log', {
      data: { eid: env, action: 'metrics', step, metrics: { loss: value } },
    });
    expect(response.ok()).toBeTruthy();
  };

  test.beforeEach(async ({ page, request }) => {
    eid = 'hparams-redraw-' + Date.now();
    envs = [0, 1, 2].map((i) => eid + '-run' + i);
    for (const [i, value] of [10, 30, null].entries()) {
      const response = await request.post('/experiments/log', {
        data: { eid: envs[i], params: { lr: 0.1 } },
      });
      expect(response.ok()).toBeTruthy();
      await logLoss(request, envs[i], 1, value === null ? null : 0);
      await logLoss(request, envs[i], 2, value);
      await logLoss(request, envs[i], 3, value === null ? null : 100);
    }
    const response = await request.post('/experiments/hparams', {
      data: { eid, env_ids: envs },
    });
    expect(response.ok()).toBeTruthy();
    await page.goto('/env/' + eid);
    await expect(page.locator('.content-hparams')).toBeVisible();
    await page.getByLabel('Select all runs').check();
    await page.getByRole('tab', { name: 'Metrics' }).click();
    await page
      .getByLabel('Group metrics by parameter')
      .selectOption({ label: 'lr' });
  });

  test.afterEach(async ({ request }) => {
    for (const env of [eid, ...envs]) {
      await request.post('/delete_env', { data: { eid: env } });
    }
  });

  test('redraws the median after filtering and refreshing unchanged steps', async ({
    page,
    request,
  }) => {
    const chart = page.locator('.hparams-metrics-plot');
    const search = page.getByLabel('Search runs');

    // calcdata contains the values Plotly actually calculated for display,
    // unlike el.data, which may update even while the rendered curve is stale.
    await expect.poll(() => medians(chart)).toEqual([[0, 20, 100]]);
    await expect
      .poll(() => bands(chart))
      .toEqual([
        [0, 15, 100],
        [0, 25, 100],
      ]);
    await search.fill(envs[0]);
    await expect.poll(() => medians(chart)).toEqual([[0, 10, 100]]);
    const revisionBefore = await chart.evaluate((el) => el.layout.datarevision);

    await logLoss(request, envs[0], 2, 50);
    await page.getByRole('button', { name: 'Refresh', exact: true }).click();
    await expect.poll(() => medians(chart)).toEqual([[0, 50, 100]]);
    await expect
      .poll(() => bands(chart))
      .toEqual([
        [0, 50, 100],
        [0, 50, 100],
      ]);
    // If a revision is supplied, it must not stay fixed when values change.
    const revisionAfter = await chart.evaluate((el) => el.layout.datarevision);
    expect(
      revisionAfter === undefined || revisionAfter !== revisionBefore
    ).toBe(true);

    await search.fill('');
    await expect.poll(() => medians(chart)).toEqual([[0, 40, 100]]);
    await expect
      .poll(() => bands(chart))
      .toEqual([
        [0, 35, 100],
        [0, 45, 100],
      ]);

    // The individual chart shares the same render path.
    await page.getByLabel('Group metrics by parameter').selectOption('');
    await expect
      .poll(() => bands(chart))
      .toEqual([
        [0, 50, 100],
        [0, 30, 100],
      ]);
    await logLoss(request, envs[1], 2, 90);
    await page.getByRole('button', { name: 'Refresh', exact: true }).click();
    await expect
      .poll(() => bands(chart))
      .toEqual([
        [0, 50, 100],
        [0, 90, 100],
      ]);
  });

  test('shows an empty-state message when grouped values are all null', async ({
    page,
  }) => {
    const chart = page.locator('.hparams-metrics-plot');
    const search = page.getByLabel('Search runs');
    await expect.poll(() => medians(chart)).toEqual([[0, 20, 100]]);

    await search.fill(envs[2]);
    await expect(page.locator('.hparams-plot-overlay')).toHaveText(
      'No finite metric values at the logged steps.'
    );
    await expect.poll(() => medians(chart)).toEqual([]);

    await search.fill('');
    await expect.poll(() => medians(chart)).toEqual([[0, 20, 100]]);
    await expect(page.locator('.hparams-plot-overlay')).toHaveCount(0);
  });
});
