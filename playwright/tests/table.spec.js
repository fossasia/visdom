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

const { runDemo } = require('../support/helpers');

test.describe('Table Pane', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/');
  });

  test('read-only table shows boolean cells', async ({ page }) => {
    await runDemo(page, 'table_readonly');

    const cells = page.locator('.layout .react-grid-item .table-cell-readonly');

    await expect(cells).toHaveText([
      'alpha',
      'true',
      'false',
      'beta',
      'false',
      'true',
    ]);
  });

  test('CSV export keeps signed numbers and quotes formulas', async ({
    page,
  }) => {
    await runDemo(page, 'table_csv');

    const downloadPromise = page.waitForEvent('download');
    await page
      .locator('.layout .react-grid-item')
      .first()
      .locator('button[title="save"]')
      .click();
    const download = await downloadPromise;

    expect(download.suggestedFilename()).toBe('visdom_table.csv');
    const csv = fs.readFileSync(await download.path(), 'utf8');
    expect(csv).toBe(
      [
        '"Run","Delta","Note"',
        '"alpha","-0.25","\'=1+1"',
        '"beta","+3","\'-1+2"',
        '"gamma","-1e-3","\'@sum"',
        '"delta","7.","\'\n=1+1"',
      ].join('\n')
    );
  });

  test('editing cells preserves scalar types and escaped strings across reload', async ({
    page,
    request,
  }) => {
    const eid = `table_types_${Date.now()}`;
    await page.goto(`/env/${eid}`);
    await expect(page.locator('text=online').first()).toBeVisible();

    const createRes = await request.post('/events', {
      data: {
        eid,
        win: 't_types',
        data: [
          {
            type: 'table',
            content: {
              headers: ['A', 'B', 'C', 'D', 'E', 'F', 'G'],
              rows: [['x', 'x', 'x', 'x', 'x', 'x', 'x']],
            },
          },
        ],
        opts: { editable: true },
      },
    });
    expect(createRes.ok()).toBe(true);

    const inputs = page.locator('.layout .react-grid-item tbody input[type="text"]');
    await expect(inputs).toHaveCount(7);

    const values = ['42', '3.5', 'true', 'false', 'null', "'42", '007'];
    for (let i = 0; i < values.length; i += 1) {
      await inputs.nth(i).fill(values[i]);
      await inputs.nth(i).press('Enter');
    }

    await expect
      .poll(async () => {
        const stateRes = await request.post('/env_state', {
          data: { eid },
        });
        const body = await stateRes.json();
        return body?.env?.jsons?.t_types?.content?.rows?.[0];
      })
      .toEqual([42, 3.5, true, false, null, '42', '007']);

    await page.reload();
    await expect(inputs).toHaveCount(7);
    await expect(inputs.nth(0)).toHaveValue('42');
    await expect(inputs.nth(1)).toHaveValue('3.5');
    await expect(inputs.nth(2)).toHaveValue('true');
    await expect(inputs.nth(3)).toHaveValue('false');
    await expect(inputs.nth(4)).toHaveValue('null');
    await expect(inputs.nth(5)).toHaveValue("'42");
    await expect(inputs.nth(6)).toHaveValue('007');
  });
});
