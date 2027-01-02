/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { spawnSync } = require('child_process');
const { test, expect } = require('@playwright/test');
const {
  delaySaves,
  getPythonExecutable,
  runDemo,
  waitForPlotRender,
} = require('../support/helpers');

const plotSelector = '.layout .window .plotly-graph-div';

async function countPlotCalls(page) {
  await page.evaluate(() => {
    window.__plotCalls = { react: 0, resize: 0 };
    const react = Plotly.react;
    Plotly.react = function (...args) {
      window.__plotCalls.react += 1;
      return react.apply(this, args);
    };
    const resize = Plotly.Plots.resize;
    Plotly.Plots.resize = function (...args) {
      window.__plotCalls.resize += 1;
      return resize.apply(this, args);
    };
  });
}

const readPlotCalls = (page) => page.evaluate(() => window.__plotCalls);

async function openSmoothing(page, value) {
  await page.locator('.layout .window button[title="smooth lines"]').click();
  const slider = page.locator('.widget input[type="range"]');
  await expect(slider).toBeVisible();
  if (value !== undefined) await slider.fill(value);
  await page.waitForTimeout(800);
}

const openProperty = async (page, key) => {
  await page
    .locator('.layout .window button[title="properties"]')
    .first()
    .click();
  const row = page
    .locator('td.table-properties-name')
    .filter({ hasText: key })
    .first()
    .locator('xpath=..');
  return row.locator('td.table-properties-value input').first();
};

test.describe('plot redraws', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/');
    await runDemo(page, 'plot_line_basic');
    await waitForPlotRender(page);
  });

  test('draws an open freeform path and switches back to zoom', async ({
    page,
  }) => {
    const graph = page.locator(plotSelector).first();
    await graph.hover();
    await graph.getByRole('button', { name: 'Draw open freeform' }).click();
    await expect
      .poll(() => graph.evaluate((el) => el._fullLayout.dragmode))
      .toBe('drawopenpath');

    const area = await graph.locator('.nsewdrag').first().boundingBox();
    const x = area.x + area.width / 2;
    const y = area.y + area.height / 2;
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x + 15, y + 10, { steps: 3 });
    await page.mouse.move(x + 30, y, { steps: 3 });
    await page.mouse.up();
    await expect
      .poll(() => graph.evaluate((el) => el.layout.shapes?.[0]?.path))
      .toMatch(/^M/);

    await graph.getByRole('button', { name: 'Zoom', exact: true }).click();
    await expect
      .poll(() => graph.evaluate((el) => el._fullLayout.dragmode))
      .toBe('zoom');
  });

  test('a redraw does not also resize the plot', async ({ page }) => {
    await openSmoothing(page, '20');
    await countPlotCalls(page);

    await page.locator('.widget input[type="range"]').fill('40');
    await page.waitForTimeout(800);

    const calls = await readPlotCalls(page);
    expect(calls.react).toBeGreaterThan(0);
    expect(calls.resize).toBe(0);
  });

  test('resizing the pane still resizes the plot', async ({ page }) => {
    await countPlotCalls(page);

    await page.setViewportSize({ width: 820, height: 620 });
    await page.waitForTimeout(800);

    const calls = await readPlotCalls(page);
    expect(calls.resize).toBeGreaterThan(0);
  });

  test('typing a note does not redraw the plot', async ({ page }) => {
    await page.locator(plotSelector).first().hover();
    await page
      .locator('.modebar-btn[data-title="annotate points"]')
      .click({ force: true });

    await page.evaluate((selector) => {
      const graph = document.querySelector(selector);
      const trace = graph._fullData[0];
      graph.emit('plotly_click', {
        points: [{ x: trace.x[0], y: trace.y[0], fullData: trace }],
        event: { clientX: 120, clientY: 120 },
      });
    }, plotSelector);

    const note = page.locator('.annotate-editor input');
    await expect(note).toBeVisible();
    await page.waitForTimeout(800);
    await countPlotCalls(page);

    await note.pressSequentially('converged', { delay: 20 });
    await page.waitForTimeout(800);

    await expect(note).toHaveValue('converged');
    const calls = await readPlotCalls(page);
    expect(calls.react).toBe(0);
  });

  test('editing a property redraws the plot', async ({ page }) => {
    await countPlotCalls(page);

    const value = await openProperty(page, 'type');
    await value.fill('bar');
    await value.press('Enter');
    await page.waitForTimeout(800);

    const calls = await readPlotCalls(page);
    expect(calls.react).toBeGreaterThan(0);
    await expect
      .poll(() =>
        page.evaluate(
          (selector) => document.querySelector(selector)._fullData[0].type,
          plotSelector
        )
      )
      .toBe('bar');
  });

  test('a numeric property stays a number', async ({ page }) => {
    const value = await openProperty(page, 'marker.line.width');
    await value.fill('5');
    await value.press('Enter');
    await page.waitForTimeout(800);

    const width = await page.evaluate(
      (selector) => document.querySelector(selector).data[0].marker.line.width,
      plotSelector
    );
    expect(width).toBe(5);
  });

  test('a rejected numeric property edit restores the editor', async ({
    page,
  }) => {
    const value = await openProperty(page, 'marker.line.width');
    await value.fill('5');
    await value.press('Enter');
    await page.waitForTimeout(800);

    await value.fill('');
    await value.press('Enter');
    await page.waitForTimeout(800);

    await expect(value).toHaveValue('5');
    const width = await page.evaluate(
      (selector) => document.querySelector(selector).data[0].marker.line.width,
      plotSelector
    );
    expect(width).toBe(5);
  });

  test('a resize while the plot redraws still ends at the pane size', async ({
    page,
  }) => {
    await page
      .locator('.layout .window button[title="smooth lines"]')
      .first()
      .click();
    await page.setViewportSize({ width: 780, height: 600 });
    await page.waitForTimeout(1500);

    const sizes = await page.evaluate((selector) => {
      const graph = document.querySelector(selector);
      return { drawn: graph._fullLayout.width, pane: graph.clientWidth };
    }, plotSelector);
    expect(Math.abs(sizes.drawn - sizes.pane)).toBeLessThanOrEqual(2);
  });

  test('the smoothed overlay reuses the plotted x data', async ({ page }) => {
    const before = await page.evaluate(
      (selector) => document.querySelector(selector).data[0].y.slice(),
      plotSelector
    );

    await openSmoothing(page, '40');

    const shared = await page.evaluate((selector) => {
      const traces = document.querySelector(selector).data;
      for (let i = 0; i < traces.length; i++) {
        for (let j = i + 1; j < traces.length; j++) {
          if (traces[i].x && traces[i].x === traces[j].x) {
            return {
              sharesX: true,
              ownY: traces[i].y !== traces[j].y,
              sourceY: traces[i].y.slice(),
            };
          }
        }
      }
      return { sharesX: false };
    }, plotSelector);

    expect(shared.sharesX).toBe(true);
    expect(shared.ownY).toBe(true);
    expect(shared.sourceY).toEqual(before);
  });
});

