/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');
const { Buffer } = require('buffer');

test('embedding hovers release GPU buffers and retain the shared texture', async ({
  page,
  request,
}) => {
  await page.addInitScript(() => {
    const buffers = new Set();
    const textures = new Set();
    const resources = { buffers: 0, textures: 0, createdBuffers: 0 };
    window.embeddingResources = resources;

    for (const Context of [
      window.WebGLRenderingContext,
      window.WebGL2RenderingContext,
    ]) {
      if (!Context) continue;
      const prototype = Context.prototype;
      for (const [type, live] of [
        ['Buffer', buffers],
        ['Texture', textures],
      ]) {
        const create = prototype[`create${type}`];
        const dispose = prototype[`delete${type}`];
        const key = type === 'Buffer' ? 'buffers' : 'textures';
        prototype[`create${type}`] = function (...args) {
          const resource = create.apply(this, args);
          if (resource) live.add(resource);
          resources[key] = live.size;
          if (type === 'Buffer') resources.createdBuffers++;
          return resource;
        };
        prototype[`delete${type}`] = function (resource) {
          dispose.call(this, resource);
          live.delete(resource);
          resources[key] = live.size;
        };
      }
    }
  });

  // Keep this resource lifecycle test independent of the sprite's CDN.
  await page.route('**/circle-sprite.png', (route) =>
    route.fulfill({
      contentType: 'image/png',
      body: Buffer.from(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=',
        'base64'
      ),
    })
  );

  const env = `hover-disposal-${Date.now()}`;
  const packet = {
    eid: env,
    win: 'embedding-hover',
    opts: { title: 'Embedding hover disposal' },
    data: [
      {
        type: 'embeddings',
        content: {
          data: [-0.5, 0.5].map((x, idx) => ({
            position: [x, 0],
            group: idx,
            name: `Entity ${idx}`,
            label: idx,
            idx,
          })),
        },
      },
    ],
  };
  const response = await request.post('/events', { data: packet });
  expect(response.ok()).toBe(true);

  try {
    await page.goto(`/env/${env}`, { waitUntil: 'domcontentloaded' });
    const canvas = page.locator('.content canvas');
    await expect(canvas).toBeVisible();
    await page.getByText('Embedding hover disposal', { exact: true }).click();
    await page.mouse.move(0, 0);
    await expect
      .poll(() => page.evaluate(() => window.embeddingResources.buffers))
      .toBeGreaterThan(0);
    const baseline = await page.evaluate(() => ({
      ...window.embeddingResources,
    }));
    const box = await canvas.boundingBox();
    const scale = box.height / (2 * Math.tan((20 * Math.PI) / 180) * 7000);

    for (let cycle = 0; cycle < 12; cycle++) {
      for (let idx = 0; idx < 2; idx++) {
        const created = await page.evaluate(
          () => window.embeddingResources.createdBuffers
        );
        await page.mouse.move(
          box.x + box.width / 2 + (idx === 0 ? -1000 : 1000) * scale,
          box.y + box.height / 2
        );
        await expect(
          page.getByText(`Entity ${idx}`, { exact: true })
        ).toBeVisible();
        await expect
          .poll(() =>
            page.evaluate(() => window.embeddingResources.createdBuffers)
          )
          .toBeGreaterThan(created);
        await expect
          .poll(() => page.evaluate(() => window.embeddingResources.buffers))
          .toBe(baseline.buffers + 2);
      }

      await page.mouse.move(0, 0);
      await expect
        .poll(() => page.evaluate(() => window.embeddingResources.buffers))
        .toBe(baseline.buffers);
      expect(
        await page.evaluate(() => window.embeddingResources.textures)
      ).toBe(baseline.textures);
    }

    const otherPane = await request.post('/events', {
      data: {
        eid: env,
        win: 'other-pane',
        opts: { title: 'Other pane' },
        data: [{ type: 'text', content: 'Focus switching target' }],
      },
    });
    expect(otherPane.ok()).toBe(true);
    const otherTitle = page.getByText('Other pane', { exact: true });
    const embeddingTitle = page.getByText('Embedding hover disposal', {
      exact: true,
    });
    await expect(otherTitle).toBeVisible();

    for (let cycle = 0; cycle < 6; cycle++) {
      await embeddingTitle.dispatchEvent('click');
      const bounds = await canvas.boundingBox();
      await page.mouse.move(
        bounds.x + bounds.width / 2 - 1000 * scale,
        bounds.y + bounds.height / 2
      );
      await expect
        .poll(() => page.evaluate(() => window.embeddingResources.buffers))
        .toBe(baseline.buffers + 2);
      // Switch focus without a mouseleave clearing the highlight first.
      await otherTitle.dispatchEvent('click');
      await expect
        .poll(() => page.evaluate(() => window.embeddingResources.buffers))
        .toBe(baseline.buffers);
    }

    for (const count of [3, 4, 2]) {
      const previousCanvas = await canvas.elementHandle();
      packet.data[0].content.data = Array.from({ length: count }, (_, idx) => ({
        position: [idx / count - 0.5, 0],
        group: idx % 2,
        name: `Entity ${idx}`,
        label: idx,
        idx,
      }));
      const updated = await request.post('/events', { data: packet });
      expect(updated.ok()).toBe(true);
      await expect
        .poll(() => previousCanvas.evaluate((element) => element.isConnected))
        .toBe(false);
      await expect(canvas).toHaveCount(1);
      await expect
        .poll(() =>
          previousCanvas.evaluate((element) => {
            const gl =
              element.getContext('webgl2') || element.getContext('webgl');
            return gl.isContextLost();
          })
        )
        .toBe(true);
      await expect
        .poll(() => page.evaluate(() => window.embeddingResources.buffers))
        .toBe(baseline.buffers);
      await previousCanvas.dispose();
    }

    await page
      .locator('.window')
      .filter({ has: embeddingTitle })
      .locator('button[title="close"]')
      .click();
    await expect(canvas).toHaveCount(0);
    await expect
      .poll(() => page.evaluate(() => window.embeddingResources.buffers))
      .toBe(0);
  } finally {
    await request.post('/delete_env', { data: { eid: env } });
  }
});

