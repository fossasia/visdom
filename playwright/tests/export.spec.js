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
});

const EXPORT_ALL_PLOTS_BUTTON = 'button[aria-label="Export All Plots"]';

test.describe('Test Export All Plots', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/');
    await expect(page.getByText('online').first()).toBeVisible();
  });

  test('export all plots button is disabled when no env is open', async ({
    page,
  }) => {
    await expect(page.locator('.rc-tree-select-clear')).toBeVisible();
    await closeEnvs(page);
    await expect(page.locator(EXPORT_ALL_PLOTS_BUTTON)).toBeDisabled();
  });

  test('shows warning toast when no visible plots exist', async ({ page }) => {
    const env = `export_all_no_plots_${Math.floor(Math.random() * 1e6)}`;
    await runDemo(page, 'text_basic', { env });
    await expect(page.locator('.layout .window')).toHaveCount(1);

    await page.locator(EXPORT_ALL_PLOTS_BUTTON).click();
    await page.getByRole('link', { name: 'Export all as PNG' }).click();

    const toast = page.locator('.visdom-toast');
    await expect(toast).toBeVisible();
    await expect(toast).toContainText('No visible plots available to export.');
  });

  test('exports only visible plots sequentially and shows summary toast', async ({
    page,
  }) => {
    const env = `export_all_plots_${Math.floor(Math.random() * 1e6)}`;
    await runDemo(page, 'plot_line_basic', { env, args: ['"line_plot_a"'] });
    await runDemo(page, 'plot_line_basic', { env, args: ['"line_plot_b"'] });
    await runDemo(page, 'plot_scatter_basic', {
      env,
      args: ['"scatter_plot"'],
    });
    await expect(page.locator('.layout .window-plot')).toHaveCount(3);

    // Filter down to 2 visible plots so the hidden scatter plot is skipped
    const filterInput = page.locator('[data-cy="filter"]');
    await filterInput.fill('line_plot', { force: true });
    await expect(page.locator('.layout .hidden-window')).toHaveCount(1);

    const visibleGraphIds = await page
      .locator('.layout > div:not(.hidden-window) .plotly-graph-div')
      .evaluateAll((els) => els.map((el) => el.id));
    expect(visibleGraphIds).toHaveLength(2);

    const hiddenGraphIds = await page
      .locator('.layout .hidden-window .plotly-graph-div')
      .evaluateAll((els) => els.map((el) => el.id));
    expect(hiddenGraphIds).toHaveLength(1);

    await page.evaluate(() => {
      window.__exportedDownloads = [];
      window.__exportedBlobTypes = new Map();
      const origCreateObjectURL = URL.createObjectURL.bind(URL);
      URL.createObjectURL = (blob) => {
        const url = origCreateObjectURL(blob);
        if (blob && typeof blob.type === 'string') {
          window.__exportedBlobTypes.set(url, blob.type);
        }
        return url;
      };
      const origCreate = document.createElement.bind(document);
      document.createElement = (tag, ...rest) => {
        const el = origCreate(tag, ...rest);
        if (tag.toLowerCase() === 'a') {
          const origClick = el.click.bind(el);
          el.click = () => {
            if (el.download) {
              const href = el.href || '';
              window.__exportedDownloads.push({
                filename: el.download,
                href,
                mimeType: window.__exportedBlobTypes.get(href) || '',
                ts: performance.now(),
              });
            }
            return origClick();
          };
        }
        return el;
      };
    });

    await page.locator(EXPORT_ALL_PLOTS_BUTTON).click();
    await page.getByRole('link', { name: 'Export all as SVG' }).click();

    const toast = page.locator('.visdom-toast');
    await expect(toast).toBeVisible();
    await expect(toast).toContainText('Triggered SVG export for 2 plots.');

    const downloads = await page.evaluate(() => window.__exportedDownloads);
    expect(downloads).toHaveLength(2);
    expect(downloads[1].ts - downloads[0].ts).toBeGreaterThanOrEqual(200);
    for (const d of downloads) {
      expect(d.filename).toMatch(/\.svg$/);
      expect(d.mimeType).toMatch(/image\/svg\+xml/);
    }
    const downloadedStems = downloads.map((d) =>
      d.filename.replace(/\.svg$/, '')
    );
    // In polling mode the two panes can land in a different layout order, so
    // compare the exported names without depending on creation order.
    expect([...downloadedStems].sort()).toEqual([
      '_line_plot_a_',
      '_line_plot_b_',
    ]);
    expect(downloadedStems).not.toContain('scatter_plot');
    expect(downloadedStems).not.toContain(hiddenGraphIds[0]);
  });

  test('PDF bulk export failure shows only summary toast without duplicate error toasts', async ({
    page,
  }) => {
    const env = `export_pdf_fail_${Math.floor(Math.random() * 1e6)}`;
    await runDemo(page, 'plot_line_basic', { env, args: ['"line_plot_a"'] });
    await runDemo(page, 'plot_line_basic', { env, args: ['"line_plot_b"'] });
    await expect(page.locator('.layout .window-plot')).toHaveCount(2);

    await page.evaluate(() => {
      window.Plotly.toImage = () =>
        Promise.reject(new Error('Simulated Plotly failure'));
    });

    await page.locator(EXPORT_ALL_PLOTS_BUTTON).click();
    await page.getByRole('link', { name: 'Export all as PDF' }).click();

    const toasts = page.locator('.visdom-toast');
    await expect(toasts).toHaveCount(1);
    await expect(toasts.first()).toContainText('Failed to export plots.');
  });

  test('timed-out export does not trigger a late download after resolving', async ({
    page,
  }) => {
    const env = `export_timeout_${Math.floor(Math.random() * 1e6)}`;
    await runDemo(page, 'plot_line_basic', { env, args: ['"line_plot_a"'] });
    await runDemo(page, 'plot_line_basic', { env, args: ['"line_plot_b"'] });
    await expect(page.locator('.layout .window-plot')).toHaveCount(2);

    await page.evaluate(() => {
      window.__exportedDownloads = [];
      const origCreate = document.createElement.bind(document);
      document.createElement = (tag, ...rest) => {
        const el = origCreate(tag, ...rest);
        if (tag.toLowerCase() === 'a') {
          const origClick = el.click.bind(el);
          el.click = () => {
            if (el.download) {
              window.__exportedDownloads.push(el.download);
            }
            return origClick();
          };
        }
        return el;
      };

      const origSetTimeout = window.setTimeout.bind(window);
      window.setTimeout = (fn, delay, ...args) => {
        const effectiveDelay = delay === 15000 ? 50 : delay;
        return origSetTimeout(fn, effectiveDelay, ...args);
      };

      const origToImage = window.Plotly.toImage.bind(window.Plotly);
      let callCount = 0;
      window.Plotly.toImage = (...args) => {
        callCount += 1;
        if (callCount === 1) {
          return new Promise((resolve) => {
            origSetTimeout(() => {
              resolve(origToImage(...args));
            }, 300);
          });
        }
        return origToImage(...args);
      };
    });

    await page.locator(EXPORT_ALL_PLOTS_BUTTON).click();
    await page.getByRole('link', { name: 'Export all as PNG' }).click();

    const toast = page.locator('.visdom-toast');
    await expect(toast).toBeVisible();
    await expect(toast).toContainText(
      'Triggered PNG export for 1 of 2 plots (1 failed).'
    );

    await page.waitForTimeout(400);
    const downloads = await page.evaluate(() => window.__exportedDownloads);
    expect(downloads).toHaveLength(1);
  });

  test('sanitizes LaTeX-special characters (%, #, {, }) in exported filenames', async ({
    page,
  }) => {
    const env = `export_sanitize_${Math.floor(Math.random() * 1e6)}`;
    await runDemo(page, 'plot_line_basic', {
      env,
      args: ['Accuracy (%) #1 {v1}'],
    });
    await expect(page.locator('.layout .window-plot')).toHaveCount(1);

    await page.evaluate(() => {
      window.__exportedDownloads = [];
      const origCreate = document.createElement.bind(document);
      document.createElement = (tag, ...rest) => {
        const el = origCreate(tag, ...rest);
        if (tag.toLowerCase() === 'a') {
          const origClick = el.click.bind(el);
          el.click = () => {
            if (el.download) {
              window.__exportedDownloads.push(el.download);
            }
            return origClick();
          };
        }
        return el;
      };
    });

    await page.locator(EXPORT_ALL_PLOTS_BUTTON).click();
    await page.getByRole('link', { name: 'Export all as SVG' }).click();

    const toast = page.locator('.visdom-toast');
    await expect(toast).toBeVisible();
    await expect(toast).toContainText('Triggered SVG export for 1 plot.');

    const downloads = await page.evaluate(() => window.__exportedDownloads);
    expect(downloads).toEqual(['Accuracy (_) _1 _v1_.svg']);
  });
});
