/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');
const { delaySaves } = require('../support/helpers');

const plotSelector = '.layout .window .plotly-graph-div';

async function openPlot(page, request, data, layout) {
  const eid = 'plot-notes-' + Date.now();
  const response = await request.post('/events', {
    data: { eid, win: 'notes', opts: {}, layout, data },
  });
  expect(response.ok()).toBeTruthy();
  await page.goto('/env/' + eid);
  const graph = page.locator(plotSelector);
  await expect(graph.locator('.scatterlayer .point').first()).toBeVisible();
  await graph.hover();
  await graph
    .locator('.modebar-btn[data-title="annotate points"]')
    .click({ force: true });
  return graph;
}

async function pointCenter(graph, trace, index) {
  const box = await graph
    .locator(`.scatterlayer .trace:has(.point) >> nth=${trace}`)
    .locator('.point')
    .nth(index)
    .boundingBox();
  return { x: box.x + box.width / 2, y: box.y + box.height / 2 };
}

async function addNote(page, graph, trace, index, text) {
  const { x, y } = await pointCenter(graph, trace, index);
  await page.mouse.move(x - 3, y);
  await page.mouse.move(x, y, { steps: 3 });
  await expect(graph.locator('.hoverlayer .hovertext').first()).toBeVisible();
  await page.mouse.click(x, y);
  const input = page.locator('.annotate-editor input');
  await input.fill(text);
  await input.press('Enter');
  await expect(input).toHaveCount(0);
}

// where the arrow of a note points, in page pixels
const noteTarget = (graph, index) =>
  graph.evaluate((el, i) => {
    const note = el._fullLayout.annotations[i];
    const rect = el.getBoundingClientRect();
    const xaxis = el._fullLayout[note.xref.replace('x', 'xaxis')];
    const yaxis = el._fullLayout[note.yref.replace('y', 'yaxis')];
    return {
      x: rect.left + xaxis._offset + xaxis.r2p(note.x),
      y: rect.top + yaxis._offset + yaxis.r2p(note.y),
    };
  }, index);

async function expectNoteOnPoint(graph, note, trace, index) {
  const point = await pointCenter(graph, trace, index);
  const target = await noteTarget(graph, note);
  expect(Math.abs(target.x - point.x)).toBeLessThan(3);
  expect(Math.abs(target.y - point.y)).toBeLessThan(3);
}

async function noteOffsets(graph, count) {
  const offsets = await graph.evaluate((el) =>
    (el.layout.annotations || []).map((note) => note.ay)
  );
  expect(offsets).toHaveLength(count);
  offsets.forEach((ay) => expect(typeof ay).toBe('number'));
  return offsets;
}

const trace = (props) => ({
  type: 'scatter',
  mode: 'markers',
  marker: { size: 10 },
  ...props,
});

test('a note on log axes points at the clicked point', async ({
  page,
  request,
}) => {
  const graph = await openPlot(
    page,
    request,
    [trace({ name: 'loss', x: [1, 10, 100, 1000], y: [1000, 100, 10, 1] })],
    { xaxis: { type: 'log' }, yaxis: { type: 'log' } }
  );

  await addNote(page, graph, 0, 2, 'converged');
  await expectNoteOnPoint(graph, 0, 0, 2);

  await graph.locator('.annotation-text-g').first().click();
  const input = page.locator('.annotate-editor input');
  await expect(input).toHaveValue('converged');
  await input.fill('done');
  await input.press('Enter');
  await expect(graph.locator('.annotation-text')).toHaveText('done');
  await expectNoteOnPoint(graph, 0, 0, 2);

  await page.reload();
  await expect(graph.locator('.annotation-text')).toHaveText('done');
  await expectNoteOnPoint(graph, 0, 0, 2);
});

test('a note stays when the answer to an older save arrives', async ({
  page,
  request,
}) => {
  await delaySaves(page, [4000, 2000]);
  const data = [trace({ x: [1, 2, 3], y: [1, 2, 3] })];
  const graph = await openPlot(page, request, data, {});
  const shown = () =>
    graph.evaluate((el) => el.layout.annotations?.map(({ text }) => text));
  await addNote(page, graph, 0, 0, 'first');
  await addNote(page, graph, 0, 2, 'second');
  // the first save is answered in between
  for (let i = 0; i < 14; i++) {
    expect(await shown()).toEqual(['first', 'second']);
    await page.waitForTimeout(500);
  }
});