test('embedding pane handles global key events only while focused', async ({
  page,
  request,
}) => {
  await page.route('**/circle-sprite.png', (route) =>
    route.fulfill({
      contentType: 'image/png',
      body: Buffer.from(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=',
        'base64'
      ),
    })
  );

  const env = `embedding-focus-${Date.now()}`;
  const response = await request.post('/events', {
    data: {
      eid: env,
      win: 'embedding-focus',
      opts: { title: 'Embedding focus events' },
      data: [
        {
          type: 'embeddings',
          content: {
            data: [
              {
                position: [0, 0],
                group: 0,
                name: 'Entity 0',
                label: 0,
                idx: 0,
              },
            ],
          },
        },
      ],
    },
  });
  expect(response.ok()).toBe(true);

  try {
    await page.goto(`/env/${env}`, { waitUntil: 'domcontentloaded' });
    const title = page.getByText('Embedding focus events', { exact: true });
    await expect(title).toBeVisible();

    const layoutWrapper = page.locator('.no-focus');
    const keyDownPrevented = () =>
      layoutWrapper.evaluate((element) => {
        const event = new KeyboardEvent('keydown', {
          key: 'x',
          bubbles: true,
          cancelable: true,
        });
        element.dispatchEvent(event);
        return event.defaultPrevented;
      });

    // Unfocused initially: global.event is not subscribed.
    expect(await keyDownPrevented()).toBe(false);

    // Focusing subscribes and handles keydown.
    await title.click();
    await expect(page.locator('.window.focus')).toHaveCount(1);
    expect(await keyDownPrevented()).toBe(true);

    // Blurring unsubscribes again.
    await layoutWrapper.blur();
    await expect(page.locator('.window.focus')).toHaveCount(0);
    expect(await keyDownPrevented()).toBe(false);

    // Refocusing re-subscribes.
    await title.click();
    await expect(page.locator('.window.focus')).toHaveCount(1);
    expect(await keyDownPrevented()).toBe(true);
  } finally {
    await request.post('/delete_env', { data: { eid: env } });
  }
});

