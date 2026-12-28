/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { spawnSync } = require('child_process');
const fs = require('fs');
const { test, expect } = require('@playwright/test');
const {
  closeEnvs,
  getPythonExecutable,
  openEnv,
} = require('../support/helpers');

test('exports every metric observation for selected runs', async ({ page }) => {
  const prefix = 'history_' + Date.now();
  const ids = [prefix + '_a', prefix + '_b'];
  const code = `
from visdom import Visdom
v = Visdom(port=8098, use_incoming_socket=False)
ids = ${JSON.stringify(ids)}
for eid in ids:
    v.experiment(name=eid, env=eid)
    v.log_metrics({'loss': 0.8}, step=1, env=eid)
    v.log_metrics({'loss': 0.4, 'accuracy': 0.9}, step=2, env=eid)
v.hparams(env_ids=ids, env='${prefix}')
`;
  const result = spawnSync(getPythonExecutable(), ['-c', code], {
    encoding: 'utf8',
  });
  if (result.status !== 0) throw new Error(result.stderr || result.stdout);
  await page.goto('/');
  await closeEnvs(page);
  await openEnv(page, prefix);
  const button = page.getByRole('button', { name: 'History CSV' });
  await expect(button).toBeEnabled();
  const downloadPromise = page.waitForEvent('download');
  await button.click();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toBe('visdom_metric_history.csv');
  const csv = fs.readFileSync(await download.path(), 'utf8');
  const rows = csv.split('\r\n');
  expect(rows[0]).toBe('env_id,run,metric,step,value,timestamp');
  expect(rows).toHaveLength(7);
  for (const id of ids) {
    expect(
      rows.some((row) => row.startsWith(`${id},${id},loss,1,0.8,`))
    ).toBeTruthy();
    expect(
      rows.some((row) => row.startsWith(`${id},${id},loss,2,0.4,`))
    ).toBeTruthy();
  }
  const selected = page.getByRole('checkbox', { name: 'Select ' + ids[0] });
  await selected.check();
  const selectedDownload = page.waitForEvent('download');
  await button.click();
  const selectedCsv = fs.readFileSync(
    await (await selectedDownload).path(),
    'utf8'
  );
  expect(selectedCsv.split('\r\n')).toHaveLength(4);
  expect(selectedCsv).not.toContain(ids[1]);
  const search = page.getByRole('textbox', { name: 'Search runs' });
  await search.fill(ids[1]);
  await expect(selected).toHaveCount(0);
  await expect(button).toBeDisabled();
  await expect(
    page.getByRole('button', { name: 'CSV', exact: true })
  ).toBeDisabled();
  await search.clear();
  await selected.uncheck();
  await page.route('**/experiments/compare', (route) =>
    route.fulfill({
      json: {
        experiments: ids.map((id) => ({
          env_id: id,
          name: '\n=SUM(1,2)',
          metrics: [
            { key: 'loss,"quoted"', value: 0.5 },
            { key: '+' + '1'.repeat(20000) + 'x', value: -1.25 },
          ],
        })),
      },
    })
  );
  const escapedDownload = page.waitForEvent('download');
  await button.click();
  const escaped = fs.readFileSync(await (await escapedDownload).path(), 'utf8');
  expect(escaped).toContain('"\'\n=SUM(1,2)"');
  expect(escaped).toContain('"loss,""quoted""",,0.5,');
  expect(escaped).toContain('"\'+' + '1'.repeat(20000) + 'x"');
  expect(escaped).toContain(',-1.25,');
  await page.unroute('**/experiments/compare');
  await page.route('**/experiments/compare', (route) =>
    route.fulfill({ status: 500 })
  );
  await button.click();
  await expect(page.getByRole('alert')).toContainText(
    'Could not load metric history'
  );
  await page.unroute('**/experiments/compare');
  await page.route('**/experiments/compare', (route) =>
    route.fulfill({
      json: {
        experiments: [
          {
            env_id: ids[0],
            metrics: Array(100001).fill({ key: 'loss', value: 1 }),
          },
          { env_id: ids[1], metrics: [] },
        ],
      },
    })
  );
  const largeDownloadPromise = page.waitForEvent('download');
  await button.click();
  const largeDownload = await largeDownloadPromise;
  const largeCsv = fs.readFileSync(await largeDownload.path(), 'utf8');
  expect(largeCsv.split('\r\n')).toHaveLength(100002);
  await page.unroute('**/experiments/compare');
  await page.clock.install();
  await page.route('**/experiments/compare', () => {});
  await button.click();
  await expect(
    page.getByRole('button', { name: 'Loading history…' })
  ).toBeVisible();
  await page.clock.fastForward(31000);
  await expect(page.getByRole('alert')).toContainText('timed out');
  await expect(button).toBeEnabled();
});