test('smoothed lines are hidden and shown with their line', async ({
  page,
  request,
}) => {
  const eid = 'smooth-legend-' + Date.now();
  const x = [...Array(20).keys()];
  const line = (name, x, y) => ({ type: 'scatter', mode: 'lines', name, x, y });
  const post = async (route, data) => {
    const response = await request.post(route, {
      data: { eid, win: 'loss', ...data },
    });
    expect(response.ok()).toBeTruthy();
  };
  const train = x.map((v) => v % 3);
  const val = x.map((v) => 5 + (v % 4));
  await post('/events', {
    layout: { showlegend: true },
    data: [line('train', x, train), line('val', x, val)],
  });
  await page.goto('/env/' + eid);
  await waitForPlotRender(page);
  await openSmoothing(page, '5');

  // every line is there twice, the original and its smoothed copy
  const graph = page.locator(plotSelector);
  const visible = () =>
    graph.evaluate((el) =>
      el._fullData
        .filter((trace) => trace.x?.length && trace.visible === true)
        .map((trace) => trace.name)
    );
  const legend = graph.locator('.legendtoggle');
  await expect.poll(visible).toEqual(['train', 'val', 'train', 'val']);

  await legend.nth(1).click();
  await expect.poll(visible).toEqual(['train', 'train']);

  // still in step after a live update
  await post('/update', { append: true, data: [line('train', [20], [1])] });
  await expect.poll(() => graph.evaluate((el) => el.data[0].x.length)).toBe(21);
  expect(await visible()).toEqual(['train', 'train']);
  await legend.nth(1).click();
  await expect.poll(visible).toEqual(['train', 'val', 'train', 'val']);

  await page.waitForTimeout(600); // not a double click with the last one
  await legend.nth(0).dblclick();
  await expect.poll(visible).toEqual(['train', 'train']);
});

test('a line keeps its own opacity, also after smoothing', async ({
  page,
  request,
}) => {
  const eid = 'line-opacity-' + Date.now();
  const x = [...Array(20).keys()];
  const y = x.map((v) => v % 3);
  const line = { type: 'scatter', mode: 'lines', x, y };
  const post = async (route, data) => {
    const response = await request.post(route, {
      data: { eid, win: 'loss', ...data },
    });
    expect(response.ok()).toBeTruthy();
  };
  const data = [
    { ...line, name: 'raw', opacity: 0.2 },
    { ...line, name: 'average' },
  ];
  await post('/events', { data, layout: {} });
  await page.goto('/env/' + eid);
  await waitForPlotRender(page);

  const graph = page.locator(plotSelector);
  const opacities = () =>
    graph.evaluate((el) =>
      el._fullData
        .filter((trace) => trace.x?.length && trace.visible === true)
        .map((trace) => Number(trace.opacity.toFixed(4)))
    );
  expect(await opacities()).toEqual([0.2, 1]);

  // the lines are faded and their smoothed copies are not
  await openSmoothing(page, '5');
  const smoothed = [0.07, 0.35, 0.2, 1];
  await expect.poll(opacities).toEqual(smoothed);
  await post('/update', {
    append: true,
    name: 'raw',
    data: [{ ...line, name: 'raw', x: [20], y: [1] }],
  });
  await expect
    .poll(() => graph.evaluate((el) => el._fullData[0].x.length))
    .toBe(21);
  expect(await opacities()).toEqual(smoothed);

  // an edit is kept, also when it's the value the line is faded to
  const opacity = await openProperty(page, 'opacity');
  await expect(opacity).toHaveValue('0.2');
  await opacity.fill(String(0.35 * 0.2));
  await opacity.press('Enter');
  await expect.poll(opacities).toEqual([0.0245, 0.35, 0.07, 1]);

  // a line that is hidden while it's faded stays hidden
  await page.locator('.layout .window button[title="properties"]').click();
  await graph.locator('.legendtoggle').nth(1).click();
  await expect.poll(opacities).toEqual([0.0245, 0.07]);
  await page.locator('.layout .window button[title="smooth lines"]').click();
  await expect.poll(opacities).toEqual([0.07]);
});

test('a 2D mesh keeps its opacity and offers no smoothing', async ({
  page,
}) => {
  await page.goto('/');
  await runDemo(page, 'plot_special_mesh_2d');
  const graphs = page.locator(plotSelector);
  await expect(graphs).toHaveCount(2);
  await expect
    .poll(() =>
      graphs.evaluateAll((els) => els.map((el) => el.data?.[0]?.opacity))
    )
    .toEqual([0.25, 0.25]);
  await expect(page.locator('button[title="smooth lines"]')).toHaveCount(0);
});

