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

test('closing a pane also closes it in other tabs', async ({
  page,
  context,
}) => {
  const env = `closepane_${Math.floor(Math.random() * 1e6)}`;
  run(env, 'draw()');
  const other = await context.newPage();
  for (const tab of [page, other]) {
    await tab.goto(`/env/${env}`);
    await expect(tab.locator('.layout .window')).toHaveCount(4);
  }

  await page
    .locator('.layout .window')
    .first()
    .locator('button[title="close"]')
    .click();

  await expect(page.locator('.layout .window')).toHaveCount(3);
  await expect(other.locator('.layout .window')).toHaveCount(3);

  await other.locator('button[title="Undo Close"]').click();
  await expect(page.locator('.layout .window')).toHaveCount(4);
  await expect(other.locator('.layout .window')).toHaveCount(4);
});

test('closing a pane also closes it for a viewer', async ({
  page,
  context,
}) => {
  const env = `closepane_${Math.floor(Math.random() * 1e6)}`;
  run(env, 'draw()');
  const viewer = await context.newPage();
  // register this tab as read-only, as the server does for a viewer
  await viewer.addInitScript(() => {
    const parse = JSON.parse;
    JSON.parse = (...args) => {
      const message = parse(...args);
      if (message?.command === 'register') message.readonly = true;
      return message;
    };
  });
  for (const tab of [page, viewer]) {
    await tab.goto(`/env/${env}`);
    await expect(tab.locator('.layout .window')).toHaveCount(4);
  }

  // the viewer itself still can't close a pane
  const close = '.layout .window button[title="close"]';
  await viewer.locator(close).first().click();
  await expect(viewer.locator('.layout .window')).toHaveCount(4);

  await page.locator(close).first().click();
  await expect(page.locator('.layout .window')).toHaveCount(3);
  await expect(viewer.locator('.layout .window')).toHaveCount(3);
});
