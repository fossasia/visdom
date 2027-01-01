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
const { getPythonExecutable } = require('../support/helpers');

const script = `
import json, sys, time, visdom
viz = visdom.Visdom(port=8098, env=sys.argv[1], raise_exceptions=True)
wins = ['one', 'two', 'three', 'four']

def draw():
    for win in wins:
        viz.text(win, win=win, opts=dict(title=win))
`;

function run(env, code) {
  const result = spawnSync(getPythonExecutable(), ['-c', script + code, env], {
    encoding: 'utf-8',
  });
  expect(result.status, result.stderr).toBe(0);
  return result.stdout.trim();
}

test.describe('Closing panes from a script', () => {
  let env;

  test.beforeEach(async ({ page }) => {
    env = `closepane_${Math.floor(Math.random() * 1e6)}`;
    run(env, 'draw()');
    await page.goto(`/env/${env}`);
    await expect(page.locator('.layout .window')).toHaveCount(4);
  });

  test('keeps panes that are drawn again right away', async ({ page }) => {
    // the browser has to answer between two draws, so give it a few chances
    const lost = run(
      env,
      `
lost = 0
for _ in range(8):
    viz.close()
    draw()
    time.sleep(0.7)
    lost += len(wins) - len(json.loads(viz.get_window_data()))
print(lost)
`
    );
    expect(lost).toBe('0');
    await expect(page.locator('.layout .window')).toHaveCount(4);
  });

  test('updates the page and can be undone', async ({ page }) => {
    const undo = page.locator('button[title="Undo Close"]');
    await expect(undo).toBeDisabled();

    run(env, "viz.close('two')");
    await expect(page.locator('.layout .window')).toHaveCount(3);

    await undo.click();
    await expect(page.locator('.layout .window')).toHaveCount(4);
  });
});

test.describe('Deleting an env from a script', () => {
  test('clears its panes and shows the env drawn again', async ({ page }) => {
    const env = `deleteenv_${Math.floor(Math.random() * 1e6)}`;
    const panes = page.locator('.layout .window');
    try {
      run(
        env,
        "viz.text('epoch 1 result', win='old_win', opts={'title': 'OLD run'})"
      );
      await page.goto(`/env/${env}`);
      await expect(panes).toHaveCount(1);
      await expect(panes.locator('.bar')).toContainText('OLD run');

      run(env, 'viz.delete_env(sys.argv[1])');
      await expect(panes).toHaveCount(0);

      run(
        env,
        "viz.text('fresh run', win='new_win', opts={'title': 'NEW run'})"
      );
      await expect(panes).toHaveCount(1);
      await expect(panes.locator('.bar')).toContainText('NEW run');
      await expect(page.getByText('OLD run')).toHaveCount(0);
    } finally {
      run(env, 'viz.delete_env(sys.argv[1])');
    }
  });

  test('clears a compared env and merges it again when redrawn', async ({
    page,
  }) => {
    const id = Math.floor(Math.random() * 1e6);
    const [envA, envB] = [`cmpa${id}`, `cmpb${id}`];
    const plot = (y) =>
      `viz.line(X=[1, 2, 3], Y=${y}, win='loss', ` +
      "opts={'title': 'loss', 'legend': ['train']})";
    const panes = page.locator('.layout .window');
    const merged = page.locator('.layout .window', {
      has: page.locator('.bar', { hasText: 'loss' }),
    });
    const mergedYs = () =>
      merged
        .locator('.plotly-graph-div')
        .evaluate((el) => el.data.map((t) => JSON.stringify(t.y)).sort());
    try {
      run(envA, plot('[1, 2, 3]'));
      run(envB, plot('[3, 2, 1]'));
      await page.goto(`/compare/${envA}+${envB}`);
      await expect(merged).toHaveCount(1);
      await expect.poll(mergedYs).toEqual(['[1,2,3]', '[3,2,1]']);

      run(envB, 'viz.delete_env(sys.argv[1])');
      // only the compare legend is left: nothing is shared by two envs now
      await expect(merged).toHaveCount(0);
      await expect(panes).toHaveCount(1);

      run(envB, plot('[5, 5, 5]'));
      await expect(merged).toHaveCount(1);
      await expect.poll(mergedYs).toEqual(['[1,2,3]', '[5,5,5]']);
    } finally {
      run(envA, `viz.delete_env('${envA}'); viz.delete_env('${envB}')`);
    }
  });
});