test('smoothing leaves the gaps in a line empty', async ({ page, request }) => {
  const eid = 'smooth-gaps-' + Date.now();
  const steps = [...Array(12).keys()];
  const slope = steps.map((v) => 100 + 10 * v);
  const replace = (list, at, value) =>
    list.map((v, i) => (at.includes(i) ? value : v));
  const last = [8, 9, 10, 11];
  const noisy = steps.map((v) => (v === 5 ? null : 100 + 4 * (v % 2)));
  const curve = steps.map((v) => (v > 4 ? null : 100 + v * v));

  const trace = (name, y, x = steps) => {
    return { type: 'scatter', mode: 'lines', name, x, y };
  };
  const data = [
    trace('middle', replace(slope, [5], null)),
    trace('start', replace(slope, [0, 1, 2], null)),
    trace('end', replace(slope, last, null)),
    // points without an x are not drawn, so their y must not count either
    trace('noX', replace(slope, [5], 999), replace(steps, [5], null)),
    trace('shortX', replace(slope, last, 999), steps.slice(0, 8)),
    trace('nanX', replace(slope, [5], 999), replace(steps, [5], '<NaN>')),
    trace('undefX', replace(slope, [5], 999), replace(steps, [5], '<undef>')),
    trace('infiniteY', replace(slope, [5], '<Infinity>')),
    trace('tooShort', curve),
    trace('noisy', noisy),
    // the difference between these two is too large for a number
    trace('huge', [1e308, -1e308, ...slope.slice(2)]),
  ];
  const response = await request.post('/events', {
    data: { eid, win: 'loss', layout: {}, data },
  });
  expect(response.ok()).toBeTruthy();
  // JSON cannot hold these values, so put them in when the page reads it
  await page.addInitScript(() => {
    const special = new Map([
      ['<NaN>', NaN],
      ['<undef>', undefined],
      ['<Infinity>', Infinity],
    ]);
    const parse = JSON.parse;
    JSON.parse = (text) =>
      parse(text, (_, value) =>
        special.has(value) ? special.get(value) : value
      );
  });
  await page.goto('/env/' + eid);
  await waitForPlotRender(page);
  await openSmoothing(page, '5');

  // calcdata holds the points Plotly has drawn, a gap has no y there
  const drawn = await page
    .locator(plotSelector)
    .evaluate((graph) =>
      graph.calcdata
        .filter(([{ trace }]) => trace.name && trace.showlegend === false)
        .map((points) => [
          points[0].trace.name,
          points.map(({ y }) => (y === undefined ? null : +y.toFixed(6))),
        ])
    );
  const { noisy: smoothed, huge, ...unchanged } = Object.fromEntries(drawn);
  expect(huge).not.toContain(null);
  // smoothing a straight line gives the same line back
  expect(unchanged).toEqual({
    middle: replace(slope, [5], null),
    start: replace(slope, [0, 1, 2], null),
    end: replace(slope, last, null),
    noX: replace(slope, [5], null),
    shortX: slope.slice(0, 8),
    nanX: replace(slope, [5], null),
    undefX: replace(slope, [5], null),
    infiniteY: replace(slope, [5], null),
    tooShort: curve,
  });
  expect(smoothed).not.toEqual(noisy);
  expect(smoothed.indexOf(null)).toBe(5);
  expect(smoothed.lastIndexOf(null)).toBe(5);
});

test('closing a 3D pane waits for its redraw and purges only that plot', async ({
  page,
  request,
}) => {
  const eid = 'plot-close-' + Date.now();
  const plot = async (win) => {
    const data = [{ type: 'scatter3d', name: win, x: [1], y: [2], z: [3] }];
    const response = await request.post('/events', {
      data: { eid, win, data, layout: {}, opts: { title: win } },
    });
    expect(response.ok()).toBeTruthy();
  };
  const pane = (win) => page.locator('.window').filter({ hasText: win });
  const context = (win) =>
    pane(win)
      .locator('canvas')
      .first()
      .evaluateHandle(
        (canvas) => canvas.getContext('webgl2') || canvas.getContext('webgl')
      );
  await plot('survivor');
  await page.goto('/env/' + eid);
  const survivor = await context('survivor');
  await page.evaluate(() => {
    window.purged = [];
    const { purge, react } = Plotly;
    Plotly.purge = (graph) => {
      window.purged.push(graph.data[0].name);
      return purge(graph);
    };
    Plotly.react = async (...args) => {
      const graph = await react(...args);
      if (graph.data[0].name === 'temporary') {
        const redraw = Promise.withResolvers();
        window.finishRedraw = redraw.resolve;
        await redraw.promise;
      }
      return graph;
    };
  });
  await plot('temporary');
  await page.waitForFunction(() => Boolean(window.finishRedraw));
  const closed = await context('temporary');
  await pane('temporary').getByTitle('close', { exact: true }).click();
  await expect(pane('temporary')).toHaveCount(0);
  expect(await page.evaluate(() => window.purged)).toEqual([]);
  await page.evaluate(() => window.finishRedraw());
  await expect
    .poll(() => page.evaluate(() => window.purged))
    .toEqual(['temporary']);
  expect(await closed.evaluate((gl) => gl.isContextLost())).toBe(true);
  expect(await survivor.evaluate((gl) => gl.isContextLost())).toBe(false);
});

const dragOnPlot = async (page, graph, offset) => {
  const area = await graph.locator('.nsewdrag').first().boundingBox();
  await page.mouse.move(area.x + 40, area.y + offset);
  await page.mouse.down();
  await page.mouse.move(area.x + 90, area.y + offset + 20, { steps: 5 });
  await page.mouse.up();
};

const drawShape = async (page, graph) => {
  await graph.hover();
  await graph.getByRole('button', { name: 'Draw open freeform' }).click();
  await dragOnPlot(page, graph, 40);
};

test('a shape drawn while the plot is updating is saved', async ({
  page,
  request,
}) => {
  const eid = 'draw-while-updating-' + Date.now();
  const win = 'loss';
  const trace = (x) => ({ type: 'scatter', name: 'loss', x, y: x });
  await request.post('/events', {
    data: { eid, win, opts: {}, layout: {}, data: [trace([0, 1, 2])] },
  });
  await page.goto('/env/' + eid);
  const graph = page.locator(plotSelector);
  await waitForPlotRender(page);

  let updating = true;
  let refused = 0;
  const updates = (async () => {
    for (let i = 3; updating; i++) {
      const response = await request.post('/update', {
        data: { eid, win, append: true, data: [trace([i])] },
      });
      if (!response.ok()) refused += 1;
      await page.waitForTimeout(50);
    }
  })();

  const plottedPoints = () => graph.evaluate((el) => el.data[0].x.length);
  const before = await plottedPoints();
  await drawShape(page, graph);
  await page.waitForTimeout(1000);
  expect(await plottedPoints()).toBeGreaterThan(before);
  updating = false;
  await updates;
  expect(refused).toBe(0);

  const saved = await request.post('/win_data', { data: { eid, win } });
  expect((await saved.json()).content.layout.shapes).toHaveLength(1);
  await page.reload();
  await expect
    .poll(() => graph.evaluate((el) => el.layout?.shapes?.length))
    .toBe(1);
});

