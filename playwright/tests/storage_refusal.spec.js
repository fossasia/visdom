/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');

function buildRefusalFrames(msg, savedLayouts, extra = {}) {
  const data = {
    cmd: msg.cmd,
    eid: msg.eid !== undefined ? msg.eid : null,
    win: msg.win !== undefined ? msg.win : null,
    op: msg.op !== undefined ? msg.op : null,
  };
  if (msg.seq !== undefined && !extra.omitSeq) {
    data.seq = msg.seq;
  }
  if (msg.cmd === 'save') {
    data.prev_eid = msg.prev_eid !== undefined ? msg.prev_eid : null;
    if (extra.envExists !== undefined) {
      data.env_exists = extra.envExists;
    }
    if (extra.canonicalEid !== undefined) {
      data.canonical_eid = extra.canonicalEid;
    }
  }
  if (msg.cmd === 'layout_item_update' && extra.item !== undefined) {
    data.item = extra.item;
  }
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
  {
    savedLayouts = null,
    getSavedLayouts = null,
    getRefusalExtra = null,
    gate = null,
    getGate = null,
    onServerMessage = null,
  } = {}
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
          const frames = buildRefusalFrames(
            msg,
            getSavedLayouts ? getSavedLayouts() : savedLayouts,
            getRefusalExtra ? getRefusalExtra(msg) : {}
          );
          const frameGate = getGate ? getGate(msg) : gate;
          if (frameGate) {
            frameGate.then(() => queued.push(...frames));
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
      if (
        body.message_type === 'query' &&
        (queued.length > 0 || onServerMessage)
      ) {
        let res;
        let data;
        try {
          res = await route.fetch();
          data = await res.json();
        } catch {
          return;
        }
        const incoming = data.messages || [];
        if (onServerMessage) {
          incoming.forEach((raw) => onServerMessage(raw));
        }
        const extra = queued.splice(0, queued.length);
        data.messages = incoming.concat(extra);
        try {
          await route.fulfill({
            response: res,
            contentType: 'application/json',
            body: JSON.stringify(data),
          });
        } catch {
          return;
        }
        return;
      }
      await route.continue();
    });
    return refused;
  }

  await page.routeWebSocket(/\/socket$/, (ws) => {
    const server = ws.connectToServer();
    if (onServerMessage) {
      server.onMessage((raw) => {
        onServerMessage(raw);
        ws.send(raw);
      });
    }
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
        const frames = buildRefusalFrames(
          msg,
          getSavedLayouts ? getSavedLayouts() : savedLayouts,
          getRefusalExtra ? getRefusalExtra(msg) : {}
        );
        const deliver = () => frames.forEach((f) => ws.send(f));
        const frameGate = getGate ? getGate(msg) : gate;
        if (frameGate) frameGate.then(deliver);
        else deliver();
        return;
      }
      server.send(raw);
    });
  });
  return refused;
}