test.describe('Deleting an env made with Save As', () => {
  let src, dst;

  test.beforeEach(() => {
    const id = Math.floor(Math.random() * 1e6);
    [src, dst] = [`saveas_src_${id}`, `saveas_dst_${id}`];
    run(src, "viz.text('original', win='old_win', opts={'title': 'SRC run'})");
  });

  test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: 'ignoreErrors' });
    run(src, `viz.delete_env('${src}'); viz.delete_env('${dst}')`);
  });

  // `typed` is the name entered in the dialog; `dst` is the normalized
  // environment ID used by the server.
  async function openAndSaveAs(page, typed = dst) {
    const panes = page.locator('.layout .window');
    await page.goto(`/env/${src}`);
    await expect(panes).toHaveCount(1);
    // counts every pane change from here on, so a clear that a re-query
    // undoes still shows up as a minimum of 0
    await page.evaluate(() => {
      const count = () => document.querySelectorAll('.layout .window').length;
      window.fewestPanes = count();
      new MutationObserver(() => {
        window.fewestPanes = Math.min(window.fewestPanes, count());
      }).observe(document.body, { childList: true, subtree: true });
    });
    await page.locator('button[title="Manage Environments"]').click();
    const dialog = page.locator(
      '[role="dialog"][aria-labelledby="env-manager-title"]'
    );
    await dialog.locator('input[type="text"]').fill(typed);
    await page.locator('button', { hasText: 'fork' }).click();
    await dialog.press('Escape');
    await expect(
      page.locator('.navbar-form .rc-tree-select-selection-item')
    ).toContainText(dst);
    // Query through src: a client made for dst would create it on connecting.
    await expect
      .poll(() =>
        run(src, `print(${JSON.stringify(dst)} in viz.get_env_list())`)
      )
      .toBe('True');
    return panes;
  }

  async function expectDeletionClears(page, panes) {
    run(dst, 'viz.delete_env(sys.argv[1])');
    await expect(panes).toHaveCount(0);

    run(dst, "viz.text('fresh', win='new_win', opts={'title': 'NEW run'})");
    await expect(panes).toHaveCount(1);
    await expect(panes.locator('.bar')).toContainText('NEW run');
    await expect(page.getByText('SRC run')).toHaveCount(0);
  }

  test('clears it when a script deletes it', async ({ page }) => {
    const panes = await openAndSaveAs(page);
    await expectDeletionClears(page, panes);
  });

  test('clears it when saved under a name the server rewrites', async ({
    page,
  }) => {
    // the server files 'x/b' as 'x_b'
    const typed = `${dst}/b`;
    dst = `${dst}_b`;
    const panes = await openAndSaveAs(page, typed);
    await expect(
      page.locator('.navbar-form .rc-tree-select-selection-item')
    ).not.toContainText(typed);
    const listed = JSON.parse(
      run(src, 'print(json.dumps(viz.get_env_list()))')
    );
    expect(listed).toContain(dst);
    expect(listed).not.toContain(typed);

    await expectDeletionClears(page, panes);
  });

  test('ignores an older list that omits it, then clears it on delete', async ({
    page,
  }, testInfo) => {
    // A list the server built before the save, handed to the page just ahead
    // of the list that Save As sends, so the page has already added and
    // selected the fork when it arrives. The notification after it shows, as
    // a toast, that the page has handled it.
    const staleList = JSON.parse(
      run(src, 'print(json.dumps(viz.get_env_list()))')
    );
    expect(staleList).not.toContain(dst);
    const older = [
      { command: 'env_update', data: staleList },
      {
        command: 'notification',
        data: { message: 'older list delivered', type: 'info' },
      },
    ].map((msg) => JSON.stringify(msg));

    // Env lists do not say what caused them, so the one Save As sends is told
    // apart by when it arrives. Right after the save, the server is sent a
    // probe that only the sender hears back about: forwarding an event for an
    // env that does not exist. The server carries out one command of a client
    // before the next, so a list the save sent reaches the page ahead of the
    // probe's answer, and one that anything later caused reaches it after.
    const probeEnv = `${dst}_probe`;
    const probe = JSON.stringify({
      cmd: 'forward_to_vis',
      data: { eid: probeEnv, target: 'probe' },
    });
    let saveFinished = false;
    let confirmation = null;
    const parse = (message) => {
      try {
        return typeof message === 'string' ? JSON.parse(message) : message;
      } catch (e) {
        return null;
      }
    };
    const isSave = (message) => (parse(message) || {}).cmd === 'save';
    // the messages the page gets in place of `message`, from the server
    const deliver = (message) => {
      const msg = parse(message);
      if (
        msg &&
        msg.command === 'notification' &&
        String(msg.data && msg.data.message).includes(probeEnv)
      ) {
        saveFinished = true;
        return [];
      }
      if (
        msg &&
        msg.command === 'env_update' &&
        confirmation === null &&
        msg.data.includes(dst)
      ) {
        confirmation = saveFinished ? 'after the save' : 'from the save';
        return [...older, message];
      }
      return [message];
    };

    if (testInfo.project.name.includes('polling')) {
      // one query at a time, so the page gets messages in the order the
      // server queued them
      let queries = Promise.resolve();
      await page.route('**/socket_wrap', async (route) => {
        const req = route.request();
        const body = req.method() === 'POST' ? req.postDataJSON() : null;
        if (body && body.message_type === 'send' && isSave(body.message)) {
          // a send is answered once its command has been carried out
          const response = await route.fetch();
          await page.request.post(req.url(), {
            data: { message_type: 'send', sid: body.sid, message: probe },
          });
          return route.fulfill({ response });
        }
        if (!body || body.message_type !== 'query') {
          return route.fallback();
        }
        const turn = queries.then(async () => {
          const response = await route.fetch();
          const json = await response.json();
          json.messages = (json.messages || []).flatMap(deliver);
          await route.fulfill({ response, json });
        });
        queries = turn.catch(() => {});
        await turn;
      });
    } else {
      await page.routeWebSocket(/\/socket$/, (ws) => {
        const server = ws.connectToServer();
        ws.onMessage((message) => {
          server.send(message);
          if (isSave(message)) {
            server.send(probe);
          }
        });
        server.onMessage((message) => {
          deliver(message).forEach((msg) => ws.send(msg));
        });
      });
    }

    const panes = await openAndSaveAs(page);
    await expect(page.getByText('older list delivered')).toBeVisible();
    // The older list took the fork out of the page's env list, and with it out
    // of the selector, so the selector shows it again only once the page has
    // handled a list after it that has the fork.
    await expect(
      page.locator('.navbar-form .rc-tree-select-selection-item')
    ).toContainText(dst);
    await expect.poll(() => saveFinished).toBe(true);
    expect(confirmation).toBe('from the save');
    await expect(panes).toHaveCount(1);
    expect(await page.evaluate(() => window.fewestPanes)).toBe(1);

    await expectDeletionClears(page, panes);
  });

  test('polls one query at a time, so an older list cannot clear it', async ({
    page,
  }, testInfo) => {
    test.skip(
      !testInfo.project.name.includes('polling'),
      'only the polling transport sends queries'
    );
    // POLLING_INTERVAL in js/settings.js
    const pollInterval = 500;
    // the list the server has before the save, so it omits the fork
    const staleList = JSON.parse(
      run(src, 'print(json.dumps(viz.get_env_list()))')
    );
    expect(staleList).not.toContain(dst);

    const signal = () => {
      let resolve;
      const promise = new Promise((r) => (resolve = r));
      return { promise, resolve };
    };
    const held = signal();
    const release = signal();
    const extraQuery = signal();
    const saveAnswered = signal();
    let confirmed = false;
    let armed = false;
    let holding = false;
    let released = false;
    let inFlight = 0;
    let maxInFlight = 0;
    const listsFork = (message) => {
      try {
        const msg = JSON.parse(message);
        return msg.command === 'env_update' && msg.data.includes(dst);
      } catch (e) {
        return false;
      }
    };

    // Queries go through side by side, as the page sends them. The first one
    // after the save is sent is answered with what the server had queued
    // before the save, plus the older list, and then held, so any query the
    // page sends meanwhile would be answered first.
    await page.route('**/socket_wrap', async (route) => {
      const req = route.request();
      const body = req.method() === 'POST' ? req.postDataJSON() : null;
      if (body && body.message_type === 'send') {
        let cmd;
        try {
          cmd = JSON.parse(body.message).cmd;
        } catch (e) {
          cmd = null;
        }
        if (cmd !== 'save') {
          return route.fallback();
        }
        armed = true;
        await held.promise;
        const response = await route.fetch();
        await route.fulfill({ response });
        saveAnswered.resolve();
        return;
      }
      if (!body || body.message_type !== 'query') {
        return route.fallback();
      }
      const hold = armed && !holding;
      holding = holding || hold;
      inFlight += 1;
      maxInFlight = Math.max(maxInFlight, inFlight);
      if (!hold && holding && !released) {
        extraQuery.resolve();
      }
      const response = await route.fetch();
      const json = await response.json();
      json.messages = json.messages || [];
      if (hold) {
        json.messages.push(
          JSON.stringify({ command: 'env_update', data: staleList }),
          JSON.stringify({
            command: 'notification',
            data: { message: 'held batch delivered', type: 'info' },
          })
        );
        held.resolve();
        await release.promise;
      } else if (released && json.messages.some(listsFork)) {
        confirmed = true;
      }
      // counted out before the page sees the answer and can send another
      inFlight -= 1;
      await route.fulfill({ response, json });
    });

    const panes = await openAndSaveAs(page);
    await panes.first().click();
    const focused = page.locator('.layout .window.focus');
    await expect(focused).toHaveCount(1);

    // The page polls again once the save is answered, and on its timer. A
    // query it sends is seen at once; one it holds back cannot be seen at all,
    // so give the timer three ticks, a bounded wait, to send one.
    await saveAnswered.promise;
    await Promise.race([
      extraQuery.promise,
      page.waitForTimeout(3 * pollInterval),
    ]);
    expect(maxInFlight).toBe(1);

    released = true;
    release.resolve();
    await expect(page.getByText('held batch delivered')).toBeVisible();
    // the poll held back meanwhile goes out and brings the save's own list
    await expect
      .poll(() => confirmed, {
        message: 'the poll held back meanwhile was sent after the release',
      })
      .toBe(true);
    expect(maxInFlight).toBe(1);

    await expect(
      page.locator('.navbar-form .rc-tree-select-selection-item')
    ).toContainText(dst);
    await expect(panes).toHaveCount(1);
    await expect(focused).toHaveCount(1);
    expect(await page.evaluate(() => window.fewestPanes)).toBe(1);

    await expectDeletionClears(page, panes);
  });
});

