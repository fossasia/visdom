/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { spawn, spawnSync } = require('child_process');
const { test, expect } = require('@playwright/test');
const { getPythonExecutable } = require('../support/helpers');

const createScript = `
import sys, numpy as np, visdom
env = sys.argv[1]
viz = visdom.Visdom(port=8098, env=env, raise_exceptions=True)
for i in range(3):
    viz.line(
        X=np.arange(20, dtype=float),
        Y=np.arange(20, dtype=float) + i,
        win='pane%d' % i,
        opts=dict(title='batching %d' % i, width=360, height=280),
    )
viz.save([env])
`;

const appendScript = `
import sys, time, numpy as np, visdom
env, win = sys.argv[1], sys.argv[2]
count, gap = int(sys.argv[3]), float(sys.argv[4])
viz = visdom.Visdom(port=8098, env=env, raise_exceptions=True)
for i in range(count):
    viz.line(
        X=np.array([20.0 + i]),
        Y=np.array([20.0 + i]),
        win=win,
        update='append',
    )
    time.sleep(gap)
`;

const appendAndCloseScript = `
import sys, numpy as np, visdom
env = sys.argv[1]
viz = visdom.Visdom(port=8098, env=env, raise_exceptions=True)
for i in range(2):
    for win in ('pane0', 'pane1'):
        viz.line(X=np.array([20.0 + i]), Y=np.array([0.0]), win=win, update='append')
viz.close('pane0')
`;

const resizeScript = `
import sys, numpy as np, visdom
env, win, height = sys.argv[1], sys.argv[2], int(sys.argv[3])
viz = visdom.Visdom(port=8098, env=env, raise_exceptions=True)
viz.line(
    X=np.arange(20, dtype=float),
    Y=np.arange(20, dtype=float),
    win=win,
    opts=dict(title='batching 0', width=360, height=height),
)
`;

const captionScript = `
import sys, visdom
env, win = sys.argv[1], sys.argv[2]
start, count = int(sys.argv[3]), int(sys.argv[4])
viz = visdom.Visdom(port=8098, env=env, raise_exceptions=True)
src = (
    'data:image/gif;base64,'
    'R0lGODlhQABAAIAAAP///wAAACH5BAEAAAAALAAAAABAAEAAAAIxhI+py+0Po5y02ouz3rz7'
    'D4biSJbmiabqyrbuC8fyTNf2jef6zvf+DwwKh8Si8VgoAAA7'
)
for i in range(start, start + count):
    viz._send(
        {
            'data': [
                {
                    'content': {'src': src, 'caption': 'frame %d' % i},
                    'type': 'image',
                }
            ],
            'win': win,
            'eid': env,
            'opts': {'title': 'captioned'},
        }
    )
`;

const gridItem = '.layout .react-grid-item';

function newEnv() {
  return `batching_${Math.floor(Math.random() * 1e6)}`;
}

function runPython(script, args) {
  const result = spawnSync(getPythonExecutable(), ['-c', script, ...args], {
    encoding: 'utf-8',
  });
  expect(result.status, result.stderr).toBe(0);
}

function streamPython(script, args) {
  const child = spawn(getPythonExecutable(), ['-c', script, ...args], {
    stdio: 'ignore',
    detached: true,
  });
  child.unref();
  return child;
}

async function openThreePanes(page, env) {
  runPython(createScript, [env]);
  await page.setViewportSize({ width: 1536, height: 900 });
  await page.goto(`/env/${env}`);
  await expect(page.locator(gridItem)).toHaveCount(3);
  await page.waitForTimeout(1500);
}

function paneByTitle(page, title) {
  return page.locator('.layout .window').filter({ hasText: title });
}

function plottedPoints(page, title) {
  return paneByTitle(page, title)
    .locator('.js-plotly-plot')
    .first()
    .evaluate((el) => el.data[0].x.length);
}

function paneHeight(page, title) {
  return paneByTitle(page, title).evaluate(
    (el) => el.closest('.react-grid-item').getBoundingClientRect().height
  );
}

async function countLayoutWrites(page, env) {
  await page.evaluate((prefix) => {
    window.__layoutWrites = 0;
    const original = Storage.prototype.setItem;
    Storage.prototype.setItem = function (key, value) {
      if (String(key).startsWith(prefix)) window.__layoutWrites += 1;
      return original.call(this, key, value);
    };
  }, `${env}_`);
}