test('a shape is not copied to a plot that replaces the one it is drawn on', async ({
  page,
  request,
}) => {
  const eid = 'draw-then-replace-' + Date.now();
  const win = 'loss';
  const send = async (y) => {
    const shapes = [{ type: 'line', x0: 0, x1: 1, y0: y, y1: y }];
    const data = [{ type: 'scatter', x: [0, 1, 2], y: [0, 1, 2] }];
    const response = await request.post('/events', {
      data: { eid, win, opts: {}, layout: { shapes }, data },
    });
    expect(response.ok()).toBeTruthy();
  };
  const savedShapes = async () => {
    const saved = await request.post('/win_data', { data: { eid, win } });
    return (await saved.json()).content.layout.shapes;
  };
  await send(1);
  await page.goto('/env/' + eid);
  await waitForPlotRender(page);

  // Hold back a save that waits for a timer until the plot is replaced.
  await page.evaluate(() => {
    const original = window.setTimeout;
    const held = [];
    window.setTimeout = (callback, delay, ...args) =>
      delay >= 300
        ? held.push(() => callback(...args))
        : original(callback, delay, ...args);
    window.runHeld = () => held.forEach((run) => run());
  });
  await drawShape(page, page.locator(plotSelector));
  await expect.poll(async () => (await savedShapes()).length).toBe(2);
  await send(2);
  await page.evaluate(() => window.runHeld());
  await page.waitForTimeout(1000);
  expect((await savedShapes()).map((shape) => shape.y0)).toEqual([2]);
});

test('shapes drawn in quick succession are saved in order', async ({
  page,
  request,
}) => {
  const eid = 'draw-twice-' + Date.now();
  const win = 'loss';
  const data = [{ type: 'scatter', x: [0, 1, 2], y: [0, 1, 2] }];
  await request.post('/events', {
    data: { eid, win, opts: {}, layout: {}, data },
  });
  await delaySaves(page, [1000, 1500]);
  await page.goto('/env/' + eid);
  const graph = page.locator(plotSelector);
  await waitForPlotRender(page);
  const shown = () => graph.evaluate((el) => el.layout.shapes?.length);
  const saved = async () => {
    const pane = await request.post('/win_data', { data: { eid, win } });
    return (await pane.json()).content.layout.shapes?.length;
  };

  await drawShape(page, graph);
  await dragOnPlot(page, graph, 80);
  await expect.poll(saved).toBe(1);
  // the answer to the first save must not remove the second shape
  await page.waitForTimeout(300);
  expect(await shown()).toBe(2);
  // the plot was redrawn, and the draw tool is still on
  await dragOnPlot(page, graph, 120);
  await expect.poll(saved).toBe(3);
  await page.waitForTimeout(700);
  expect(await saved()).toBe(3);
  expect(await shown()).toBe(3);
});

test('an unanswered edit stays on its own history frame', async ({
  page,
  request,
}) => {
  const eid = 'draw-history-' + Date.now();
  const win = 'loss';
  const content = {
    data: [{ type: 'scatter', x: [0, 1, 2], y: [0, 1, 2] }],
    layout: { shapes: [] },
  };
  const data = [{ type: 'plot_history', content }];
  await request.post('/events', { data: { eid, win, opts: {}, data } });
  await request.post('/update', { data: { eid, win, opts: {}, data } });
  await delaySaves(page, [1000, 1000]);
  await page.goto('/env/' + eid);
  const graph = page.locator(plotSelector);
  await waitForPlotRender(page);
  const slider = page.locator('.widget input[type="range"]');
  await slider.fill('0');
  const shown = () => graph.evaluate((el) => el.layout.shapes?.length);
  const line = { type: 'line', x0: 0, x1: 1, y0: 1, y1: 1 };
  for (const shapes of [[], [line]]) {
    await graph.evaluate((el, s) => Plotly.relayout(el, { shapes: s }), shapes);
  }
  await expect.poll(shown).toBe(1);

  await slider.fill('1');
  await expect.poll(shown).toBe(0);
  await page.waitForTimeout(2500);
  expect(await shown()).toBe(0);
  const pane = await request.post('/win_data', { data: { eid, win } });
  const frames = (await pane.json()).content;
  expect(frames.map(({ layout }) => layout.shapes.length)).toEqual([1, 0]);
  await slider.fill('0');
  await expect.poll(shown).toBe(1);
});

test('a live rolling trace keeps its newest samples', async ({
  page,
  request,
}) => {
  const eid = 'rolling-' + Date.now();
  const trace = (x) => ({ type: 'scatter', name: 'loss', x, y: x });
  const win = 'loss';
  const post = async (route, data) => {
    const response = await request.post(route, { data: { eid, win, ...data } });
    expect(response.ok()).toBeTruthy();
  };
  await post('/events', {
    opts: { max_points: 3 },
    layout: {},
    data: [trace([0, 1, 2, 3])],
  });
  await page.goto('/env/' + eid);
  const xs = () =>
    page.locator(plotSelector).evaluate((graph) => graph.data[0].x);
  await expect.poll(xs).toEqual([1, 2, 3]);
  await post('/update', { append: true, data: [trace([4, 5])] });
  await expect.poll(xs).toEqual([3, 4, 5]);
  await page.reload();
  await expect.poll(xs).toEqual([3, 4, 5]);
});

