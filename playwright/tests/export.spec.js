/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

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

  // Replace the content of the first exported pane, so the exported renderer
  // itself has to deal with it.
  function withPaneContent(html, content) {
    const match = html.match(/const DATA = ([\s\S]*?);\nconst IDS/);
    const data = JSON.parse(match[1]);
    const id = Object.keys(data)[0];
    data[id].content = content;
    // Same escaping buildExportHtml applies, so the payload cannot end the
    // inline script block.
    const json = JSON.stringify(data).replace(/<\/script/gi, '<\\/script');
    return html.replace(match[1], json);
  }

  async function openExport(page, context, demo) {
    const env = `export_sanitize_${Math.floor(Math.random() * 1e6)}`;
    await runDemo(page, demo, { env });
    await expect(page.locator('.layout .window')).toHaveCount(1);

    await stubBlobCapture(page);
    await page.locator(EXPORT_BUTTON).click();
    const html = await readCapturedHtml(page);

    const exported = await context.newPage();
    return { html, exported };
  }

  test('exported page strips scripts and event handlers from pane content', async ({
    page,
    context,
  }) => {
    const { html, exported } = await openExport(page, context, 'text_basic');
    const payload =
      '<b>kept</b><img src="x" onerror="window.__pwned = 1">' +
      '<a href="javascript:window.__pwned = 1">link</a>' +
      '<' +
      'script>window.__pwned = 1<' +
      '/script>';

    await exported.setContent(withPaneContent(html, payload), {
      waitUntil: 'domcontentloaded',
    });
    await exported.waitForSelector('.pc');

    const result = await exported.evaluate(() => {
      const pane = document.querySelector('.pc');
      return {
        html: pane.innerHTML,
        text: pane.textContent,
        pwned: window.__pwned === 1,
      };
    });

    expect(result.html).toContain('<b>kept</b>');
    expect(result.html).not.toContain('<script');
    expect(result.html).not.toContain('onerror');
    expect(result.html).not.toContain('javascript:');
    expect(result.pwned).toBe(false);
    expect(result.text).toContain('kept');
  });

  test('exported page keeps inline SVG and drops scripts inside it', async ({
    page,
    context,
  }) => {
    const { html, exported } = await openExport(page, context, 'image_svg');
    const payload =
      '<svg height="120" width="120" onload="window.__pwned = 1">' +
      '<ellipse cx="60" cy="60" rx="40" ry="20" style="fill:red" />' +
      '<foreignObject><body xmlns="http://www.w3.org/1999/xhtml">x</body>' +
      '</foreignObject>' +
      '<' +
      'script>window.__pwned = 1<' +
      '/script></svg>';

    await exported.setContent(withPaneContent(html, payload), {
      waitUntil: 'domcontentloaded',
    });
    await exported.waitForSelector('.pc');

    const result = await exported.evaluate(() => {
      const pane = document.querySelector('.pc');
      return {
        html: pane.innerHTML,
        pwned: window.__pwned === 1,
      };
    });

    expect(result.html).toContain('<ellipse');
    expect(result.html).toContain('fill:red');
    expect(result.html).not.toContain('<script');
    expect(result.html).not.toContain('onload');
    expect(result.html).not.toContain('foreignObject');
    expect(result.pwned).toBe(false);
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
