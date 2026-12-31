/**
 * SPDX-License-Identifier: Apache-2.0
 * https://www.apache.org/licenses/LICENSE-2.0
 */

const { test, expect } = require('@playwright/test');

const trace = (x) => ({
  type: 'scatter',
  mode: 'lines',
  name: 'training',
  x,
  y: x.map((n) => n * 2),
});

async function createPlot(request, eid, x, archived = true) {
  const response = await request.post('/events', {
    data: {
      eid,
      win: 'loss',
      layout: {},
      opts: { title: 'Loss', archive_history: archived, max_points: 2 },
      data: [trace(x)],
    },
  });
  expect(await response.text()).toBe('loss');
}

const openButton = (page) =>
  page.getByRole('button', { name: 'View plot history' });
const historyDialog = (page) =>
  page.getByRole('dialog', { name: 'Plot history' });
const livePlot = (page) => page.locator('.layout .js-plotly-plot');
const xs = (locator) => locator.evaluate((el) => el.data?.[0]?.x);

test('pages through archived points while the live trace advances', async ({
  page,
  request,
}) => {
  const eid = 'history-pages-' + Date.now();
  const x = Array.from({ length: 1001 }, (_, i) => i);
  await createPlot(request, eid, x);
  await page.goto('/env/' + eid);
  await livePlot(page).waitFor();
  await expect.poll(() => xs(livePlot(page))).toEqual([999, 1000]);
  await openButton(page).click();

  const dialog = historyDialog(page);
  const previous = dialog.getByRole('button', { name: 'Previous' });
  const next = dialog.getByRole('button', { name: 'Next' });
  const archive = dialog.locator('.js-plotly-plot');
  await expect(previous).toBeDisabled();
  await expect.poll(() => xs(archive)).toEqual(x.slice(0, 1000));
  await next.click();
  await expect(dialog).toContainText('Point 1001');
  await expect.poll(() => xs(archive)).toEqual([1000]);
  await expect(next).toBeDisabled();
  await previous.click();
  await expect(dialog).toContainText('Points 1–1000');

  const response = await request.post('/update', {
    data: { eid, win: 'loss', append: true, data: [trace([1001])] },
  });
  expect(response.ok()).toBeTruthy();
  await expect.poll(() => xs(livePlot(page))).toEqual([1000, 1001]);
  expect(await xs(archive)).toEqual(x.slice(0, 1000));
  await dialog.getByRole('button', { name: 'Back to live' }).click();
  await expect(dialog).toHaveCount(0);
  await expect(openButton(page)).toBeFocused();
  expect(await xs(livePlot(page))).toEqual([1000, 1001]);
});

test('draws separate line segments around an archived gap', async ({
  page,
  request,
}) => {
  const eid = 'history-gap-' + Date.now();
  const data = trace([1, 2, 3, 4, 5]);
  data.y[2] = null;
  const response = await request.post('/events', {
    data: {
      eid,
      win: 'loss',
      layout: {},
      opts: { title: 'Loss', archive_history: true, max_points: 2 },
      data: [data],
    },
  });
  expect(await response.text()).toBe('loss');
  await page.goto('/env/' + eid);
  await openButton(page).click();
  const archive = historyDialog(page).locator('.js-plotly-plot');
  await expect(archive.locator('.scatterlayer path.js-line')).toHaveCount(2);
  expect(await archive.evaluate((el) => el.data[0].y)).toEqual(data.y);
  await page.keyboard.press('Escape');
  await expect(historyDialog(page)).toHaveCount(0);
  await expect.poll(() => xs(livePlot(page))).toEqual([4, 5]);
});

test('retries a failed page and dismisses history with Escape', async ({
  page,
  request,
}) => {
  const eid = 'history-retry-' + Date.now();
  await createPlot(request, eid, [1, 2, 3]);
  await page.goto('/env/' + eid);
  await page.route('**/win_data', (route) => route.fulfill({ status: 503 }), {
    times: 1,
  });
  await openButton(page).click();
  const dialog = historyDialog(page);
  await expect(dialog.getByRole('alert')).toContainText('Could not load');
  await dialog.getByRole('button', { name: 'Retry' }).click();
  await expect(dialog).toContainText('Points 1–3');
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
});