test('embedding pane updates hover preview, loading opacity, tooltip visibility, and same-length data', async ({
  page,
  request,
}) => {
  await page.route('**/circle-sprite.png', (route) =>
    route.fulfill({
      contentType: 'image/png',
      body: Buffer.from(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=',
        'base64'
      ),
    })
  );

  const selectedEvents = [];
  const recordEvent = (payload) => {
    const data = payload && payload.data;
    if (data && data.event_type === 'EntitySelected') {
      selectedEvents.push(data);
    }
  };
  const receivedMarkers = new Set();
  const recordIncoming = (payload) => {
    const raw = JSON.stringify(payload || '');
    for (const marker of ['preview-0-late', 'preview-0-rev-late']) {
      if (raw.includes(marker)) receivedMarkers.add(marker);
    }
  };
  page.on('websocket', (ws) => {
    ws.on('framesent', (frame) => {
      try {
        recordEvent(JSON.parse(frame.payload));
      } catch (_err) {
        // ignore non-JSON frames
      }
    });
    ws.on('framereceived', (frame) => {
      recordIncoming(frame.payload);
    });
  });
  page.on('response', async (res) => {
    if (res.url().includes('/socket_wrap')) {
      try {
        recordIncoming(await res.text());
      } catch (_err) {
        // ignore aborted/empty polling responses
      }
    }
  });
  page.on('request', (req) => {
    if (req.method() !== 'POST' || !req.url().includes('/socket_wrap')) {
      return;
    }
    try {
      const body = JSON.parse(req.postData() || '{}');
      if (body.message_type === 'send' && body.message) {
        const msg =
          typeof body.message === 'string'
            ? JSON.parse(body.message)
            : body.message;
        recordEvent(msg);
      }
    } catch (_err) {
      // ignore non-JSON polling bodies
    }
  });

  const env = `embedding-hover-preview-${Date.now()}`;
  const response = await request.post('/events', {
    data: {
      eid: env,
      win: 'embedding-preview',
      opts: { title: 'Embedding hover preview' },
      data: [
        {
          type: 'embeddings',
          content: {
            data: [-0.5, 0.5].map((x, idx) => ({
              position: [x, 0],
              group: idx,
              name: `Entity ${idx}`,
              label: idx,
              idx,
            })),
          },
        },
      ],
    },
  });
  expect(response.ok()).toBe(true);

  try {
    await page.goto(`/env/${env}`, { waitUntil: 'domcontentloaded' });
    const canvas = page.locator('.content canvas');
    await expect(canvas).toBeVisible();
    await page.getByText('Embedding hover preview', { exact: true }).click();

    const box = await canvas.boundingBox();
    const scale = box.height / (2 * Math.tan((20 * Math.PI) / 180) * 7000);
    const pt0 = [box.x + box.width / 2 - 1000 * scale, box.y + box.height / 2];
    const pt1 = [box.x + box.width / 2 + 1000 * scale, box.y + box.height / 2];

    // Hover Entity 0 and return EntitySelected preview; must appear right away.
    await page.mouse.move(pt0[0], pt0[1]);
    await expect(page.getByText('Entity 0', { exact: true })).toBeVisible();
    await expect.poll(() => selectedEvents.length).toBe(1);
    expect(selectedEvents[0].entityId).toBe('Entity 0');

    const upd0 = await request.post('/update', {
      data: {
        win: 'embedding-preview',
        eid: env,
        data: {
          update_type: 'EntitySelected',
          selected: {
            html: '<span id="preview-0">Preview Zero</span>',
            entityId: 'Entity 0',
          },
        },
      },
    });
    expect(upd0.ok()).toBe(true);
    await expect(page.locator('#preview-0')).toBeVisible();
    await expect
      .poll(() =>
        page.evaluate(() => {
          const el = document.querySelector('#preview-0');
          return el && el.parentElement
            ? getComputedStyle(el.parentElement).opacity
            : null;
        })
      )
      .toBe('1');

    // Hover Entity 1: previous preview dims while waiting, then Entity 1 shows.
    await page.mouse.move(pt1[0], pt1[1]);
    await expect(page.getByText('Entity 1', { exact: true })).toBeVisible();
    await expect
      .poll(() =>
        page.evaluate(() => {
          const el = document.querySelector('#preview-0');
          return el && el.parentElement
            ? getComputedStyle(el.parentElement).opacity
            : null;
        })
      )
      .toBe('0.2');
    await expect.poll(() => selectedEvents.length).toBe(2);
    expect(selectedEvents[1].entityId).toBe('Entity 1');

    // A late reply for Entity 0 must be ignored so the previous preview stays
    // dimmed at 0.2.
    const late0 = await request.post('/update', {
      data: {
        win: 'embedding-preview',
        eid: env,
        data: {
          update_type: 'EntitySelected',
          selected: {
            html: '<span id="preview-0-late">Late Zero</span>',
            entityId: 'Entity 0',
          },
        },
      },
    });
    expect(late0.ok()).toBe(true);
    await expect.poll(() => receivedMarkers.has('preview-0-late')).toBe(true);
    await expect(page.locator('#preview-0')).toBeVisible();
    await expect(page.locator('#preview-0-late')).toHaveCount(0);
    await expect
      .poll(() =>
        page.evaluate(() => {
          const el = document.querySelector('#preview-0');
          return el && el.parentElement
            ? getComputedStyle(el.parentElement).opacity
            : null;
        })
      )
      .toBe('0.2');

    const upd1 = await request.post('/update', {
      data: {
        win: 'embedding-preview',
        eid: env,
        data: {
          update_type: 'EntitySelected',
          selected: {
            html: '<span id="preview-1">Preview One</span>',
            entityId: 'Entity 1',
          },
        },
      },
    });
    expect(upd1.ok()).toBe(true);
    await expect(page.locator('#preview-1')).toBeVisible();
    await expect
      .poll(() =>
        page.evaluate(() => {
          const el = document.querySelector('#preview-1');
          return el && el.parentElement
            ? getComputedStyle(el.parentElement).opacity
            : null;
        })
      )
      .toBe('1');

    // Reverse order: hovering 0 then 1, reply 1 arrives first, then late
    // reply 0. The matching preview for Entity 1 must stay at full opacity.
    await page.mouse.move(pt0[0], pt0[1]);
    await expect(page.getByText('Entity 0', { exact: true })).toBeVisible();
    await page.mouse.move(pt1[0], pt1[1]);
    await expect(page.getByText('Entity 1', { exact: true })).toBeVisible();

    const rev1 = await request.post('/update', {
      data: {
        win: 'embedding-preview',
        eid: env,
        data: {
          update_type: 'EntitySelected',
          selected: {
            html: '<span id="preview-1-rev">Preview One Rev</span>',
            entityId: 'Entity 1',
          },
        },
      },
    });
    expect(rev1.ok()).toBe(true);
    await expect(page.locator('#preview-1-rev')).toBeVisible();
    await expect
      .poll(() =>
        page.evaluate(() => {
          const el = document.querySelector('#preview-1-rev');
          return el && el.parentElement
            ? getComputedStyle(el.parentElement).opacity
            : null;
        })
      )
      .toBe('1');

    const revLate0 = await request.post('/update', {
      data: {
        win: 'embedding-preview',
        eid: env,
        data: {
          update_type: 'EntitySelected',
          selected: {
            html: '<span id="preview-0-rev-late">Late Zero Rev</span>',
            entityId: 'Entity 0',
          },
        },
      },
    });
    expect(revLate0.ok()).toBe(true);
    await expect
      .poll(() => receivedMarkers.has('preview-0-rev-late'))
      .toBe(true);
    await expect(page.locator('#preview-1-rev')).toBeVisible();
    await expect(page.locator('#preview-0-rev-late')).toHaveCount(0);
    expect(
      await page.evaluate(() => {
        const el = document.querySelector('#preview-1-rev');
        return el && el.parentElement
          ? getComputedStyle(el.parentElement).opacity
          : null;
      })
    ).toBe('1');

    // Moving onto empty space inside the canvas hides the tooltip.
    await page.mouse.move(box.x + 15, box.y + box.height - 15);
    await expect(page.getByText('Entity 1', { exact: true })).toBeHidden();

    // Leaving the canvas entirely also hides the tooltip.
    await page.mouse.move(pt0[0], pt0[1]);
    await expect(page.getByText('Entity 0', { exact: true })).toBeVisible();
    await page.mouse.move(0, 0);
    await expect(page.getByText('Entity 0', { exact: true })).toBeHidden();

    // Replacing content.data with a same-length array updates plotted points.
    const previousCanvas = await canvas.elementHandle();
    const replaced = await request.post('/events', {
      data: {
        eid: env,
        win: 'embedding-preview',
        opts: { title: 'Embedding hover preview' },
        data: [
          {
            type: 'embeddings',
            content: {
              data: [-0.5, 0.5].map((x, idx) => ({
                position: [x, 0],
                group: idx,
                name: `Replaced ${idx}`,
                label: idx + 10,
                idx,
              })),
            },
          },
        ],
      },
    });
    expect(replaced.ok()).toBe(true);
    await expect
      .poll(() => previousCanvas.evaluate((el) => el.isConnected))
      .toBe(false);
    await previousCanvas.dispose();
    await expect(canvas).toHaveCount(1);
    await page.mouse.move(pt0[0], pt0[1]);
    await expect(page.getByText('Replaced 0', { exact: true })).toBeVisible();
  } finally {
    await request.post('/delete_env', { data: { eid: env } });
  }
});

