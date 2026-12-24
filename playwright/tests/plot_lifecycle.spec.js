/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

/* eslint-env node */

const fs = require('fs');
const path = require('path');
const webpack = require('webpack');
const { test, expect } = require('@playwright/test');

let bundle;
const pageErrors = new WeakMap();
// Playwright requires destructuring even when only testInfo is needed.
// eslint-disable-next-line no-empty-pattern
test.beforeAll(async ({}, testInfo) => {
  const directory = testInfo.outputPath('plot-bundle');
  fs.mkdirSync(directory, { recursive: true });
  // Only pane chrome and unused smoothing are stubbed; PlotPane's own effects,
  // annotations, resize handling and redraws are bundled from production.
  const pane = path.join(directory, 'pane.js');
  const smoothing = path.join(directory, 'smoothing.js');
  fs.writeFileSync(
    pane,
    `import React from 'react';
    export default p => React.createElement('section',
      {style:{width:400,height:300}}, p.children);`
  );
  fs.writeFileSync(smoothing, 'exports.sgg = () => [];');
  const compiler = webpack({
    mode: 'development',
    devtool: false,
    entry: path.join(__dirname, '../support/plot_lifecycle_harness.js'),
    output: { path: directory, filename: 'plots.js' },
    resolve: {
      modules: [
        path.dirname(path.dirname(require.resolve('react/package.json'))),
        'node_modules',
      ],
      alias: {
        [path.resolve(__dirname, '../../js/panes/Pane.js')]: pane,
        'ml-savitzky-golay-generalized': smoothing,
      },
    },
    module: {
      rules: [
        {
          test: /\.js$/,
          exclude: /node_modules/,
          use: {
            loader: require.resolve('babel-loader'),
            options: {
              babelrc: false,
              configFile: false,
              presets: [require.resolve('@babel/preset-react')],
            },
          },
        },
      ],
    },
  });
  await new Promise((resolve, reject) =>
    compiler.run((error, stats) => {
      compiler.close(() => {
        if (error) reject(error);
        else if (stats.hasErrors()) reject(new Error(stats.toString()));
        else resolve();
      });
    })
  );
  bundle = fs.readFileSync(path.join(directory, 'plots.js'), 'utf8');
});

test.beforeEach(async ({ page }) => {
  const errors = [];
  pageErrors.set(page, errors);
  page.on('pageerror', (error) => errors.push(error.message));
  await page.route('**/plot-lifecycle', (route) =>
    route.fulfill({
      contentType: 'text/html',
      body: '<div id="root"></div>',
    })
  );
  await page.goto('/plot-lifecycle');
});

test.afterEach(async ({ page }) => {
  expect(pageErrors.get(page)).toEqual([]);
});

async function mockPlotly(page) {
  await page.evaluate(() => {
    window.draws = [];
    window.purged = [];
    window.resizes = 0;
    window.Plotly = {
      react(element) {
        element.on = () => element;
        element.removeListener = () => element;
        const draw = { element };
        window.draws.push(draw);
        return new Promise((resolve, reject) => {
          draw.resolve = () => {
            element._fullLayout = {};
            resolve(element);
          };
          draw.reject = reject;
          if (!window.holdDraws || element.id === 'anchor') draw.resolve();
        });
      },
      purge(element) {
        window.purged.push(element.id);
        delete element._fullLayout;
      },
      Plots: { resize: async () => window.resizes++ },
    };
  });
  await page.addScriptTag({ content: bundle });
}

test('purges on close but not on updates or resizing', async ({ page }) => {
  await mockPlotly(page);
  await page.evaluate(() => window.renderPlots());
  await page.evaluate(() => window.renderPlots({ revision: 2 }));
  await page.evaluate(() => {
    document.querySelector('section').style.width = '500px';
  });
  await expect
    .poll(() => page.evaluate(() => window.resizes))
    .toBeGreaterThan(0);
  expect(await page.evaluate(() => window.purged)).toEqual([]);
  await page.evaluate(() => window.renderPlots({ temporary: false }));
  await expect
    .poll(() => page.evaluate(() => window.purged))
    .toEqual(['temporary-2']);
});

test('closing during a redraw waits before purging the captured graph', async ({
  page,
}) => {
  await mockPlotly(page);
  await page.evaluate(() => {
    window.holdDraws = true;
    window.renderPlots();
    window.renderPlots({ temporary: false });
  });
  expect(await page.evaluate(() => window.purged)).toEqual([]);
  await page.evaluate(() => window.draws[1].resolve());
  await expect
    .poll(() => page.evaluate(() => window.purged))
    .toEqual(['temporary-1']);
  expect(
    await page.evaluate(() => Boolean(window.draws[1].element._fullLayout))
  ).toBe(false);
});

test('waits for older redraws even when the latest finishes first', async ({
  page,
}) => {
  await mockPlotly(page);
  await page.evaluate(() => {
    window.holdDraws = true;
    window.renderPlots();
    window.renderPlots({ revision: 2 });
    window.renderPlots({ temporary: false });
  });
  await page.evaluate(() => window.draws[2].resolve());
  expect(await page.evaluate(() => window.purged)).toEqual([]);
  await page.evaluate(() => window.draws[1].resolve());
  await expect
    .poll(() => page.evaluate(() => window.purged))
    .toEqual(['temporary-2']);
});

