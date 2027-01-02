// SPDX-License-Identifier: Apache-2.0
// https://www.apache.org/licenses/LICENSE-2.0

const { expect, test } = require('@playwright/test');

async function comparison({ page, request }) {
  const suffix = Math.random().toString(36).slice(2, 9);
  const first = 'a' + suffix;
  const second = 'b' + suffix;
  const path = '/compare/' + first + '+' + second;
  const plot = page.locator('.js-plotly-plot');
  const write = async (eid, value) => {
    const response = await request.post('/events', {
      data: {
        eid,
        win: 'loss',
        opts: { title: 'Loss' },
        layout: { title: 'Loss' },
        data: [
          {
            type: 'scatter',
            mode: 'lines',
            name: 'loss',
            x: [0, 1],
            y: [0, value],
          },
        ],
      },
    });
    expect(response.ok()).toBeTruthy();
  };
  const latest = () =>
    plot.first().evaluate((graph) => graph.data?.[0].y.at(-1));
  await write(first, 1);
  await write(second, 2);
  await page.addInitScript(() => {
    const parse = JSON.parse;
    JSON.parse = (input, reviver) => {
      const record = parse(input, reviver);
      if (
        record?.eid &&
        record.command === 'window' &&
        record.type === 'plot'
      ) {
        window.lastSourceSample = record.content.data[0].y.at(-1);
      }
      return record;
    };
  });
  await page.goto(path);
  await expect.poll(latest).toBe(1);
  return { first, second, path, plot, write, latest };
}

async function holdFirstRefresh(page, path, respondAfterSnapshot = false) {
  let release;
  const hold = new Promise((resolve) => {
    release = resolve;
  });
  let requests = 0;
  let snapshotted = false;
  await page.route(
    (url) => url.pathname === path,
    async (route) => {
      if (route.request().method() !== 'POST' || ++requests !== 1) {
        return route.continue();
      }
      if (respondAfterSnapshot) {
        const response = await route.fetch();
        snapshotted = true;
        await hold;
        return route.fulfill({ response });
      }
      await hold;
      return route.continue();
    }
  );
  return { release, count: () => requests, snapshotted: () => snapshotted };
}

test('a burst queues at most one trailing comparison refresh', async ({
  page,
  request,
}) => {
  const { first, path, write, latest } = await comparison({ page, request });
  const held = await holdFirstRefresh(page, path, true);
  const started = performance.now();
  try {
    await write(first, 3);
    await expect.poll(held.snapshotted).toBe(true);
    for (let value = 4; value <= 19; value++) await write(first, value);

    await expect
      .poll(() => page.evaluate(() => window.lastSourceSample))
      .toBe(19);
    const inFlight = held.count();
    held.release();
    await expect.poll(latest).toBe(19);
    await test.info().attach('comparison burst', {
      body: JSON.stringify({
        requests: held.count(),
        requestsWhileHeld: inFlight,
        elapsedMs: Math.round(performance.now() - started),
      }),
      contentType: 'application/json',
    });
    expect(inFlight).toBe(1);
    expect(held.count()).toBe(2);
  } finally {
    held.release();
  }
});

test('explicit Show All supersedes a pending refresh and closes reconcile', async ({
  page,
  request,
}) => {
  const { first, second, path, plot, write } = await comparison({
    page,
    request,
  });
  const held = await holdFirstRefresh(page, path);
  const showAll = page.getByTitle('Show All Windows from All Environments');
  try {
    await write(first, 3);
    await expect.poll(held.count).toBe(1);
    await showAll.click();
    held.release();
    await expect(plot).toHaveCount(3);
    await showAll.click();
    await expect(plot).toHaveCount(1);
    const response = await request.post('/close', {
      data: { eid: second, win: 'loss' },
    });
    expect(response.ok()).toBeTruthy();
    await expect(plot).toHaveCount(0);
  } finally {
    held.release();
  }
});

