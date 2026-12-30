/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { spawnSync } = require('child_process');
const { test, expect } = require('@playwright/test');
const { getPythonExecutable } = require('../support/helpers');

const script = `
import json, sys, time, visdom
viz = visdom.Visdom(port=8098, env=sys.argv[1], raise_exceptions=True)
wins = ['one', 'two', 'three', 'four']

def draw():
    for win in wins:
        viz.text(win, win=win, opts=dict(title=win))
`;

function run(env, code) {
  const result = spawnSync(getPythonExecutable(), ['-c', script + code, env], {
    encoding: 'utf-8',
  });
  expect(result.status, result.stderr).toBe(0);
  return result.stdout.trim();
}

test.describe('Closing panes from a script', () => {
  let env;

  test.beforeEach(async ({ page }) => {
    env = `closepane_${Math.floor(Math.random() * 1e6)}`;
    run(env, 'draw()');
    await page.goto(`/env/${env}`);
    await expect(page.locator('.layout .window')).toHaveCount(4);
  });

  test('keeps panes that are drawn again right away', async ({ page }) => {
    // the browser has to answer between two draws, so give it a few chances
    const lost = run(
      env,
      `
lost = 0
for _ in range(8):
    viz.close()
    draw()
    time.sleep(0.7)
    lost += len(wins) - len(json.loads(viz.get_window_data()))
print(lost)
`
    );
    expect(lost).toBe('0');
    await expect(page.locator('.layout .window')).toHaveCount(4);
  });

  test('updates the page and can be undone', async ({ page }) => {
    const undo = page.locator('button[title="Undo Close"]');
    await expect(undo).toBeDisabled();

    run(env, "viz.close('two')");
    await expect(page.locator('.layout .window')).toHaveCount(3);

    await undo.click();
    await expect(page.locator('.layout .window')).toHaveCount(4);
  });
});

test.describe('Deleting an env from a script', () => {
  test('clears its panes and shows the env drawn again', async ({ page }) => {
    const env = `deleteenv_${Math.floor(Math.random() * 1e6)}`;
    const panes = page.locator('.layout .window');
    try {
      run(
        env,
        "viz.text('epoch 1 result', win='old_win', opts={'title': 'OLD run'})"
      );
      await page.goto(`/env/${env}`);
      await expect(panes).toHaveCount(1);
      await expect(panes.locator('.bar')).toContainText('OLD run');

      run(env, 'viz.delete_env(sys.argv[1])');
      await expect(panes).toHaveCount(0);

      run(
        env,
        "viz.text('fresh run', win='new_win', opts={'title': 'NEW run'})"
      );
      await expect(panes).toHaveCount(1);
      await expect(panes.locator('.bar')).toContainText('NEW run');
      await expect(page.getByText('OLD run')).toHaveCount(0);
    } finally {
      run(env, 'viz.delete_env(sys.argv[1])');
    }
  });

  test('clears a compared env and merges it again when redrawn', async ({
    page,
  }) => {
    const id = Math.floor(Math.random() * 1e6);
    const [envA, envB] = [`cmpa${id}`, `cmpb${id}`];
    const plot = (y) =>
      `viz.line(X=[1, 2, 3], Y=${y}, win='loss', ` +
      "opts={'title': 'loss', 'legend': ['train']})";
    const panes = page.locator('.layout .window');
    const merged = page.locator('.layout .window', {
      has: page.locator('.bar', { hasText: 'loss' }),
    });
    const mergedYs = () =>
      merged
        .locator('.plotly-graph-div')
        .evaluate((el) => el.data.map((t) => JSON.stringify(t.y)).sort());
    try {
      run(envA, plot('[1, 2, 3]'));
      run(envB, plot('[3, 2, 1]'));
      await page.goto(`/compare/${envA}+${envB}`);
      await expect(merged).toHaveCount(1);
      await expect.poll(mergedYs).toEqual(['[1,2,3]', '[3,2,1]']);

      run(envB, 'viz.delete_env(sys.argv[1])');
      // only the compare legend is left: nothing is shared by two envs now
      await expect(merged).toHaveCount(0);
      await expect(panes).toHaveCount(1);

      run(envB, plot('[5, 5, 5]'));
      await expect(merged).toHaveCount(1);
      await expect.poll(mergedYs).toEqual(['[1,2,3]', '[5,5,5]']);
    } finally {
      run(envA, `viz.delete_env('${envA}'); viz.delete_env('${envB}')`);
    }
  });
});