for (const recovery of ['retry', 'live update', 'append on a later page']) {
  test(`redraws a failed history chart on ${recovery}`, async ({
    page,
    request,
  }) => {
    const eid = 'history-redraw-' + Date.now();
    const earlierPage = recovery === 'append on a later page';
    const x = earlierPage
      ? Array.from({ length: 1001 }, (_, i) => i)
      : [1, 2, 3];
    await createPlot(request, eid, x);
    await page.goto('/env/' + eid);
    await livePlot(page).waitFor();
    const reads = [];
    page.on('request', (req) => {
      if (req.url().endsWith('/win_data')) reads.push(req);
    });
    await page.evaluate(() => {
      const draw = window.Plotly.newPlot;
      window.Plotly.newPlot = function (node, ...args) {
        if (node.closest('.scalar-history-chart')) {
          window.Plotly.newPlot = draw;
          return Promise.reject(new Error('First history draw failed'));
        }
        return draw.call(this, node, ...args);
      };
    });
    await openButton(page).click();
    const dialog = historyDialog(page);
    await expect(dialog.getByRole('alert')).toContainText('Could not draw');
    if (recovery === 'retry') {
      await dialog.getByRole('button', { name: 'Retry' }).click();
    } else {
      await dialog.getByRole('button', { name: 'Retry' }).focus();
      const response = await request.post('/update', {
        data: { eid, win: 'loss', append: true, data: [trace([x.at(-1) + 1])] },
      });
      expect(response.ok()).toBeTruthy();
      if (!earlierPage) await expect(dialog).toContainText('Points 1–4');
    }
    await expect(dialog.getByRole('alert')).toHaveCount(0);
    const chart = dialog.locator('.js-plotly-plot');
    await expect(chart).toBeVisible();
    const expected = recovery === 'live update' ? [...x, 4] : x.slice(0, 1000);
    await expect.poll(() => xs(chart)).toEqual(expected);
    if (earlierPage) expect(reads).toHaveLength(1);
    await page.keyboard.press('Escape');
    await expect(dialog).toHaveCount(0);
  });
}

test('cannot mistake a legacy response for the requested archive', async ({
  page,
  request,
}) => {
  const eid = 'history-legacy-' + Date.now();
  await createPlot(request, eid, [1, 2, 3]);
  await page.goto('/env/' + eid);
  await page.route('**/win_data', (route) =>
    route.fulfill({
      json: { offset: 0, points: [{ x: 7, y: 2 }], has_more: false },
    })
  );
  await openButton(page).click();
  await expect(historyDialog(page).getByRole('alert')).toContainText('reload');
  await expect(historyDialog(page).getByRole('img')).toHaveCount(0);
});

test('a disconnected viewer cannot read a replacement archive under the old plot', async ({
  page,
  request,
}) => {
  const eid = 'history-disconnect-' + Date.now();
  await createPlot(request, eid, [1, 2, 3]);
  await page.goto('/env/' + eid);
  await openButton(page).waitFor();
  await page.getByRole('button', { name: 'online', exact: true }).click();
  await expect(
    page.getByRole('button', { name: 'offline', exact: true })
  ).toBeVisible();
  await createPlot(request, eid, [4, 5, 6]);
  const response = page.waitForResponse('**/win_data');
  await openButton(page).click();
  expect((await response).status()).toBe(409);
  await expect(historyDialog(page).getByRole('alert')).toContainText('changed');
  await expect(historyDialog(page).getByRole('img')).toHaveCount(0);
});

test('a fork retains the live plot without the source archive button', async ({
  page,
  request,
}) => {
  const eid = 'history-fork-' + Date.now();
  const fork = eid + '-copy';
  await createPlot(request, eid, [1, 2, 3]);
  await page.goto('/env/' + eid);
  await openButton(page).waitFor();
  for (const [target, action] of [
    [fork, 'Fork'],
    [eid, 'Save'],
  ]) {
    await page.getByTitle('Manage Environments', { exact: true }).click();
    await page.getByLabel('Environment name').fill(target);
    const dialog = page.locator('[aria-labelledby="env-manager-title"]');
    await dialog.getByRole('button', { name: action, exact: true }).click();
    await dialog.press('Escape');
    await expect(
      page.locator(`.rc-tree-select [title="${target}"]`)
    ).toBeVisible();
    await expect.poll(() => xs(livePlot(page))).toEqual([2, 3]);
    await expect(openButton(page)).toHaveCount(0);
  }
});

test('replacing the run cancels an in-flight history request', async ({
  page,
  request,
}) => {
  const eid = 'history-replace-' + Date.now();
  await createPlot(request, eid, [1, 2, 3]);
  await page.goto('/env/' + eid);
  const intercepted = new Promise((resolve) => {
    page.route('**/win_data', resolve, { times: 1 });
  });
  await openButton(page).click();
  const stale = await intercepted;
  await expect(historyDialog(page)).toContainText('Loading history');
  await createPlot(request, eid, [4, 5, 6]);
  await expect(historyDialog(page)).toHaveCount(0);
  await expect.poll(() => stale.request().failure()).not.toBeNull();
  await openButton(page).click();
  const graph = historyDialog(page).locator('.js-plotly-plot');
  await expect.poll(() => xs(graph)).toEqual([4, 5, 6]);
});