test('a gateway 504 drains delayed frames before opening the next snapshot', async ({
  page,
  request,
}) => {
  const { first, path, plot, write, latest } = await comparison({
    page,
    request,
  });
  let delayed;
  let requests = 0;
  let release;
  const hold = new Promise((resolve) => {
    release = resolve;
  });
  await page.route(
    (url) => url.pathname === path,
    async (route) => {
      if (route.request().method() !== 'POST') return route.continue();
      if (++requests > 1) {
        if (requests === 2) await hold;
        return route.continue();
      }
      delayed = route.request().postData();
      return route.fulfill({ status: 504, body: 'Gateway Timeout' });
    }
  );

  try {
    await write(first, 3);
    await expect(
      page.getByText('Could not load the selected environments.')
    ).toBeVisible();
    await expect.poll(latest).toBe(1);
    await page.getByTitle('Show All Windows from All Environments').click();
    await write(first, 4);
    await expect
      .poll(() => page.evaluate(() => window.lastSourceSample))
      .toBe(4);
    expect(requests).toBe(1);

    // The upstream server handles the original payload after the gateway has
    // already answered. Its pane and layout travel over the configured socket.
    const response = await request.post(path, { data: delayed });
    expect(response.ok()).toBeTruthy();
    await expect.poll(() => requests).toBe(2);
    await expect(plot).toHaveCount(0);
    release();
    await expect(plot).toHaveCount(3);
  } finally {
    release();
  }
});

test('selecting another environment recovers when a 504 has no snapshot', async ({
  page,
  request,
}) => {
  const { first, second, path, plot, write, latest } = await comparison({
    page,
    request,
  });
  let failedBody;
  const healthySids = [];
  await page.route(
    (url) => url.pathname === path,
    (route) => {
      if (route.request().method() !== 'POST') return route.continue();
      failedBody = route.request().postData();
      return route.fulfill({ status: 504, body: 'Gateway Timeout' });
    }
  );
  await page.route(
    (url) => url.pathname === '/env/' + first,
    (route) => {
      if (route.request().method() === 'POST') {
        healthySids.push(JSON.parse(route.request().postData()).sid);
      }
      return route.continue();
    }
  );

  await write(first, 3);
  await expect(
    page.getByText('Could not load the selected environments.')
  ).toBeVisible();
  await page
    .locator('.rc-tree-select-selection-item')
    .filter({ hasText: second })
    .locator('.rc-tree-select-selection-item-remove')
    .click({ force: true });

  await expect.poll(() => healthySids.length).toBe(1);
  expect(healthySids[0]).not.toBe(JSON.parse(failedBody).sid);
  await expect.poll(latest).toBe(3);

  // An upstream response for the abandoned SID cannot affect the new view.
  const stale = await request.post(path, { data: failedBody });
  expect(stale.ok()).toBeTruthy();
  await write(first, 4);
  await expect.poll(latest).toBe(4);
  await expect(plot).toHaveCount(1);
});

test('a handled malformed comparison releases a healthy selection', () => {
  const EnvRequests = require('../../js/api/EnvRequests').default;
  const error =
    'Could not compare environments: invalid environment JSON format';
  for (const httpFirst of [false, true]) {
    const scheduler = new EnvRequests();
    const sent = [];
    const target = (key) => ({
      key,
      compare: true,
      send: (settle) => sent.push(settle),
    });
    const applied = [];
    try {
      scheduler.request(target('malformed'), false);
      if (httpFirst) sent[0](true);
      scheduler.receiveHandledFailure(error);
      scheduler.request(target('healthy'), false);
      if (!httpFirst) {
        expect(sent).toHaveLength(1);
        sent[0](true);
      }
      expect(sent).toHaveLength(2);
      scheduler.receivePane({ id: 'healthy-pane', has_compare: true });
      scheduler.receiveLayout((panes) => applied.push(panes));
      sent[1](true);
      expect(applied).toEqual([[{ id: 'healthy-pane', has_compare: true }]]);
    } finally {
      scheduler.reset();
    }
  }
});

test('a layout received before a gateway failure is discarded', () => {
  const EnvRequests = require('../../js/api/EnvRequests').default;
  const scheduler = new EnvRequests();
  const sent = [];
  const applied = [];
  const target = (key) => ({
    key,
    compare: true,
    send: (settle) => sent.push(settle),
  });
  try {
    scheduler.request(target('comparison'), false);
    scheduler.receivePane({ id: 'failed-pane', has_compare: true });
    scheduler.receiveLayout((panes) => applied.push(panes));
    sent[0](false);
    expect(applied).toEqual([]);
    scheduler.request(target('healthy'), false);
    expect(sent).toHaveLength(2);
  } finally {
    scheduler.reset();
  }
});

