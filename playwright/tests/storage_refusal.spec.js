/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');

function buildRefusalFrames(msg, savedLayouts) {
  const data = {
    cmd: msg.cmd,
    eid: msg.eid !== undefined ? msg.eid : null,
    win: msg.win !== undefined ? msg.win : null,
    op: msg.op !== undefined ? msg.op : null,
  };
  if (msg.cmd === 'table_edit' && msg.data && typeof msg.data === 'object') {
    if ('row' in msg.data) data.row = msg.data.row;
    if ('col' in msg.data) data.col = msg.data.col;
  }
  const frames = [
    JSON.stringify({
      command: 'notification',
      data: { message: 'out of storage', type: 'error' },
    }),
    JSON.stringify({
      command: 'storage_refused',
      data,
    }),
  ];
  if (msg.cmd === 'save_layouts' && savedLayouts !== null) {
    frames.push(
      JSON.stringify({
        command: 'layout_update',
        data: savedLayouts,
      })
    );
  }
  return frames;
}

async function interceptStorageRefusal(
  page,
  testInfo,
  shouldRefuse,
  { savedLayouts = null, gate = null } = {}
) {
  const refused = [];
  const isPolling =
    (testInfo.project.metadata || {}).transport === 'polling' ||
    testInfo.project.name.endsWith('-polling');

  if (isPolling) {
    const queued = [];
    await page.route('**/socket_wrap', async (route) => {
      const req = route.request();
      let body;
      try {
        body = JSON.parse(req.postData() || '{}');
      } catch {
        await route.continue();
        return;
      }
      if (body.message_type === 'send') {
        let msg;
        try {
          msg = JSON.parse(body.message);
        } catch {
          await route.continue();
          return;
        }
        if (shouldRefuse(msg)) {
          refused.push(msg);
          const frames = buildRefusalFrames(msg, savedLayouts);
          if (gate) {
            gate.then(() => queued.push(...frames));
          } else {
            queued.push(...frames);
          }
          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({ success: true }),
          });
          return;
        }
      }
      if (body.message_type === 'query' && queued.length > 0) {
        const res = await route.fetch();
        const data = await res.json();
        const extra = queued.splice(0, queued.length);
        data.messages = (data.messages || []).concat(extra);
        await route.fulfill({
          response: res,
          contentType: 'application/json',
          body: JSON.stringify(data),
        });
        return;
      }
      await route.continue();
    });
    return refused;
  }

  await page.routeWebSocket(/\/socket$/, (ws) => {
    const server = ws.connectToServer();
    ws.onMessage((raw) => {
      let msg;
      try {
        msg = JSON.parse(raw);
      } catch {
        server.send(raw);
        return;
      }
      if (shouldRefuse(msg)) {
        refused.push(msg);
        const frames = buildRefusalFrames(msg, savedLayouts);
        const deliver = () => frames.forEach((f) => ws.send(f));
        if (gate) gate.then(deliver);
        else deliver();
        return;
      }
      server.send(raw);
    });
  });
  return refused;
}

