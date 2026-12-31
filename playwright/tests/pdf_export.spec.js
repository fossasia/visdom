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

const LINE = { type: 'scatter', x: [1, 2, 3], y: [1, 3, 2] };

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

      expect(pdf.images).toBe(0);
      expect(pdf.fonts).toBeGreaterThan(0);
      expect(pdf.embeddedFonts).toBe(pdf.fonts);
      expect(pdf.texts).toContain('λ = 0.5');
      expect(pdf.texts).toContain('bold');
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

  expect(pdf.images).toBeGreaterThan(0);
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

test('keeps the look of underlined text and repeated spaces', async ({
  page,
}) => {
  await openPlot(page, [LINE], {
    title: { text: 'loss    accuracy' },
    xaxis: { title: { text: '<u>epoch</u>' } },
  });
  const pdf = readPdf(await exportPdf(page));

  expect(pdf.texts).toContain('loss    accuracy');
  expect(pdf.texts).not.toContain('epoch');
  expect(pdf.images).toBeGreaterThan(0);
});

test('exports a gradient with transparency as an image', async ({ page }) => {
  const fillgradient = {
    type: 'vertical',
    colorscale: [
      [0, 'rgba(0, 0, 255, 0)'],
      [1, 'rgba(0, 0, 255, 1)'],
    ],
  };
  await openPlot(page, [{ ...LINE, fill: 'tozeroy', fillgradient }], {});
  const pdf = (await exportPdf(page)).toString('latin1');

  expect(pdf).toContain('/DCTDecode');
});

test('finishes the export when the pane is closed meanwhile', async ({
  page,
}) => {
  let loadPdfCode;
  const held = new Promise((resolve) => {
    loadPdfCode = resolve;
  });
  await page.route('**/vectorPdf.js*', async (route) => {
    await held;
    await route.continue();
  });
  await openPlot(page, [LINE], { title: { text: 'closing' } });
  const downloaded = page.waitForEvent('download');
  await clickPdf(page);
  await page.locator('button[title="close"]').first().click();
  await expect(page.locator('.js-plotly-plot')).toHaveCount(0);
  loadPdfCode();
  const pdf = readPdf(fs.readFileSync(await (await downloaded).path()));

  expect(pdf.texts).toContain('closing');
});
