/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const fs = require('fs');
const { test, expect } = require('@playwright/test');
const { readPdf } = require('../support/pdf');

const LINE = {
  type: 'scatter',
  x: [1, 2, 3],
  y: [1, 3, 2],
  line: { color: 'rgb(255, 0, 0)' },
};
const RED = '1 0 0';

async function openPlot(page, data, layout) {
  const env = `pdf_export_${Math.floor(Math.random() * 1e6)}`;
  const response = await page.request.post('/events', {
    data: { data, layout, win: 'plot', eid: env, opts: {} },
  });
  expect(response.ok()).toBe(true);
  await page.goto(`/env/${env}`);
  await expect(page.locator('.js-plotly-plot .main-svg').first()).toBeVisible();
}

async function clickPdf(page) {
  const pane = page.locator('.window').first();
  await pane.locator('button[title="export"]').click();
  await pane
    .locator('.export-dropdown-menu > li > button', { hasText: 'PDF' })
    .click();
}

async function exportPdf(page) {
  const [download] = await Promise.all([
    page.waitForEvent('download'),
    clickPdf(page),
  ]);
  expect(download.suggestedFilename()).toMatch(/\.pdf$/);
  return fs.readFileSync(await download.path());
}

// Tagged and untagged copies: the Firefox project only runs @firefox tests.
for (const [name, tag] of [
  ['Export a plot as PDF', []],
  ['Export a plot as PDF in Firefox', ['@firefox']],
]) {
  test.describe(name, { tag }, () => {
    test('keeps lines as vectors and text as embedded fonts', async ({
      page,
    }) => {
      await openPlot(page, [LINE], { title: { text: 'λ = 0.5 <b>bold</b>' } });
      const pdf = readPdf(await exportPdf(page));

      // the 700 x 450 px of the other export formats, in points
      expect([pdf.width, pdf.height]).toEqual([525, 337.5]);
      expect(pdf.images).toBe(0);
      expect(pdf.fonts).toBeGreaterThan(0);
      expect(pdf.embeddedFonts).toBe(pdf.fonts);
      expect(pdf.texts.join('')).toContain('λ = 0.5 bold');

      const [line] = pdf.strokes.filter(({ color }) => color === RED);
      const [[x1, y1], [x2, y2], [x3, y3]] = line.points;
      expect(x2 - x1).toBeCloseTo(x3 - x2, 1);
      expect((y3 - y1) / (y2 - y1)).toBeCloseTo(0.5, 1);
    });

    test('keeps the exponents of a log axis and negative ticks', async ({
      page,
    }) => {
      await openPlot(page, [{ ...LINE, x: [-2, 0, 2], y: [1e-4, 1e-2, 1] }], {
        yaxis: { type: 'log', exponentformat: 'power' },
      });
      const { texts } = readPdf(await exportPdf(page));

      expect(texts).toEqual(expect.arrayContaining(['−2', '−3', '−4']));
      expect(texts.filter((text) => text === '10')).toHaveLength(4);
      expect(texts).toContain('−1');
    });
  });
}

test('draws labels the PDF font cannot show as images', async ({ page }) => {
  await openPlot(page, [LINE], {
    title: { text: '训练损失' },
    xaxis: { title: { text: 'epoch' } },
  });
  const pdf = readPdf(await exportPdf(page));

  expect(pdf.images).toBe(1);
  expect(pdf.texts).toContain('epoch');
});

test('loads the PDF code only when a PDF is exported', async ({ page }) => {
  const requests = [];
  page.on('request', (request) => {
    if (request.url().includes('vectorPdf')) requests.push(request.url());
  });
  await openPlot(page, [LINE], {});
  expect(requests).toHaveLength(0);
  await exportPdf(page);
  expect(requests).toHaveLength(1);
});

test('falls back to an image when the vector export fails', async ({
  page,
}) => {
  await page.route('**/vectorPdf.js*', (route) => route.abort());
  await openPlot(page, [LINE], {});
  const pdf = (await exportPdf(page)).toString('latin1');

  expect(pdf).toContain('/DCTDecode');
});

