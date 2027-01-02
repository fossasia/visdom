/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');

test.describe('Saving over another environment', () => {
  const suffix = Math.floor(Math.random() * 1e6);
  const source = `replace_source_${suffix}`;
  const target = `replace_target_${suffix}`;

  async function addPane(request, eid, win) {
    const response = await request.post('/events', {
      data: {
        eid,
        win,
        opts: { title: win },
        data: [{ type: 'text', content: `${win} of ${eid}` }],
      },
    });
    expect(response.ok()).toBe(true);
  }

  async function panesOf(request, eid) {
    const response = await request.post('/win_data', {
      data: { eid, win: null },
    });
    return Object.keys(JSON.parse(await response.text()));
  }

  test.beforeEach(async ({ page, request }) => {
    await addPane(request, source, 'new');
    await addPane(request, target, 'old');
    await page.goto(`/env/${source}`);
    await expect(page.getByText(`new of ${source}`)).toBeVisible();
    await page.getByTitle('Manage Environments').click();
  });

  test.afterEach(async ({ request }) => {
    for (const eid of [source, target]) {
      await request.post('/delete_env', { data: { eid } });
    }
  });

  // The server turns each of these into the name of the existing environment.
  for (const [label, typed] of [
    ['its exact name', target],
    ['spaces around the name', ` ${target} `],
    ['a slash in the name', target.replace('_', '/')],
  ]) {
    test(`asks first when given ${label}`, async ({ page, request }) => {
      const dialog = page.getByRole('dialog');
      await dialog.getByLabel('Environment name').fill(typed);
      await dialog
        .getByRole('button', { name: 'Replace', exact: true })
        .click();
      await expect(dialog.getByRole('alert')).toContainText(
        `"${target}" already exists`
      );

      await dialog.getByRole('button', { name: 'Cancel' }).click();
      await expect(dialog.getByRole('alert')).toHaveCount(0);
      expect(await panesOf(request, target)).toEqual(['old']);

      await dialog
        .getByRole('button', { name: 'Replace', exact: true })
        .click();
      await dialog.getByRole('button', { name: 'Replace environment' }).click();
      await expect.poll(() => panesOf(request, target)).toEqual(['new']);
      expect(await panesOf(request, source)).toEqual(['new']);
    });
  }

  test('changing the name withdraws the question', async ({ page }) => {
    const dialog = page.getByRole('dialog');
    const name = dialog.getByLabel('Environment name');
    await name.fill(target);
    await dialog.getByRole('button', { name: 'Replace', exact: true }).click();
    await expect(dialog.getByRole('alert')).toBeVisible();
    await name.fill(`${target}_copy`);
    await expect(dialog.getByRole('alert')).toHaveCount(0);
    await expect(dialog.getByRole('button', { name: 'Fork' })).toBeEnabled();

    await name.fill(target);
    await expect(
      dialog.getByRole('button', { name: 'Replace', exact: true })
    ).toBeEnabled();
    await expect(dialog.getByRole('alert')).toHaveCount(0);
  });
});