test('selection changes discard obsolete snapshots in either delivery order', () => {
  const EnvRequests = require('../../js/api/EnvRequests').default;
  const scheduler = new EnvRequests();
  const sent = [];
  const apply = (panes) => applied.push(panes);
  const applied = [];
  const target = (key, compare = true) => ({
    key,
    compare,
    send: (settle) => sent.push({ key, settle }),
  });
  try {
    scheduler.request(target('compare'), false);
    scheduler.receivePane({ id: 'obsolete', has_compare: true });
    scheduler.request(target('single', false), false);
    scheduler.receiveLayout(apply);
    expect(applied).toEqual([]);
    expect(sent.map(({ key }) => key)).toEqual(['compare']);

    sent[0].settle(true);
    expect(sent.map(({ key }) => key)).toEqual(['compare', 'single']);
    sent[1].settle(true);
    scheduler.request(target('next'), false);
    expect(sent).toHaveLength(2);
    scheduler.receiveLayout(apply);
    expect(applied).toEqual([]);
    expect(sent.map(({ key }) => key)).toEqual(['compare', 'single', 'next']);

    scheduler.receivePane({ id: 'next', has_compare: true });
    scheduler.receiveLayout(apply);
    sent[2].settle(true);
    expect(applied).toEqual([[{ id: 'next', has_compare: true }]]);
  } finally {
    scheduler.reset();
  }
});

test('reconnect discards pending refreshes and ignores an old HTTP completion', () => {
  const EnvRequests = require('../../js/api/EnvRequests').default;
  const scheduler = new EnvRequests();
  const sent = [];
  const target = (key) => ({
    key,
    compare: true,
    send: (settle) => sent.push({ key, settle }),
  });
  try {
    scheduler.request(target('old-session'), false);
    scheduler.request(target('old-session'), true);
    scheduler.reset();
    scheduler.request(target('new-session'), false);
    expect(sent[0].settle(false, true)).toBe(false);
    expect(sent.map(({ key }) => key)).toEqual(['old-session', 'new-session']);
    scheduler.receivePane({ id: 'new', has_compare: true });
    scheduler.receiveLayout((panes) =>
      expect(panes).toEqual([{ id: 'new', has_compare: true }])
    );
    sent[1].settle(true);
    expect(sent).toHaveLength(2);
  } finally {
    scheduler.reset();
  }
});

test('snapshot progress extends the inactivity deadline', () => {
  const { mock } = require('node:test');
  const EnvRequests = require('../../js/api/EnvRequests').default;
  const scheduler = new EnvRequests();
  let settle;
  const timeout = mock.fn();
  const apply = mock.fn();
  mock.timers.enable({ apis: ['setTimeout'] });
  try {
    scheduler.request(
      {
        compare: true,
        send: (callback) => (settle = callback),
        timeout,
      },
      false
    );
    const panes = [
      { id: 'one', has_compare: true },
      { id: 'two', has_compare: true },
    ];
    for (const pane of panes) {
      mock.timers.tick(45000);
      scheduler.receivePane(pane);
    }
    mock.timers.tick(45000);
    scheduler.receiveLayout(apply);
    mock.timers.tick(45000);
    settle(true);
    expect(apply.mock.calls[0].arguments).toEqual([panes]);
    mock.timers.tick(60000);
    expect(timeout.mock.callCount()).toBe(0);
  } finally {
    scheduler.reset();
    mock.timers.reset();
  }
});

test('unrelated panes cannot keep a stalled snapshot alive', () => {
  const { mock } = require('node:test');
  const EnvRequests = require('../../js/api/EnvRequests').default;
  const scheduler = new EnvRequests();
  const timeout = mock.fn();
  mock.timers.enable({ apis: ['setTimeout'] });
  try {
    scheduler.request({ compare: true, send: () => {}, timeout }, false);
    mock.timers.tick(45000);
    scheduler.receivePane({ command: 'window_update', eid: 'selected' });
    scheduler.receivePane({ command: 'window', eid: 'other' });
    mock.timers.tick(15000);
    expect(timeout.mock.callCount()).toBe(1);
    expect(scheduler.active).toBeNull();
  } finally {
    scheduler.reset();
    mock.timers.reset();
  }
});