test('keeps the text of a WebGL plot', async ({ page }) => {
  await openPlot(page, [{ ...LINE, type: 'scattergl' }], {
    title: { text: 'webgl' },
  });
  const pdf = readPdf(await exportPdf(page));

  expect(pdf.images).toBeGreaterThan(0);
  expect(pdf.texts).toContain('webgl');
});

test('keeps the look of underlined or shadowed text and repeated spaces', async ({
  page,
}) => {
  await openPlot(page, [LINE], {
    title: { text: 'loss    accuracy' },
    xaxis: { title: { text: '<u>epoch</u>' } },
    yaxis: { title: { text: 'score', font: { shadow: 'auto' } } },
  });
  const pdf = readPdf(await exportPdf(page));

  expect(pdf.texts).toContain('loss    accuracy');
  // drawn as images, with invisible text over them for search and selection
  expect(pdf.images).toBe(2);
  expect(pdf.hiddenTexts).toEqual(['epoch', 'score']);
});

for (const [name, alpha, vector] of [
  ['an even gradient as vectors', 0.5, true],
  ['a gradient that fades out as an image', 0, false],
]) {
  test(`exports ${name}`, async ({ page }) => {
    const fillgradient = {
      type: 'vertical',
      colorscale: [
        [0, `rgba(0, 0, 255, ${alpha})`],
        [1, 'rgba(0, 255, 0, 0.5)'],
      ],
    };
    await openPlot(page, [{ ...LINE, fill: 'tozeroy', fillgradient }], {});
    const pdf = await exportPdf(page);

    expect(pdf.includes('/DCTDecode')).toBe(!vector);
    expect(pdf.includes('/FontFile2')).toBe(vector);
  });
}

test('falls back to an image for a plot with an SVG picture', async ({
  page,
}) => {
  const svg =
    '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>';
  const source = `data:image/svg+xml,${encodeURIComponent(svg)}`;
  await openPlot(page, [LINE], {
    images: [{ source, x: 0, y: 1, sizex: 1, sizey: 1 }],
  });

  expect((await exportPdf(page)).includes('/DCTDecode')).toBe(true);
});

test('keeps the size of a LaTeX title', async ({ page }) => {
  await openPlot(page, [LINE], { title: { text: '$\\alpha + \\beta$' } });
  const math = page.locator('.g-gtitle g[class$="-math-group"] svg').first();
  await expect(math).toBeAttached();
  const pxPerUnit = await math.evaluate(
    (svg) => svg.getBoundingClientRect().width / svg.viewBox.baseVal.width
  );
  const { symbolScales } = readPdf(await exportPdf(page));

  expect(symbolScales).toHaveLength(3);
  symbolScales.forEach((scale) => {
    expect(scale / (pxPerUnit * 0.75)).toBeCloseTo(1, 1);
  });
});

test('exports the plot as it was when PDF was clicked', async ({ page }) => {
  let loadPdfCode;
  const held = new Promise((resolve) => {
    loadPdfCode = resolve;
  });
  await page.route('**/vectorPdf.js*', async (route) => {
    await held;
    await route.continue();
  });
  await openPlot(page, [LINE], { title: { text: 'before' } });
  const eid = new URL(page.url()).pathname.split('/').pop();
  const downloaded = page.waitForEvent('download');
  await clickPdf(page);

  const layout = { title: { text: 'after' } };
  await page.request.post('/events', {
    data: { data: [LINE], layout, win: 'plot', eid, opts: {} },
  });
  await expect(page.locator('.gtitle')).toHaveText('after');
  await page.locator('button[title="close"]').first().click();
  await expect(page.locator('.js-plotly-plot')).toHaveCount(0);
  loadPdfCode();
  const pdf = readPdf(fs.readFileSync(await (await downloaded).path()));

  expect(pdf.texts).toContain('before');
  expect(pdf.texts).not.toContain('after');
});
