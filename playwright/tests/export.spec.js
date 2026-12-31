/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const crypto = require('crypto');
const { test, expect } = require('@playwright/test');
const { runDemo, closeEnvs } = require('../support/helpers');

const EXPORT_BUTTON = 'button[aria-label="Export as HTML"]';

async function stubBlobCapture(page) {
  await page.evaluate(() => {
    window.__exportedBlob = null;
    const original = URL.createObjectURL.bind(URL);
    URL.createObjectURL = (blob) => {
      window.__exportedBlob = blob;
      return 'blob:fake-url-for-testing';
    };
    window.__restoreCreateObjectURL = () => {
      URL.createObjectURL = original;
    };
  });
}

async function readCapturedHtml(page) {
  return page.evaluate(async () => {
    if (!window.__exportedBlob) {
      throw new Error('__exportedBlob was not set — export did not fire');
    }
    return window.__exportedBlob.text();
  });
}

test.describe('Test Export Env as HTML', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/');
    await expect(page.getByText('online').first()).toBeVisible();
  });

  test('export button is disabled when no env is open', async ({ page }) => {
    await expect(page.locator('.rc-tree-select-clear')).toBeVisible();
    await closeEnvs(page);
    await expect(page.locator(EXPORT_BUTTON)).toBeDisabled();
  });

  test('downloads a valid HTML file when panes are available', async ({
    page,
  }) => {
    const env = `export_test_${Math.floor(Math.random() * 1e6)}`;
    await runDemo(page, 'text_basic', { env });
    await expect(page.locator('.layout .window')).toHaveCount(1);

    await stubBlobCapture(page);
    const exportBtn = page.locator(EXPORT_BUTTON);
    await expect(exportBtn).toBeEnabled();
    await exportBtn.click();

    const html = await readCapturedHtml(page);
    expect(html).toContain('<!DOCTYPE html>');
    expect(html).toContain('id="board"');
    expect(html).toContain('plotly');
    expect(html).toContain('const DATA =');
    expect(html).toContain('const IDS  =');
    expect(html).toContain(env);
  });

  test('exported HTML contains pane data for plot', async ({ page }) => {
    const env = `export_content_${Math.floor(Math.random() * 1e6)}`;
    await runDemo(page, 'plot_line_basic', { env });
    await expect(page.locator('.layout .window')).toHaveCount(1);

    await stubBlobCapture(page);
    await page.locator(EXPORT_BUTTON).click();

    const html = await readCapturedHtml(page);
    expect(html).toContain('"type"');
    expect(html).toContain('"data"');
    expect(html).toContain(env);
  });

  test('exported HTML renders embeddings pane in Visdom content.data format', async ({
    page,
    context,
    request,
  }) => {
    const env = `export_embeddings_${crypto.randomUUID()}`;
    const posted = await request.post('/events', {
      data: {
        eid: env,
        win: 'emb-export',
        opts: { title: 'Embeddings export', width: 800, height: 280 },
        data: [
          {
            type: 'embeddings',
            content: {
              data: [
                {
                  position: [-0.5, 0.25],
                  group: 0,
                  name: 'Entity 0',
                  label: '<b>cat</b>',
                  idx: 0,
                },
                {
                  position: [-0.25, 0.5],
                  group: 0,
                  name: 'Entity 1',
                  label: '<b>cat</b>',
                  idx: 1,
                },
                {
                  position: [0.5, -0.25],
                  group: 1,
                  name: 'A & "B"',
                  label: 'dog & wolf',
                  idx: 2,
                },
                {
                  position: [0.75, -0.5],
                  group: 1,
                  idx: 3,
                },
              ],
            },
          },
        ],
      },
    });
    expect(posted.ok()).toBe(true);

    try {
      await page.route('**/circle-sprite.png', (route) =>
        route.fulfill({
          contentType: 'image/png',
          body: Buffer.from(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=',
            'base64'
          ),
        })
      );
      await page.goto(`/env/${env}`, { waitUntil: 'domcontentloaded' });
      await expect(
        page.getByText('Embeddings export', { exact: true })
      ).toBeVisible();

      await stubBlobCapture(page);
      await page.locator(EXPORT_BUTTON).click();
      const rawHtml = await readCapturedHtml(page);
      // Force a non-square 800x280 exported pane to exercise aspect ratio lock.
      const html = rawHtml
        .replace(/"initW":\d+/, '"initW":800')
        .replace(/"initH":\d+/, '"initH":280');

      const exportPage = await context.newPage();
      try {
        await exportPage.route('https://cdn.plot.ly/**', (route) =>
          route.fulfill({
            contentType: 'application/javascript',
            body: 'window.__plotlyCalls=[];window.Plotly={newPlot:(el,traces,layout,cfg)=>{window.__plotlyCalls.push({traces,layout,cfg,w:el.parentElement.parentElement.style.width,h:el.parentElement.parentElement.style.height});el.classList.add("js-plotly-plot");},Plots:{resize:()=>{}}};',
          })
        );
        await exportPage.setContent(html, { waitUntil: 'load' });

        const text = await exportPage.locator('.pc').first().innerText();
        expect(text).not.toContain('unsupported data format');
        const calls = await exportPage.evaluate(() => window.__plotlyCalls);
        expect(calls).toHaveLength(1);
        expect(calls[0].w).toBe('800px');
        expect(calls[0].h).toBe('280px');
        expect(calls[0].layout.showlegend).toBe(true);
        expect(calls[0].layout.yaxis).toEqual({
          scaleanchor: 'x',
          scaleratio: 1,
        });
        expect(calls[0].traces).toHaveLength(2);
        expect(calls[0].traces.map((tr) => tr.name)).toEqual([
          '&lt;b&gt;cat&lt;/b&gt;',
          'Group 1',
        ]);
        expect(calls[0].traces.map((tr) => tr.marker.color)).toEqual([
          '#1f78b4',
          '#b2df8a',
        ]);
        expect(calls[0].traces[0].x).toEqual([-0.5, -0.25]);
        expect(calls[0].traces[0].y).toEqual([0.25, 0.5]);
        expect(calls[0].traces[0].hoverinfo).toBe('text');
        expect(calls[0].traces[0].text).toEqual([
          'Entity 0 - Label: &lt;b&gt;cat&lt;/b&gt;',
          'Entity 1 - Label: &lt;b&gt;cat&lt;/b&gt;',
        ]);
        expect(calls[0].traces[1].x).toEqual([0.5, 0.75]);
        expect(calls[0].traces[1].y).toEqual([-0.25, -0.5]);
        expect(calls[0].traces[1].text).toEqual([
          'A &amp; &#34;B&#34; - Label: dog &amp; wolf',
          '(0.75, -0.5)',
        ]);
      } finally {
        await exportPage.close();
      }
    } finally {
      await request.post('/delete_env', { data: { eid: env } });
    }
  });

  test('shows toast notification when all panes are closed before export', async ({
    page,
  }) => {
    const env = `export_empty_${Math.floor(Math.random() * 1e6)}`;
    await runDemo(page, 'text_basic', { env });
    await expect(page.locator('.layout .window')).toHaveCount(1);

    await page
      .locator('.layout .react-grid-item')
      .first()
      .locator('button[title="close"]')
      .click();
    await expect(page.locator('.layout .react-grid-item')).toHaveCount(0);

    await page.locator(EXPORT_BUTTON).click();

    const toast = page.locator('.visdom-toast');
    await expect(toast).toBeVisible();
    await expect(toast).toContainText('No panes available to export.');
  });
});