test('tooltip does not cancel hover on a top-right corner point', async ({
  page,
  request,
}) => {
  await page.route('**/circle-sprite.png', (route) =>
    route.fulfill({
      contentType: 'image/png',
      body: Buffer.from(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=',
        'base64'
      ),
    })
  );

  const selectedEvents = [];
  const recordEvent = (payload) => {
    const data = payload && payload.data;
    if (data && data.event_type === 'EntitySelected') {
      selectedEvents.push(data);
    }
  };
  const receivedMarkers = new Set();
  const recordIncoming = (payload) => {
    const raw = JSON.stringify(payload || '');
    for (const marker of ['preview-0-late', 'preview-0-rev-late']) {
      if (raw.includes(marker)) receivedMarkers.add(marker);
    }
  };
  page.on('websocket', (ws) => {
    ws.on('framesent', (frame) => {
      try {
        recordEvent(JSON.parse(frame.payload));
      } catch (_err) {
        // ignore non-JSON frames
      }
    });
    ws.on('framereceived', (frame) => {
      recordIncoming(frame.payload);
    });
  });
  page.on('response', async (res) => {
    if (res.url().includes('/socket_wrap')) {
      try {
        recordIncoming(await res.text());
      } catch (_err) {
        // ignore aborted/empty polling responses
      }
    }
  });
  page.on('request', (req) => {
    if (req.method() !== 'POST' || !req.url().includes('/socket_wrap')) {
      return;
    }
    try {
      const body = JSON.parse(req.postData() || '{}');
      if (body.message_type === 'send' && body.message) {
        const msg =
          typeof body.message === 'string'
            ? JSON.parse(body.message)
            : body.message;
        recordEvent(msg);
      }
    } catch (_err) {
      // ignore non-JSON polling bodies
    }
  });

  const env = `embedding-corner-${Date.now()}`;
  const posted = await request.post('/events', {
    data: {
      eid: env,
      win: 'corner-win',
      opts: { title: 'Corner hover' },
      data: [
        {
          type: 'embeddings',
          content: {
            data: [
              {
                position: [0, 0],
                group: 0,
                name: 'Seed',
                label: 0,
                idx: 0,
              },
            ],
          },
        },
      ],
    },
  });
  expect(posted.ok()).toBe(true);

  try {
    await page.goto(`/env/${env}`, { waitUntil: 'domcontentloaded' });
    const canvas = page.locator('.content canvas');
    await expect(canvas).toBeVisible();
    await page.getByText('Corner hover', { exact: true }).click();

    const box = await canvas.boundingBox();
    const scale = box.height / (2 * Math.tan((20 * Math.PI) / 180) * 7000);
    // Place the point 50px from the right edge and 25px from the top edge
    // so it sits directly underneath the 150px-wide top-right tooltip box.
    const localX = box.width - 50;
    const localY = 25;
    const worldX = (localX - box.width / 2) / (scale * 2000);
    const worldY = (box.height / 2 - localY) / (scale * 2000);

    const prevCanvas = await canvas.elementHandle();
    const placed = await request.post('/events', {
      data: {
        eid: env,
        win: 'corner-win',
        opts: { title: 'Corner hover' },
        data: [
          {
            type: 'embeddings',
            content: {
              data: [
                {
                  position: [worldX, worldY],
                  group: 0,
                  name: 'Corner 0',
                  label: 0,
                  idx: 0,
                },
                {
                  position: [-0.5, -0.5],
                  group: 1,
                  name: 'Other 1',
                  label: 1,
                  idx: 1,
                },
              ],
            },
          },
        ],
      },
    });
    expect(placed.ok()).toBe(true);
    await expect
      .poll(() => prevCanvas.evaluate((el) => el.isConnected))
      .toBe(false);
    await prevCanvas.dispose();

    const updatedBox = await canvas.boundingBox();
    await page.mouse.move(updatedBox.x + localX, updatedBox.y + localY);
    await expect(page.getByText('Corner 0', { exact: true })).toBeVisible();
    // Tooltip mounting under the pointer must not cancel EntitySelected.
    await expect.poll(() => selectedEvents.length).toBe(1);
    expect(selectedEvents[0].entityId).toBe('Corner 0');

    const upd = await request.post('/update', {
      data: {
        win: 'corner-win',
        eid: env,
        data: {
          update_type: 'EntitySelected',
          selected: {
            html: '<span id="corner-preview">Corner Preview</span>',
            entityId: 'Corner 0',
          },
        },
      },
    });
    expect(upd.ok()).toBe(true);
    await expect(page.locator('#corner-preview')).toBeVisible();
  } finally {
    await request.post('/delete_env', { data: { eid: env } });
  }
});

