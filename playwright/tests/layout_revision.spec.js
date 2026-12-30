/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');

// Records what a tab sends and receives, and can hold server messages back to
// make the tab fall behind.
async function openTab(browser, baseURL, eid) {
  const context = await browser.newContext({ baseURL });
  const page = await context.newPage();
  const tab = { page, context, sent: [], received: [], held: null };
  // lose: the server never gets saves. rewrite: alters what the tab is sent.
  await page.routeWebSocket(/\/socket$/, (ws) => {
    const server = ws.connectToServer();
    ws.onMessage((message) => {
      const frame = JSON.parse(message);
      tab.sent.push(frame);
      if (!(tab.lose && frame.cmd === 'save_layouts')) server.send(message);
    });
    server.onMessage((message) => {
      const deliver = () => {
        tab.received.push(JSON.parse(message));
        ws.send(tab.rewrite ? tab.rewrite(message) : message);
      };
      if (tab.held) tab.held.push(deliver);
      else deliver();
    });
  });
  await page.goto(`/env/${eid}`);
  await expect(page.locator('.layout .window')).toHaveCount(1);
  await page.getByTitle('Manage Views').click();
  return tab;
}

const hold = (tab) => (tab.held = []);
const release = (tab) => {
  const held = tab.held;
  tab.held = null;
  held.forEach((deliver) => deliver());
};

async function save(tab, name) {
  await tab.page.locator('#view-name').fill(name);
  await tab.page.getByRole('button', { name: /^(Save|Fork)$/ }).click();
}

const views = (tab) => tab.page.locator('#view-delete option');
const saves = (tab) => tab.sent.filter((m) => m.cmd === 'save_layouts');
const updates = (tab) =>
  tab.received.filter((m) => m.command === 'layout_update');
const errors = (tab) =>
  tab.received.filter(
    (m) => m.command === 'notification' && m.data.type === 'error'
  );

let eid;
test.beforeEach(async ({ request }) => {
  eid = `revision-${Date.now()}`;
  await request.post('/events', {
    data: {
      eid,
      win: 'pane',
      data: [{ type: 'text', content: 'pane' }],
    },
  });
});

test('a save carries the revision last received', async ({
  browser,
  baseURL,
}) => {
  const tab = await openTab(browser, baseURL, eid);
  const opened = updates(tab).at(-1).revision;
  await save(tab, 'first');
  await expect.poll(() => saves(tab).length).toBe(1);
  expect(saves(tab)[0].base_revision).toBe(opened);
  await expect.poll(() => updates(tab).at(-1).revision).not.toBe(opened);
  const next = updates(tab).at(-1).revision;
  await save(tab, 'second');
  await expect.poll(() => saves(tab).length).toBe(2);
  expect(saves(tab)[1].base_revision).toBe(next);
  await tab.context.close();
});

test('a rejected save keeps the view and can be retried', async ({
  browser,
  baseURL,
}) => {
  const a = await openTab(browser, baseURL, eid);
  const b = await openTab(browser, baseURL, eid);
  hold(b);
  await save(a, 'from-a');
  await expect(views(a).filter({ hasText: 'from-a' })).toHaveCount(1);
  await save(b, 'from-b');
  await expect.poll(() => b.held.length).toBeGreaterThanOrEqual(3);
  release(b);

  await expect.poll(() => errors(b).length).toBe(1);
  // resynchronized, without losing the view that was refused
  await expect(views(b).filter({ hasText: 'from-a' })).toHaveCount(1);
  await expect(views(b).filter({ hasText: 'from-b' })).toHaveCount(1);
  await expect(views(a).filter({ hasText: 'from-b' })).toHaveCount(0);

  await save(b, 'from-b');
  for (const name of ['from-a', 'from-b']) {
    await expect(views(a).filter({ hasText: name })).toHaveCount(1);
  }
  expect(errors(b)).toHaveLength(1);
  await a.context.close();
  await b.context.close();
});

