/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const fs = require('fs');
const path = require('path');
const { test, expect } = require('@playwright/test');
const { runDemo, closeEnvs } = require('../support/helpers');

const EXPORT_BUTTON = 'button[aria-label="Export as HTML"]';

function loadBuildExportHtml() {
  const file = path.join(
    __dirname,
    '../../js/template/exportTemplate.js'
  );
  const src = fs
    .readFileSync(file, 'utf8')
    .replace(
      /export\s+default\s+buildExportHtml\s*;?/,
      'module.exports = buildExportHtml;'
    );
  const mod = { exports: {} };
  return new Function('module', 'exports', src + '\nreturn module.exports;')(
    mod,
    mod.exports
  );
}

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

  test('sanitizes text and svg panes in exported HTML', async ({
    page,
    context,
  }) => {
    const env = `export_sanitize_${Math.floor(Math.random() * 1e6)}`;
    const leadingStyle =
      '<style>.html-lbl{color:rgb(255, 0, 0)}' +
      '.grad{fill:url(\\23 gradient)}' +
      '.qurl{background:url("http://evil.invalid/a)b.png")}' +
      '.iset{background-image:image-set("http://evil.invalid/i.png" 1x)}' +
      '.wiset{background-image:-webkit-image-set(' +
      'url("http://evil.invalid/w.png") 1x)}' +
      '@import "http://evil.invalid/a;b.css";' +
      '@\\69\r\nmport "https://example.invalid/crlf.css";' +
      '.crlf{background:u\\72\r\nl(https://example.invalid/crlf.png)}' +
      '@\\69mport "https://example.invalid/esc.css";' +
      '.esc{background:u\\72l(https://example.invalid/esc.png)}\\</style>';
    const svgPayload = [
      '<svg xmlns="http://www.w3.org/2000/svg" width="220" height="80">',
      '<style>.svg-lbl{fill:#0369a1}' +
        '@import url(https://example.invalid/x.css);</style>',
      '<script>window.__xss=true;</script>',
      '<image href="invalid://x" onerror="window.__xss=true" />',
      '<rect id="svg-pres" width="220" height="80" fill="#e0f2fe" ' +
        'filter="url(http://evil.invalid/f.svg#x)" ' +
        'cursor="url(http://evil.invalid/c.png), auto"/>',
      '<rect id="svg-local" width="10" height="10" ' +
        'fill="url(#local-grad)"/>',
      '<text class="svg-lbl" x="20" y="45">Safe SVG</text>',
      '<foreignObject x="0" y="0" width="200" height="20">',
      '<span>Blocked FO</span></foreignObject>',
      '</svg>',
    ].join('');
    const payload = [
      leadingStyle,
      svgPayload,
      '<script>window.__xss=true;</script>',
      '<template><img src="x" onerror="window.__xss=true"></template>',
      '<form onmouseover="window.__xss=true">',
      '<input name="attributes"><input name="tagName"></form>',
      '<a id="bad-a" ' +
        'href="data:image/svg+xml,<svg onload=window.__xss=true></svg>">' +
        'bad</a>',
      '<a id="ping-a" href="https://example.com" ' +
        'ping="http://evil.invalid/ping">ok</a>',
      '<img id="ok-img" src="https://example.invalid/photo.png" ' +
        'srcset="https://example.invalid/a.png 1x, javascript:alert(1) 2x">',
      '<audio id="ok-aud" src="data:audio/wav;base64,AAAA"></audio>',
      '<video id="ok-vid" src="https://example.invalid/v.mp4"></video>',
      '<div id="inl" style="background-image:' +
        'url(http://evil.invalid/s.png);color:red">hi</div>',
      '<table id="bg-tbl" background="http://evil.invalid/t.png">' +
        '<tr><td>x</td></tr></table>',
      '<p class="html-lbl">Safe text</p>',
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
    const exportedTextHtml = await readCapturedHtml(page);

    const buildExportHtml = loadBuildExportHtml();
    const longUnterminated =
      '<style>.hang{background:url(' + ' '.repeat(10000) + '</style>';
    const exportedSvgHtml = buildExportHtml(
      'Sanitize SVG',
      {
        svg_pane: {
          type: 'svg',
          title: 'Direct SVG',
          content: svgPayload + longUnterminated,
          initW: 320,
          initH: 200,
        },
      },
      ['svg_pane']
    );

    const checkExport = async (html, expectHtmlStyle) => {
      const exportPage = await context.newPage();
      await exportPage.route('https://cdn.plot.ly/**', (route) =>
        route.abort()
      );
      await exportPage.route('https://example.invalid/**', (route) =>
        route.abort()
      );
      await exportPage.route('http://evil.invalid/**', (route) =>
        route.abort()
      );
      const start = Date.now();
      await exportPage.setContent(html, { waitUntil: 'domcontentloaded' });
      await exportPage.waitForTimeout(300);
      const elapsedMs = Date.now() - start;

      const result = await exportPage.evaluate(() => {
        const getAttrs = Object.getOwnPropertyDescriptor(
          Element.prototype,
          'attributes'
        ).get;
        const pc = document.querySelector('#board .pc');
        const svgTextEl = pc?.querySelector('svg text');
        const safePEl = pc?.querySelector('p.html-lbl');
        const allStyles = Array.from(pc?.querySelectorAll('style') || [])
          .map((s) => s.textContent || '')
          .join('\n');
        const htmlStyleColor = safePEl
          ? window.getComputedStyle(safePEl).color
          : '';
        return {
          xss: Boolean(window.__xss),
          scriptCount: pc?.querySelectorAll('script').length || 0,
          templateCount: pc?.querySelectorAll('template').length || 0,
          foreignObjCount: pc?.querySelectorAll('foreignObject').length || 0,
          onAttrs: Array.from(pc?.querySelectorAll('*') || []).reduce(
            (count, el) =>
              count +
              Array.from(getAttrs.call(el)).filter((a) =>
                a.name.toLowerCase().startsWith('on')
              ).length,
            0
          ),
          svgText: svgTextEl?.textContent || '',
          safeText: safePEl?.textContent || '',
          badLinkHref:
            pc?.querySelector('#bad-a')?.getAttribute('href') ?? null,
          pingAttr: pc?.querySelector('#ping-a')?.getAttribute('ping') ?? null,
          okImgSrc: pc?.querySelector('#ok-img')?.getAttribute('src') ?? null,
          okSrcset:
            pc?.querySelector('#ok-img')?.getAttribute('srcset') ?? null,
          okAudSrc: pc?.querySelector('#ok-aud')?.getAttribute('src') ?? null,
          okVidSrc: pc?.querySelector('#ok-vid')?.getAttribute('src') ?? null,
          inlineStyle: pc?.querySelector('#inl')?.getAttribute('style') ?? '',
          tblBg:
            pc?.querySelector('#bg-tbl')?.getAttribute('background') ?? null,
          svgFilter:
            pc?.querySelector('#svg-pres')?.getAttribute('filter') ?? '',
          svgCursor:
            pc?.querySelector('#svg-pres')?.getAttribute('cursor') ?? '',
          svgLocalFill:
            pc?.querySelector('#svg-local')?.getAttribute('fill') ?? '',
          svgStyle: pc?.querySelector('svg style')?.textContent || '',
          allStyles,
          htmlStyleColor,
        };
      });

      await exportPage.close();

      expect(elapsedMs).toBeLessThan(5000);
      expect(result.xss).toBe(false);
      expect(result.scriptCount).toBe(0);
      expect(result.templateCount).toBe(0);
      expect(result.foreignObjCount).toBe(0);
      expect(result.onAttrs).toBe(0);
      expect(result.svgText).toBe('Safe SVG');
      expect(result.badLinkHref).toBeNull();
      expect(result.svgFilter).not.toContain('evil.invalid');
      expect(result.svgCursor).not.toContain('evil.invalid');
      expect(result.svgLocalFill).toBe('url(#local-grad)');
      expect(result.svgStyle).toContain('.svg-lbl');
      expect(result.allStyles.toLowerCase()).not.toContain('@import');
      expect(result.allStyles).not.toContain('example.invalid');
      expect(result.allStyles).not.toContain('evil.invalid');
      if (expectHtmlStyle) {
        expect(result.safeText).toBe('Safe text');
        expect(result.htmlStyleColor).toBe('rgb(255, 0, 0)');
        expect(result.allStyles).toContain('.html-lbl');
        expect(result.allStyles).not.toContain('b.png');
        expect(result.allStyles).not.toContain('b.css');
        expect(result.pingAttr).toBeNull();
        expect(result.okImgSrc).toBe('https://example.invalid/photo.png');
        expect(result.okSrcset).toContain('https://example.invalid/a.png 1x');
        expect(result.okSrcset).not.toContain('javascript:');
        expect(result.okAudSrc).toBe('data:audio/wav;base64,AAAA');
        expect(result.okVidSrc).toBe('https://example.invalid/v.mp4');
        expect(result.inlineStyle).not.toContain('evil.invalid');
        expect(result.inlineStyle).toContain('color:red');
        expect(result.tblBg).toBeNull();
      }
    };

    await checkExport(exportedTextHtml, true);
    await checkExport(exportedSvgHtml, false);
  });
});
