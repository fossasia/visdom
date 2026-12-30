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
const {
  closeEnvs,
  getPythonExecutable,
  openEnv,
} = require('../support/helpers');

const script = `
import sys, visdom
viz = visdom.Visdom(port=8098, env=sys.argv[1], raise_exceptions=True)
for name in ('one', 'two', 'three'):
    viz.text(name, win=name, opts=dict(title=name, width=250, height=200))
`;

function createPanes(env) {
  const result = spawnSync(getPythonExecutable(), ['-c', script, env], {
    encoding: 'utf-8',
  });
  expect(result.status, result.stderr).toBe(0);
}

const panes = (page) => page.locator('.layout .react-grid-item');

const pane = (page, name) => panes(page).filter({ hasText: name });

async function openPanes(page, env) {
  await page.goto(`/env/${env}`);
  await expect(panes(page)).toHaveCount(3);
  // let the grid settle (initial width measurement + relayout)
  await page.waitForTimeout(1000);
}

const paneBoxes = async (page) => {
  const boxes = {};
  for (const name of ['one', 'two', 'three']) {
    const box = await pane(page, name).boundingBox();
    boxes[name] = [box.x, box.y, box.width, box.height].map(Math.round);
  }
  return boxes;
};

async function dragMouse(page, locator, deltaX, deltaY) {
  const box = await locator.boundingBox();
  const startX = box.x + box.width / 2;
  const startY = box.y + box.height / 2;
  await page.mouse.move(startX, startY);
  await page.mouse.down();
  await page.mouse.move(startX + deltaX, startY + deltaY, { steps: 16 });
  await page.mouse.up();
  // wait out the drop animation and the delayed localStorage write
  await page.waitForTimeout(800);
}

async function saveEnv(page) {
  await page.locator('button[title="Manage Environments"]').click();
  const modal = page.locator(
    '[role="dialog"][aria-labelledby="env-manager-title"]'
  );
  await modal.getByRole('button', { name: 'Save', exact: true }).click();
  await modal.press('Escape');
  await expect(modal).toHaveCount(0);
}

const resizeHandle = (page, name) =>
  pane(page, name).locator('.react-resizable-handle').first();

test.describe('Saved pane layout', () => {
  let env, otherPage;

  test.beforeEach(async ({ page, browser }) => {
    env = `savedlayout_${Math.floor(Math.random() * 1e6)}`;
    createPanes(env);

    await openPanes(page, env);
    const initial = await paneBoxes(page);

    // a second browser that has already seen the default layout
    const context = await browser.newContext({
      viewport: page.viewportSize(),
    });
    otherPage = await context.newPage();
    await openPanes(otherPage, env);

    await dragMouse(page, pane(page, 'three').locator('.bar'), -520, 0);
    await dragMouse(page, resizeHandle(page, 'two'), 60, 45);
    expect(await paneBoxes(page)).not.toEqual(initial);
    await saveEnv(page);
  });

  test.afterEach(async () => {
    await otherPage.context().close();
  });

  test('is restored in a new browser', async ({ page, browser }) => {
    const context = await browser.newContext({
      viewport: page.viewportSize(),
    });
    const newPage = await context.newPage();
    await openPanes(newPage, env);
    expect(await paneBoxes(newPage)).toEqual(await paneBoxes(page));
    await context.close();
  });

  test('replaces an older layout in another browser', async ({ page }) => {
    await openPanes(otherPage, env);
    expect(await paneBoxes(otherPage)).toEqual(await paneBoxes(page));

    // and again for a layout saved after that
    await dragMouse(page, pane(page, 'three').locator('.bar'), 640, 0);
    await saveEnv(page);
    await openPanes(otherPage, env);
    expect(await paneBoxes(otherPage)).toEqual(await paneBoxes(page));
  });

  test('is applied to an open tab that reconnects', async ({ page }) => {
    const saved = await paneBoxes(page);
    expect(await paneBoxes(otherPage)).not.toEqual(saved);

    await otherPage.getByRole('button', { name: 'online' }).click();
    await otherPage.getByRole('button', { name: 'offline' }).click();
    await expect.poll(() => paneBoxes(otherPage)).toEqual(saved);

    // the next change must not store the old layout again
    await dragMouse(otherPage, resizeHandle(otherPage, 'one'), 60, 45);
    const { two, three } = await paneBoxes(otherPage);
    await openPanes(otherPage, env);
    expect(await paneBoxes(otherPage)).toMatchObject({ two, three });
    expect(two.slice(2)).toEqual(saved.two.slice(2));
  });

  test('keeps unsaved moves in a tab that reconnects', async ({ page }) => {
    await dragMouse(page, pane(page, 'three').locator('.bar'), 640, 0);
    await dragMouse(page, pane(page, 'one').locator('.bar'), 640, 260);
    const moved = await paneBoxes(page);

    await page.getByRole('button', { name: 'online' }).click();
    await page.getByRole('button', { name: 'offline' }).click();
    await page.waitForTimeout(1000);
    expect(await paneBoxes(page)).toEqual(moved);

    await openPanes(page, env);
    expect(await paneBoxes(page)).toEqual(moved);
  });

  test('does not undo later unsaved moves', async ({ page }) => {
    const saved = await paneBoxes(page);
    await dragMouse(page, resizeHandle(page, 'three'), 40, 30);
    await dragMouse(page, pane(page, 'three').locator('.bar'), 640, 0);
    const moved = await paneBoxes(page);
    expect(moved).not.toEqual(saved);

    await openPanes(page, env);
    expect(await paneBoxes(page)).toEqual(moved);
  });

  test('is not changed by a resize in another browser', async ({ page }) => {
    await openPanes(otherPage, env);
    const saved = await paneBoxes(otherPage);
    await dragMouse(otherPage, resizeHandle(otherPage, 'one'), 60, 45);
    await resizeHandle(otherPage, 'two').dblclick();
    await otherPage.waitForTimeout(800);
    const resized = await paneBoxes(otherPage);
    expect(resized.one).not.toEqual(saved.one);
    expect(resized.two).not.toEqual(saved.two);

    await dragMouse(page, pane(page, 'three').locator('.bar'), 640, 0);
    const moved = await paneBoxes(page);
    await openPanes(page, env);
    expect(await paneBoxes(page)).toEqual(moved);

    // the other browser still has its own sizes
    await openPanes(otherPage, env);
    const kept = await paneBoxes(otherPage);
    for (const name of ['one', 'two']) {
      expect(kept[name].slice(2)).toEqual(resized[name].slice(2));
    }
  });

  test('is not applied to another environment', async ({ page }, testInfo) => {
    test.skip(
      testInfo.config.metadata.transport === 'polling',
      'delays messages on the WebSocket'
    );
    const otherEnv = `${env}other`;
    createPanes(otherEnv);

    let held = null;
    await page.routeWebSocket(/socket/, (ws) => {
      const server = ws.connectToServer();
      server.onMessage((message) => {
        if (held) held.push(() => ws.send(message));
        else ws.send(message);
      });
    });
    await openPanes(page, otherEnv);
    const initial = await paneBoxes(page);

    // the saved env's messages only arrive after switching back from it
    held = [];
    await closeEnvs(page);
    await openEnv(page, env);
    await closeEnvs(page);
    await openEnv(page, otherEnv);
    await page.waitForTimeout(500);
    const late = held;
    held = null;
    late.forEach((send) => send());

    await openPanes(page, otherEnv);
    expect(await paneBoxes(page)).toEqual(initial);
  });
});