test('invalidation cancels a refresh waiting for cadence', () => {
  const { mock } = require('node:test');
  const EnvRequests = require('../../js/api/EnvRequests').default;
  const scheduler = new EnvRequests();
  const send = mock.fn();
  const target = { key: 'compare', compare: true, send };
  mock.timers.enable({ apis: ['setTimeout', 'Date'], now: 0 });
  try {
    scheduler.request(target, false);
    send.mock.calls[0].arguments[0](true);
    scheduler.receiveLayout(() => {});
    scheduler.request(target, true);
    expect(scheduler.timer).not.toBeNull();
    scheduler.invalidate();
    mock.timers.tick(250);
    expect(send.mock.callCount()).toBe(1);
    expect(scheduler.desired).toBeNull();
  } finally {
    scheduler.reset();
    mock.timers.reset();
  }
});

test('clearing a selection discards the snapshot but retains its boundary', () => {
  const EnvRequests = require('../../js/api/EnvRequests').default;
  const scheduler = new EnvRequests();
  const calls = [];
  const target = {
    key: 'compare',
    compare: true,
    send: (done) => calls.push(done),
  };
  try {
    scheduler.request(target, false);
    scheduler.request(target, true);
    scheduler.receivePane({ id: 'previous', has_compare: true });
    let applied = false;
    scheduler.receiveLayout(() => {
      applied = true;
    });
    scheduler.invalidate();
    expect(scheduler.obsolete).toBe(true);
    expect(scheduler.pending).toBeNull();
    scheduler.request({ key: 'next', send: (done) => calls.push(done) }, false);
    expect(calls).toHaveLength(1);
    calls[0](true);
    expect(applied).toBe(false);
    expect(calls).toHaveLength(2);
  } finally {
    scheduler.reset();
  }
});

test('fork waits for an older comparison before switching its subscription', async ({
  page,
  request,
}) => {
  const { first, path, write, plot } = await comparison({ page, request });
  const fork = first + '-fork';
  const held = await holdFirstRefresh(page, path);
  const forkQuery = [];
  await page.route(
    (url) => url.pathname === '/env/' + fork,
    (route) => {
      if (route.request().method() === 'POST') forkQuery.push(route.request());
      return route.continue();
    }
  );
  try {
    await write(first, 3);
    await expect.poll(held.count).toBe(1);
    await write(first, 4);
    await expect
      .poll(() => page.evaluate(() => window.lastSourceSample))
      .toBe(4);

    await page.getByTitle('Manage Environments').click();
    const dialog = page.getByRole('dialog', { name: 'Manage Environments' });
    await dialog.getByLabel('Environment name').fill(fork);
    await dialog.getByRole('button', { name: 'Fork', exact: true }).click();
    const environments = page.getByRole('group', { name: 'Environment:' });
    await expect(environments.locator('[title="' + fork + '"]')).toHaveCount(0);
    const before = await request.get('/env/' + fork);
    expect(before.status()).toBe(404);
    held.release();
    await expect(environments.locator('[title="' + fork + '"]')).toHaveCount(1);
    await expect
      .poll(async () => (await request.get('/env/' + fork)).status())
      .toBe(200);
    await write(fork, 5);
    await expect
      .poll(() => plot.first().evaluate((graph) => graph.data[0].y.at(-1)))
      .toBe(5);
    expect(held.count()).toBe(1);
    expect(forkQuery).toHaveLength(0);
  } finally {
    held.release();
  }
});

test('a newer selection supersedes a save waiting for the snapshot', () => {
  const EnvRequests = require('../../js/api/EnvRequests').default;
  const scheduler = new EnvRequests();
  const sent = [];
  const save = [];
  try {
    scheduler.request({ key: 'old', send: (done) => sent.push(done) }, false);
    scheduler.invalidate();
    scheduler.afterSnapshot((ready) => save.push(ready));
    expect(save).toHaveLength(0);
    scheduler.request(
      { key: 'latest', send: (done) => sent.push(done) },
      false
    );
    expect(save).toEqual([false]);
    expect(sent).toHaveLength(1);
    scheduler.receiveLayout(() => {});
    sent[0](true);
    expect(save).toEqual([false]);
    expect(sent).toHaveLength(2);
  } finally {
    scheduler.reset();
  }
});
