/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');

for (const directed of [true, false]) {
  test(`network links and labels (directed=${directed})`, async ({
    page,
    request,
  }) => {
    const env = `network_${directed}_${Date.now()}`;
    const edges = directed
      ? [
          { source: 0, target: 1, label: 'forward' },
          { source: 1, target: 0, label: 'back' },
          { source: 1, target: 2, label: 'single' },
        ]
      : [{ source: 0, target: 1, label: 'single' }];
    const response = await request.post('/events', {
      data: {
        eid: env,
        win: 'network',
        data: [
          {
            type: 'network',
            content: {
              nodes: [0, 1, 2].map((name) => ({ name, label: String(name) })),
              edges,
            },
          },
        ],
        opts: { directed, showEdgeLabels: true, showVertexLabels: true },
      },
    });
    expect(response.ok()).toBe(true);
    await page.goto(`/env/${env}`);
    const links = page.locator('.Network_Div .link');
    await expect(links).toHaveCount(edges.length);
    await expect(page.locator('.Network_Div .edgelabel')).toHaveText(
      edges.map((edge) => edge.label)
    );
    await expect
      .poll(() =>
        links.evaluateAll((paths) =>
          paths.every((path) => {
            const data = path.getAttribute('d');
            return data && !/NaN|undefined/.test(data);
          })
        )
      )
      .toBe(true);
    const paths = await links.evaluateAll((elements) =>
      elements.map((element) => element.getAttribute('d'))
    );
    expect(paths[0].includes('Q')).toBe(directed);
    if (directed) {
      expect(paths[1]).toContain('Q');
      expect(paths[2]).toContain('L');
      await expect
        .poll(() =>
          page.locator('.Network_Div .edgelabel').evaluateAll((elements) => {
            const a = elements[0].getBoundingClientRect();
            const b = elements[1].getBoundingClientRect();
            return Math.hypot(
              a.x + a.width / 2 - b.x - b.width / 2,
              a.y + a.height / 2 - b.y - b.height / 2
            );
          })
        )
        .toBeGreaterThan(15);
      await expect
        .poll(() =>
          page.locator('.Network_Div .edgepath').evaluateAll((elements) => {
            const a = elements[0].getPointAtLength(
              elements[0].getTotalLength() / 2
            );
            const b = elements[1].getPointAtLength(
              elements[1].getTotalLength() / 2
            );
            return Math.hypot(a.x - b.x, a.y - b.y);
          })
        )
        .toBeGreaterThan(20);
    } else {
      expect(paths[0]).toContain('L');
    }
  });
}

for (const directed of [true, false]) {
  test(`self-loops are drawn outside their node (directed=${directed})`, async ({
    page,
    request,
  }) => {
    const env = `network_self_loop_${directed}_${Date.now()}`;
    const response = await request.post('/events', {
      data: {
        eid: env,
        win: 'network',
        data: [
          {
            type: 'network',
            content: {
              nodes: [0, 1].map((name) => ({ name, label: String(name) })),
              edges: [
                { source: 0, target: 0, label: 'loop' },
                { source: 0, target: 1, label: 'single' },
              ],
            },
          },
        ],
        opts: { directed, showEdgeLabels: true },
      },
    });
    expect(response.ok()).toBe(true);
    await page.goto(`/env/${env}`);

    for (const name of ['link', 'edgepath']) {
      const paths = page.locator(`.Network_Div .${name}`);
      await expect(paths).toHaveCount(2);
      await expect
        .poll(() =>
          paths.first().evaluate((path) => {
            if (!path.getAttribute('d')) return 0;
            const start = path.getPointAtLength(0);
            const middle = path.getPointAtLength(path.getTotalLength() / 2);
            return Math.hypot(middle.x - start.x, middle.y - start.y);
          })
        )
        .toBeGreaterThan(20);
      await expect(paths.nth(1)).toHaveAttribute('d', / L /);
    }
    const label = page.locator('.Network_Div .edgelabel').first();
    await expect
      .poll(() => label.evaluate((text) => text.getBoundingClientRect().width))
      .toBeGreaterThan(0);
  });
}

test('graphs on the same page keep their own arrows and labels', async ({
  page,
  request,
}) => {
  const env = `network_shared_page_${Date.now()}`;
  const graphs = [
    {
      win: 'directed',
      directed: true,
      edges: [
        { source: 0, target: 1, label: 'd-one' },
        { source: 1, target: 2, label: 'd-two' },
      ],
    },
    {
      win: 'directed-2',
      directed: true,
      edges: [
        { source: 0, target: 1, label: 'e-one' },
        { source: 1, target: 2, label: 'e-two' },
      ],
    },
    {
      win: 'undirected',
      directed: false,
      edges: [
        { source: 0, target: 1, label: 'u-one' },
        { source: 0, target: 2, label: 'u-two' },
      ],
    },
  ];
  for (const { win, directed, edges } of graphs) {
    const response = await request.post('/events', {
      data: {
        eid: env,
        win,
        data: [
          {
            type: 'network',
            content: {
              nodes: [0, 1, 2].map((name) => ({ name, label: String(name) })),
              edges,
            },
          },
        ],
        opts: { title: win, directed, showEdgeLabels: true },
      },
    });
    expect(response.ok()).toBe(true);
  }
  await page.goto(`/env/${env}`);
  await expect(page.locator('.Network_Div .edgelabel')).toHaveCount(6);

  // Look every reference up the way the browser does, in the whole document,
  // then check that it lands inside the graph that made it.
  const references = await page
    .locator('.Network_Div svg')
    .evaluateAll((svgs) =>
      svgs.map((svg) => {
        const isOwn = (id, tag) => {
          const target = document.getElementById(id);
          return svg.contains(target) && target.matches(tag);
        };
        return {
          labels: [...svg.querySelectorAll('textPath')].map((label) => ({
            text: label.textContent,
            ownEdge: isOwn(label.href.baseVal.slice(1), 'path'),
          })),
          arrows: [...svg.querySelectorAll('.link')].map((link) => {
            const marker = link.getAttribute('marker-end');
            return marker && isOwn(marker.match(/#([^)"']+)/)[1], 'marker');
          }),
        };
      })
    );
  const byFirstLabel = Object.fromEntries(
    references.map((graph) => [graph.labels[0].text, graph])
  );
  expect(byFirstLabel).toEqual({
    'd-one': {
      labels: [
        { text: 'd-one', ownEdge: true },
        { text: 'd-two', ownEdge: true },
      ],
      arrows: [true, true],
    },
    'e-one': {
      labels: [
        { text: 'e-one', ownEdge: true },
        { text: 'e-two', ownEdge: true },
      ],
      arrows: [true, true],
    },
    'u-one': {
      labels: [
        { text: 'u-one', ownEdge: true },
        { text: 'u-two', ownEdge: true },
      ],
      arrows: [null, null],
    },
  });
});