test('saving an unchanged note keeps shapes that are not saved yet', async ({
  page,
  request,
}) => {
  await delaySaves(page, [0, 4000, 2000]);
  const data = [trace({ x: [1, 2, 3], y: [1, 2, 3] })];
  const graph = await openPlot(page, request, data, {});
  await addNote(page, graph, 0, 0, 'note');
  await page.waitForTimeout(800);
  const line = (y) => ({ type: 'line', x0: 1, x1: 3, y0: y, y1: y });
  for (const shapes of [[line(1.5)], [line(1.5), line(2.5)]]) {
    await graph.evaluate((el, s) => Plotly.relayout(el, { shapes: s }), shapes);
  }
  await graph.locator('.annotation-text').click();
  await page.locator('.annotate-editor input').press('Enter');
  // the save of the first shape is answered in between
  for (let i = 0; i < 14; i++) {
    expect(await graph.evaluate((el) => el.layout.shapes.length)).toBe(2);
    await page.waitForTimeout(500);
  }
});

test('notes far apart on a log axis do not stack', async ({
  page,
  request,
}) => {
  const graph = await openPlot(
    page,
    request,
    [trace({ name: 'loss', x: [1, 10, 100, 1000], y: [1, 1, 1, 1] })],
    { xaxis: { type: 'log' } }
  );

  await addNote(page, graph, 0, 0, 'a');
  await addNote(page, graph, 0, 2, 'b');
  const offsets = await noteOffsets(graph, 2);
  expect(offsets[1]).toBe(offsets[0]);
});

test('notes on a log second x axis are spaced by that axis', async ({
  page,
  request,
}) => {
  const graph = await openPlot(
    page,
    request,
    [
      trace({ name: 'x1', x: [1, 500, 1000], y: [5, 6, 5] }),
      trace({ name: 'x2', x: [1, 100, 1000], y: [1, 1, 1], xaxis: 'x2' }),
    ],
    { xaxis2: { type: 'log', overlaying: 'x', side: 'top' } }
  );

  await addNote(page, graph, 1, 0, 'a');
  await addNote(page, graph, 1, 1, 'b');
  const offsets = await noteOffsets(graph, 2);
  expect(offsets[1]).toBe(offsets[0]);
});

test('a note stacks over one that leaves its axes out', async ({
  page,
  request,
}) => {
  const graph = await openPlot(
    page,
    request,
    [trace({ name: 'loss', x: [1, 2, 3], y: [1, 2, 1] })],
    {
      annotations: [
        { x: 2, y: 2, text: 'given', hovertext: 'given', ax: 0, ay: -30 },
      ],
    }
  );

  await addNote(page, graph, 0, 1, 'added');
  const offsets = await noteOffsets(graph, 2);
  expect(offsets[1]).toBeLessThan(offsets[0]);
});

for (const [name, yaxis2, stacked] of [
  ['stack when the y axes overlay', { overlaying: 'y', side: 'right' }, true],
  ['do not stack across y subplots', { domain: [0.6, 1] }, false],
]) {
  test(`notes at one x ${name}`, async ({ page, request }) => {
    const graph = await openPlot(
      page,
      request,
      [
        trace({ name: 'y1', x: [1, 2, 3], y: [1, 2, 3] }),
        trace({ name: 'y2', x: [1, 2, 3], y: [500, 900, 100], yaxis: 'y2' }),
      ],
      { yaxis: stacked ? {} : { domain: [0, 0.4] }, yaxis2 }
    );

    await addNote(page, graph, 0, 1, 'a');
    await addNote(page, graph, 1, 1, 'b');
    const offsets = await noteOffsets(graph, 2);
    if (stacked) expect(offsets[1]).toBeLessThan(offsets[0]);
    else expect(offsets[1]).toBe(offsets[0]);
  });
}

test('a note on the second y axis points at the clicked point', async ({
  page,
  request,
}) => {
  const graph = await openPlot(
    page,
    request,
    [
      trace({ name: 'y1', x: [1, 2, 3], y: [1, 2, 3] }),
      trace({ name: 'y2', x: [1, 2, 3], y: [500, 900, 100], yaxis: 'y2' }),
    ],
    { yaxis2: { overlaying: 'y', side: 'right' } }
  );

  await addNote(page, graph, 1, 0, 'peak');
  await expectNoteOnPoint(graph, 0, 1, 0);
});
