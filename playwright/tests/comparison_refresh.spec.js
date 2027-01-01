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
  await page.route(
    (url) => url.pathname === path,
    async (route) => {
      if (route.request().method() !== 'POST' || ++requests !== 1) {
        return route.continue();
      }
      if (respondAfterSnapshot) {
        const response = await route.fetch();
        await hold;
        return route.fulfill({ response });
      }
      await hold;
      return route.continue();
    }
  );
  return { release, count: () => requests };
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
    await expect.poll(latest).toBe(3);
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

test('a failed compare POST releases the next live refresh', async ({
  page,
  request,
}) => {
  const { first, path, write, latest } = await comparison({ page, request });
  let failed = false;
  await page.route(
    (url) => url.pathname === path,
    (route) => {
      if (failed || route.request().method() !== 'POST')
        return route.continue();
      failed = true;
      return route.fulfill({ status: 503, body: 'Unavailable' });
    }
  );

  await write(first, 3);
  await expect(
    page.getByText('Could not load the selected environments.')
  ).toBeVisible();
  await write(first, 4);
  await expect.poll(latest).toBe(4);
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
    scheduler.receivePane({ id: 'obsolete' });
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

    scheduler.receivePane({ id: 'next' });
    scheduler.receiveLayout(apply);
    expect(applied).toEqual([[{ id: 'next' }]]);
    sent[2].settle(true);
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
    scheduler.receivePane({ id: 'new' });
    scheduler.receiveLayout((panes) => expect(panes).toEqual([{ id: 'new' }]));
    sent[1].settle(true);
    expect(sent).toHaveLength(2);
  } finally {
    scheduler.reset();
  }
});