test('text-only traces have visible and labelled archived coordinates', async ({
  page,
  request,
}) => {
  const eid = 'history-labels-' + Date.now();
  const response = await request.post('/events', {
    data: {
      eid,
      win: 'labels',
      layout: {},
      opts: { archive_history: true, max_points: 2 },
      data: [{ ...trace([1, 2, 3]), mode: 'text', text: ['a', 'b', 'c'] }],
    },
  });
  expect(await response.text()).toBe('labels');
  await page.goto('/env/' + eid);
  await openButton(page).click();
  const dialog = historyDialog(page);
  await expect(dialog.locator('.scatterlayer .point')).toHaveCount(3);
  await expect(
    dialog.getByRole('img', { name: /from \(1, 2\) to \(3, 6\)/ })
  ).toBeVisible();
});

test('ordinary rolling windows and comparisons have no history button', async ({
  page,
  request,
}) => {
  const eid = 'history-plain-' + Date.now();
  const other = eid + '-other';
  await createPlot(request, eid, [1, 2, 3], false);
  await page.goto('/env/' + eid);
  await expect(livePlot(page)).toBeVisible();
  await expect(openButton(page)).toHaveCount(0);

  await createPlot(request, other, [3, 4, 5]);
  await page.goto('/compare/' + other + '+' + eid);
  await expect(livePlot(page).first()).toBeVisible();
  await expect(openButton(page)).toHaveCount(0);
});

test('keeps axis semantics and shows a sample between gaps', async ({
  page,
  request,
}) => {
  const eid = 'history-axes-' + Date.now();
  const start = Date.UTC(2025, 0, 1);
  const data = trace(Array.from({ length: 7 }, (_, i) => start + i * 86400000));
  data.y = [1, 2, null, 10, null, 100, 200];
  const response = await request.post('/events', {
    data: {
      eid,
      win: 'loss',
      opts: { archive_history: true, max_points: 2 },
      layout: {
        xaxis: { type: 'date', title: { text: 'Day' } },
        yaxis: { type: 'log', title: { text: 'Loss' }, range: [2, 3] },
      },
      data: [data],
    },
  });
  expect(await response.text()).toBe('loss');
  await page.goto('/env/' + eid);
  await openButton(page).click();
  const archive = historyDialog(page).locator('.js-plotly-plot');
  await expect(archive.locator('.scatterlayer .point')).toHaveCount(5);
  await expect(archive.locator('.scatterlayer path.js-line')).toHaveCount(3);
  expect(
    await archive.evaluate((el) => [
      el._fullLayout.xaxis.type,
      el._fullLayout.yaxis.type,
      el._fullLayout.yaxis.autorange,
    ])
  ).toEqual(['date', 'log', true]);
  await expect(archive.locator('.xtitle')).toHaveText('Day');
  await expect(archive.locator('.ytitle')).toHaveText('Loss');
});

test('reads the axes selected by the archived trace', async ({
  page,
  request,
}) => {
  const eid = 'history-secondary-' + Date.now();
  const response = await request.post('/events', {
    data: {
      eid,
      win: 'loss',
      opts: { archive_history: true, max_points: 2 },
      data: [{ ...trace([1, 2, 3]), xaxis: 'x2', yaxis: 'y3' }],
      layout: {
        xaxis: { type: 'linear', title: { text: 'Other x' } },
        yaxis: { type: 'linear', title: { text: 'Other y' } },
        xaxis2: { type: 'date', title: { text: 'Time' } },
        yaxis3: {
          type: 'log',
          title: { text: 'Training loss' },
          range: [0, 1],
        },
      },
    },
  });
  expect(await response.text()).toBe('loss');
  await page.goto('/env/' + eid);
  await openButton(page).click();
  const chart = historyDialog(page).locator('.js-plotly-plot');
  await expect(chart.locator('.xtitle')).toHaveText('Time');
  await expect(chart.locator('.ytitle')).toHaveText('Training loss');
  expect(
    await chart.evaluate(({ _fullLayout: { xaxis, yaxis } }) => [
      xaxis.type,
      yaxis.type,
      yaxis.autorange,
    ])
  ).toEqual(['date', 'log', true]);
});

test('refreshes a partial last page when appends cross the page boundary', async ({
  page,
  request,
}) => {
  const eid = 'history-grow-' + Date.now();
  const x = Array.from({ length: 1001 }, (_, i) => i);
  await createPlot(request, eid, x.slice(0, 500));
  await page.goto('/env/' + eid);
  await openButton(page).click();
  const dialog = historyDialog(page);
  const next = dialog.getByRole('button', { name: 'Next' });
  await expect(dialog).toContainText('Points 1–500');
  await expect(next).toBeDisabled();
  const response = await request.post('/update', {
    data: { eid, win: 'loss', append: true, data: [trace(x.slice(500))] },
  });
  expect(response.ok()).toBeTruthy();
  await expect(dialog).toContainText('Points 1–1000');
  await next.click();
  await expect(dialog).toContainText('Point 1001');
  await expect
    .poll(() => xs(dialog.locator('.js-plotly-plot')))
    .toEqual([1000]);
});