test('nested same-count window_update rebuilds embeddings scene', async ({
  page,
  request,
}, testInfo) => {
  await page.route('**/circle-sprite.png', (route) =>
    route.fulfill({
      contentType: 'image/png',
      body: Buffer.from(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=',
        'base64'
      ),
    })
  );

  const isPolling = testInfo.project.metadata.transport === 'polling';
  let activeWs = null;
  const queuedMessages = [];
  if (isPolling) {
    await page.route('**/socket_wrap', async (route) => {
      const req = route.request();
      let body = {};
      try {
        body = JSON.parse(req.postData() || '{}');
      } catch (_err) {
        body = {};
      }
      if (body.message_type === 'query' && queuedMessages.length > 0) {
        const response = await route.fetch();
        const json = await response.json();
        json.messages = [
          ...(json.messages || []),
          ...queuedMessages.splice(0),
        ];
        await route.fulfill({ response, json });
        return;
      }
      await route.continue();
    });
  } else {
    await page.routeWebSocket(/\/socket$/, (ws) => {
      const server = ws.connectToServer();
      activeWs = ws;
      ws.onMessage((msg) => server.send(msg));
      server.onMessage((msg) => ws.send(msg));
    });
  }

  const env = `embedding-nested-${Date.now()}`;
  const posted = await request.post('/events', {
    data: {
      eid: env,
      win: 'nested-win',
      opts: { title: 'Nested update' },
      data: [
        {
          type: 'embeddings',
          content: {
            data: [-0.5, 0.5].map((x, idx) => ({
              position: [x, 0],
              group: idx,
              name: `Entity ${idx}`,
              label: idx,
              idx,
            })),
          },
        },
      ],
    },
  });
  expect(posted.ok()).toBe(true);

  try {
    await page.goto(`/env/${env}`, { waitUntil: 'domcontentloaded' });
    const canvas = page.locator('.content canvas');
    await expect(canvas).toBeVisible();
    await page.getByText('Nested update', { exact: true }).click();

    const box = await canvas.boundingBox();
    const scale = box.height / (2 * Math.tan((20 * Math.PI) / 180) * 7000);
    const oldPt0 = [
      box.x + box.width / 2 - 1000 * scale,
      box.y + box.height / 2,
    ];
    const center = [box.x + box.width / 2, box.y + box.height / 2];

    await page.mouse.move(oldPt0[0], oldPt0[1]);
    await expect(page.getByText('Entity 0', { exact: true })).toBeVisible();

    const prevCanvas = await canvas.elementHandle();
    const patchMsg = JSON.stringify({
      command: 'window_update',
      win: 'nested-win',
      eid: env,
      version: 2,
      content: [
        { op: 'replace', path: '/content/data/0/position/0', value: 0 },
        { op: 'replace', path: '/content/data/0/name', value: 'Nested 0' },
        { op: 'replace', path: '/contentID', value: 'nested-cid-2' },
        { op: 'replace', path: '/version', value: 2 },
      ],
    });
    if (isPolling) {
      queuedMessages.push(patchMsg);
    } else {
      await expect.poll(() => activeWs).not.toBeNull();
      activeWs.send(patchMsg);
    }

    await expect
      .poll(() => prevCanvas.evaluate((el) => el.isConnected))
      .toBe(false);
    await prevCanvas.dispose();

    // Old coordinate no longer contains Entity 0; center now shows Nested 0.
    await page.mouse.move(oldPt0[0], oldPt0[1]);
    await expect(page.getByText('Entity 0', { exact: true })).toBeHidden();
    await page.mouse.move(center[0], center[1]);
    await expect(page.getByText('Nested 0', { exact: true })).toBeVisible();
  } finally {
    await request.post('/delete_env', { data: { eid: env } });
  }
});
