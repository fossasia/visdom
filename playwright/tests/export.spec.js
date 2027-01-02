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

  test('exported page keeps media and SVG detail, and order between styles',
    async ({ page, context }) => {
      const { html, exported } = await openExport(page, context, 'text_basic');
      const payload =
        '<style>.lead-order{color:rgb(255, 0, 0)}</style>' +
        '<style>.lead-order{color:rgb(0, 0, 255)}</style>' +
        '<p class="lead-order">order</p>' +
        '<audio controls src="data:audio/wav;base64,UklGRg=="></audio>' +
        '<video controls width="120">' +
        '<source src="https://example.com/a.mp4" type="video/mp4"></video>' +
        '<svg viewBox="0 0 10 10" height="40" width="40">' +
        '<text x="1" y="5" font-style="italic" letter-spacing="2"' +
        ' text-rendering="optimizeLegibility" clip-rule="evenodd">t</text>' +
        '<image width="4" height="4"' +
        ' href="data:image/png;base64,iVBORw0KGgo="></image></svg>' +
        '<style>@\\69 mport url("https://evil.example/x.css");</style>';

      await exported.setContent(withPaneContent(html, payload), {
        waitUntil: 'domcontentloaded',
      });
      await exported.waitForSelector('.pc');

      const result = await exported.evaluate(() => {
        const pane = document.querySelector('.pc');
        const text = pane.querySelector('svg text');
        const image = pane.querySelector('svg image');
        const ordered = pane.querySelector('.lead-order');
        return {
          audioSrc: pane.querySelector('audio')
            ? pane.querySelector('audio').getAttribute('src')
            : null,
          videoSource: pane.querySelector('video source')
            ? pane.querySelector('video source').getAttribute('src')
            : null,
          fontStyle: text && text.getAttribute('font-style'),
          letterSpacing: text && text.getAttribute('letter-spacing'),
          textRendering: text && text.getAttribute('text-rendering'),
          clipRule: text && text.getAttribute('clip-rule'),
          imageHref:
            image &&
            (image.getAttribute('href') || image.getAttribute('xlink:href')),
          color: ordered ? getComputedStyle(ordered).color : null,
          html: pane.innerHTML,
        };
      });

      expect(result.audioSrc).toBe('data:audio/wav;base64,UklGRg==');
      expect(result.videoSource).toBe('https://example.com/a.mp4');
      expect(result.fontStyle).toBe('italic');
      expect(result.letterSpacing).toBe('2');
      expect(result.textRendering).toBe('optimizeLegibility');
      expect(result.clipRule).toBe('evenodd');
      expect(result.imageHref).toContain('data:image/png;base64,');
      // The second rule must still win: head styles keep their order.
      expect(result.color).toBe('rgb(0, 0, 255)');
      // The escaped @import is @import to the browser, so the block is gone.
      expect(result.html).not.toContain('evil.example');
    });

  test('exported page drops remote CSS in SVG attributes and keeps filters',
    async ({ page, context }) => {
      const { html, exported } = await openExport(page, context, 'image_svg');
      const payload =
        '<svg viewBox="0 0 10 10" height="40" width="40">' +
        '<rect width="4" height="4"' +
        ' filter="url(https://evil.example/f.svg#f)"></rect>' +
        '<rect width="4" height="4" filter="url(#local)"></rect>' +
        '<rect width="4" height="4"' +
        ' cursor="url(https://evil.example/c.cur), auto"></rect>' +
        // u\72l( is url( to the browser, so the gate has to decode first.
        '<rect width="4" height="4"' +
        ' cursor="u\\72l(https://evil.example/x.png)"></rect>' +
        '<defs><filter id="local">' +
        '<feColorMatrix type="saturate" values="0"></feColorMatrix>' +
        '<feBlend mode="multiply" in="a" in2="b"></feBlend>' +
        '</filter></defs></svg>' +
        '<style>.sneaky{background-image:url("https://evil.example/url(#")}' +
        '</style>' +
        '<style>.sneaky-set{background-image:' +
        'image-set("https://evil.example/i.png" 1x)}</style>';

      await exported.setContent(withPaneContent(html, payload), {
        waitUntil: 'domcontentloaded',
      });
      await exported.waitForSelector('.pc');

      const result = await exported.evaluate(() => {
        const pane = document.querySelector('.pc');
        const local = pane.querySelector('svg rect[filter="url(#local)"]');
        const matrix = pane.querySelector('feColorMatrix');
        const blend = pane.querySelector('feBlend');
        return {
          localFilter: local && local.getAttribute('filter'),
          values: matrix && matrix.getAttribute('values'),
          mode: blend && blend.getAttribute('mode'),
          html: pane.innerHTML,
        };
      });

      // A local reference stays, a remote one is gone, and image-set too.
      expect(result.localFilter).toBe('url(#local)');
      expect(result.html).not.toContain('evil.example');
      expect(result.html).not.toContain('72l(');
      // The filter settings the exporter used to keep are still there.
      expect(result.values).toBe('0');
      expect(result.mode).toBe('multiply');
    });

  test('exported page drops a javascript poster and non-media data URLs',
    async ({ page, context }) => {
      const { html, exported } = await openExport(page, context, 'text_basic');
      const payload =
        '<video controls poster="javascript:alert(1)"></video>' +
        '<video controls poster="data:image/png;base64,iVBORw0KGgo="></video>' +
        '<a href="&#127;javascript:alert(1)">del</a>' +
        '<a href="&#160;javascript:alert(1)">nbsp</a>' +
        '<img src="data:text/html,<' +
        'script>alert(1)<' +
        '/script>">' +
        '<svg viewBox="0 0 10 10" height="40" width="40">' +
        '<image width="4" height="4"' +
        ' href="data:image/svg+xml,<svg onload=alert(1)/>"></image></svg>' +
        '<img alt="inline" src="data:image/png;base64,iVBORw0KGgo=">';

      await exported.setContent(withPaneContent(html, payload), {
        waitUntil: 'domcontentloaded',
      });
      await exported.waitForSelector('.pc');

      const result = await exported.evaluate(() => {
        const pane = document.querySelector('.pc');
        const videos = Array.from(pane.querySelectorAll('video'));
        const image = pane.querySelector('svg image');
        return {
          jsPoster: videos[0] && videos[0].getAttribute('poster'),
          dataPoster: videos[1] && videos[1].getAttribute('poster'),
          hrefs: Array.from(pane.querySelectorAll('a')).map((a) =>
            a.getAttribute('href')
          ),
          imgSrcs: Array.from(pane.querySelectorAll('img')).map((img) =>
            img.getAttribute('src')
          ),
          imageHref: image && image.getAttribute('href'),
          pwned: window.__pwned === 1,
        };
      });

      // A poster is fetched like a src, so it takes the same scheme check.
      expect(result.jsPoster).toBeNull();
      expect(result.dataPoster).toBe('data:image/png;base64,iVBORw0KGgo=');
      // DEL and the non-breaking space are ignored by a browser before the
      // scheme is read, so they cannot smuggle javascript: through.
      expect(result.hrefs).toEqual([null, null]);
      // A data: URL is kept only for the media type the tag shows.
      expect(result.imgSrcs).toEqual([
        null,
        'data:image/png;base64,iVBORw0KGgo=',
      ]);
      expect(result.imageHref).toBeNull();
      expect(result.pwned).toBe(false);
    });

  test('exported page drops CRLF-escaped CSS, image-set, src() and SVG data URLs',
    async ({ page, context }) => {
      const { html, exported } = await openExport(page, context, 'image_svg');
      // A CRLF after a hex escape is a single newline to the CSS parser, so
      // u\72<CRLF>l( is url( and @\69<CRLF>mport is @import.
      const crlf = '&#13;&#10;';
      const payload =
        '<div style="background-image:u\\72' + crlf +
        'l(https://evil.example/crlf.png)">crlf-style</div>' +
        '<svg viewBox="0 0 10 10" height="40" width="40">' +
        '<style>@\\69' + crlf + 'mport "https://evil.example/crlf.css";</style>' +
        '<style>rect{background-image:u\\72' + crlf +
        'l(https://evil.example/crlf-bg.png)}</style>' +
        '<style>rect{fill:url(data:image/svg+xml,%3Csvg%2F%3E)}</style>' +
        '<rect width="4" height="4"' +
        ' cursor=\'image-set("https://evil.example/c.cur" 1x), auto\'></rect>' +
        '<rect width="4" height="4"' +
        ' style="background:src(&#39;https://evil.example/s.png&#39;)"></rect>' +
        '<defs><path id="p" d="M0,10 L100,10"></path></defs>' +
        '<text><textPath href="#p">hello</textPath></text>' +
        '<filter id="fl"><feFlood flood-color="red"></feFlood>' +
        '<feComposite operator="in"></feComposite>' +
        '<feDropShadow dx="1"></feDropShadow>' +
        '<feConvolveMatrix kernelMatrix="1"></feConvolveMatrix></filter>' +
        '<rect width="4" height="4" filter="url(#fl)"></rect></svg>' +
        '<div style="background:url(data:image/svg+xml,%3Csvg%2F%3E)">' +
        'svg-data</div>' +
        '<div style="background:url(data:image/png;base64,iVBORw0KGgo=)">' +
        'png-data</div>';

      await exported.setContent(withPaneContent(html, payload), {
        waitUntil: 'domcontentloaded',
      });
      await exported.waitForSelector('.pc');

      const result = await exported.evaluate(() => {
        const pane = document.querySelector('.pc');
        const path = pane.querySelector('textPath');
        const flood = pane.querySelector('feFlood');
        const composite = pane.querySelector('feComposite');
        const shadow = pane.querySelector('feDropShadow');
        const matrix = pane.querySelector('feConvolveMatrix');
        return {
          textPathHref: path && path.getAttribute('href'),
          textPathText: path && path.textContent,
          floodColor: flood && flood.getAttribute('flood-color'),
          compositeOperator: composite && composite.getAttribute('operator'),
          shadowDx: shadow && shadow.getAttribute('dx'),
          matrixFound: Boolean(matrix),
          kernelAttrs: matrix
            ? Array.from(matrix.attributes, (a) => a.name + '=' + a.value).join(' ')
            : null,
          html: pane.innerHTML,
        };
      });

      // Every escape and fetch function named in the discussion is gone.
      expect(result.html).not.toContain('evil.example');
      expect(result.html).not.toContain('image-set');
      expect(result.html).not.toContain('data:image/svg+xml');
      // A raster data URL in CSS still works, and the pane text survives.
      expect(result.html).toContain('data:image/png;base64,iVBORw0KGgo=');
      expect(result.html).toContain('crlf-style');
      // SVG text paths and the filter primitives keep their settings.
      expect(result.textPathHref).toBe('#p');
      expect(result.textPathText).toBe('hello');
      expect(result.floodColor).toBe('red');
      expect(result.compositeOperator).toBe('in');
      expect(result.shadowDx).toBe('1');
      expect(result.matrixFound).toBe(true);
      // SVG attribute names are case sensitive in the DOM and the HTML parser
      // re-cases kernelmatrix to kernelMatrix, so compare without case.
      expect(result.kernelAttrs.toLowerCase()).toContain('kernelmatrix=1');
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
