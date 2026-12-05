/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

/**
 * History panes draw `content[selected]`. The server validates slider updates,
 * but `selected` can still reach the browser unchecked -- here through an
 * uploaded dashboard, as it would from an env saved before that validation
 * existed. A value that names no frame must not crash the page: each pane
 * shows the frame `clampFrame` picks for it.
 */

const { test, expect } = require('@playwright/test');

const PANE_SEL = '.layout .react-grid-item';

// A 1x1 transparent PNG; the frames are told apart by caption, not pixels.
const PIXEL =
  'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=';

const imageFrames = (name, n) =>
  Array.from({ length: n }, (_, i) => ({
    src: PIXEL,
    caption: `${name} frame ${i}`,
  }));

const plotFrames = (name, n) =>
  Array.from({ length: n }, (_, i) => ({
    data: [{ type: 'scatter', x: [0, 1], y: [i, i] }],
    layout: {},
    caption: `${name} frame ${i}`,
  }));

const pane = (i, type, title, content, selected) => {
  const p = {
    command: 'window',
    version: 1,
    id: title,
    title,
    inflate: true,
    width: null,
    height: null,
    contentID: `${title}-content`,
    comment: '',
    type,
    content,
    show_slider: true,
    i,
  };
  if (selected !== undefined) p.selected = selected;
  return p;
};

// [pane title, type, frame count, stored selected, frame expected on screen]
const CASES = [
  ['img-fraction', 'image_history', 3, 0.5, 2],
  ['img-missing', 'image_history', 3, undefined, 2],
  ['img-too-big', 'image_history', 3, 99, 2],
  ['plot-negative', 'plot_history', 2, -1, 0],
  ['plot-fraction', 'plot_history', 2, 0.5, 1],
];

const dashboard = () => {
  const jsons = {};
  CASES.forEach(([title, type, n, selected], i) => {
    const frames =
      type === 'image_history' ? imageFrames(title, n) : plotFrames(title, n);
    jsons[title] = pane(i, type, title, frames, selected);
  });
  return { jsons, reload: {} };
};

test.describe('History pane frame selection', () => {
  test('a stored selected that names no frame still renders a frame', async ({
    page,
  }) => {
    const errors = [];
    page.on('pageerror', (err) => errors.push(err.message));

    await page.goto('/');
    await expect(page.locator('.visdom-title')).toBeVisible({ timeout: 15000 });

    await page.setInputFiles('input[type="file"]', {
      name: 'history_slider.json',
      mimeType: 'application/json',
      buffer: Buffer.from(JSON.stringify(dashboard())),
    });
    await expect(page.locator('.visdom-toast-message')).toContainText(
      /successfully loaded as/i,
      { timeout: 10000 }
    );

    for (const [title, , , , expected] of CASES) {
      const win = page.locator(PANE_SEL).filter({ hasText: title });
      await expect(win, title).toHaveCount(1, { timeout: 10000 });
      await expect(win, title).toContainText(`${title} frame ${expected}`);
    }

    expect(errors).toEqual([]);
  });
});
