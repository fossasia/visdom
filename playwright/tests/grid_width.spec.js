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

// three 470px panes fit in one row at 1536px, but only two at 1280px
const script = `
import sys, numpy as np, visdom
viz = visdom.Visdom(port=8098, env=sys.argv[1], raise_exceptions=True)
for i in range(3):
    viz.line(Y=np.arange(5), opts=dict(width=470, height=372, title=str(i)))
`;

test('initial layout uses the measured grid width', async ({ page }) => {
  const env = `gridwidth_${Math.floor(Math.random() * 1e6)}`;
  const result = spawnSync(getPythonExecutable(), ['-c', script, env], {
    encoding: 'utf-8',
  });
  expect(result.status, result.stderr).toBe(0);

  await page.setViewportSize({ width: 1536, height: 900 });
  await page.goto(`/env/${env}`);

  const panes = page.locator('.layout .react-grid-item');
  await expect(panes).toHaveCount(3);
  // let the grid settle (initial width measurement + relayout)
  await page.waitForTimeout(1000);

  const rowCount = () =>
    panes.evaluateAll(
      (els) =>
        new Set(els.map((el) => Math.round(el.getBoundingClientRect().top)))
          .size
    );
  expect(await rowCount()).toBe(1);

  // shrinking the window must repack against the new width
  await page.setViewportSize({ width: 1280, height: 900 });
  await expect.poll(rowCount).toBe(2);
});

test('zero-width resize does not poison cols to NaN', async ({
  page,
  request,
}) => {
  const pageErrors = [];
  page.on('pageerror', (err) => pageErrors.push(err));

  const env = `gridwidth_zero_${Math.floor(Math.random() * 1e6)}`;
  try {
    const result = spawnSync(getPythonExecutable(), ['-c', script, env], {
      encoding: 'utf-8',
    });
    expect(result.status, result.stderr).toBe(0);

    await page.setViewportSize({ width: 1536, height: 900 });
    await page.goto(`/env/${env}`);

    const panes = page.locator('.layout .react-grid-item');
    await expect(panes).toHaveCount(3);

    const rowCount = () =>
      panes.evaluateAll(
        (els) =>
          new Set(els.map((el) => Math.round(el.getBoundingClientRect().top)))
            .size
      );
    await expect.poll(rowCount).toBe(1);

    // collapse the app container to 0px and let the resize debounce complete
    await page.evaluate(() => {
      document.getElementById('app').style.display = 'none';
      window.dispatchEvent(new Event('resize'));
    });
    await page.waitForTimeout(350);

    // restore at a narrower width; cols must stay valid (not NaN) and repack
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.evaluate(() => {
      document.getElementById('app').style.display = '';
      window.dispatchEvent(new Event('resize'));
    });
    await expect.poll(rowCount).toBe(2);

    const transforms = await panes.evaluateAll((els) =>
      els.map((el) => ({
        width: el.getBoundingClientRect().width,
        inlineTransform: el.style.transform,
        computedTransform: getComputedStyle(el).transform,
      }))
    );
    for (const item of transforms) {
      expect(Number.isFinite(item.width) && item.width > 0).toBe(true);
      expect(item.inlineTransform).not.toContain('NaN');
      expect(item.computedTransform).not.toBe('none');
    }
    expect(pageErrors).toEqual([]);
  } finally {
    await request.post('/delete_env', { data: { eid: env } });
  }
});

test('rapid resize events debounce until after resizing stops', async ({
  page,
  request,
}) => {
  const env = `gridwidth_debounce_${Math.floor(Math.random() * 1e6)}`;
  try {
    const result = spawnSync(getPythonExecutable(), ['-c', script, env], {
      encoding: 'utf-8',
    });
    expect(result.status, result.stderr).toBe(0);

    await page.setViewportSize({ width: 1536, height: 900 });
    await page.goto(`/env/${env}`);

    const panes = page.locator('.layout .react-grid-item');
    await expect(panes).toHaveCount(3);

    const rowCount = () =>
      panes.evaluateAll(
        (els) =>
          new Set(els.map((el) => Math.round(el.getBoundingClientRect().top)))
            .size
      );
    await expect.poll(rowCount).toBe(1);

    // shrink the app width and keep firing resize events every 50ms for 400ms;
    // a working 200ms debounce must not repack before the burst ends
    const rowsDuringBurst = await page.evaluate(
      () =>
        new Promise((resolve) => {
          const app = document.getElementById('app');
          app.style.width = '1280px';
          window.dispatchEvent(new Event('resize'));
          let count = 0;
          const interval = setInterval(() => {
            count += 1;
            window.dispatchEvent(new Event('resize'));
            if (count >= 8) {
              clearInterval(interval);
              const els = Array.from(
                document.querySelectorAll('.layout .react-grid-item')
              );
              resolve(
                new Set(
                  els.map((el) => Math.round(el.getBoundingClientRect().top))
                ).size
              );
            }
          }, 50);
        })
    );
    expect(rowsDuringBurst).toBe(1);

    // once resize events stop, the debounced relayout repacks into 2 rows
    await expect.poll(rowCount).toBe(2);
  } finally {
    await request.post('/delete_env', { data: { eid: env } });
  }
});