test.describe('Storage refusal UI rollback', () => {
  test('reverts table cell and header edits when refused', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-table-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'tbl',
        data: [
          {
            type: 'table',
            editable: true,
            content: { headers: ['Name'], rows: [['alpha']] },
          },
        ],
      },
    });
    expect(res.ok()).toBeTruthy();

    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) =>
        msg.cmd === 'table_edit' &&
        (msg.op === 'edit_cell' || msg.op === 'edit_header')
    );

    await page.goto('/env/' + eid);
    const headerInput = page.locator('.table-header-cell input').first();
    const cellInput = page.locator('tbody .table-cell input').first();
    await expect(headerInput).toHaveValue('Name');
    await expect(cellInput).toHaveValue('alpha');

    await headerInput.fill('Renamed');
    await headerInput.press('Enter');
    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect(headerInput).toHaveValue('Name');

    await cellInput.fill('beta');
    await cellInput.press('Enter');
    await expect(cellInput).toHaveValue('alpha');
    expect(refused.map((m) => m.op)).toEqual(['edit_header', 'edit_cell']);
  });

  test('reverts pane comment when refused', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-comment-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'txt',
        opts: { comment: 'orig comment' },
        data: [{ type: 'text', content: 'hello world' }],
      },
    });
    expect(res.ok()).toBeTruthy();

    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => msg.cmd === 'update_comment'
    );

    await page.goto('/env/' + eid);
    const pane = page.locator('.layout .window').first();
    await pane.locator('button[title="comment"]').click();
    const textarea = pane.locator('textarea.comment-textarea');
    await expect(textarea).toHaveValue('orig comment');

    await textarea.fill('unsaved edit');
    await textarea.blur();
    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect(textarea).toHaveValue('orig comment');
    expect(refused).toHaveLength(1);
  });

  test('reverts plot annotation when refused', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-plot-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'plt',
        opts: {},
        layout: { title: 'demo' },
        data: [{ x: [1, 2], y: [3, 4], type: 'scatter', mode: 'markers' }],
      },
    });
    expect(res.ok()).toBeTruthy();

    let releaseRefusal;
    const gate = new Promise((resolve) => {
      releaseRefusal = resolve;
    });
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => msg.cmd === 'update_plot_layout',
      { gate }
    );

    await page.goto('/env/' + eid);
    const graph = page.locator('.layout .window .plotly-graph-div');
    await expect(graph.locator('.scatterlayer .point').first()).toBeVisible();
    await graph.hover();
    await graph
      .locator('.modebar-btn[data-title="annotate points"]')
      .click({ force: true });

    const box = await graph.locator('.scatterlayer .point').first().boundingBox();
    const x = box.x + box.width / 2;
    const y = box.y + box.height / 2;
    await page.mouse.move(x - 3, y);
    await page.mouse.move(x, y, { steps: 3 });
    await expect(graph.locator('.hoverlayer .hovertext').first()).toBeVisible();
    await page.mouse.click(x, y);
    const input = page.locator('.annotate-editor input');
    await input.fill('refused note');
    await input.press('Enter');

    await expect
      .poll(() => graph.evaluate((el) => (el.layout.annotations || []).length))
      .toBe(1);
    releaseRefusal();

    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect
      .poll(() => graph.evaluate((el) => (el.layout.annotations || []).length))
      .toBe(0);
    expect(refused).toHaveLength(1);
  });

  test('reverts pane resize width and height when layout_item_update is refused', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-resize-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'txt',
        data: [{ type: 'text', content: 'resize me' }],
      },
    });
    expect(res.ok()).toBeTruthy();

    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => msg.cmd === 'layout_item_update'
    );

    await page.goto('/env/' + eid);
    const gridItem = page.locator('.layout .react-grid-item').first();
    await expect(gridItem).toBeVisible();
    const before = await gridItem.boundingBox();

    const handle = gridItem.locator('.react-resizable-handle');
    const hBox = await handle.boundingBox();
    await page.mouse.move(hBox.x + hBox.width / 2, hBox.y + hBox.height / 2);
    await page.mouse.down();
    await page.mouse.move(hBox.x + hBox.width / 2 + 120, hBox.y + 80, {
      steps: 5,
    });
    await page.mouse.up();

    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect
      .poll(async () => {
        const after = await gridItem.boundingBox();
        return (
          Math.abs(after.width - before.width) < 5 &&
          Math.abs(after.height - before.height) < 5
        );
      })
      .toBe(true);
    expect(refused).toHaveLength(1);
  });

  test('reverts saved view when save_layouts is refused', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-layouts-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'txt',
        data: [{ type: 'text', content: 'layout test' }],
      },
    });
    expect(res.ok()).toBeTruthy();

    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => msg.cmd === 'save_layouts',
      { savedLayouts: '{}' }
    );

    await page.goto('/env/' + eid);
    await page.locator('button[title="Manage Views"]').click();
    const modal = page.locator('.ReactModal__Content');
    await modal.locator('input[type="text"]').fill('unsaved-view');
    await modal.locator('button', { hasText: 'fork' }).click();

    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect(page.locator('#viewDropdown')).toContainText('current');
    await page
      .locator('.ReactModal__Overlay')
      .click({ position: { x: 5, y: 5 } });
    await expect(modal).toBeHidden();
    await page.locator('#viewDropdown').click();
    await expect(
      page.locator('.dropdown-menu li', { hasText: 'unsaved-view' })
    ).toHaveCount(0);
    expect(refused).toHaveLength(1);
  });
});