test('zoomed date or category plot resets x-axis type and range on numeric update', async ({
  page,
  request,
}) => {
  const eid = 'xaxis-reset-' + Date.now();
  const win = 'dual-axis-transition';
  const post = async (data, layout) => {
    const response = await request.post('/events', {
      data: { eid, win, layout, data },
    });
    expect(response.ok()).toBeTruthy();
  };
  const graph = page.locator(plotSelector);
  const readXAxis = () =>
    graph.evaluate((el) => ({
      type: el._fullLayout?.xaxis?.type,
      autorange: el._fullLayout?.xaxis?.autorange,
      range: el._fullLayout?.xaxis?.range,
    }));

  await post(
    [
      {
        type: 'scatter',
        name: 'y1',
        x: ['2023-01-01', '2023-01-02', '2023-01-03'],
        y: [1, 2, 3],
      },
    ],
    { xaxis: { type: 'date' } }
  );
  await page.goto('/env/' + eid);
  await expect.poll(async () => (await readXAxis()).type).toBe('date');

  await graph.evaluate((el) =>
    Plotly.relayout(el, {
      'xaxis.autorange': false,
      'xaxis.range': ['2023-01-01 12:00', '2023-01-02 12:00'],
    })
  );
  await expect.poll(async () => (await readXAxis()).autorange).toBe(false);

  await post(
    [{ type: 'scatter', name: 'y1', x: [10, 20, 30], y: [4, 5, 6] }],
    {}
  );
  await expect
    .poll(async () => {
      const axis = await readXAxis();
      return (
        axis.type === 'linear' &&
        axis.autorange === true &&
        Array.isArray(axis.range) &&
        axis.range[0] <= 10 &&
        axis.range[1] >= 30
      );
    })
    .toBe(true);

  await post(
    [{ type: 'scatter', name: 'y1', x: ['A', 'B', 'C'], y: [1, 2, 3] }],
    { xaxis: { type: 'category' } }
  );
  await expect.poll(async () => (await readXAxis()).type).toBe('category');

  await graph.evaluate((el) =>
    Plotly.relayout(el, {
      'xaxis.autorange': false,
      'xaxis.range': [0.2, 1.5],
    })
  );
  await expect.poll(async () => (await readXAxis()).autorange).toBe(false);

  await post(
    [{ type: 'scatter', name: 'y1', x: [100, 200, 300], y: [4, 5, 6] }],
    {}
  );
  await expect
    .poll(async () => {
      const axis = await readXAxis();
      return (
        axis.type === 'linear' &&
        axis.autorange === true &&
        Array.isArray(axis.range) &&
        axis.range[0] <= 100 &&
        axis.range[1] >= 300
      );
    })
    .toBe(true);
});

test('zoomed date chart resets x-axis type and range when replaced by a categorical bar chart', async ({
  page,
  request,
}) => {
  const eid = 'xaxis-bar-reset-' + Date.now();
  const win = 'date-to-bar-transition';
  const post = async (data, layout) => {
    const response = await request.post('/events', {
      data: { eid, win, layout, data },
    });
    expect(response.ok()).toBeTruthy();
  };
  const graph = page.locator(plotSelector);
  const readXAxis = () =>
    graph.evaluate((el) => ({
      traceType: el._fullData?.[0]?.type,
      type: el._fullLayout?.xaxis?.type,
      autorange: el._fullLayout?.xaxis?.autorange,
      range: el._fullLayout?.xaxis?.range,
    }));

  await post(
    [
      {
        type: 'scatter',
        name: 'y1',
        x: ['2023-01-01', '2023-01-02', '2023-01-03'],
        y: [1, 2, 3],
      },
    ],
    { xaxis: { type: 'date' } }
  );
  await page.goto('/env/' + eid);
  await expect.poll(async () => (await readXAxis()).type).toBe('date');

  await graph.evaluate((el) =>
    Plotly.relayout(el, {
      'xaxis.autorange': false,
      'xaxis.range': ['2023-01-01 12:00', '2023-01-02 12:00'],
    })
  );
  await expect.poll(async () => (await readXAxis()).autorange).toBe(false);

  // Bar charts sent by vis.bar(..., opts={'rownames': [...]}) omit layout.xaxis
  await post(
    [{ type: 'bar', x: ['train', 'val', 'test'], y: [10, 20, 15] }],
    {}
  );
  await expect
    .poll(async () => {
      const axis = await readXAxis();
      return (
        axis.traceType === 'bar' &&
        axis.type === 'category' &&
        axis.autorange === true &&
        Array.isArray(axis.range) &&
        typeof axis.range[0] === 'number' &&
        axis.range[0] <= 0 &&
        axis.range[1] >= 2
      );
    })
    .toBe(true);

  // Updating with the same categorical axis type should preserve user zoom
  await graph.evaluate((el) =>
    Plotly.relayout(el, {
      'xaxis.autorange': false,
      'xaxis.range': [0.2, 1.5],
    })
  );
  await expect.poll(async () => (await readXAxis()).autorange).toBe(false);

  await post(
    [{ type: 'bar', x: ['train', 'val', 'test'], y: [12, 18, 22] }],
    {}
  );
  await expect
    .poll(async () => {
      const axis = await readXAxis();
      return axis.type === 'category' && axis.autorange === false;
    })
    .toBe(true);

  // Replacing the zoomed categorical bar chart with date data resets zoom again
  await post(
    [
      {
        type: 'scatter',
        name: 'y1',
        x: ['2023-01-01', '2023-01-02', '2023-01-03'],
        y: [1, 2, 3],
      },
    ],
    {}
  );
  await expect
    .poll(async () => {
      const axis = await readXAxis();
      return (
        axis.traceType === 'scatter' &&
        axis.type === 'date' &&
        axis.autorange === true
      );
    })
    .toBe(true);
});

