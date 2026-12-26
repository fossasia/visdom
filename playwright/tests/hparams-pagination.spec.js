/**
 * SPDX-License-Identifier: Apache-2.0
 * https://www.apache.org/licenses/LICENSE-2.0
 */

const { test, expect } = require('@playwright/test');

async function post(request, path, data) {
  const response = await request.post('/experiments/' + path, { data });
  expect(response.ok()).toBeTruthy();
}

test('hparams keeps rows during loading and retries a failed page', async ({
  page,
  request,
}) => {
  const eid = 'hp-pages-' + Date.now();
  const ids = [eid + '-b', eid + '-a', eid + '-c'];
  const win = 'runs';
  try {
    for (const id of ids) {
      await post(request, 'log', { eid: id, name: id, params: { epochs: 5 } });
    }
    await post(request, 'hparams', {
      eid,
      win,
      env_ids: ids,
      limit: 2,
      opts: { width: 900, height: 520 },
    });
    await page.goto('/env/' + eid);
    const pane = page.locator('.content-hparams');
    const next = pane.getByRole('button', { name: 'Next', exact: true });
    const previous = pane.getByRole('button', {
      name: 'Previous',
      exact: true,
    });
    const rows = pane.locator('tbody tr');
    await expect(pane).toContainText('1–2 of 3 runs', { timeout: 15000 });
    await expect(pane).toContainText('compare and export use this page only');
    await expect(rows).toHaveCount(2);
    await expect(rows.first()).toContainText(ids[0]);
    await expect(pane.locator('.hparams-sortby')).toContainText('none');
    await expect(previous).toBeDisabled();

    let release;
    const held = new Promise((resolve) => {
      release = resolve;
    });
    const endpoint = '**/experiments/hparams/page';
    await page.route(endpoint, async (route) => {
      await held;
      await route.fulfill({ status: 503, body: 'Unavailable' });
    });
    try {
      await next.click();
      await expect(pane).toContainText('Loading runs…');
      await expect(next).toBeDisabled();
      await expect(rows).toHaveCount(2);
    } finally {
      release();
    }
    await expect(pane.getByRole('alert')).toContainText('Could not load runs');
    await expect(rows.first()).toContainText(ids[0]);
    await page.unroute(endpoint);
    await pane.getByRole('button', { name: 'Retry' }).click();
    await expect(pane).toContainText('3–3 of 3 runs');
    await expect(rows).toHaveCount(1);
    await expect(rows.first()).toContainText(ids[2]);
    await expect(next).toBeDisabled();
    await previous.click();
    await expect(rows.first()).toContainText(ids[0]);
    await expect(pane.getByRole('alert')).toHaveCount(0);

    await post(request, 'hparams/update', { eid, win, limit: 3 });
    await expect(rows).toHaveCount(3);
    await expect(next).toHaveCount(0);
    await expect(previous).toHaveCount(0);
  } finally {
    for (const id of [eid, ...ids]) {
      await request.post('/delete_env', { data: { eid: id } });
    }
  }
});

test('Next crosses 10,000 and Previous restores the page', async ({
  page,
  request,
}) => {
  const eid = 'hp-deep-' + Date.now();
  const content = (offset) => ({
    records: [{ env_id: 'run-' + offset }],
    page: { offset, limit: 1, total: 10001 },
  });
  // Start at the boundary without logging ten thousand runs in the browser.
  const response = await request.post('/events', {
    data: {
      eid,
      win: 'runs',
      data: [{ type: 'hparams', content: content(9999) }],
      opts: { width: 900, height: 520 },
    },
  });
  expect(response.ok()).toBeTruthy();
  try {
    await page.route('**/experiments/hparams/page', (route) =>
      route.fulfill({ json: content(route.request().postDataJSON().offset) })
    );
    await page.goto('/env/' + eid);
    const pane = page.locator('.content-hparams');
    const next = pane.getByRole('button', { name: 'Next', exact: true });
    const row = pane.locator('.hparams-run-name');
    await expect(row).toHaveText('run-9999', { timeout: 15000 });
    await next.click();
    await expect(row).toHaveText('run-10000');
    await expect(next).toBeDisabled();
    await pane.getByRole('button', { name: 'Previous', exact: true }).click();
    await expect(row).toHaveText('run-9999');
  } finally {
    await request.post('/delete_env', { data: { eid } });
  }
});

test('query sorting agrees across pages and small dashboards', async ({
  page,
  request,
}) => {
  const eid = 'hp-sort-' + Date.now();
  const win = 'runs';
  const scores = [undefined, '10', 2, 5];
  const ids = scores.map((_, i) => eid + '-' + i);
  try {
    for (const [i, score] of scores.entries()) {
      await post(request, 'log', {
        eid: ids[i],
        params: { batch: eid, score },
      });
    }
    await post(request, 'hparams', {
      eid,
      win,
      query: `batch = "${eid}"`,
      limit: 3,
      opts: { width: 900, height: 520 },
    });
    await page.goto('/env/' + eid);
    const pane = page.locator('.content-hparams');
    const names = pane.locator('.hparams-run-name');
    const sort = pane.locator('.hparams-sortby');
    const score = pane.getByTitle('Sort by score', { exact: true });
    await expect(sort).toContainText('Newest first', { timeout: 15000 });
    await score.click();
    await expect(names).toHaveText([ids[2], ids[3], ids[1]]);
    await score.click();
    await expect(names).toHaveText([ids[3], ids[2], ids[1]]);
    await pane.getByRole('button', { name: 'Next', exact: true }).click();
    await expect(names).toHaveText([ids[0]]);
    await expect(score).toHaveCount(0);
    await expect(sort).toContainText('score');
    await sort.getByRole('button', { name: /Sorted descending/ }).click();
    await expect(sort).toContainText('Newest first');
    await expect(pane).toContainText('1–3 of 4 runs');

    // Stall only the first sort. The second click aborts it and must request
    // descending order while the visible rows still show the default order.
    const endpoint = '**/experiments/hparams/page';
    await page.route(endpoint, () => {}, { times: 1 });
    const stalled = page.waitForRequest(endpoint);
    await score.click();
    expect((await stalled).postDataJSON().descending).toBe(false);
    await expect(pane).toContainText('Loading runs…');
    await expect(sort).toContainText('Newest first');
    await score.click();
    await expect(
      sort.getByRole('button', { name: /Sorted descending/ })
    ).toBeVisible();

    await post(request, 'hparams/update', { eid, win, limit: 4 });
    await expect(names).toHaveCount(4);
    await score.click();
    await expect(names).toHaveText([ids[2], ids[3], ids[1], ids[0]]);
    await score.click();
    await expect(names).toHaveText([ids[3], ids[2], ids[1], ids[0]]);
  } finally {
    for (const id of [eid, ...ids]) {
      await request.post('/delete_env', { data: { eid: id } });
    }
  }
});