test('appending to one pane does not rewrite every pane layout', async ({
  page,
}) => {
  const env = newEnv();
  await openThreePanes(page, env);
  const before = await plottedPoints(page, 'batching 0');
  await countLayoutWrites(page, env);

  runPython(appendScript, [env, 'pane0', '6', '0.15']);
  await expect.poll(() => plottedPoints(page, 'batching 0')).toBe(before + 6);
  await page.waitForTimeout(1200);

  expect(await page.evaluate(() => window.__layoutWrites)).toBe(0);
  await expect(page.locator(gridItem)).toHaveCount(3);
});

test('repeated updates to a captioned pane do not grow it', async ({
  page,
}) => {
  const env = newEnv();
  await openThreePanes(page, env);
  runPython(captionScript, [env, 'caption0', '0', '1']);
  await expect(page.locator(gridItem)).toHaveCount(4);
  await expect(paneByTitle(page, 'captioned')).toContainText('frame 0');
  await page.waitForTimeout(1000);

  const before = await paneHeight(page, 'captioned');
  await countLayoutWrites(page, env);

  runPython(captionScript, [env, 'caption0', '1', '5']);
  await expect(paneByTitle(page, 'captioned')).toContainText('frame 5');
  await page.waitForTimeout(1200);

  expect(await paneHeight(page, 'captioned')).toBe(before);
  expect(await page.evaluate(() => window.__layoutWrites)).toBe(0);
});

test('an update that changes a pane height still rewrites the layout', async ({
  page,
}) => {
  const env = newEnv();
  await openThreePanes(page, env);
  const before = await page
    .locator(gridItem)
    .first()
    .evaluate((el) => el.getBoundingClientRect().height);

  await countLayoutWrites(page, env);
  runPython(resizeScript, [env, 'pane0', '520']);

  await expect
    .poll(() => page.evaluate(() => window.__layoutWrites))
    .toBeGreaterThan(0);
  await expect
    .poll(() =>
      page
        .locator(gridItem)
        .first()
        .evaluate((el) => el.getBoundingClientRect().height)
    )
    .toBeGreaterThan(before);
});

test('a manual resize survives a content-only update', async ({ page }) => {
  const env = newEnv();
  await openThreePanes(page, env);

  const item = page.locator(gridItem).first();
  const before = await item.boundingBox();
  const handle = await item.locator('.react-resizable-handle').boundingBox();

  await page.mouse.move(
    handle.x + handle.width / 2,
    handle.y + handle.height / 2
  );
  await page.mouse.down();
  await page.mouse.move(
    handle.x + handle.width / 2 + 220,
    handle.y + handle.height / 2 + 140,
    { steps: 10 }
  );
  await page.mouse.up();

  await expect
    .poll(() => item.evaluate((el) => el.getBoundingClientRect().width))
    .toBeGreaterThan(before.width);
  await page.waitForTimeout(800);
  const resized = await item.boundingBox();

  const points = await plottedPoints(page, 'batching 0');
  runPython(appendScript, [env, 'pane0', '3', '0.15']);
  await expect.poll(() => plottedPoints(page, 'batching 0')).toBe(points + 3);
  await page.waitForTimeout(1200);

  const after = await item.boundingBox();
  expect(Math.round(after.width)).toBe(Math.round(resized.width));
  expect(Math.round(after.height)).toBe(Math.round(resized.height));
});

test('the title filter still hides panes after an update', async ({ page }) => {
  const env = newEnv();
  await openThreePanes(page, env);

  const before = await plottedPoints(page, 'batching 0');
  runPython(appendScript, [env, 'pane0', '3', '0.15']);
  await expect.poll(() => plottedPoints(page, 'batching 0')).toBe(before + 3);

  await page.locator('[data-cy=filter]').fill('batching 1');
  await expect
    .poll(() => page.locator('.layout .hidden-window').count())
    .toBe(2);

  await page.locator('[data-cy=filter]').fill('');
  await expect
    .poll(() => page.locator('.layout .hidden-window').count())
    .toBe(0);
});

test('focus still follows a click after an update', async ({ page }) => {
  const env = newEnv();
  await openThreePanes(page, env);

  const before = await plottedPoints(page, 'batching 0');
  runPython(appendScript, [env, 'pane0', '3', '0.15']);
  await expect.poll(() => plottedPoints(page, 'batching 0')).toBe(before + 3);

  const second = paneByTitle(page, 'batching 1');
  await second.locator('.bar > div.pull-right').click();
  await expect(second).toHaveClass(/focus/);
  await expect
    .poll(() => page.locator('.layout .window.focus').count())
    .toBe(1);

  const third = paneByTitle(page, 'batching 2');
  await third.locator('.bar > div.pull-right').click();
  await expect(third).toHaveClass(/focus/);
  await expect
    .poll(() => page.locator('.layout .window.focus').count())
    .toBe(1);
  await expect(page.locator(gridItem)).toHaveCount(3);
});