test.describe('the view a user picked', () => {
  let eid;
  const post = async (request, data, layout) => {
    const response = await request.post('/events', {
      data: { eid, win: 'plot', data, layout },
    });
    expect(response.ok()).toBeTruthy();
  };

  async function drag(page, locator) {
    const box = await locator.boundingBox();
    const x = box.x + box.width / 2;
    const y = box.y + box.height / 2;
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x + 60, y + 40, { steps: 8 });
    await page.mouse.up();
  }

  // send a change and wait until Plotly has drawn it
  async function redraw(graph, send) {
    await graph.evaluate((el) => {
      window.redrawn = new Promise((done) =>
        el.once('plotly_afterplot', () => done())
      );
    });
    await send();
    await graph.evaluate(() => window.redrawn);
  }

  test.beforeEach(() => {
    eid = 'keep-view-' + Date.now();
  });

  test('stays when a 3D plot is redrawn', async ({ page, request }) => {
    // Plotly happens to keep the view of a plain slope, so draw waves
    const row = [...Array(8).keys()];
    const surface = (step) => [
      {
        type: 'surface',
        name: `step ${step}`,
        z: row.map((x) => row.map((y) => Math.sin(x * step + y))),
      },
    ];
    const graph = page.locator(plotSelector);
    const eye = () =>
      graph.evaluate((el) => el._fullLayout?.scene?._scene?.getCamera().eye);
    const step = () => graph.evaluate((el) => el.data?.[0].name);

    await post(request, surface(2), { scene: {} });
    await page.goto('/env/' + eid);
    await expect.poll(async () => (await eye())?.x).toBeCloseTo(1.25);

    await drag(page, graph.locator('.gl-container canvas').first());
    await expect
      .poll(() => graph.evaluate((el) => el.layout.scene.camera))
      .toBeTruthy();
    const rotated = await eye();
    expect(rotated.x).not.toBeCloseTo(1.25, 1);

    for (const next of [3, 4]) {
      await redraw(graph, () => post(request, surface(next), { scene: {} }));
      expect(await step()).toBe(`step ${next}`);
      const kept = await eye();
      for (const axis of ['x', 'y', 'z']) {
        expect(kept[axis]).toBeCloseTo(rotated[axis], 2);
      }
    }

    // a camera set by the script is used
    const camera = { eye: { x: 0, y: 0, z: 2.5 } };
    await post(request, surface(5), { scene: { camera } });
    await expect.poll(async () => (await eye()).z).toBeCloseTo(2.5, 2);

    // null asks for the default camera
    await post(request, surface(6), { scene: { camera: null } });
    await expect.poll(async () => (await eye()).z).toBeCloseTo(1.25, 2);

    // no scene is left behind when the plot is not 3D anymore
    const line = [{ type: 'scatter', name: 'line', x: [0, 1], y: [0, 1] }];
    await post(request, line, {});
    await expect.poll(step).toBe('line');
    expect(await graph.evaluate((el) => 'scene' in el.layout)).toBe(false);
  });

  test('stays when points are added to a 3D plot', async ({
    page,
    request,
  }) => {
    const trace = (x) => ({
      type: 'scatter3d',
      mode: 'markers',
      name: 'a',
      x,
      y: x.map((v) => v * v),
      z: x.map((v) => Math.sin(v)),
    });
    const graph = page.locator(plotSelector);
    const eye = () =>
      graph.evaluate((el) => el._fullLayout?.scene?._scene?.getCamera().eye.x);
    const update = async (x, layout = {}) => {
      await redraw(graph, async () => {
        const response = await request.post('/update', {
          data: { eid, win: 'plot', data: [trace(x)], layout, append: true },
        });
        expect(response.ok()).toBeTruthy();
      });
      expect(await graph.evaluate((el) => el.data[0].x.at(-1))).toBe(x.at(-1));
    };

    await post(request, [trace([0, 1, 2, 3])], { scene: {} });
    await page.goto('/env/' + eid);
    await expect.poll(eye).toBeCloseTo(1.25);

    const canvas = graph.locator('.gl-container canvas').first();
    await canvas.hover();
    let last = await eye();
    for (const x of [4, 5, 6]) {
      if (x === 6) {
        await drag(page, canvas);
        await page.waitForTimeout(500);
        last = await eye();
      }
      let zoomed;
      // Plotly ignores a scroll that comes right after a redraw
      await expect(async () => {
        await page.mouse.wheel(0, 120);
        await page.waitForTimeout(500); // the zoom is animated
        zoomed = await eye();
        expect(zoomed).toBeGreaterThan(last + 0.1);
      }).toPass();
      await update([x]);
      last = await eye();
      expect(last).toBeCloseTo(zoomed, 2);
    }

    // a camera set by the script is used
    const camera = { eye: { x: 0.5, y: 0, z: 2.5 } };
    await update([7], { scene: { camera } });
    await expect.poll(eye).toBeCloseTo(0.5, 2);
  });

  test('stays on both y axes', async ({ page, request }) => {
    const lines = (last) => [
      { type: 'scatter', mode: 'lines', x: [0, 1, 2, 3], y: [1, 3, 2, last] },
      {
        type: 'scatter',
        mode: 'lines',
        x: [0, 1, 2, 3],
        y: [10, 80, 40, last * 10],
        yaxis: 'y2',
      },
    ];
    const layout = { yaxis2: { overlaying: 'y', side: 'right' } };
    const graph = page.locator(plotSelector);
    const ranges = () =>
      graph.evaluate((el) =>
        ['xaxis', 'yaxis', 'yaxis2'].map((axis) => el._fullLayout[axis].range)
      );

    await post(request, lines(4), layout);
    await page.goto('/env/' + eid);
    await waitForPlotRender(page);
    const initial = await ranges();
    await drag(page, graph.locator('.nsewdrag').first());
    await expect.poll(ranges).not.toEqual(initial);
    const zoomed = await ranges();
    expect(zoomed[2]).not.toEqual(initial[2]);

    // also when the script leaves out the right axis or sends new ranges
    const range = [0, 200];
    const newRanges = {
      xaxis: { range },
      yaxis: { range },
      yaxis2: { ...layout.yaxis2, range },
    };
    for (const [last, next] of [
      [9, layout],
      [8, {}],
      [7, newRanges],
    ]) {
      await redraw(graph, () => post(request, lines(last), next));
      expect(await graph.evaluate((el) => el.data[0].y[3])).toBe(last);
      expect(await ranges()).toEqual(zoomed);
    }
  });

  const shown = (graph) =>
    graph.evaluate((el) => el._fullData.map((trace) => trace.visible));

  test('stays when a figure with a menu is redrawn', async ({
    page,
    request,
  }) => {
    // the traces have no name, only the first one is shown at the start
    const layers = [0, 1, 2];
    const only = (layer) => layers.map((k) => k === layer);
    const traces = layers.map((k) => ({
      type: 'scatter',
      x: [0, 1],
      y: [k, k + 1],
      visible: k === 0,
    }));
    const buttons = layers.map((k) => ({
      label: 'layer ' + k,
      method: 'update',
      args: [{ visible: only(k) }],
    }));
    const layout = { updatemenus: [{ buttons }] };
    const send = () => post(request, traces, layout);
    const graph = page.locator(plotSelector);

    await send();
    await page.goto('/env/' + eid);
    await waitForPlotRender(page);
    await redraw(graph, send);
    expect(await shown(graph)).toEqual(only(0));

    await graph.locator('.updatemenu-header').click();
    await graph.locator('.updatemenu-dropdown-button').nth(2).click();
    await expect.poll(() => shown(graph)).toEqual(only(2));
    await redraw(graph, send);
    expect(await shown(graph)).toEqual(only(2));
    const header = graph.locator('.updatemenu-header');
    await expect(header).toContainText('layer 2');

    // a menu that is added in front does not get the choice of the other one
    const scales = ['linear', 'log'].map((type) => ({
      label: type,
      method: 'relayout',
      args: ['yaxis.type', type],
    }));
    layout.updatemenus.unshift({ buttons: scales, y: 0.5 });
    await redraw(graph, send);
    await expect(header).toContainText(['linear', 'layer 2']);

    // the script renames the entries, for example to show a new score
    buttons.forEach((button, k) => (button.label = `score ${k}`));
    await redraw(graph, send);
    await expect(header).toContainText(['linear', 'score 2']);
    expect(await shown(graph)).toEqual(only(2));

    // 'score 2' is now the label of another entry
    buttons.forEach((button, k) => (button.label = `score ${k + 1}`));
    await redraw(graph, send);
    await expect(header).toContainText(['linear', 'score 3']);
    expect(await shown(graph)).toEqual(only(2));

    // without the picked layer, the plot starts the way the script sent it
    traces.pop();
    buttons.pop();
    buttons.forEach(({ args }) => args[0].visible.pop());
    await redraw(graph, send);
    await expect(header).toContainText(['linear', 'score 1']);
    expect(await shown(graph)).toEqual([true, false]);

    // the same when the whole menu is gone
    await header.nth(1).click();
    await graph.locator('.updatemenu-dropdown-button').nth(1).click();
    await expect.poll(() => shown(graph)).toEqual([false, true]);
    layout.updatemenus.pop();
    await redraw(graph, send);
    expect(await shown(graph)).toEqual([true, false]);
  });

  test('stays when a line is hidden in the properties', async ({
    page,
    request,
  }) => {
    const lines = ['a', 'b'].map((name) => ({
      type: 'scatter',
      name,
      x: [0, 1],
      y: [0, 1],
      visible: true,
    }));
    const send = () => post(request, lines, {});
    const graph = page.locator(plotSelector);
    await send();
    await page.goto('/env/' + eid);
    await waitForPlotRender(page);

    const visible = await openProperty(page, 'visible');
    await visible.click();
    await expect.poll(() => shown(graph)).toEqual([false, true]);
    await redraw(graph, send);
    expect(await shown(graph)).toEqual([false, true]);
  });

  test('stays when the menus are not a list', async ({ page, request }) => {
    const line = (last) => [{ type: 'scatter', x: [0, 1], y: [0, last] }];
    const menu = { buttons: [{ label: 'a', method: 'skip' }] };
    const slider = { steps: [{ label: 'a', method: 'skip' }] };
    const graph = page.locator(plotSelector);
    await post(request, line(1), { updatemenus: menu, sliders: slider });
    await page.goto('/env/' + eid);
    await waitForPlotRender(page);

    const layout = {
      updatemenus: [{ buttons: { 0: menu.buttons[0] } }, null],
      sliders: { 0: slider },
    };
    await redraw(graph, () => post(request, line(2), layout));
    expect(await graph.evaluate((el) => el.data[0].y[1])).toBe(2);
  });

  test('stays on buttons with the same label and on a button that is off', async ({
    page,
    request,
  }) => {
    const only = (layer) => [0, 1].map((k) => k === layer);
    const traces = [0, 1].map((k) => ({
      type: 'scatter',
      x: [0, 1],
      y: [k, k + 1],
      visible: k === 0,
    }));
    const layers = [0, 1].map((k) => ({
      label: 'layer',
      method: 'update',
      args: [{ visible: only(k) }],
    }));
    const faint = {
      label: 'faint',
      method: 'restyle',
      args: ['opacity', 0.3],
      args2: ['opacity', 1],
    };
    const updatemenus = [
      { type: 'buttons', buttons: layers },
      { type: 'buttons', buttons: [faint], y: 0.4 },
    ];
    const send = () => post(request, traces, { updatemenus });
    const graph = page.locator(plotSelector);
    const active = () =>
      graph.evaluate((el) => el._fullLayout.updatemenus.map((m) => m.active));

    await send();
    await page.goto('/env/' + eid);
    await waitForPlotRender(page);
    expect(await active()).toEqual([0, 0]);

    const button = graph.locator('.updatemenu-button');
    await button.nth(1).click();
    await expect.poll(active).toEqual([1, 0]);
    await button.nth(2).click();
    await expect.poll(active).toEqual([1, -1]);
    await redraw(graph, send);
    expect(await active()).toEqual([1, -1]);
    expect(await shown(graph)).toEqual(only(1));
  });

  test('stays on a slider when a menu with the same labels is added', async ({
    page,
    request,
  }) => {
    const traces = [{ type: 'scatter', x: [0, 1], y: [0, 1] }];
    const entries = ['low', 'high'].map((label) => ({ label, method: 'skip' }));
    const layout = { sliders: [{ steps: entries }] };
    const send = () => post(request, traces, layout);
    const graph = page.locator(plotSelector);

    await send();
    await page.goto('/env/' + eid);
    await waitForPlotRender(page);
    const rail = graph.locator('.slider-rail-touch-rect');
    const { width, height } = await rail.boundingBox();
    await rail.click({ position: { x: width - 5, y: height / 2 } });
    await expect
      .poll(() => graph.evaluate((el) => el.layout.sliders[0].active))
      .toBe(1);

    layout.updatemenus = [{ buttons: entries }];
    await redraw(graph, send);
    const active = await graph.evaluate(({ _fullLayout: layout }) => ({
      slider: layout.sliders[0].active,
      menu: layout.updatemenus[0].active,
    }));
    expect(active).toEqual({ slider: 1, menu: 0 });
  });

  test('stays when a line is hidden or shown in the legend', async ({
    page,
    request,
  }) => {
    const line = (name, visible) => ({
      type: 'scatter',
      name,
      x: [0, 1],
      y: [0, 1],
      visible,
    });
    const layout = { showlegend: true };
    // 'constructor' is a name that every object already has
    const lines = [
      line('constructor'),
      line('constructor'),
      line('lr', 'legendonly'),
    ];
    const send = () => post(request, lines, layout);
    const graph = page.locator(plotSelector);
    const legend = graph.locator('.legendtoggle');

    // a line that is new in the plot starts the way the script sent it
    await post(request, lines.slice(0, 2), layout);
    await page.goto('/env/' + eid);
    await waitForPlotRender(page);
    await redraw(graph, send);
    expect(await shown(graph)).toEqual([true, true, 'legendonly']);

    // only the clicked line is hidden, not the other one with its name
    await legend.nth(1).click();
    const hidden = [true, 'legendonly', 'legendonly'];
    await expect.poll(() => shown(graph)).toEqual(hidden);
    await redraw(graph, send);
    expect(await shown(graph)).toEqual(hidden);

    await page.waitForTimeout(600); // not a double click with the last one
    await legend.nth(2).click();
    const lrShown = [true, 'legendonly', true];
    await expect.poll(() => shown(graph)).toEqual(lrShown);
    await redraw(graph, send);
    expect(await shown(graph)).toEqual(lrShown);
  });
});

