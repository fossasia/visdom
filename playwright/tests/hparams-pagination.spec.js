/**
 * SPDX-License-Identifier: Apache-2.0
 * https://www.apache.org/licenses/LICENSE-2.0
 */

const { test, expect } = require('@playwright/test');

test('hparams keeps rows during loading and retries a failed page', async ({
  page,
  request,
}) => {
  const eid = 'hp-pages-' + Date.now();
  const ids = [eid + '-b', eid + '-a', eid + '-c'];
  const win = 'runs';
  const post = async (path, data) => {
    const response = await request.post('/experiments/' + path, { data });
    expect(response.ok()).toBeTruthy();
  };
  try {
    for (const id of ids) {
      await post('log', { eid: id, name: id, params: { epochs: 5 } });
    }
    await post('hparams', {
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
    await expect(pane).toContainText('1–2 of 3 runs');
    await expect(pane).toContainText('compare and export use this page only');
    await expect(rows).toHaveCount(2);
    await expect(rows.first()).toContainText(ids[0]);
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

    await post('hparams/update', { eid, win, limit: 3 });
    await expect(rows).toHaveCount(3);
    await expect(next).toHaveCount(0);
    await expect(previous).toHaveCount(0);
  } finally {
    for (const id of [eid, ...ids]) {
      await request.post('/delete_env', { data: { eid: id } });
    }
  }
});