test.describe('A poll query that is never answered', () => {
  let env = null;
  // lets the held query's route handler finish, even after a failed assertion
  let releaseHeld = null;

  test.afterEach(async ({ page }) => {
    releaseHeld?.();
    releaseHeld = null;
    await page.unrouteAll({ behavior: 'ignoreErrors' });
    if (env !== null) {
      run(env, 'viz.delete_env(sys.argv[1])');
      env = null;
    }
  });

  test('is given up on after the timeout without AbortSignal.timeout', async ({
    page,
  }, testInfo) => {
    test.skip(
      !testInfo.project.name.includes('polling'),
      'only the polling transport sends queries'
    );
    env = `pollquery_${Math.floor(Math.random() * 1e6)}`;
    run(env, "viz.text('kept', win='kept_win', opts={'title': 'KEPT'})");
    // QUERY_TIMEOUT and POLLING_INTERVAL in js/api/Legacy.js, js/settings.js
    const queryTimeout = 60 * 1000;
    const pollInterval = 500;
    // The page's timers run on this clock, so the timeout can be reached. It
    // brings its own AbortSignal.timeout, so it goes in before that is removed.
    await page.clock.install();
    await page.addInitScript(() => {
      // a browser without AbortSignal.timeout
      AbortSignal.timeout = undefined;
      // counts the queries the page sends, as it sends them
      window.queriesSent = 0;
      const fetch = window.fetch;
      window.fetch = function (url, init) {
        const body = init && init.body;
        if (
          typeof body === 'string' &&
          body.includes('"message_type":"query"')
        ) {
          window.queriesSent += 1;
        }
        return fetch.apply(this, arguments);
      };
    });

    let armed = false;
    let heldQuery = null;
    let lateAnswerTried = false;
    const release = new Promise((resolve) => (releaseHeld = resolve));
    await page.route('**/socket_wrap', async (route) => {
      const req = route.request();
      const body = req.method() === 'POST' ? req.postDataJSON() : null;
      if (!armed || !body || body.message_type !== 'query') {
        return route.fallback();
      }
      // the first query once armed gets no answer until the page gave up
      armed = false;
      heldQuery = req;
      await release;
      await route
        .fulfill({
          json: {
            success: true,
            messages: [
              JSON.stringify({
                command: 'notification',
                data: { message: 'late answer delivered', type: 'info' },
              }),
            ],
          },
        })
        .catch(() => {});
      lateAnswerTried = true;
    });

    const panes = page.locator('.layout .window');
    const indicator = page.locator('button.topbar-conn');
    await page.goto(`/env/${env}`);
    expect(await page.evaluate(() => typeof AbortSignal.timeout)).toBe(
      'undefined'
    );
    await expect(panes).toHaveCount(1);
    await expect(indicator).toHaveAttribute('title', 'Connected');

    armed = true;
    await expect
      .poll(() => heldQuery !== null, { message: 'a query was held' })
      .toBe(true);
    const sentWhileHeld = await page.evaluate(() => window.queriesSent);

    // Timer ticks while the query is pending send nothing more.
    await page.clock.runFor(5 * pollInterval);
    expect(await page.evaluate(() => window.queriesSent)).toBe(sentWhileHeld);
    await expect(indicator).toHaveAttribute('title', 'Connected');

    // Past the timeout the page aborts the query and closes the connection.
    const aborted = page.waitForEvent('requestfailed', {
      predicate: (req) => req === heldQuery,
      timeout: 5000,
    });
    await page.clock.runFor(queryTimeout);
    await aborted;
    await expect(indicator).toHaveAttribute(
      'title',
      'Disconnected -- click to reconnect'
    );

    // Closed, it polls no more.
    await page.clock.runFor(5 * pollInterval);
    expect(await page.evaluate(() => window.queriesSent)).toBe(sentWhileHeld);

    // An answer that comes after it gave up is not acted on.
    releaseHeld();
    await expect
      .poll(() => lateAnswerTried, { message: 'the late answer was sent' })
      .toBe(true);
    await expect(page.getByText('late answer delivered')).toHaveCount(0);
    await expect(panes).toHaveCount(1);
  });
});