test('confusion matrix labels stay on their cells when the categories are reordered', async ({
  page,
}) => {
  const eid = 'reordered-' + Date.now();
  const script = `
import visdom
vis = visdom.Visdom(port=8098, env='${eid}', use_incoming_socket=False)
for win, axis in {
    'array': {'categoryarray': ['7', '3']},
    'descending': {'categoryorder': 'category descending'},
    'total': {'categoryorder': 'total ascending'},
}.items():
    vis.confusion_matrix(
        cm=[[11, 12], [21, 2]], labels=[3, 7], win=win,
        opts={'layoutopts': {'plotly': {'xaxis': axis, 'yaxis': dict(axis)}}},
    )
# Plotly's median sorts the counts as text: of 2, 10 and 4 it takes 2
median = {'categoryorder': 'median ascending'}
vis.confusion_matrix(
    cm=[[2, 3, 0], [10, 3, 0], [4, 3, 0]], labels=[3, 7, 9], win='median',
    opts={'layoutopts': {'plotly': {'xaxis': median, 'yaxis': dict(median)}}},
)
`;
  const run = spawnSync(getPythonExecutable(), ['-c', script], {
    encoding: 'utf-8',
  });
  expect(run.status, run.stderr).toBe(0);

  await page.goto('/env/' + eid);
  const graphs = page.locator(plotSelector);
  await expect(graphs).toHaveCount(4);
  await expect(graphs.locator('.heatmap-label')).toHaveCount(21);
  const mismatches = await graphs.evaluateAll((els) =>
    els.flatMap((el) => {
      const { xaxis, yaxis } = el._fullLayout;
      const { x, y, z } = el.data[0];
      const area = el.querySelector('.nsewdrag').getBoundingClientRect();
      const category = (axis, at) => axis._categories[Math.round(axis.p2l(at))];
      return [...el.querySelectorAll('.heatmap-label text')]
        .filter((label) => {
          const box = label.getBoundingClientRect();
          const column = category(xaxis, box.x + box.width / 2 - area.x);
          const row = category(yaxis, box.y + box.height / 2 - area.y);
          const cell = z[y.indexOf(row)]?.[x.indexOf(column)];
          return String(cell) !== label.textContent;
        })
        .map((label) => label.textContent);
    })
  );
  expect(mismatches).toEqual([]);
  const firstColumns = await graphs.evaluateAll((els) =>
    els.map((el) => el._fullLayout.xaxis._categories[0])
  );
  // The windows need not be laid out in the order they were made
  expect(firstColumns.sort()).toEqual(['7', '7', '7', '9']);
});