test('a pane closed while updates stream stays closed', async ({ page }) => {
  const env = newEnv();
  await openThreePanes(page, env);

  const before = await plottedPoints(page, 'batching 0');
  streamPython(appendScript, [env, 'pane0', '160', '0.025']);
  await expect
    .poll(() => plottedPoints(page, 'batching 0'))
    .toBeGreaterThan(before);

  await page
    .locator(gridItem)
    .nth(2)
    .locator('.pane-close')
    .click({ force: true });

  await expect(page.locator(gridItem)).toHaveCount(2);
  const duringClose = await plottedPoints(page, 'batching 0');
  await expect
    .poll(() => plottedPoints(page, 'batching 0'))
    .toBeGreaterThan(duringClose);
  await expect(page.locator(gridItem)).toHaveCount(2);

  await page.waitForTimeout(1600);
  await expect(page.locator(gridItem)).toHaveCount(2);
});

// Keeps updates queued until releaseBatch, so that a test does not depend on
// what happens to arrive within the 100 ms before a batch is processed.
async function holdBatch(page) {
  await page.evaluate(() => {
    const original = window.setTimeout;
    const held = [];
    window.setTimeout = (callback, delay, ...args) => {
      if (delay !== 100) return original(callback, delay, ...args);
      return held.push(() => callback(...args));
    };
    window.heldBatches = () => held.length;
    window.releaseBatch = () => {
      window.setTimeout = original;
      held.forEach((run) => original(run, 0));
    };
  });
}

const batchIsHeld = (page) =>
  expect.poll(() => page.evaluate(() => window.heldBatches())).toBe(1);

const releaseBatch = (page) => page.evaluate(() => window.releaseBatch());

test('closing a pane keeps the updates queued for the others', async ({
  page,
}) => {
  const env = newEnv();
  await openThreePanes(page, env);

  const before = await plottedPoints(page, 'batching 1');
  await holdBatch(page);
  runPython(appendAndCloseScript, [env]);
  await batchIsHeld(page);
  await expect(page.locator(gridItem)).toHaveCount(2);
  await releaseBatch(page);

  await expect.poll(() => plottedPoints(page, 'batching 1')).toBe(before + 2);
  await expect(page.locator(gridItem)).toHaveCount(2);
});

test('clearing an environment also closes a pane that is still queued', async ({
  page,
  request,
}) => {
  const env = newEnv();
  await openThreePanes(page, env);

  await holdBatch(page);
  runPython(captionScript, [env, 'queued', '0', '1']);
  await batchIsHeld(page);
  await page.locator('#clear-button').click();
  await page.locator('#clear-button').click();
  await expect(page.locator(gridItem)).toHaveCount(0);
  await releaseBatch(page);

  const panes = async () => {
    const response = await request.post('/win_data', {
      data: { eid: env, win: null },
    });
    return Object.keys(await response.json());
  };
  await expect.poll(panes).toEqual([]);
  await page.waitForTimeout(500);
  await expect(page.locator(gridItem)).toHaveCount(0);
});

test('switching environments while updates stream shows the new one', async ({
  page,
}) => {
  const env = newEnv();
  runPython(createScript, [`${env}b`]);
  await openThreePanes(page, `${env}a`);

  // a different number of points tells the two environments apart
  const before = await plottedPoints(page, 'batching 0');
  runPython(appendScript, [`${env}b`, 'pane0', '5', '0']);

  await holdBatch(page);
  runPython(appendScript, [`${env}a`, 'pane0', '2', '0']);
  await batchIsHeld(page);
  await page.locator('button[title="Next Environment"]').click();
  await expect(
    page.locator('.navbar-form .rc-tree-select-selection-item')
  ).toHaveAttribute('title', `${env}b`);
  await expect(page.locator(gridItem)).toHaveCount(0);
  // let the panes of the new environment join the queue
  await page.waitForTimeout(1000);
  await releaseBatch(page);

  await expect(page.locator(gridItem)).toHaveCount(3);
  await expect.poll(() => plottedPoints(page, 'batching 0')).toBe(before + 5);
});