test('a failed redraw still releases its graph on close', async ({ page }) => {
  await mockPlotly(page);
  await page.evaluate(() => {
    window.holdDraws = true;
    window.renderPlots();
    window.renderPlots({ temporary: false });
    window.draws[1].reject(new Error('redraw failed'));
  });
  await expect
    .poll(() => page.evaluate(() => window.purged))
    .toEqual(['temporary-1']);
});

test('replayed mount effects do not purge a live plot', async ({ page }) => {
  await mockPlotly(page);
  await page.evaluate(() => window.renderPlots({ strict: true }));
  expect(await page.evaluate(() => window.purged)).toEqual([]);
  await page.evaluate(() =>
    window.renderPlots({ strict: true, temporary: false })
  );
  await expect
    .poll(() => page.evaluate(() => window.purged))
    .toEqual(['temporary-1']);
  expect(
    await page.evaluate(() =>
      Boolean(document.getElementById('anchor')._fullLayout)
    )
  ).toBe(true);
});

async function realPlotly(page) {
  const plotly =
    process.env.VISDOM_TEST_PLOTLY_PATH ||
    path.resolve(__dirname, '../../py/visdom/static/js/plotly-plotly.min.js');
  await page.addScriptTag({ path: plotly });
  await page.evaluate(() => {
    window.completed = 0;
    window.purges = 0;
    const react = Plotly.react,
      purge = Plotly.purge;
    Plotly.react = (...args) =>
      react(...args).then((result) => {
        window.completed++;
        return result;
      });
    Plotly.purge = (...args) => {
      window.purges++;
      return purge(...args);
    };
  });
  await page.addScriptTag({ content: bundle });
}

test('closing during an annotation waits for relayout before purge', async ({
  page,
}) => {
  await realPlotly(page);
  await page.addStyleTag({
    path: path.resolve(__dirname, '../../py/visdom/static/css/style.css'),
  });
  await page.evaluate(() => window.renderPlots({ readonly: false }));
  const graph = page.locator('#temporary-1');
  await graph.locator('[data-title="annotate points"]').click({ force: true });
  await graph.evaluate((el) => {
    el.emit('plotly_click', {
      points: [{ x: 0, y: 0, fullData: el._fullData[0] }],
    });
  });
  const note = page.locator('.annotate-editor input');
  await note.fill('checkpoint');
  await page.evaluate(() => {
    const relayout = Plotly.relayout;
    Plotly.relayout = (...args) =>
      new Promise((resolve, reject) => {
        window.finishNote = () => relayout(...args).then(resolve, reject);
      });
  });
  await note.press('Enter');
  await page.evaluate(() =>
    window.renderPlots({ temporary: false, readonly: false })
  );
  expect(await page.evaluate(() => window.purges)).toBe(0);
  await page.evaluate(() => window.finishNote());
  await expect.poll(() => page.evaluate(() => window.purges)).toBe(1);
});

test('a pending real Plotly redraw is disposed after closing', async ({
  page,
}) => {
  await realPlotly(page);
  await page.evaluate(() => window.renderPlots({ traceType: 'scatter3d' }));
  await expect.poll(() => page.evaluate(() => window.completed)).toBe(2);
  await page.evaluate(() => {
    const react = Plotly.react;
    // Delay a real update to an already initialized graph until after close.
    Plotly.react = (...args) =>
      new Promise((resolve, reject) => {
        window.finishDraw = () => react(...args).then(resolve, reject);
      });
    window.renderPlots({ revision: 2, traceType: 'scatter3d' });
    window.closedGraph = document.querySelector('[id^="temporary-"]');
    window.renderPlots({ temporary: false, traceType: 'scatter3d' });
  });
  expect(await page.evaluate(() => window.purges)).toBe(0);
  await page.evaluate(() => window.finishDraw());
  await expect.poll(() => page.evaluate(() => window.purges)).toBe(1);
  expect(
    await page.evaluate(() => Boolean(window.closedGraph._fullLayout))
  ).toBe(false);
});

test('repeatedly closing 3D panes preserves an existing WebGL plot', async ({
  page,
}) => {
  test.setTimeout(90000);
  await realPlotly(page);
  const session = await page.context().newCDPSession(page);
  for (let cycle = 0; cycle < 20; cycle++) {
    const completed = await page.evaluate(() => window.completed);
    await page.evaluate(
      (cycle) =>
        window.renderPlots({ revision: cycle, traceType: 'scatter3d' }),
      cycle
    );
    await expect
      .poll(() => page.evaluate(() => window.completed))
      .toBe(completed + (cycle === 0 ? 2 : 1));
    if (cycle === 0) {
      await page.evaluate(() => {
        const canvas = document.querySelector('#anchor canvas');
        window.anchorContext =
          canvas.getContext('webgl2') || canvas.getContext('webgl');
        window.anchorLost = false;
        canvas.addEventListener('webglcontextlost', () => {
          window.anchorLost = true;
        });
      });
    }
    await page.evaluate(() =>
      window.renderPlots({ temporary: false, traceType: 'scatter3d' })
    );
    await expect.poll(() => page.evaluate(() => window.purges)).toBe(cycle + 1);
    // Avoid depending on the runner's garbage collection schedule.
    await session.send('HeapProfiler.collectGarbage');
  }
  expect(await page.evaluate(() => window.anchorLost)).toBe(false);
  expect(await page.evaluate(() => window.anchorContext.isContextLost())).toBe(
    false
  );
  expect(
    await page.evaluate(() =>
      Boolean(document.getElementById('anchor')._fullLayout.scene)
    )
  ).toBe(true);
});
