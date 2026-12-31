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

    // Tab and modifier shortcuts are not prevented while onEvent is subscribed.
    const dispatchKeyDown = (eventInit) =>
      layoutWrapper.evaluate((el, init) => {
        const event = new KeyboardEvent('keydown', {
          ...init,
          bubbles: true,
          cancelable: true,
        });
        el.dispatchEvent(event);
        return event.defaultPrevented;
      }, eventInit);

    for (const init of [
      { key: 'Tab' },
      { key: 'r', ctrlKey: true },
      { key: 'l', metaKey: true },
      { key: 'ArrowLeft', altKey: true },
    ]) {
      await expect(page.locator('.window.focus')).toHaveCount(1);
      expect(await dispatchKeyDown(init)).toBe(false);
    }
  } finally {
    await request.post('/delete_env', { data: { eid: env } });
  }
});

test('embedding back and selection mode buttons do not trap keyboard focus', async ({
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

  const env = `embedding-keyboard-${Date.now()}`;
  let envCreated = false;
  try {
    const response = await request.post('/events', {
      data: {
        eid: env,
        win: 'embedding-keyboard',
        opts: { title: 'Embedding keyboard controls' },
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
    envCreated = response.ok();
    expect(response.ok()).toBe(true);

    const drilldownOne = await request.post('/update', {
      data: {
        eid: env,
        win: 'embedding-keyboard',
        data: {
          update_type: 'RegionSelected',
          points: [
            {
              position: [0.25, 0.25],
              group: 0,
              name: 'Entity 0',
              label: 0,
              idx: 0,
            },
          ],
        },
      },
    });
    expect(drilldownOne.ok()).toBe(true);

    const drilldownTwo = await request.post('/update', {
      data: {
        eid: env,
        win: 'embedding-keyboard',
        data: {
          update_type: 'RegionSelected',
          points: [
            {
              position: [0.5, 0.5],
              group: 0,
              name: 'Entity 0',
              label: 0,
              idx: 0,
            },
          ],
        },
      },
    });
    expect(drilldownTwo.ok()).toBe(true);

    let popCount = 0;
    const recordCommand = (raw) => {
      try {
        const msg = JSON.parse(raw);
        if (msg.cmd === 'pop_embeddings_pane') {
          popCount += 1;
        }
      } catch (_err) {
        // ignore non-JSON frames
      }
    };
    page.on('websocket', (ws) => {
      ws.on('framesent', (frame) => recordCommand(frame.payload));
    });
    page.on('request', (req) => {
      if (req.method() === 'POST' && req.url().includes('/socket_wrap')) {
        try {
          const body = req.postDataJSON();
          if (body && body.message_type === 'send') {
            recordCommand(body.message);
          }
        } catch (_err) {
          // ignore non-JSON bodies
        }
      }
    });

    await page.goto(`/env/${env}`, { waitUntil: 'networkidle' });
    const pane = page.locator('.window').filter({
      has: page.getByText('Embedding keyboard controls', { exact: true }),
    });
    const backButton = pane.locator('[role="button"][title="Go back"]');
    const selectionButton = pane.locator(
      '[role="button"][title="Selection mode"]'
    );
    const selectionHint = pane.getByText(
      'Selection mode: Drag a selection around points to re-run embeddings on'
    );

    await expect(backButton).toBeVisible();
    await expect(selectionButton).toBeVisible();

    // Tab and Shift+Tab move focus away from both buttons while keeping the pane focused.
    const title = pane.getByText('Embedding keyboard controls', {
      exact: true,
    });
    await title.click();
    await expect(page.locator('.window.focus')).toHaveCount(1);
    await page.evaluate(
      () =>
        new Promise((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(resolve))
        )
    );

    await backButton.focus();
    await expect(backButton).toBeFocused();
    await expect(page.locator('.window.focus')).toHaveCount(1);
    await page.keyboard.press('Tab');
    await expect(selectionButton).toBeFocused();
    await expect(page.locator('.window.focus')).toHaveCount(1);
    await page.keyboard.press('Shift+Tab');
    await expect(backButton).toBeFocused();
    await expect(page.locator('.window.focus')).toHaveCount(1);
    await page.keyboard.press('Tab');
    await expect(selectionButton).toBeFocused();
    await expect(page.locator('.window.focus')).toHaveCount(1);

    // Back button has an accurate tooltip.
    await expect(backButton).toHaveAttribute('title', 'Go back');

    // Modified Space/Enter shortcuts are ignored by both buttons.
    const dispatchKey = (locator, init) =>
      locator.evaluate((el, eventInit) => {
        const event = new KeyboardEvent('keydown', {
          ...eventInit,
          bubbles: true,
          cancelable: true,
        });
        el.dispatchEvent(event);
        return event.defaultPrevented;
      }, init);

    for (const mod of [
      { ctrlKey: true },
      { metaKey: true },
      { altKey: true },
    ]) {
      expect(await dispatchKey(selectionButton, { key: ' ', ...mod })).toBe(
        false
      );
      expect(await dispatchKey(selectionButton, { key: 'Enter', ...mod })).toBe(
        false
      );
      await expect(selectionHint).toBeHidden();
      expect(await dispatchKey(backButton, { key: ' ', ...mod })).toBe(false);
      expect(await dispatchKey(backButton, { key: 'Enter', ...mod })).toBe(
        false
      );
      expect(popCount).toBe(0);
    }

    // Space and Enter toggle selection mode; repeated keydown events are ignored.
    const dispatchRepeatKey = (locator, key) =>
      dispatchKey(locator, { key, repeat: true });

    await page.keyboard.press('Space');
    await expect(selectionHint).toBeVisible();
    expect(await dispatchRepeatKey(selectionButton, ' ')).toBe(true);
    await expect(selectionHint).toBeVisible();
    expect(await dispatchRepeatKey(selectionButton, 'Enter')).toBe(true);
    await expect(selectionHint).toBeVisible();
    await page.keyboard.press('Space');
    await expect(selectionHint).toBeHidden();
    await page.keyboard.press('Enter');
    await expect(selectionHint).toBeVisible();
    await page.keyboard.press('Enter');
    await expect(selectionHint).toBeHidden();

    // Mouse click still activates selection mode.
    await selectionButton.click();
    await expect(selectionHint).toBeVisible();

    // Enter and Space each pop one drilldown level; repeated keydown events are ignored.
    await backButton.focus();
    await expect(backButton).toBeFocused();
    await page.keyboard.press('Enter');
    await expect.poll(() => popCount).toBe(1);
    await expect(backButton).toBeVisible();
    await backButton.focus();
    await expect(backButton).toBeFocused();
    expect(await dispatchRepeatKey(backButton, 'Enter')).toBe(true);
    expect(await dispatchRepeatKey(backButton, ' ')).toBe(true);
    await page.waitForTimeout(150);
    expect(popCount).toBe(1);
    await expect(backButton).toBeVisible();
    await page.keyboard.press('Space');
    await expect.poll(() => popCount).toBe(2);
    await expect(backButton).toBeHidden();
  } finally {
    if (envCreated) {
      await request.post('/delete_env', { data: { eid: env } });
    }
  }
});

test('moving focus with Tab to another pane transfers focused state and keyboard events', async ({
  page,
  request,
}) => {
  const env = `embeddings-tab-transfer-${Date.now()}`;
  const keyTargets = [];
  let envCreated = false;

  const recordOutgoing = (raw) => {
    try {
      const msg = typeof raw === 'string' ? JSON.parse(raw) : raw;
      const inner =
        msg && msg.message_type === 'send' && typeof msg.message === 'string'
          ? JSON.parse(msg.message)
          : msg;
      if (
        inner &&
        inner.cmd === 'forward_to_vis' &&
        inner.data &&
        (inner.data.event_type === 'KeyPress' ||
          inner.data.event_type === 'KeyDown') &&
        inner.data.key === 'k'
      ) {
        keyTargets.push(inner.data.target);
      }
    } catch (_err) {
      // ignore unrelated frames
    }
  };

  page.on('websocket', (ws) => {
    ws.on('framesent', (frame) => recordOutgoing(frame.payload));
  });
  page.on('request', (req) => {
    if (req.url().includes('/socket_wrap') && req.method() === 'POST') {
      const data = req.postData();
      if (data) recordOutgoing(data);
    }
  });

  const makeEmbeddingPayload = (win, title) => ({
    eid: env,
    win,
    opts: { title },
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
  });

  try {
    const firstRes = await request.post('/events', {
      data: makeEmbeddingPayload('embedding-first', 'First Pane'),
    });
    envCreated = firstRes.ok();
    expect(firstRes.ok()).toBe(true);

    const secondRes = await request.post('/events', {
      data: makeEmbeddingPayload('embedding-second', 'Second Pane'),
    });
    expect(secondRes.ok()).toBe(true);

    await page.goto(`/env/${env}`, { waitUntil: 'networkidle' });
    const firstPane = page.locator('.window', { hasText: 'First Pane' });
    const secondPane = page.locator('.window', { hasText: 'Second Pane' });
    await expect(firstPane).toBeVisible();
    await expect(secondPane).toBeVisible();

    const firstControl = firstPane.locator('button').first();
    await firstControl.focus();
    await expect
      .poll(() =>
        firstPane.evaluate((el) => el.contains(document.activeElement))
      )
      .toBe(true);
    await expect(firstPane).toHaveClass(/\bfocus\b/);
    await expect(secondPane).not.toHaveClass(/\bfocus\b/);

    // Press Tab until focus enters a control inside the second pane.
    let reachedSecondPane = false;
    for (let i = 0; i < 15; i += 1) {
      await page.keyboard.press('Tab');
      const insideSecond = await secondPane.evaluate((el) =>
        el.contains(document.activeElement)
      );
      if (insideSecond) {
        reachedSecondPane = true;
        break;
      }
    }
    expect(reachedSecondPane).toBe(true);

    await expect(firstPane).not.toHaveClass(/\bfocus\b/);
    await expect(secondPane).toHaveClass(/\bfocus\b/);
    await expect(page.locator('.window.focus')).toHaveCount(1);

    await page.keyboard.press('k');
    await expect.poll(() => keyTargets.length).toBeGreaterThan(0);
    expect(keyTargets.every((t) => t === 'embedding-second')).toBe(true);
  } finally {
    if (envCreated) {
      await request.post('/delete_env', { data: { eid: env } });
    }
  }
});
