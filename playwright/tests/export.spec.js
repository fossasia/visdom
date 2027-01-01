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

  test('sanitizes active SVG/text markup in exported HTML while keeping safe content', async ({
    page,
    context,
  }) => {
    const env = `export_sanitize_${Math.floor(Math.random() * 1e6)}`;
    const payload = [
      '<svg xmlns="http://www.w3.org/2000/svg" width="220" height="80">',
      '<style>.lbl{fill:#0369a1}@import url(https://example.invalid/x.css);</style>',
      '<image href="invalid://x" onerror="window.__xss=true" />',
      '<rect width="220" height="80" fill="#e0f2fe"/>',
      '<text class="lbl" x="20" y="45">Safe SVG</text>',
      '<foreignObject x="0" y="0" width="200" height="20"><span>Label</span></foreignObject>',
      '</svg>',
      '<form onmouseover="window.__xss=true"><input name="attributes"></form>',
      '<a href="data:image/svg+xml,<svg onload=window.__xss=true></svg>">bad</a>',
      '<img src="https://example.invalid/tracker.png">',
      '<p>Safe text</p>',
    ].join('');

    await page.evaluate(
      async ({ eid, text }) => {
        const res = await fetch('/events', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            eid,
            data: [{ type: 'text', content: text }],
            opts: { title: 'Sanitize test' },
          }),
        });
        if (!res.ok) throw new Error(`POST /events failed: ${res.status}`);
      },
      { eid: env, text: payload }
    );

    await page.goto(`/env/${encodeURIComponent(env)}`);
    await expect(page.locator('.layout .window')).toHaveCount(1);

    await stubBlobCapture(page);
    await page.locator(EXPORT_BUTTON).click();
    const html = await readCapturedHtml(page);

    const exportPage = await context.newPage();
    await exportPage.setContent(html, { waitUntil: 'domcontentloaded' });
    await exportPage.waitForTimeout(300);

    const result = await exportPage.evaluate(() => {
      const getAttrs = Object.getOwnPropertyDescriptor(
        Element.prototype,
        'attributes'
      ).get;
      return {
        xss: Boolean(window.__xss),
        onAttrs: Array.from(document.querySelectorAll('*')).reduce(
          (count, el) =>
            count +
            Array.from(getAttrs.call(el)).filter((a) =>
              a.name.toLowerCase().startsWith('on')
            ).length,
          0
        ),
        hasSvgText: document.body.textContent.includes('Safe SVG'),
        hasForeignLabel: document.body.textContent.includes('Label'),
        hasSafeText: document.body.textContent.includes('Safe text'),
        badLinkHref: document.querySelector('a')?.getAttribute('href'),
        trackerSrc: document.querySelector('img')?.getAttribute('src'),
        styleText: document.querySelector('svg style')?.textContent || '',
      };
    });

    await exportPage.close();

    expect(result.xss).toBe(false);
    expect(result.onAttrs).toBe(0);
    expect(result.hasSvgText).toBe(true);
    expect(result.hasForeignLabel).toBe(true);
    expect(result.hasSafeText).toBe(true);
    expect(result.badLinkHref).toBeNull();
    expect(result.trackerSrc).toBeNull();
    expect(result.styleText).toContain('.lbl');
    expect(result.styleText).not.toContain('@import');
  });
});