test('a rejected deletion stays pending', async ({ browser, baseURL }) => {
  const a = await openTab(browser, baseURL, eid);
  await save(a, 'keep');
  const b = await openTab(browser, baseURL, eid);
  await expect(views(b).filter({ hasText: 'keep' })).toHaveCount(1);
  hold(b);
  await save(a, 'other');
  await expect(views(a).filter({ hasText: 'other' })).toHaveCount(1);
  await b.page.locator('#view-delete').selectOption('keep');
  await b.page.getByRole('button', { name: 'Delete view' }).click();
  await expect.poll(() => b.held.length).toBeGreaterThanOrEqual(3);
  release(b);

  await expect.poll(() => errors(b).length).toBe(1);
  await expect(views(b).filter({ hasText: 'other' })).toHaveCount(1);
  await expect(views(b).filter({ hasText: 'keep' })).toHaveCount(0);
  await expect(views(a).filter({ hasText: 'keep' })).toHaveCount(1);

  await save(b, 'retry'); // the next save carries the deletion
  await expect(views(a).filter({ hasText: 'retry' })).toHaveCount(1);
  await expect(views(a).filter({ hasText: 'keep' })).toHaveCount(0);
  await expect(views(a).filter({ hasText: 'other' })).toHaveCount(1);
  await a.context.close();
  await b.context.close();
});

async function remove(tab, name) {
  await tab.page.locator('#view-delete').selectOption(name);
  await tab.page.getByRole('button', { name: 'Delete view' }).click();
}
const named = (tab, name) =>
  views(tab).filter({
    hasText: new RegExp(`^${name.replace(/[()]/g, '\\$&')}$`),
  });

test('unsaved changes survive the broadcast a new tab causes', async ({
  browser,
  baseURL,
}) => {
  const a = await openTab(browser, baseURL, eid);
  await save(a, 'old');
  await expect.poll(() => updates(a).length).toBeGreaterThan(1);
  await expect(views(a).filter({ hasText: 'old' })).toHaveCount(1);
  a.lose = true;
  await save(a, 'added');
  await remove(a, 'old');
  const count = updates(a).length;
  const b = await openTab(browser, baseURL, eid);
  await expect.poll(() => updates(a).length).toBeGreaterThan(count);

  await expect(named(a, 'added')).toHaveCount(1);
  await expect(named(a, 'old')).toHaveCount(0);
  await expect(named(b, 'old')).toHaveCount(1);
  await expect(named(b, 'added')).toHaveCount(0);
  expect(saves(a)).toHaveLength(3); // nothing was retried automatically
  await a.context.close();
  await b.context.close();
});

test('a conflicting edit is listed beside the other one', async ({
  browser,
  baseURL,
  request,
}) => {
  const a = await openTab(browser, baseURL, eid);
  const b = await openTab(browser, baseURL, eid);
  hold(b);
  // a second pane reaches a only, so the two tabs save different views
  await request.post('/events', {
    data: { eid, win: 'second', data: [{ type: 'text', content: 'second' }] },
  });
  await expect(a.page.locator('.layout .window')).toHaveCount(2);
  await save(a, 'same');
  await expect(named(a, 'same')).toHaveCount(1);
  await save(b, 'same');
  await expect.poll(() => b.held.length).toBeGreaterThanOrEqual(3);
  release(b);

  await expect(named(b, 'same')).toHaveCount(1);
  await expect(named(b, 'same (unsaved)')).toHaveCount(1);
  expect(saves(b)).toHaveLength(1);
  await a.context.close();
  await b.context.close();
});

test('malformed layouts from a server do not break the page', async ({
  browser,
  baseURL,
}) => {
  const tab = await openTab(browser, baseURL, eid);
  const crashes = [];
  tab.page.on('pageerror', (error) => crashes.push(error.message));
  const bad = [
    { [eid]: null },
    { [eid]: { broken: null, ok: { pane: null } } },
    [null],
  ];
  for (const [index, layouts] of bad.entries()) {
    tab.rewrite = (message) => {
      const frame = JSON.parse(message);
      if (frame.command !== 'layout_update') return message;
      return JSON.stringify({ ...frame, data: JSON.stringify(layouts) });
    };
    const other = await openTab(browser, baseURL, eid);
    await other.context.close();
    await expect.poll(() => updates(tab).length).toBeGreaterThan(index + 1);
  }
  await expect(named(tab, 'broken')).toHaveCount(0);
  await save(tab, 'still-works');
  await expect(named(tab, 'still-works')).toHaveCount(1);
  expect(crashes).toEqual([]);
  await tab.context.close();
});