async function waitForStableBox(page, locator) {
  await expect
    .poll(async () => {
      const a = await locator.boundingBox();
      await page.waitForTimeout(250);
      const b = await locator.boundingBox();
      return Boolean(
        a &&
          b &&
          ['x', 'y', 'width', 'height'].every((k) => Math.abs(a[k] - b[k]) < 1)
      );
    })
    .toBe(true);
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
    const viewSection = page.locator(
      '[role="dialog"][aria-labelledby="env-manager-title"] section[aria-label="Views"]'
    );
    await viewSection.locator('#view-name').fill('unsaved-view');
    await viewSection.getByRole('button', { name: 'Fork' }).click();

    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect(page.locator('#viewDropdown')).toContainText('current');
    await expect(
      viewSection.getByRole('combobox', { name: 'Saved view' })
    ).toHaveValue('current');
    await viewSection.locator('#view-name').fill('retry-view');
    await expect(
      viewSection.getByRole('button', { name: 'Fork' })
    ).toBeEnabled();
    await viewSection.locator('#view-name').press('Escape');
    await expect(viewSection).toHaveCount(0);
    await page.locator('#viewDropdown').click();
    await expect(
      page.locator('.dropdown-menu li', { hasText: 'unsaved-view' })
    ).toHaveCount(0);
    expect(refused).toHaveLength(1);
  });

  test('does not overwrite a view selected after a refused resize', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-resize-view-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'txt',
        data: [{ type: 'text', content: 'view switch test' }],
      },
    });
    expect(res.ok()).toBeTruthy();

    let refuseEnabled = false;
    let releaseRefusal;
    const gate = new Promise((resolve) => {
      releaseRefusal = resolve;
    });
    let markWideSaved;
    const wideSaved = new Promise((resolve) => {
      markWideSaved = resolve;
    });
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => refuseEnabled && msg.cmd === 'layout_item_update',
      {
        gate,
        onServerMessage: (raw) => {
          if (typeof raw !== 'string') return;
          try {
            const parsed = JSON.parse(raw);
            if (parsed.command === 'layout_update') {
              const layouts = JSON.parse(parsed.data || '{}');
              if (layouts[eid] && layouts[eid].wide) markWideSaved();
            }
          } catch {
            // ignore non-JSON frames
          }
        },
      }
    );

    await page.goto('/env/' + eid);
    const gridItem = page.locator('.layout .react-grid-item').first();
    await expect(gridItem).toBeVisible();
    const narrowBox = await gridItem.boundingBox();

    await page.locator('button[title="Manage Views"]').click();
    const viewSection = page.locator(
      '[role="dialog"][aria-labelledby="env-manager-title"] section[aria-label="Views"]'
    );
    await viewSection.locator('#view-name').fill('narrow');
    await viewSection.getByRole('button', { name: 'Fork' }).click();
    await viewSection.press('Escape');
    await expect(viewSection).toHaveCount(0);
    await expect(page.locator('#viewDropdown')).toContainText('narrow');

    const handle = gridItem.locator('.react-resizable-handle');
    const h1 = await handle.boundingBox();
    await page.mouse.move(h1.x + h1.width / 2, h1.y + h1.height / 2);
    await page.mouse.down();
    await page.mouse.move(h1.x + h1.width / 2 + 180, h1.y + 80, {
      steps: 5,
    });
    await page.mouse.up();
    await expect
      .poll(async () => (await gridItem.boundingBox()).width)
      .toBeGreaterThan(narrowBox.width + 60);
    const wideBox = await gridItem.boundingBox();

    await page.locator('button[title="Manage Views"]').click();
    await viewSection.locator('#view-name').fill('wide');
    await viewSection.getByRole('button', { name: 'Fork' }).click();
    await viewSection.press('Escape');
    await expect(viewSection).toHaveCount(0);
    await expect(page.locator('#viewDropdown')).toContainText('wide');
    await wideSaved;

    // Reload so pendingResizesRef starts empty; the refused drag is the only
    // queued entry for this pane, proving updateToLayout supersedes it.
    await page.goto('/env/' + eid);
    await expect(gridItem).toBeVisible();
    await page.locator('#viewDropdown').click();
    await page.locator('.dropdown-menu li', { hasText: 'wide' }).click();
    await expect(page.locator('#viewDropdown')).toContainText('wide');
    await expect
      .poll(async () =>
        Math.abs((await gridItem.boundingBox()).width - wideBox.width)
      )
      .toBeLessThan(10);

    refuseEnabled = true;

    const h2 = await handle.boundingBox();
    await page.mouse.move(h2.x + h2.width / 2, h2.y + h2.height / 2);
    await page.mouse.down();
    await page.mouse.move(h2.x + h2.width / 2 + 120, h2.y + 40, {
      steps: 5,
    });
    await page.mouse.up();
    await expect(page.locator('#viewDropdown')).toContainText('current');

    await page.locator('#viewDropdown').click();
    await page.locator('.dropdown-menu li', { hasText: 'narrow' }).click();
    await expect(page.locator('#viewDropdown')).toContainText('narrow');
    await expect
      .poll(async () =>
        Math.abs((await gridItem.boundingBox()).width - narrowBox.width)
      )
      .toBeLessThan(10);

    releaseRefusal();
    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect(page.locator('#viewDropdown')).toContainText('narrow');
    const afterWidth = (await gridItem.boundingBox()).width;
    expect(Math.abs(afterWidth - narrowBox.width)).toBeLessThan(10);
    expect(Math.abs(afterWidth - wideBox.width)).toBeGreaterThan(40);
    expect(refused).toHaveLength(1);
  });

  test('preserves view and reloads fallback env on refused saves', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-save-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'txt',
        data: [{ type: 'text', content: 'keep me' }],
      },
    });
    expect(res.ok()).toBeTruthy();

    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => msg.cmd === 'save'
    );

    await page.goto('/env/' + eid);
    const pane = page.locator('.layout .window').first();
    await expect(pane).toContainText('keep me');

    await page.locator('button[title="Manage Views"]').click();
    const viewSection = page.locator(
      '[role="dialog"][aria-labelledby="env-manager-title"] section[aria-label="Views"]'
    );
    await viewSection.locator('#view-name').fill('wide');
    await viewSection.getByRole('button', { name: 'Fork' }).click();
    await viewSection.press('Escape');
    await expect(viewSection).toHaveCount(0);
    await expect(page.locator('#viewDropdown')).toContainText('wide');

    await page.locator('button[title="Manage Environments"]').click();
    const envModal = page.locator('.env-manager');
    const saveRow = envModal.locator('#env-save-name').locator('..');
    await envModal.locator('#env-save-name').fill(eid);
    await saveRow.getByRole('button').click();
    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect(page.locator('#viewDropdown')).toContainText('wide');

    const forkName = eid + '-fork';
    const reloadPromise = page.waitForResponse(
      (resp) =>
        resp.request().method() === 'POST' && resp.url().endsWith('/env/' + eid)
    );
    await envModal.locator('#env-save-name').fill(forkName);
    await saveRow.getByRole('button').click();
    const reloadResp = await reloadPromise;
    expect(reloadResp.ok()).toBeTruthy();
    await expect
      .poll(() =>
        page.evaluate(() => JSON.parse(localStorage.getItem('envIDs') || '[]'))
      )
      .toEqual([eid]);
    await expect(pane).toContainText('keep me');
    await expect(
      envModal.locator('#env-tags-target option', { hasText: forkName })
    ).toHaveCount(0);
    expect(refused).toHaveLength(2);
  });

  test('preserves newer view selection when a delayed save_layouts refusal arrives', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-view-race-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'txt',
        data: [{ type: 'text', content: 'view race test' }],
      },
    });
    expect(res.ok()).toBeTruthy();

    let refuseEnabled = false;
    let releaseRefusal;
    const gate = new Promise((resolve) => {
      releaseRefusal = resolve;
    });
    let savedLayoutSnapshot = null;
    let markViewsSaved;
    const viewsSaved = new Promise((resolve) => {
      markViewsSaved = resolve;
    });
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => refuseEnabled && msg.cmd === 'save_layouts',
      {
        gate,
        getSavedLayouts: () => savedLayoutSnapshot,
        onServerMessage: (raw) => {
          if (typeof raw !== 'string') return;
          try {
            const parsed = JSON.parse(raw);
            if (parsed.command === 'layout_update') {
              const layouts = JSON.parse(parsed.data || '{}');
              if (layouts[eid] && layouts[eid].viewA && layouts[eid].viewC) {
                savedLayoutSnapshot = parsed.data;
                markViewsSaved();
              }
            }
          } catch {
            // ignore non-JSON frames
          }
        },
      }
    );

    await page.goto('/env/' + eid);
    const viewSection = page.locator(
      '[role="dialog"][aria-labelledby="env-manager-title"] section[aria-label="Views"]'
    );
    await page.locator('button[title="Manage Views"]').click();
    await viewSection.locator('#view-name').fill('viewA');
    await viewSection.getByRole('button', { name: 'Fork' }).click();
    await viewSection.locator('#view-name').fill('viewC');
    await viewSection.getByRole('button', { name: 'Fork' }).click();
    await viewsSaved;

    // Start from viewA so the refused fork of viewB records viewA as fallback.
    await viewSection.locator('#view-name').press('Escape');
    await expect(viewSection).toHaveCount(0);
    await page.locator('#viewDropdown').click();
    await page.locator('.dropdown-menu li', { hasText: 'viewA' }).click();
    await expect(page.locator('#viewDropdown')).toContainText('viewA');

    refuseEnabled = true;
    await page.locator('button[title="Manage Views"]').click();
    await viewSection.locator('#view-name').fill('viewB');
    await viewSection.getByRole('button', { name: 'Fork' }).click();
    await expect(page.locator('#viewDropdown')).toContainText('viewB');
    await viewSection.locator('#view-name').press('Escape');
    await expect(viewSection).toHaveCount(0);

    // Switch to viewC before the delayed refusal + layout_update arrives.
    await page.locator('#viewDropdown').click();
    await page.locator('.dropdown-menu li', { hasText: 'viewC' }).click();
    await expect(page.locator('#viewDropdown')).toContainText('viewC');

    releaseRefusal();
    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect(page.locator('#viewDropdown')).toContainText('viewC');
    await page.locator('#viewDropdown').click();
    await expect(
      page.locator('.dropdown-menu li', { hasText: 'viewB' })
    ).toHaveCount(0);
    await expect(
      page.locator('.dropdown-menu li', { hasText: 'viewA' })
    ).toHaveCount(1);
    expect(refused).toHaveLength(1);
  });

  test('preserves accepted resize and view on subsequent refused resize after view save', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-resize-seq-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'txt',
        data: [{ type: 'text', content: 'resize sequence test' }],
      },
    });
    expect(res.ok()).toBeTruthy();

    let refuseEnabled = false;
    let savedItem = null;
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => refuseEnabled && msg.cmd === 'layout_item_update',
      {
        getRefusalExtra: () => (savedItem ? { item: savedItem } : {}),
      }
    );

    await page.goto('/env/' + eid);
    const gridItem = page.locator('.layout .react-grid-item').first();
    await expect(gridItem).toBeVisible();
    const initialBox = await gridItem.boundingBox();
    await expect
      .poll(() =>
        page.evaluate(
          (key) => JSON.parse(localStorage.getItem(key) || 'null'),
          eid + '_txt'
        )
      )
      .not.toBeNull();
    const initialItem = await page.evaluate(
      (key) => JSON.parse(localStorage.getItem(key) || 'null'),
      eid + '_txt'
    );
    const handle = gridItem.locator('.react-resizable-handle');

    // Step 1: accepted resize (initial -> mid). Wait for persisted mid item.
    const h1 = await handle.boundingBox();
    await page.mouse.move(h1.x + h1.width / 2, h1.y + h1.height / 2);
    await page.mouse.down();
    await page.mouse.move(h1.x + h1.width / 2 + 120, h1.y + 40, { steps: 5 });
    await page.mouse.up();
    await expect
      .poll(async () => (await gridItem.boundingBox()).width)
      .toBeGreaterThan(initialBox.width + 40);
    const midBox = await gridItem.boundingBox();
    await expect
      .poll(() =>
        page.evaluate((key) => {
          const parsed = JSON.parse(localStorage.getItem(key) || 'null');
          return parsed ? parsed.w : 0;
        }, eid + '_txt')
      )
      .toBeGreaterThan(initialItem.w);
    savedItem = await page.evaluate(
      (key) => JSON.parse(localStorage.getItem(key) || 'null'),
      eid + '_txt'
    );
    expect(savedItem).toBeTruthy();

    // Step 2: save a view (supersedes queued entry) and resize again (refused).
    const viewSection = page.locator(
      '[role="dialog"][aria-labelledby="env-manager-title"] section[aria-label="Views"]'
    );
    await page.locator('button[title="Manage Views"]').click();
    await viewSection.locator('#view-name').fill('midview');
    await viewSection.getByRole('button', { name: 'Fork' }).click();
    await viewSection.locator('#view-name').press('Escape');
    await expect(viewSection).toHaveCount(0);

    refuseEnabled = true;
    const h2 = await handle.boundingBox();
    await page.mouse.move(h2.x + h2.width / 2, h2.y + h2.height / 2);
    await page.mouse.down();
    await page.mouse.move(h2.x + h2.width / 2 + 180, h2.y + 80, { steps: 5 });
    await page.mouse.up();

    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect(page.locator('#viewDropdown')).toContainText('midview');
    await expect
      .poll(async () => {
        const after = await gridItem.boundingBox();
        return (
          Math.abs(after.width - midBox.width) < 10 &&
          Math.abs(after.height - midBox.height) < 10
        );
      })
      .toBe(true);
    expect(
      Math.abs((await gridItem.boundingBox()).width - initialBox.width)
    ).toBeGreaterThan(30);

    // Reload confirms mid size persisted, not initial and not refused wide.
    await page.goto('/env/' + eid);
    await expect(gridItem).toBeVisible();
    await expect
      .poll(async () =>
        Math.abs((await gridItem.boundingBox()).width - midBox.width)
      )
      .toBeLessThan(10);
    expect(refused).toHaveLength(1);
  });

  test('rolls back refused resize using server item after switching env and back', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-resize-envswitch-' + Date.now();
    const otherEid = 'refusal-resize-other-' + Date.now();
    for (const target of [eid, otherEid]) {
      const res = await request.post('/events', {
        data: {
          eid: target,
          win: 'txt',
          data: [{ type: 'text', content: 'env switch ' + target }],
        },
      });
      expect(res.ok()).toBeTruthy();
    }

    let refuseEnabled = false;
    let savedItem = null;
    let releaseRefusal;
    const gate = new Promise((resolve) => {
      releaseRefusal = resolve;
    });
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => refuseEnabled && msg.cmd === 'layout_item_update',
      {
        gate,
        getRefusalExtra: () => (savedItem ? { item: savedItem } : {}),
      }
    );

    await page.goto('/env/' + eid);
    const gridItem = page.locator('.layout .react-grid-item').first();
    await expect(gridItem).toBeVisible();
    const initialBox = await gridItem.boundingBox();
    await expect
      .poll(() =>
        page.evaluate(
          (key) => JSON.parse(localStorage.getItem(key) || 'null'),
          eid + '_txt'
        )
      )
      .not.toBeNull();
    const initialItem = await page.evaluate(
      (key) => JSON.parse(localStorage.getItem(key) || 'null'),
      eid + '_txt'
    );
    const handle = gridItem.locator('.react-resizable-handle');

    // Accepted resize to mid first.
    const h1 = await handle.boundingBox();
    await page.mouse.move(h1.x + h1.width / 2, h1.y + h1.height / 2);
    await page.mouse.down();
    await page.mouse.move(h1.x + h1.width / 2 + 120, h1.y + 40, { steps: 5 });
    await page.mouse.up();
    await expect
      .poll(async () => (await gridItem.boundingBox()).width)
      .toBeGreaterThan(initialBox.width + 40);
    const midBox = await gridItem.boundingBox();
    await expect
      .poll(() =>
        page.evaluate((key) => {
          const parsed = JSON.parse(localStorage.getItem(key) || 'null');
          return parsed ? parsed.w : 0;
        }, eid + '_txt')
      )
      .toBeGreaterThan(initialItem.w);
    savedItem = await page.evaluate(
      (key) => JSON.parse(localStorage.getItem(key) || 'null'),
      eid + '_txt'
    );

    // Trigger refused resize (gated), then switch env via UI and back so
    // pendingResizesRef retains the superseded entry on the same React mount.
    // Set savedItem to initialItem (distinct from reloaded mid) BEFORE the drag
    // so buildRefusalFrames captures it when intercepting the resize.
    savedItem = initialItem;
    refuseEnabled = true;
    const h2 = await handle.boundingBox();
    await page.mouse.move(h2.x + h2.width / 2, h2.y + h2.height / 2);
    await page.mouse.down();
    await page.mouse.move(h2.x + h2.width / 2 + 180, h2.y + 80, { steps: 5 });
    await page.mouse.up();
    await expect
      .poll(async () => (await gridItem.boundingBox()).width)
      .toBeGreaterThan(midBox.width + 60);

    // Switch to otherEid via Next/Previous or env tree select.
    const selectEnv = async (targetEid) => {
      const clearBtn = page.locator('.navbar-form .rc-tree-select-clear');
      if ((await clearBtn.count()) > 0) {
        await clearBtn.first().click({ force: true });
      }
      await page
        .locator('.navbar-form .rc-tree-select')
        .first()
        .click({ position: { x: 5, y: 10 }, force: true });
      const tree = page.locator('.rc-tree-select-tree');
      const switcher = tree.locator('.rc-tree-select-tree-switcher_close');
      while ((await switcher.count()) > 0) {
        await switcher.first().click({ force: true });
      }
      await tree
        .getByText(targetEid, { exact: true })
        .first()
        .click({ force: true });
      await page.keyboard.press('Escape');
    };

    await selectEnv(otherEid);
    await expect(page.locator('.layout .window').first()).toContainText(
      'env switch ' + otherEid
    );
    await selectEnv(eid);
    await expect(page.locator('.layout .window').first()).toContainText(
      'env switch ' + eid
    );

    // Deliver the distinct authoritative serverItem (initialItem) that differs
    // from the currently rendered mid size (restored on env reload) so this
    // test fails if superseded entries drop serverItem.
    releaseRefusal();
    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect
      .poll(async () => {
        const after = await gridItem.boundingBox();
        return (
          Math.abs(after.width - initialBox.width) < 10 &&
          Math.abs(after.height - initialBox.height) < 10
        );
      })
      .toBe(true);
    expect(
      Math.abs((await gridItem.boundingBox()).width - midBox.width)
    ).toBeGreaterThan(30);
    await expect
      .poll(() =>
        page.evaluate((key) => {
          const parsed = JSON.parse(localStorage.getItem(key) || 'null');
          return parsed ? parsed.w : -1;
        }, eid + '_txt')
      )
      .toBe(initialItem.w);
    expect(refused).toHaveLength(1);
  });

  test('keeps an accepted forked env when a subsequent save to it is refused', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-fork-seq-' + Date.now();
    const forkName = eid + '-fork';
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'txt',
        data: [{ type: 'text', content: 'forked content' }],
      },
    });
    expect(res.ok()).toBeTruthy();

    let refuseEnabled = false;
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => refuseEnabled && msg.cmd === 'save',
      {
        getRefusalExtra: () => ({ envExists: true }),
      }
    );

    await page.goto('/env/' + eid);
    const pane = page.locator('.layout .window').first();
    await expect(pane).toContainText('forked content');

    // Step 1: accepted fork to forkName.
    await page.locator('button[title="Manage Environments"]').click();
    const envModal = page.locator('.env-manager');
    const saveRow = envModal.locator('#env-save-name').locator('..');
    await envModal.locator('#env-save-name').fill(forkName);
    await saveRow.getByRole('button').click();
    await expect(
      page.locator('.navbar-form .rc-tree-select-selection-item')
    ).toContainText([forkName]);
    await expect(
      envModal.locator('#env-tags-target option', { hasText: forkName })
    ).toHaveCount(1);
    await expect
      .poll(async () => {
        const r = await request.post('/env_state', { data: { eid: forkName } });
        return r.status();
      })
      .toBe(200);

    // Step 2: subsequent save to that already-accepted fork is refused.
    refuseEnabled = true;
    await envModal.locator('#env-save-name').fill(forkName);
    await saveRow.getByRole('button').click();
    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect(
      page.locator('.navbar-form .rc-tree-select-selection-item')
    ).toContainText([forkName]);
    await expect(
      envModal.locator('#env-tags-target option', { hasText: forkName })
    ).toHaveCount(1);
    expect(refused).toHaveLength(1);
  });

  test('restores source env panes and subscription when cross-env save to existing env is refused', async ({
    page,
    request,
  }, testInfo) => {
    const envA = 'refusal-cross-save-a-' + Date.now();
    const envB = 'refusal-cross-save-b-' + Date.now();
    for (const [target, content] of [
      [envA, 'source env A'],
      [envB, 'target env B'],
    ]) {
      const res = await request.post('/events', {
        data: {
          eid: target,
          win: 'txt',
          data: [{ type: 'text', content }],
        },
      });
      expect(res.ok()).toBeTruthy();
    }

    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => msg.cmd === 'save',
      {
        getRefusalExtra: () => ({ envExists: true }),
      }
    );

    await page.goto('/env/' + envA);
    const pane = page.locator('.layout .window').first();
    await expect(pane).toContainText('source env A');

    const reloadPromise = page.waitForResponse(
      (resp) =>
        resp.request().method() === 'POST' && resp.url().endsWith('/env/' + envA)
    );
    await page.locator('button[title="Manage Environments"]').click();
    const envModal = page.locator('.env-manager');
    const saveRow = envModal.locator('#env-save-name').locator('..');
    await envModal.locator('#env-save-name').fill(envB);
    await expect(saveRow.getByRole('button')).toHaveText('Save');
    await saveRow.getByRole('button').click();

    const reloadResp = await reloadPromise;
    expect(reloadResp.ok()).toBeTruthy();
    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect(
      page.locator('.navbar-form .rc-tree-select-selection-item')
    ).toContainText([envA]);
    await expect
      .poll(() =>
        page.evaluate(() => JSON.parse(localStorage.getItem('envIDs') || '[]'))
      )
      .toEqual([envA]);
    await expect(pane).toContainText('source env A');
    await expect(
      envModal.locator('#env-tags-target option', { hasText: envB })
    ).toHaveCount(1);
    expect(refused).toHaveLength(1);
  });

  test('preserves reselected existing env when delayed cross-env refusal arrives', async ({
    page,
    request,
  }, testInfo) => {
    const stamp = Date.now();
    const envA = 'refusal-reselect-a-' + stamp;
    const envB = 'refusal-reselect-b-' + stamp;
    const envC = 'refusal-reselect-c-' + stamp;
    for (const [target, content] of [
      [envA, 'source env A'],
      [envB, 'target env B'],
      [envC, 'other env C'],
    ]) {
      const res = await request.post('/events', {
        data: {
          eid: target,
          win: 'txt',
          data: [{ type: 'text', content }],
        },
      });
      expect(res.ok()).toBeTruthy();
    }

    let releaseRefusal;
    const gate = new Promise((resolve) => {
      releaseRefusal = resolve;
    });
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => msg.cmd === 'save',
      {
        gate,
        getRefusalExtra: () => ({ envExists: true }),
      }
    );

    await page.goto('/env/' + envA);
    const pane = page.locator('.layout .window').first();
    await expect(pane).toContainText('source env A');

    // Save A onto existing B (optimistic selection moves to B; refusal gated).
    await page.locator('button[title="Manage Environments"]').click();
    const envModal = page.locator('.env-manager');
    const saveRow = envModal.locator('#env-save-name').locator('..');
    await envModal.locator('#env-save-name').fill(envB);
    await expect(saveRow.getByRole('button')).toHaveText('Save');
    await saveRow.getByRole('button').click();
    await expect.poll(() => refused.length).toBe(1);
    await expect(
      page.locator('.navbar-form .rc-tree-select-selection-item')
    ).toContainText([envB]);
    await envModal.locator('#env-save-name').press('Escape');
    await expect(envModal).toHaveCount(0);

    // Explicitly select C, then select B again so B displays its own panes.
    const selectEnv = async (targetEid) => {
      const clearBtn = page.locator('.navbar-form .rc-tree-select-clear');
      if ((await clearBtn.count()) > 0) {
        await clearBtn.first().click({ force: true });
      }
      await page
        .locator('.navbar-form .rc-tree-select')
        .first()
        .click({ position: { x: 5, y: 10 }, force: true });
      const tree = page.locator('.rc-tree-select-tree');
      const switcher = tree.locator('.rc-tree-select-tree-switcher_close');
      while ((await switcher.count()) > 0) {
        await switcher.first().click({ force: true });
      }
      await tree
        .getByText(targetEid, { exact: true })
        .first()
        .click({ force: true });
      await page.keyboard.press('Escape');
    };

    await selectEnv(envC);
    await expect(pane).toContainText('other env C');
    await selectEnv(envB);
    await expect(pane).toContainText('target env B');

    let envAReloaded = false;
    page.on('request', (req) => {
      if (req.method() === 'POST' && req.url().endsWith('/env/' + envA)) {
        envAReloaded = true;
      }
    });

    // Deliver the delayed refusal for A -> B; newer selection of B must stick.
    releaseRefusal();
    await expect(page.getByText('out of storage').first()).toBeVisible();
    await page.waitForTimeout(300);
    expect(envAReloaded).toBe(false);
    await expect(
      page.locator('.navbar-form .rc-tree-select-selection-item')
    ).toContainText([envB]);
    await expect
      .poll(() =>
        page.evaluate(() => JSON.parse(localStorage.getItem('envIDs') || '[]'))
      )
      .toEqual([envB]);
    await expect(pane).toContainText('target env B');
    expect(refused).toHaveLength(1);
  });

  test('preserves saved-view width on refused resize when server reload item differs', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-view-dims-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'txt',
        data: [{ type: 'text', content: 'saved view width test' }],
      },
    });
    expect(res.ok()).toBeTruthy();

    let refuseEnabled = false;
    let wideItem = null;
    let markNarrowSaved;
    const narrowSaved = new Promise((resolve) => {
      markNarrowSaved = resolve;
    });
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => refuseEnabled && msg.cmd === 'layout_item_update',
      {
        getRefusalExtra: () => (wideItem ? { item: wideItem } : {}),
        onServerMessage: (raw) => {
          if (typeof raw !== 'string') return;
          try {
            const parsed = JSON.parse(raw);
            if (parsed.command === 'layout_update') {
              const layouts = JSON.parse(parsed.data || '{}');
              if (layouts[eid] && layouts[eid].narrow) {
                markNarrowSaved();
              }
            }
          } catch {
            // ignore non-JSON frames
          }
        },
      }
    );

    await page.goto('/env/' + eid);
    const gridItem = page.locator('.layout .react-grid-item').first();
    await expect(gridItem).toBeVisible();
    const narrowBox = await gridItem.boundingBox();
    await expect
      .poll(() =>
        page.evaluate(
          (key) => JSON.parse(localStorage.getItem(key) || 'null'),
          eid + '_txt'
        )
      )
      .not.toBeNull();
    const narrowItem = await page.evaluate(
      (key) => JSON.parse(localStorage.getItem(key) || 'null'),
      eid + '_txt'
    );

    // Save the narrow view while current layout is narrow.
    const viewSection = page.locator(
      '[role="dialog"][aria-labelledby="env-manager-title"] section[aria-label="Views"]'
    );
    await page.locator('button[title="Manage Views"]').click();
    await viewSection.locator('#view-name').fill('narrow');
    await viewSection.getByRole('button', { name: 'Fork' }).click();
    await narrowSaved;
    await viewSection.locator('#view-name').press('Escape');
    await expect(viewSection).toHaveCount(0);

    // Switch to current and accept a wider resize so server reload is wide.
    await page.locator('#viewDropdown').click();
    await page.locator('.dropdown-menu li', { hasText: 'current' }).click();
    await expect(page.locator('#viewDropdown')).toContainText('current');
    const handle = gridItem.locator('.react-resizable-handle');
    const h1 = await handle.boundingBox();
    await page.mouse.move(h1.x + h1.width / 2, h1.y + h1.height / 2);
    await page.mouse.down();
    await page.mouse.move(h1.x + h1.width / 2 + 120, h1.y + 40, { steps: 5 });
    await page.mouse.up();
    await expect
      .poll(async () => (await gridItem.boundingBox()).width)
      .toBeGreaterThan(narrowBox.width + 40);
    const wideBox = await gridItem.boundingBox();
    await expect
      .poll(() =>
        page.evaluate((key) => {
          const parsed = JSON.parse(localStorage.getItem(key) || 'null');
          return parsed ? parsed.w : 0;
        }, eid + '_txt')
      )
      .toBeGreaterThan(narrowItem.w);
    wideItem = await page.evaluate(
      (key) => JSON.parse(localStorage.getItem(key) || 'null'),
      eid + '_txt'
    );
    await expect
      .poll(async () => {
        const r = await request.get(
          '/download_env?eid=' + encodeURIComponent(eid)
        );
        if (!r.ok()) return -1;
        const body = await r.json();
        return body.reload && body.reload.txt ? body.reload.txt.w : -1;
      })
      .toBe(wideItem.w);

    // Reload so server reload is wide, then select narrow (displays narrowBox).
    await page.goto('/env/' + eid);
    await expect(gridItem).toBeVisible();
    await expect
      .poll(async () =>
        Math.abs((await gridItem.boundingBox()).width - wideBox.width)
      )
      .toBeLessThan(10);
    await page.locator('#viewDropdown').click();
    await page.locator('.dropdown-menu li', { hasText: 'narrow' }).click();
    await expect(page.locator('#viewDropdown')).toContainText('narrow');
    await expect
      .poll(async () =>
        Math.abs((await gridItem.boundingBox()).width - narrowBox.width)
      )
      .toBeLessThan(10);

    // Resize from narrow while refusal carries server's wider reload item.
    refuseEnabled = true;
    const h2 = await handle.boundingBox();
    await page.mouse.move(h2.x + h2.width / 2, h2.y + h2.height / 2);
    await page.mouse.down();
    await page.mouse.move(h2.x + h2.width / 2 + 240, h2.y + 80, { steps: 5 });
    await page.mouse.up();

    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect(page.locator('#viewDropdown')).toContainText('narrow');
    await expect
      .poll(async () => {
        const after = await gridItem.boundingBox();
        return (
          Math.abs(after.width - narrowBox.width) < 10 &&
          Math.abs(after.height - narrowBox.height) < 10
        );
      })
      .toBe(true);
    expect(
      Math.abs((await gridItem.boundingBox()).width - wideBox.width)
    ).toBeGreaterThan(40);
    await expect
      .poll(() =>
        page.evaluate((key) => {
          const parsed = JSON.parse(localStorage.getItem(key) || 'null');
          return parsed ? parsed.w : -1;
        }, eid + '_txt')
      )
      .toBe(narrowItem.w);
    expect(refused).toHaveLength(1);
  });

  test('keeps accepted resize from saved view on subsequent refused resize', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-view-accept-refuse-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'txt',
        data: [{ type: 'text', content: 'accepted then refused from view' }],
      },
    });
    expect(res.ok()).toBeTruthy();

    let refuseEnabled = false;
    let midItem = null;
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => refuseEnabled && msg.cmd === 'layout_item_update',
      {
        getRefusalExtra: () => (midItem ? { item: midItem } : {}),
      }
    );

    await page.goto('/env/' + eid);
    const gridItem = page.locator('.layout .react-grid-item').first();
    await expect(gridItem).toBeVisible();
    const narrowBox = await gridItem.boundingBox();
    await expect
      .poll(() =>
        page.evaluate(
          (key) => JSON.parse(localStorage.getItem(key) || 'null'),
          eid + '_txt'
        )
      )
      .not.toBeNull();
    const narrowItem = await page.evaluate(
      (key) => JSON.parse(localStorage.getItem(key) || 'null'),
      eid + '_txt'
    );

    // Save narrow view so first drag starts from a saved view.
    const viewSection = page.locator(
      '[role="dialog"][aria-labelledby="env-manager-title"] section[aria-label="Views"]'
    );
    await page.locator('button[title="Manage Views"]').click();
    await viewSection.locator('#view-name').fill('narrow');
    await viewSection.getByRole('button', { name: 'Fork' }).click();
    await viewSection.locator('#view-name').press('Escape');
    await expect(viewSection).toHaveCount(0);
    await expect(page.locator('#viewDropdown')).toContainText('narrow');

    // Step 1: accepted resize from narrow -> mid (view flips to current).
    const handle = gridItem.locator('.react-resizable-handle');
    const h1 = await handle.boundingBox();
    await page.mouse.move(h1.x + h1.width / 2, h1.y + h1.height / 2);
    await page.mouse.down();
    await page.mouse.move(h1.x + h1.width / 2 + 120, h1.y + 40, { steps: 5 });
    await page.mouse.up();
    await expect
      .poll(async () => (await gridItem.boundingBox()).width)
      .toBeGreaterThan(narrowBox.width + 40);
    const midBox = await gridItem.boundingBox();
    await expect
      .poll(() =>
        page.evaluate((key) => {
          const parsed = JSON.parse(localStorage.getItem(key) || 'null');
          return parsed ? parsed.w : 0;
        }, eid + '_txt')
      )
      .toBeGreaterThan(narrowItem.w);
    midItem = await page.evaluate(
      (key) => JSON.parse(localStorage.getItem(key) || 'null'),
      eid + '_txt'
    );

    // Step 2: refused resize from mid -> wide carrying serverItem = midItem.
    refuseEnabled = true;
    const h2 = await handle.boundingBox();
    await page.mouse.move(h2.x + h2.width / 2, h2.y + h2.height / 2);
    await page.mouse.down();
    await page.mouse.move(h2.x + h2.width / 2 + 180, h2.y + 80, { steps: 5 });
    await page.mouse.up();

    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect(page.locator('#viewDropdown')).toContainText('current');
    await expect
      .poll(async () => {
        const after = await gridItem.boundingBox();
        return (
          Math.abs(after.width - midBox.width) < 10 &&
          Math.abs(after.height - midBox.height) < 10
        );
      })
      .toBe(true);
    expect(
      Math.abs((await gridItem.boundingBox()).width - narrowBox.width)
    ).toBeGreaterThan(30);
    await expect
      .poll(() =>
        page.evaluate((key) => {
          const parsed = JSON.parse(localStorage.getItem(key) || 'null');
          return parsed ? parsed.w : -1;
        }, eid + '_txt')
      )
      .toBe(midItem.w);
    expect(refused).toHaveLength(1);
  });

  test('preserves newer comment draft when earlier comment save is refused', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-comment-race-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'txt',
        opts: { comment: 'orig' },
        data: [{ type: 'text', content: 'comment race' }],
      },
    });
    expect(res.ok()).toBeTruthy();

    let refuseCount = 0;
    let releaseFirst;
    const firstGate = new Promise((resolve) => {
      releaseFirst = resolve;
    });
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => {
        if (msg.cmd === 'update_comment' && refuseCount === 0) {
          refuseCount += 1;
          return true;
        }
        return false;
      },
      { gate: firstGate }
    );

    await page.goto('/env/' + eid);
    const pane = page.locator('.layout .window').first();
    await pane.locator('button[title="comment"]').click();
    const textarea = pane.locator('textarea.comment-textarea');
    await expect(textarea).toHaveValue('orig');

    // Draft 1 triggers the gated refusal via blur (must still include seq!).
    await textarea.fill('draft one');
    await textarea.blur();
    await expect.poll(() => refused.length).toBe(1);
    expect(typeof refused[0].seq).toBe('number');

    // Type draft 2 AND wait for its debounce to send so no timer is active
    // when refusal 1 arrives, verifying seq matching protects draft 2.
    await textarea.focus();
    await textarea.fill('draft two');
    await expect
      .poll(async () => {
        const r = await request.post('/env_state', { data: { eid } });
        if (!r.ok()) return '';
        const body = await r.json();
        return body.txt ? body.txt.comment : '';
      })
      .toBe('draft two');

    releaseFirst();
    await expect(page.getByText('out of storage').first()).toBeVisible();
    // Wait briefly so any stale reset effect from storage_refused has run.
    await page.waitForTimeout(300);
    await expect(textarea).toHaveValue('draft two');
  });

  test('preserves newer table cell edit when earlier edit is refused', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-table-race-' + Date.now();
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

    let refuseCount = 0;
    let releaseFirst;
    const firstGate = new Promise((resolve) => {
      releaseFirst = resolve;
    });
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => {
        if (
          msg.cmd === 'table_edit' &&
          msg.op === 'edit_cell' &&
          refuseCount === 0
        ) {
          refuseCount += 1;
          return true;
        }
        return false;
      },
      { gate: firstGate }
    );

    await page.goto('/env/' + eid);
    const cellInput = page.locator('tbody .table-cell input').first();
    await expect(cellInput).toHaveValue('alpha');

    // Edit 1 is refused (gated); submit edit 2 before refusal 1 arrives.
    await cellInput.fill('first');
    await cellInput.press('Enter');
    await expect.poll(() => refused.length).toBe(1);

    await cellInput.fill('second');
    await cellInput.press('Enter');
    await expect
      .poll(async () => {
        const r = await request.post('/env_state', { data: { eid } });
        if (!r.ok()) return '';
        const body = await r.json();
        return body.tbl ? body.tbl.content.rows[0][0] : '';
      })
      .toBe('second');

    releaseFirst();
    await expect(page.getByText('out of storage').first()).toBeVisible();
    await page.waitForTimeout(300);
    await expect(cellInput).toHaveValue('second');
    expect(typeof refused[0].seq).toBe('number');
  });

  test('reverts embeddings pane comment when refused', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-emb-comment-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'emb',
        opts: { title: 'Emb test', comment: 'emb orig' },
        data: [
          {
            type: 'embeddings',
            content: {
              data: [
                {
                  position: [-0.5, 0],
                  group: 0,
                  name: 'E0',
                  label: 0,
                  idx: 0,
                },
                {
                  position: [0.5, 0],
                  group: 1,
                  name: 'E1',
                  label: 1,
                  idx: 1,
                },
              ],
            },
          },
        ],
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
    await expect(textarea).toHaveValue('emb orig');

    await textarea.fill('emb unsaved');
    await textarea.blur();
    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect(textarea).toHaveValue('emb orig');
    expect(refused).toHaveLength(1);
    expect(typeof refused[0].seq).toBe('number');
  });

  test('rolls back cleanly after repeated accepted resizes', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-resize-bounded-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'txt',
        data: [{ type: 'text', content: 'bounded resize queue' }],
      },
    });
    expect(res.ok()).toBeTruthy();

    let refuseEnabled = false;
    let savedItem = null;
    let seenResizeCount = 0;
    const isPolling =
      (testInfo.project.metadata || {}).transport === 'polling' ||
      testInfo.project.name.endsWith('-polling');
    if (isPolling) {
      page.on('request', (req) => {
        if (req.url().includes('/socket_wrap') && req.method() === 'POST') {
          const data = req.postData() || '';
          if (data.includes('layout_item_update')) {
            seenResizeCount += 1;
          }
        }
      });
    } else {
      page.on('websocket', (ws) => {
        ws.on('framesent', (frame) => {
          if (
            typeof frame.payload === 'string' &&
            frame.payload.includes('layout_item_update')
          ) {
            seenResizeCount += 1;
          }
        });
      });
    }
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => refuseEnabled && msg.cmd === 'layout_item_update',
      {
        getRefusalExtra: () => (savedItem ? { item: savedItem } : {}),
      }
    );

    await page.goto('/env/' + eid);
    const gridItem = page.locator('.layout .react-grid-item').first();
    await expect(gridItem).toBeVisible();
    const handle = gridItem.locator('.react-resizable-handle');

    // Run 34 accepted resizes (> MAX_PENDING_RESIZES_PER_WIN = 32).
    for (let i = 0; i < 34; i += 1) {
      const box = await handle.boundingBox();
      const dx = i % 2 === 0 ? 70 : -70;
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await page.mouse.down();
      await page.mouse.move(
        box.x + box.width / 2 + dx,
        box.y + box.height / 2,
        { steps: 1 }
      );
      await page.mouse.up();
    }
    await expect.poll(() => seenResizeCount).toBeGreaterThanOrEqual(34);

    // One final accepted resize to a distinct wider size.
    const baseBox = await gridItem.boundingBox();
    const preResp = await request.get(
      '/download_env?eid=' + encodeURIComponent(eid)
    );
    const preBody = preResp.ok() ? await preResp.json() : {};
    const prevW =
      preBody.reload && preBody.reload.txt ? preBody.reload.txt.w : 0;
    const hAccepted = await handle.boundingBox();
    await page.mouse.move(
      hAccepted.x + hAccepted.width / 2,
      hAccepted.y + hAccepted.height / 2
    );
    await page.mouse.down();
    await page.mouse.move(
      hAccepted.x + hAccepted.width / 2 + 120,
      hAccepted.y + 40,
      { steps: 3 }
    );
    await page.mouse.up();
    await expect
      .poll(async () => (await gridItem.boundingBox()).width)
      .toBeGreaterThan(baseBox.width + 40);
    const acceptedBox = await gridItem.boundingBox();
    await expect
      .poll(async () => {
        const r = await request.get(
          '/download_env?eid=' + encodeURIComponent(eid)
        );
        if (!r.ok()) return 0;
        const body = await r.json();
        return body.reload && body.reload.txt ? body.reload.txt.w : 0;
      })
      .toBeGreaterThan(prevW);
    const postResp = await request.get(
      '/download_env?eid=' + encodeURIComponent(eid)
    );
    const postBody = await postResp.json();
    savedItem = postBody.reload.txt;

    // Refused resize after the burst must snap back to the last accepted size.
    refuseEnabled = true;
    const hRefused = await handle.boundingBox();
    await page.mouse.move(
      hRefused.x + hRefused.width / 2,
      hRefused.y + hRefused.height / 2
    );
    await page.mouse.down();
    await page.mouse.move(
      hRefused.x + hRefused.width / 2 + 180,
      hRefused.y + 80,
      { steps: 3 }
    );
    await page.mouse.up();

    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect
      .poll(async () => {
        const after = await gridItem.boundingBox();
        return (
          Math.abs(after.width - acceptedBox.width) < 10 &&
          Math.abs(after.height - acceptedBox.height) < 10
        );
      })
      .toBe(true);
    expect(refused).toHaveLength(1);
  });

  test('preserves saved view across overlapping refused resizes on two panes', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-two-pane-view-' + Date.now();
    for (const [win, content] of [
      ['paneA', 'pane A text'],
      ['paneB', 'pane B text'],
    ]) {
      const res = await request.post('/events', {
        data: { eid, win, data: [{ type: 'text', content }] },
      });
      expect(res.ok()).toBeTruthy();
    }

    let markViewSaved;
    const viewSaved = new Promise((resolve) => {
      markViewSaved = resolve;
    });
    const releaseByWin = {};
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => msg.cmd === 'layout_item_update',
      {
        getGate: (msg) =>
          new Promise((resolve) => {
            releaseByWin[msg.win] = resolve;
          }),
        onServerMessage: (raw) => {
          try {
            const parsed = JSON.parse(raw);
            if (parsed.command === 'layout_update') {
              const layouts = JSON.parse(parsed.data || '{}');
              if (layouts[eid] && layouts[eid].wide) {
                markViewSaved();
              }
            }
          } catch {
            // ignore non-JSON frames
          }
        },
      }
    );

    await page.goto('/env/' + eid);
    const panes = page.locator('.layout .react-grid-item');
    await expect(panes).toHaveCount(2);
    const paneA = panes.filter({ hasText: 'pane A text' }).first();
    const paneB = panes.filter({ hasText: 'pane B text' }).first();
    await expect(paneA).toBeVisible();
    await expect(paneB).toBeVisible();
    const baseA = await paneA.boundingBox();
    const baseB = await paneB.boundingBox();

    // Save current layout as view "wide" (becomes active).
    const viewSection = page.locator(
      '[role="dialog"][aria-labelledby="env-manager-title"] section[aria-label="Views"]'
    );
    await page.locator('button[title="Manage Views"]').click();
    await viewSection.locator('#view-name').fill('wide');
    await viewSection.getByRole('button', { name: 'Fork' }).click();
    await viewSaved;
    await viewSection.locator('#view-name').press('Escape');
    await expect(viewSection).toHaveCount(0);
    await expect(page.locator('#viewDropdown')).toContainText('wide');

    // Resize pane A, leaving its refusal held so view flips to "current".
    const hA = await paneA.locator('.react-resizable-handle').boundingBox();
    await page.mouse.move(hA.x + hA.width / 2, hA.y + hA.height / 2);
    await page.mouse.down();
    await page.mouse.move(hA.x + hA.width / 2 + 120, hA.y + 40, { steps: 5 });
    await page.mouse.up();
    await expect.poll(() => Boolean(releaseByWin.paneA)).toBe(true);
    await expect(page.locator('#viewDropdown')).toContainText('current');
    await expect
      .poll(async () => (await paneA.boundingBox()).width)
      .toBeGreaterThan(baseA.width + 40);

    // Resize pane B while pane A's refusal is still held.
    // Wait for React Grid Layout to finish repositioning pane B after pane A
    // expanded, otherwise mouse.down() can miss the moving resize handle.
    let prevB = await paneB.boundingBox();
    await expect
      .poll(
        async () => {
          const nextB = await paneB.boundingBox();
          const settled =
            nextB &&
            prevB &&
            Math.abs(nextB.x - prevB.x) < 1 &&
            Math.abs(nextB.y - prevB.y) < 1;
          prevB = nextB;
          return Boolean(settled);
        },
        { intervals: [250, 250, 250, 500] }
      )
      .toBe(true);
    const handleB = paneB.locator('.react-resizable-handle');
    await handleB.scrollIntoViewIfNeeded();
    const hB = await handleB.boundingBox();
    await page.mouse.move(hB.x + hB.width / 2, hB.y + hB.height / 2);
    await page.mouse.down();
    await page.mouse.move(hB.x + hB.width / 2 + 120, hB.y + 40, { steps: 5 });
    await page.mouse.up();
    await expect.poll(() => Boolean(releaseByWin.paneB)).toBe(true);
    await expect
      .poll(async () => (await paneB.boundingBox()).width)
      .toBeGreaterThan(baseB.width + 40);

    // Release refusals in order: A then B.
    releaseByWin.paneA();
    await expect
      .poll(async () =>
        Math.abs((await paneA.boundingBox()).width - baseA.width)
      )
      .toBeLessThan(10);
    releaseByWin.paneB();
    await expect
      .poll(async () =>
        Math.abs((await paneB.boundingBox()).width - baseB.width)
      )
      .toBeLessThan(10);
    await expect(page.locator('#viewDropdown')).toContainText('wide');
    expect(refused).toHaveLength(2);
    expect(Number.isInteger(refused[0].seq)).toBe(true);
    expect(Number.isInteger(refused[1].seq)).toBe(true);
    expect(refused[0].seq).not.toBe(refused[1].seq);
  });

  test('does not let delayed pending resize refusal undo newer accepted resize', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-resize-pending-seq-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'txt',
        data: [{ type: 'text', content: 'pending seq resize' }],
      },
    });
    expect(res.ok()).toBeTruthy();

    let refuseEnabled = true;
    let releaseFirst;
    let firstItem = null;
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => refuseEnabled && msg.cmd === 'layout_item_update',
      {
        getGate: () =>
          new Promise((resolve) => {
            releaseFirst = resolve;
          }),
        getRefusalExtra: () => (firstItem ? { item: firstItem } : {}),
      }
    );

    await page.goto('/env/' + eid);
    const gridItem = page.locator('.layout .react-grid-item').first();
    await expect(gridItem).toBeVisible();
    await expect
      .poll(() =>
        page.evaluate(
          (key) => JSON.parse(localStorage.getItem(key) || 'null'),
          eid + '_txt'
        )
      )
      .not.toBeNull();
    firstItem = await page.evaluate(
      (key) => JSON.parse(localStorage.getItem(key) || 'null'),
      eid + '_txt'
    );
    const initialBox = await gridItem.boundingBox();

    // First resize is refused and held while still pending (no view switch).
    const h1 = await gridItem.locator('.react-resizable-handle').boundingBox();
    await page.mouse.move(h1.x + h1.width / 2, h1.y + h1.height / 2);
    await page.mouse.down();
    await page.mouse.move(h1.x + h1.width / 2 + 90, h1.y + 30, { steps: 4 });
    await page.mouse.up();
    await expect.poll(() => Boolean(releaseFirst)).toBe(true);

    // Second resize of the same pane succeeds while resize #1 is still pending.
    refuseEnabled = false;
    await waitForStableBox(page, gridItem);
    const h2 = await gridItem.locator('.react-resizable-handle').boundingBox();
    await page.mouse.move(h2.x + h2.width / 2, h2.y + h2.height / 2);
    await page.mouse.down();
    await page.mouse.move(h2.x + h2.width / 2 + 180, h2.y + 70, { steps: 5 });
    await page.mouse.up();
    await expect
      .poll(async () => (await gridItem.boundingBox()).width)
      .toBeGreaterThan(initialBox.width + 120);
    await waitForStableBox(page, gridItem);
    const acceptedBox = await gridItem.boundingBox();
    let acceptedW = 0;
    await expect
      .poll(async () => {
        const r = await request.get(
          '/download_env?eid=' + encodeURIComponent(eid)
        );
        if (!r.ok()) return 0;
        const body = await r.json();
        acceptedW = body.reload && body.reload.txt ? body.reload.txt.w : 0;
        return acceptedW;
      })
      .toBeGreaterThan(firstItem.w);

    // Deliver the delayed refusal for pending resize #1;
    // newer accepted width must stick.
    releaseFirst();
    await expect(page.getByText('out of storage').first()).toBeVisible();
    await page.waitForTimeout(300);
    expect(
      Math.abs((await gridItem.boundingBox()).width - acceptedBox.width)
    ).toBeLessThan(10);
    const localW = await page.evaluate((key) => {
      const parsed = JSON.parse(localStorage.getItem(key) || 'null');
      return parsed ? parsed.w : -1;
    }, eid + '_txt');
    expect(localW).toBe(acceptedW);
    const dl = await (
      await request.get('/download_env?eid=' + encodeURIComponent(eid))
    ).json();
    expect(dl.reload.txt.w).toBe(acceptedW);
    expect(refused).toHaveLength(1);
    expect(Number.isInteger(refused[0].seq)).toBe(true);
  });

  test('keeps view on current when pane A resize succeeds and pane B resize is refused', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-two-pane-accept-refuse-' + Date.now();
    for (const [win, content] of [
      ['paneA', 'pane A accepted'],
      ['paneB', 'pane B refused'],
    ]) {
      const res = await request.post('/events', {
        data: { eid, win, data: [{ type: 'text', content }] },
      });
      expect(res.ok()).toBeTruthy();
    }

    let refuseEnabled = false;
    let markViewSaved;
    const viewSaved = new Promise((resolve) => {
      markViewSaved = resolve;
    });
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => refuseEnabled && msg.cmd === 'layout_item_update',
      {
        onServerMessage: (raw) => {
          try {
            const parsed = JSON.parse(raw);
            if (parsed.command === 'layout_update') {
              const layouts = JSON.parse(parsed.data || '{}');
              if (layouts[eid] && layouts[eid].wide) {
                markViewSaved();
              }
            }
          } catch {
            // ignore non-JSON frames
          }
        },
      }
    );

    await page.goto('/env/' + eid);
    const panes = page.locator('.layout .react-grid-item');
    await expect(panes).toHaveCount(2);
    const paneA = panes.filter({ hasText: 'pane A accepted' }).first();
    const paneB = panes.filter({ hasText: 'pane B refused' }).first();
    await expect(paneA).toBeVisible();
    await expect(paneB).toBeVisible();
    const baseA = await paneA.boundingBox();
    const baseB = await paneB.boundingBox();

    // Save current layout as view "wide" (becomes active).
    const viewSection = page.locator(
      '[role="dialog"][aria-labelledby="env-manager-title"] section[aria-label="Views"]'
    );
    await page.locator('button[title="Manage Views"]').click();
    await viewSection.locator('#view-name').fill('wide');
    await viewSection.getByRole('button', { name: 'Fork' }).click();
    await viewSaved;
    await viewSection.locator('#view-name').press('Escape');
    await expect(viewSection).toHaveCount(0);
    await expect(page.locator('#viewDropdown')).toContainText('wide');

    // Capture initial persisted width of paneA before resizing it.
    const baseADownload = await request.get(
      '/download_env?eid=' + encodeURIComponent(eid)
    );
    const baseABody = baseADownload.ok() ? await baseADownload.json() : {};
    const baseAW =
      baseABody.reload && baseABody.reload.paneA
        ? baseABody.reload.paneA.w
        : 0;

    // Resize pane A and let it succeed (view switches to "current").
    const hA = await paneA.locator('.react-resizable-handle').boundingBox();
    await page.mouse.move(hA.x + hA.width / 2, hA.y + hA.height / 2);
    await page.mouse.down();
    await page.mouse.move(hA.x + hA.width / 2 + 120, hA.y + 40, { steps: 5 });
    await page.mouse.up();
    await expect(page.locator('#viewDropdown')).toContainText('current');
    await expect
      .poll(async () => (await paneA.boundingBox()).width)
      .toBeGreaterThan(baseA.width + 40);
    await waitForStableBox(page, paneA);
    const acceptedA = await paneA.boundingBox();
    await expect
      .poll(async () => {
        const r = await request.get(
          '/download_env?eid=' + encodeURIComponent(eid)
        );
        if (!r.ok()) return 0;
        const body = await r.json();
        return body.reload && body.reload.paneA ? body.reload.paneA.w : 0;
      })
      .toBeGreaterThan(baseAW);

    // Wait for pane B to settle after pane A expands,
    // then refuse pane B's resize.
    await waitForStableBox(page, paneB);
    refuseEnabled = true;
    const handleB = paneB.locator('.react-resizable-handle');
    await handleB.scrollIntoViewIfNeeded();
    const hB = await handleB.boundingBox();
    await page.mouse.move(hB.x + hB.width / 2, hB.y + hB.height / 2);
    await page.mouse.down();
    await page.mouse.move(hB.x + hB.width / 2 + 120, hB.y + 40, { steps: 5 });
    await page.mouse.up();

    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect
      .poll(async () =>
        Math.abs((await paneB.boundingBox()).width - baseB.width)
      )
      .toBeLessThan(10);
    expect(
      Math.abs((await paneA.boundingBox()).width - acceptedA.width)
    ).toBeLessThan(10);
    await expect(page.locator('#viewDropdown')).toContainText('current');
    expect(refused).toHaveLength(1);
    expect(refused[0].win).toBe('paneB');
  });

  test('removes unsaved raw env alias when canonical env already exists', async ({
    page,
    request,
  }, testInfo) => {
    const stamp = Date.now();
    const srcEnv = 'refusal-alias-src-' + stamp;
    const canonicalEnv = 'refusal-alias-' + stamp + '_tgt';
    const rawAliasEnv = 'refusal-alias-' + stamp + '/tgt';
    for (const [target, content] of [
      [srcEnv, 'source alias env'],
      [canonicalEnv, 'existing canonical env'],
    ]) {
      const res = await request.post('/events', {
        data: { eid: target, win: 'txt', data: [{ type: 'text', content }] },
      });
      expect(res.ok()).toBeTruthy();
    }

    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => msg.cmd === 'save',
      {
        getRefusalExtra: () => ({
          envExists: true,
          canonicalEid: canonicalEnv,
        }),
      }
    );

    await page.goto('/env/' + srcEnv);
    const pane = page.locator('.layout .window').first();
    await expect(pane).toContainText('source alias env');

    await page.locator('button[title="Manage Environments"]').click();
    const envModal = page.locator('.env-manager');
    const saveRow = envModal.locator('#env-save-name').locator('..');
    await envModal.locator('#env-save-name').fill(rawAliasEnv);
    await saveRow.getByRole('button').click();

    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect(
      page.locator('.navbar-form .rc-tree-select-selection-item')
    ).toContainText([srcEnv]);
    await expect(
      envModal.locator('#env-tags-target option', { hasText: rawAliasEnv })
    ).toHaveCount(0);
    await expect(
      envModal.locator('#env-tags-target option', { hasText: canonicalEnv })
    ).toHaveCount(1);
    expect(refused).toHaveLength(1);
  });

  test('does not let delayed superseded resize refusal undo newer accepted resize', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-resize-superseded-seq-' + Date.now();
    const res = await request.post('/events', {
      data: { eid, win: 'txt', data: [{ type: 'text', content: 'seq resize' }] },
    });
    expect(res.ok()).toBeTruthy();

    let refuseEnabled = true;
    let releaseFirst;
    let firstItem = null;
    let markViewsSaved;
    const viewsSaved = new Promise((resolve) => {
      markViewsSaved = resolve;
    });
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => refuseEnabled && msg.cmd === 'layout_item_update',
      {
        getGate: () =>
          new Promise((resolve) => {
            releaseFirst = resolve;
          }),
        getRefusalExtra: () => (firstItem ? { item: firstItem } : {}),
        onServerMessage: (raw) => {
          try {
            const parsed = JSON.parse(raw);
            if (parsed.command === 'layout_update') {
              const layouts = JSON.parse(parsed.data || '{}');
              if (layouts[eid] && layouts[eid].narrow && layouts[eid].wide) {
                markViewsSaved();
              }
            }
          } catch {
            // ignore non-JSON frames
          }
        },
      }
    );

    await page.goto('/env/' + eid);
    const gridItem = page.locator('.layout .react-grid-item').first();
    await expect(gridItem).toBeVisible();
    await expect
      .poll(() =>
        page.evaluate(
          (key) => JSON.parse(localStorage.getItem(key) || 'null'),
          eid + '_txt'
        )
      )
      .not.toBeNull();
    firstItem = await page.evaluate(
      (key) => JSON.parse(localStorage.getItem(key) || 'null'),
      eid + '_txt'
    );
    const initialBox = await gridItem.boundingBox();

    // Save "narrow" and "wide" views, then select "narrow".
    const viewSection = page.locator(
      '[role="dialog"][aria-labelledby="env-manager-title"] section[aria-label="Views"]'
    );
    await page.locator('button[title="Manage Views"]').click();
    await viewSection.locator('#view-name').fill('narrow');
    await viewSection.getByRole('button', { name: 'Fork' }).click();
    await viewSection.locator('#view-name').fill('wide');
    await viewSection.getByRole('button', { name: 'Fork' }).click();
    await viewsSaved;
    await viewSection.locator('#view-name').press('Escape');
    await expect(viewSection).toHaveCount(0);
    await page.locator('#viewDropdown').click();
    await page.locator('.dropdown-menu li', { hasText: 'narrow' }).click();
    await expect(page.locator('#viewDropdown')).toContainText('narrow');

    // Refused resize #1 on "narrow" (held).
    const h1 = await gridItem.locator('.react-resizable-handle').boundingBox();
    await page.mouse.move(h1.x + h1.width / 2, h1.y + h1.height / 2);
    await page.mouse.down();
    await page.mouse.move(h1.x + h1.width / 2 + 90, h1.y + 30, { steps: 4 });
    await page.mouse.up();
    await expect.poll(() => Boolean(releaseFirst)).toBe(true);

    // Switch to "wide" (supersedes resize #1), then accept a newer resize #2.
    refuseEnabled = false;
    await page.locator('#viewDropdown').click();
    await page.locator('.dropdown-menu li', { hasText: 'wide' }).click();
    await expect(page.locator('#viewDropdown')).toContainText('wide');

    const h2 = await gridItem.locator('.react-resizable-handle').boundingBox();
    await page.mouse.move(h2.x + h2.width / 2, h2.y + h2.height / 2);
    await page.mouse.down();
    await page.mouse.move(h2.x + h2.width / 2 + 180, h2.y + 70, { steps: 5 });
    await page.mouse.up();
    await expect
      .poll(async () => (await gridItem.boundingBox()).width)
      .toBeGreaterThan(initialBox.width + 80);
    const acceptedBox = await gridItem.boundingBox();
    await expect
      .poll(async () => {
        const r = await request.get(
          '/download_env?eid=' + encodeURIComponent(eid)
        );
        if (!r.ok()) return 0;
        const body = await r.json();
        return body.reload && body.reload.txt ? body.reload.txt.w : 0;
      })
      .toBeGreaterThan(firstItem.w);

    // Now release the stale refusal for superseded resize #1.
    releaseFirst();
    await expect(page.getByText('out of storage').first()).toBeVisible();
    await page.waitForTimeout(300);
    expect(
      Math.abs((await gridItem.boundingBox()).width - acceptedBox.width)
    ).toBeLessThan(10);
    await expect(page.locator('#viewDropdown')).toContainText('current');
    expect(refused).toHaveLength(1);
    expect(Number.isInteger(refused[0].seq)).toBe(true);
  });

  test('preserves accepted resize when older server omits seq', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-resize-no-seq-' + Date.now();
    const res = await request.post('/events', {
      data: { eid, win: 'txt', data: [{ type: 'text', content: 'no seq' }] },
    });
    expect(res.ok()).toBeTruthy();

    let refuseEnabled = false;
    let savedItem = null;
    let markViewSaved;
    const viewSaved = new Promise((resolve) => {
      markViewSaved = resolve;
    });
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => refuseEnabled && msg.cmd === 'layout_item_update',
      {
        getRefusalExtra: () =>
          savedItem ? { item: savedItem, omitSeq: true } : { omitSeq: true },
        onServerMessage: (raw) => {
          try {
            const parsed = JSON.parse(raw);
            if (parsed.command === 'layout_update') {
              const layouts = JSON.parse(parsed.data || '{}');
              if (layouts[eid] && layouts[eid].wide) {
                markViewSaved();
              }
            }
          } catch {
            // ignore non-JSON frames
          }
        },
      }
    );

    await page.goto('/env/' + eid);
    const gridItem = page.locator('.layout .react-grid-item').first();
    await expect(gridItem).toBeVisible();
    const initialBox = await gridItem.boundingBox();
    await expect
      .poll(() =>
        page.evaluate(
          (key) => JSON.parse(localStorage.getItem(key) || 'null'),
          eid + '_txt'
        )
      )
      .not.toBeNull();
    const initialItem = await page.evaluate(
      (key) => JSON.parse(localStorage.getItem(key) || 'null'),
      eid + '_txt'
    );

    // Save "wide" view (active), accept resize #1, then refuse resize #2
    // with seq omitted (older server behavior).
    const viewSection = page.locator(
      '[role="dialog"][aria-labelledby="env-manager-title"] section[aria-label="Views"]'
    );
    await page.locator('button[title="Manage Views"]').click();
    await viewSection.locator('#view-name').fill('wide');
    await viewSection.getByRole('button', { name: 'Fork' }).click();
    await viewSaved;
    await viewSection.locator('#view-name').press('Escape');
    await expect(viewSection).toHaveCount(0);
    await expect(page.locator('#viewDropdown')).toContainText('wide');

    const h1 = await gridItem.locator('.react-resizable-handle').boundingBox();
    await page.mouse.move(h1.x + h1.width / 2, h1.y + h1.height / 2);
    await page.mouse.down();
    await page.mouse.move(h1.x + h1.width / 2 + 120, h1.y + 40, { steps: 5 });
    await page.mouse.up();
    await expect
      .poll(async () => (await gridItem.boundingBox()).width)
      .toBeGreaterThan(initialBox.width + 40);
    const acceptedBox = await gridItem.boundingBox();
    await expect
      .poll(async () => {
        const r = await request.get(
          '/download_env?eid=' + encodeURIComponent(eid)
        );
        if (!r.ok()) return 0;
        const body = await r.json();
        return body.reload && body.reload.txt ? body.reload.txt.w : 0;
      })
      .toBeGreaterThan(initialItem.w);
    const dl = await (
      await request.get('/download_env?eid=' + encodeURIComponent(eid))
    ).json();
    savedItem = dl.reload.txt;

    refuseEnabled = true;
    const h2 = await gridItem.locator('.react-resizable-handle').boundingBox();
    await page.mouse.move(h2.x + h2.width / 2, h2.y + h2.height / 2);
    await page.mouse.down();
    await page.mouse.move(h2.x + h2.width / 2 + 160, h2.y + 60, { steps: 5 });
    await page.mouse.up();

    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect
      .poll(async () =>
        Math.abs((await gridItem.boundingBox()).width - acceptedBox.width)
      )
      .toBeLessThan(10);
    await expect(page.locator('#viewDropdown')).toContainText('current');
    expect(refused).toHaveLength(1);
  });

  test('keeps comment draft protected while textarea stays focused', async ({
    page,
    request,
  }, testInfo) => {
    const eid = 'refusal-comment-focus-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'txt',
        opts: { comment: 'orig' },
        data: [{ type: 'text', content: 'focus test' }],
      },
    });
    expect(res.ok()).toBeTruthy();

    let commentRefusalCount = 0;
    let releaseSecondRefusal;
    const secondGate = new Promise((resolve) => {
      releaseSecondRefusal = resolve;
    });
    const refused = await interceptStorageRefusal(
      page,
      testInfo,
      (msg) => msg.cmd === 'update_comment',
      {
        getGate: () => {
          commentRefusalCount += 1;
          return commentRefusalCount === 2 ? secondGate : undefined;
        },
      }
    );

    await page.goto('/env/' + eid);
    const pane = page.locator('.layout .window').first();
    await pane.locator('button[title="comment"]').click();
    const textarea = pane.locator('textarea.comment-textarea');
    await expect(textarea).toHaveValue('orig');

    // Keep focus in textarea so debounced save fires and is refused in place.
    await textarea.focus();
    await textarea.fill('unsaved draft');
    await expect(page.getByText('out of storage').first()).toBeVisible();
    await expect(textarea).toHaveValue('orig');
    await expect(textarea).toBeFocused();
    expect(refused).toHaveLength(1);

    // Continue typing without refocusing; an external comment update must not
    // clobber the active draft while the 2nd refusal is gated.
    await textarea.fill('second focused draft');
    const upd = await request.post('/events', {
      data: {
        eid,
        win: 'txt',
        opts: { comment: 'external' },
        data: [{ type: 'text', content: 'updated' }],
      },
    });
    expect(upd.ok()).toBeTruthy();
    await expect(pane).toContainText('updated');
    await expect(textarea).toHaveValue('second focused draft');
    releaseSecondRefusal();
    await expect.poll(() => refused.length).toBe(2);
  });

  test('preserves dual-axis zoom and keeps polar layout clean', async ({
    page,
    request,
  }) => {
    const eid = 'refusal-dual-axis-' + Date.now();
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'dual',
        layout: { title: 'Dual' },
        data: [
          { type: 'scatter', x: [1, 2, 3], y: [1, 2, 3], name: 'a' },
          {
            type: 'scatter',
            x: [1, 2, 3],
            y: [10, 20, 30],
            yaxis: 'y2',
            name: 'b',
          },
        ],
      },
    });
    expect(res.ok()).toBeTruthy();
    const polarRes = await request.post('/events', {
      data: {
        eid,
        win: 'pol',
        layout: { title: 'Polar' },
        data: [{ type: 'scatterpolar', r: [1, 2], theta: [0, 90] }],
      },
    });
    expect(polarRes.ok()).toBeTruthy();

    await page.goto('/env/' + eid);
    const plots = page.locator('.js-plotly-plot');
    await expect(plots).toHaveCount(2);

    const dualPlot = page
      .locator('.layout .window', { hasText: 'Dual' })
      .locator('.js-plotly-plot');
    const polarPlot = page
      .locator('.layout .window', { hasText: 'Polar' })
      .locator('.js-plotly-plot');
    await expect
      .poll(() =>
        dualPlot.evaluate((el) => Boolean(el.layout && el.layout.yaxis2))
      )
      .toBe(true);

    // Zoom y2 via real Plotly.relayout, then trigger a redraw via /update.
    await dualPlot.evaluate((el) =>
      window.Plotly.relayout(el, {
        'yaxis2.autorange': false,
        'yaxis2.range': [12, 22],
      })
    );
    const upd = await request.post('/update', {
      data: {
        eid,
        win: 'dual',
        append: true,
        data: [
          { type: 'scatter', x: [4], y: [4], name: 'a' },
          { type: 'scatter', x: [4], y: [40], yaxis: 'y2', name: 'b' },
        ],
      },
    });
    expect(upd.ok()).toBeTruthy();
    await expect
      .poll(() => dualPlot.evaluate((el) => el.data[0].x.length))
      .toBe(4);
    const range = await dualPlot.evaluate((el) => el.layout.yaxis2.range);
    expect(range).toEqual([12, 22]);

    const polarHasXY = await polarPlot.evaluate(
      (el) => 'xaxis' in el.layout || 'yaxis' in el.layout
    );
    expect(polarHasXY).toBe(false);

    // Mixed Cartesian + pie plot keeps Cartesian zoom across redraw.
    const mixRes = await request.post('/events', {
      data: {
        eid,
        win: 'mix',
        layout: { title: 'Mixed' },
        data: [
          {
            type: 'scatter',
            x: [1, 2, 3],
            y: [1, 4, 9],
            name: 's',
          },
          {
            type: 'pie',
            values: [1, 2],
            labels: ['a', 'b'],
            domain: { x: [0.6, 1], y: [0, 1] },
          },
        ],
      },
    });
    expect(mixRes.ok()).toBeTruthy();
    const mixPlot = page
      .locator('.layout .window', { hasText: 'Mixed' })
      .locator('.js-plotly-plot');
    await expect(mixPlot).toBeVisible();
    await mixPlot.evaluate((el) =>
      window.Plotly.relayout(el, {
        'xaxis.autorange': false,
        'xaxis.range': [1.2, 2.8],
      })
    );
    const mixUpd = await request.post('/events', {
      data: {
        eid,
        win: 'mix',
        layout: { title: 'Mixed' },
        data: [
          { type: 'scatter', x: [1, 2, 3, 4], y: [1, 4, 9, 16], name: 's' },
          {
            type: 'pie',
            values: [1, 2],
            labels: ['a', 'b'],
            domain: { x: [0.6, 1], y: [0, 1] },
          },
        ],
      },
    });
    expect(mixUpd.ok()).toBeTruthy();
    await expect
      .poll(() => mixPlot.evaluate((el) => el.data[0].x.length))
      .toBe(4);
    expect(await mixPlot.evaluate((el) => el.layout.xaxis.range)).toEqual([
      1.2, 2.8,
    ]);
  });
});