for (const append of [true, false]) {
  test(`labels first given to a ${
    append ? 'append' : 'replace'
  } are drawn`, async ({ page, request }) => {
    const eid = 'labels-' + append + '-' + Date.now();
    const win = 'points';
    const trace = (extra) => ({
      type: 'scatter',
      name: '1',
      mode: 'markers',
      x: [1, 2],
      y: [1, 2],
      marker: { size: 10 },
      ...extra,
    });
    const post = async (route, data) => {
      const response = await request.post(route, {
        data: { eid, win, ...data },
      });
      expect(response.ok()).toBeTruthy();
    };
    await post('/events', { opts: {}, layout: {}, data: [trace()] });
    await page.goto('/env/' + eid);
    const graph = page.locator(plotSelector);
    await expect(graph.locator('.scatterlayer .point')).toHaveCount(2);
    await expect(graph.locator('.scatterlayer .textpoint')).toHaveCount(0);

    await post('/update', {
      append,
      explicit_opts: ['markersize'],
      data: [
        trace({
          mode: 'markers+text',
          text: ['first', 'second'],
          marker: { size: 30 },
        }),
      ],
    });
    await expect(graph.locator('.scatterlayer .textpoint')).toContainText(
      append ? ['', '', 'first', 'second'] : ['first', 'second']
    );
    const sizes = await graph.evaluate((el) => el.data[0].marker.size);
    expect(sizes).toEqual(append ? [10, 10, 30, 30] : 30);
  });
}
