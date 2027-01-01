/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');

for (const success of [false, true]) {
  test(`an old poll (${
    success ? 'success' : 'failure'
  }) does not cancel the replacement tag snapshot`, async ({
    page,
    request,
  }, testInfo) => {
    test.skip(
      !testInfo.project.name.includes('polling'),
      'Polling transport only'
    );
    const env = `tagpoll-${Date.now()}`;
    let releaseSnapshot, markSnapshot;
    const heldSnapshot = new Promise((resolve) => {
      releaseSnapshot = resolve;
    });
    const snapshotStarted = new Promise((resolve) => {
      markSnapshot = resolve;
    });
    try {
      expect(
        (
          await request.post('/experiments/log', {
            data: { eid: env, tags: { stage: 'fresh' } },
          })
        ).ok()
      ).toBe(true);
      // Observe when the poller has had a turn to act on the obsolete response.
      await page.addInitScript(() => {
        const fetch = window.fetch;
        window.fetch = async (...args) => {
          const response = await fetch(...args);
          if (response.headers.get('x-stale-poll') === 'true') {
            const json = response.json.bind(response);
            response.json = async () => {
              const data = await json();
              // Disconnect aborts the fetch. Hold the already-read reply so
              // the old poll still settles after the new session registers.
              await new Promise((resolve) => {
                window.releaseStalePoll = resolve;
              });
              setTimeout(() => {
                document.documentElement.dataset.stalePollDone = 'true';
              }, 0);
              return data;
            };
          }
          return response;
        };
      });
      const initialSnapshot = page.waitForResponse('**/experiments/tags');
      await page.goto('/');
      await (await initialSnapshot).finished();
      let interceptedPoll = false;
      await page.route('**/socket_wrap', async (route) => {
        const req = route.request();
        if (
          interceptedPoll ||
          req.method() !== 'POST' ||
          req.postDataJSON().message_type !== 'query'
        ) {
          return route.fallback();
        }
        interceptedPoll = true;
        await route.fulfill({
          json: success
            ? {
                success: true,
                messages: [
                  JSON.stringify({
                    command: 'register',
                    data: req.postDataJSON().sid,
                  }),
                ],
              }
            : { success: false },
          headers: { 'x-stale-poll': 'true' },
        });
      });
      await page.waitForFunction(() => Boolean(window.releaseStalePoll));
      const online = page.getByText('online', { exact: true });
      await online.click();
      await page.route(
        '**/experiments/tags',
        async (route) => {
          markSnapshot();
          await heldSnapshot;
          const response = await route.fetch();
          const tags = await response.json();
          tags[env] = { stage: 'replacement-snapshot' };
          await route.fulfill({ response, json: tags });
        },
        { times: 1 }
      );
      await page.getByText('offline', { exact: true }).click();
      await snapshotStarted;
      await page.evaluate(() => window.releaseStalePoll());
      await expect(page.locator('html')).toHaveAttribute(
        'data-stale-poll-done',
        'true'
      );
      await expect(online).toBeVisible();
      releaseSnapshot();
      await page.locator('.navbar-form .rc-tree-select').first().click();
      await expect(
        page.getByText(`${env} [stage=replacement-snapshot]`, { exact: true })
      ).toBeVisible();
    } finally {
      releaseSnapshot();
      await page.unrouteAll({ behavior: 'wait' });
      await request.post('/delete_env', { data: { eid: env } });
    }
  });
}

const scenarios = [
  {
    name: 'live experiment tags survive a delayed initial snapshot',
    updates: [{ tags: { stage: 'second' } }],
  },
  {
    name: 'the latest live tag update wins over the initial snapshot',
    updates: [{ tags: { stage: 'second' } }, { tags: { stage: 'third' } }],
  },
  {
    name: 'a delayed snapshot does not restore replaced tag keys',
    initial: { stage: 'first', obsolete: 'old' },
    updates: [{ tags: { stage: 'second' }, replace: true }],
  },
  {
    name: 'a delayed snapshot does not restore cleared tags',
    updates: [{ tags: { stage: 'second' } }, { tags: {}, replace: true }],
  },
  {
    name: 'reconnecting invalidates an older pending tag snapshot',
    updates: [{ tags: { stage: 'second' } }],
    reconnect: true,
  },
  {
    name: 'a failed tag snapshot keeps live updates and permits a fresh sync',
    updates: [{ tags: { stage: 'second' } }],
    reject: true,
  },
  {
    name: 'deleted environments do not regain tags when recreated after a snapshot',
    updates: [{ tags: { stage: 'second' } }],
    remove: true,
  },
  {
    name: 'recreating an environment before a snapshot does not restore old tags',
    updates: [{ tags: { stage: 'second' } }],
    remove: true,
    recreateBeforeSnapshot: true,
  },
  {
    name: 'fresh tags on a recreated environment survive an older snapshot',
    updates: [{ tags: { stage: 'second' } }],
    remove: true,
    recreateBeforeSnapshot: true,
    recreatedTags: { stage: 'third' },
  },
  ...[false, true].map((delayRequest) => ({
    name: `a recreated fork keeps its tags when the first snapshot is read ${
      delayRequest ? 'after' : 'before'
    } the fork`,
    updates: [{ tags: { stage: 'second' } }],
    remove: true,
    recreateBeforeSnapshot: true,
    fork: true,
    delayRequest,
    recreatedTags: { stage: 'fresh' },
  })),
];

for (const scenario of scenarios) {
  test(scenario.name, async ({ page, request }) => {
    const suffix = Date.now();
    const env = `tagsync-${suffix}`;
    const untouched = `tagkeep-${suffix}`;
    const untouchedTags = scenario.fork
      ? scenario.recreatedTags
      : { marker: 'snapshot' };
    const [markerKey, markerValue] = Object.entries(untouchedTags)[0];
    const initial = scenario.initial || { stage: 'first' };
    let releaseSnapshot;
    let markIntercepted;
    const intercepted = new Promise((resolve) => {
      markIntercepted = resolve;
    });
    let captureSnapshot;
    const release = new Promise((resolve) => {
      releaseSnapshot = resolve;
    });
    const captured = new Promise((resolve) => {
      captureSnapshot = resolve;
    });
    const tree = page.locator(
      '.rc-tree-select-dropdown:not(.rc-tree-select-dropdown-hidden)'
    );
    const tagLabel = (tags) => {
      const entries = Object.entries(tags).map(
        ([key, value]) => `${key}=${value}`
      );
      return tree.getByText(
        entries.length ? `${env} [${entries.join(', ')}]` : env,
        { exact: true }
      );
    };
    const untouchedLabel = tree.getByText(
      `${untouched} [${markerKey}=${markerValue}]`,
      {
        exact: true,
      }
    );
    const reconnect = async () => {
      await page.locator('text=online').first().click();
      await expect(page.locator('text=offline').first()).toBeVisible();
      await page.locator('text=offline').first().click();
      await expect(page.locator('text=online').first()).toBeVisible();
      await page.locator('.navbar-form .rc-tree-select').first().click();
      await expect(untouchedLabel).toBeVisible();
    };
    const recreate = async () => {
      if (scenario.fork) {
        expect(
          (
            await request.post('/fork_env', {
              data: { prev_eid: untouched, eid: env },
            })
          ).ok()
        ).toBe(true);
        await expect(tagLabel(scenario.recreatedTags)).toBeVisible();
        return;
      }
      const data = { eid: env, params: { recreated: true } };
      if (scenario.recreatedTags) data.tags = scenario.recreatedTags;
      expect((await request.post('/experiments/log', { data })).ok()).toBe(
        true
      );
      await expect(tagLabel(scenario.recreatedTags || {})).toBeVisible();
    };

    try {
      if (scenario.reconnect) {
        await page.addInitScript(() => {
          const open = XMLHttpRequest.prototype.open;
          let first = true;
          XMLHttpRequest.prototype.open = function (method, url, ...args) {
            if (
              first &&
              new URL(url, location.href).pathname.endsWith('/experiments/tags')
            ) {
              first = false;
              // jQuery handles the load event before loadend is dispatched.
              this.addEventListener(
                'loadend',
                () => {
                  document.documentElement.dataset.staleTagRequestDone = 'true';
                },
                { once: true }
              );
            }
            return open.call(this, method, url, ...args);
          };
        });
      }
      expect(
        (
          await request.post('/experiments/log', {
            data: { eid: env, tags: initial },
          })
        ).ok()
      ).toBe(true);
      expect(
        (
          await request.post('/experiments/log', {
            data: { eid: untouched, tags: untouchedTags },
          })
        ).ok()
      ).toBe(true);
      await page.route(
        '**/experiments/tags',
        async (route) => {
          markIntercepted();
          if (scenario.delayRequest) await release;
          const response = await route.fetch();
          captureSnapshot(await response.json());
          await release;
          if (scenario.reject) {
            await route.fulfill({
              status: 503,
              json: { error: 'unavailable' },
            });
          } else {
            await route.fulfill({ response });
          }
        },
        { times: 1 }
      );
      await page.goto('/', { waitUntil: 'domcontentloaded' });
      await intercepted;
      if (!scenario.delayRequest)
        expect((await captured)[env]).toEqual(initial);
      await expect(page.locator('text=online').first()).toBeVisible();
      await page.locator('.navbar-form .rc-tree-select').first().click();
      await expect(untouchedLabel).toHaveCount(0);

      for (const update of scenario.updates) {
        const endpoint = update.replace
          ? '/experiments/tags'
          : '/experiments/log';
        const data = { eid: env, tags: update.tags };
        if (update.replace)
          Object.assign(data, { action: 'set', append: false });
        expect((await request.post(endpoint, { data })).ok()).toBe(true);
        await expect(tagLabel(update.tags)).toBeVisible();
      }
      const latest = tagLabel(
        scenario.updates[scenario.updates.length - 1].tags
      );
      if (scenario.reconnect) await reconnect();
      if (scenario.remove) {
        expect(
          (await request.post('/delete_env', { data: { eid: env } })).ok()
        ).toBe(true);
        await expect(latest).toHaveCount(0);
        if (scenario.recreateBeforeSnapshot) await recreate();
      }

      const completed = page.waitForResponse((response) =>
        response.url().endsWith('/experiments/tags')
      );
      releaseSnapshot();
      await (await completed).finished();
      if (scenario.delayRequest) {
        const tags = await captured;
        expect(tags[env]).toEqual(scenario.recreatedTags);
        expect(tags[untouched]).toEqual(scenario.recreatedTags);
      }
      if (scenario.reject) {
        await expect(
          page.getByText('Unable to load environment tags.', { exact: true })
        ).toBeVisible();
        await expect(latest).toBeVisible();
        await reconnect();
      } else if (scenario.reconnect) {
        await expect(page.locator('html')).toHaveAttribute(
          'data-stale-tag-request-done',
          'true'
        );
        // Flush React rendering only after the page has handled the stale XHR.
        await page.evaluate(
          () =>
            new Promise((resolve) =>
              requestAnimationFrame(() => requestAnimationFrame(resolve))
            )
        );
      } else {
        // Prove React applied the snapshot before checking retained live tags.
        await expect(untouchedLabel).toBeVisible();
      }
      if (scenario.remove) {
        if (!scenario.recreateBeforeSnapshot) await recreate();
        const tags = await (await request.get('/experiments/tags')).json();
        expect(tags[env]).toEqual(scenario.recreatedTags);
        await expect(tagLabel(scenario.recreatedTags || {})).toBeVisible();
        await expect(latest).toHaveCount(0);
      } else {
        await expect(latest).toBeVisible();
      }
    } finally {
      releaseSnapshot();
      await page.unrouteAll({ behavior: 'wait' });
      await request.post('/delete_env', { data: { eid: env } });
      await request.post('/delete_env', { data: { eid: untouched } });
    }
  });
}

test('stale EnvModal tag save does not overwrite status for another environment', async ({
  page,
  request,
}) => {
  const stamp = Date.now();
  const envA = `tagmodal-a-${stamp}`;
  const envB = `tagmodal-b-${stamp}`;
  let releaseSave;
  const heldSave = new Promise((resolve) => {
    releaseSave = resolve;
  });
  let markSaveStarted;
  const saveStarted = new Promise((resolve) => {
    markSaveStarted = resolve;
  });

  for (const eid of [envA, envB]) {
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'w',
        opts: { title: eid },
        data: [{ type: 'text', content: eid }],
      },
    });
    expect(res.ok()).toBe(true);
  }

  try {
    await page.route('**/experiments/tags', async (route) => {
      if (
        route.request().method() === 'POST' ||
        route.request().method() === 'PUT'
      ) {
        markSaveStarted();
        await heldSave;
      }
      await route.continue();
    });

    await page.goto(`/env/${envA}`);
    await page.locator('button[title="Manage Environments"]').click();
    await page.getByRole('button', { name: 'Tags' }).click();
    await page.getByRole('button', { name: 'Add Tag' }).click();
    await page.getByLabel('Tag name 1').fill('lr');
    await page.getByLabel('Tag value 1').fill('0.01');
    await page.getByRole('button', { name: 'Update Tags' }).click();
    await saveStarted;

    // Close and reopen the modal, then switch to envB and add unsaved edits before envA's save completes.
    await page.getByRole('button', { name: 'Close dialog' }).click();
    await page.locator('button[title="Manage Environments"]').click();
    await page.getByRole('button', { name: 'Tags' }).click();
    await page.getByLabel('Tag environment').selectOption(envB);
    await page.getByRole('button', { name: 'Add Tag' }).click();
    await page.getByLabel('Tag name 1').fill('draft_key');
    await page.getByLabel('Tag value 1').fill('draft_val');

    const saveResponse = page.waitForResponse(
      (res) =>
        res.url().includes('/experiments/tags') &&
        (res.request().method() === 'POST' || res.request().method() === 'PUT')
    );
    releaseSave();
    await (await saveResponse).finished();
    await page.evaluate(
      () =>
        new Promise((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(resolve))
        )
    );

    await expect(page.locator('.env-tag-actions button')).toHaveText(
      'Update Tags'
    );
    // Unsaved edits for envB must be preserved when envA's delayed save resolves.
    await expect(page.getByLabel('Tag name 1')).toHaveValue('draft_key');
    await expect(page.getByLabel('Tag value 1')).toHaveValue('draft_val');
  } finally {
    releaseSave();
    await page.unrouteAll({ behavior: 'wait' });
    await request.post('/delete_env', { data: { eid: envA } });
    await request.post('/delete_env', { data: { eid: envB } });
  }
});

test('deleting tagEnv invalidates pending tag save status for fallback env', async ({
  page,
  request,
}) => {
  const stamp = Date.now();
  const activeEnv = `tagdel-active-${stamp}`;
  const targetEnv = `tagdel-target-${stamp}`;
  let releaseSave;
  const heldSave = new Promise((resolve) => {
    releaseSave = resolve;
  });
  let markSaveStarted;
  const saveStarted = new Promise((resolve) => {
    markSaveStarted = resolve;
  });

  for (const eid of [activeEnv, targetEnv]) {
    const res = await request.post('/events', {
      data: {
        eid,
        win: 'w',
        opts: { title: eid },
        data: [{ type: 'text', content: eid }],
      },
    });
    expect(res.ok()).toBe(true);
  }

  try {
    await page.route('**/experiments/tags', async (route) => {
      if (
        route.request().method() === 'POST' ||
        route.request().method() === 'PUT'
      ) {
        markSaveStarted();
        await heldSave;
      }
      await route.continue();
    });

    await page.goto(`/env/${activeEnv}`);
    await page.locator('button[title="Manage Environments"]').click();
    await page.getByRole('button', { name: 'Tags' }).click();
    await page.getByLabel('Tag environment').selectOption(targetEnv);
    await page.getByRole('button', { name: 'Add Tag' }).click();
    await page.getByLabel('Tag name 1').fill('lr');
    await page.getByLabel('Tag value 1').fill('0.01');
    await page.getByRole('button', { name: 'Update Tags' }).click();
    await saveStarted;

    // Delete targetEnv while its tag save is still pending.
    await page.getByRole('button', { name: 'Delete' }).click();
    await page.getByRole('checkbox', { name: targetEnv }).check();
    await page.getByRole('button', { name: 'Delete Selected' }).click();
    await page.getByRole('button', { name: 'Tags' }).click();
    await expect(page.getByLabel('Tag environment')).toHaveValue(activeEnv);

    const saveResponse = page.waitForResponse(
      (res) =>
        res.url().includes('/experiments/tags') &&
        (res.request().method() === 'POST' || res.request().method() === 'PUT')
    );
    releaseSave();
    await (await saveResponse).finished();
    await page.evaluate(
      () =>
        new Promise((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(resolve))
        )
    );

    await expect(page.locator('.env-tag-actions button')).toHaveText(
      'Update Tags'
    );
  } finally {
    releaseSave();
    await page.unrouteAll({ behavior: 'wait' });
    await request.post('/delete_env', { data: { eid: activeEnv } });
    await request.post('/delete_env', { data: { eid: targetEnv } });
  }
});

test('older tag save response does not overwrite newer cached tags', async ({
  page,
  request,
}) => {
  const stamp = Date.now();
  const env = `tagorder-${stamp}`;
  let saveCount = 0;
  let releaseFirstSave;
  const heldFirstSave = new Promise((resolve) => {
    releaseFirstSave = resolve;
  });
  let markFirstStarted;
  const firstStarted = new Promise((resolve) => {
    markFirstStarted = resolve;
  });

  const res = await request.post('/events', {
    data: {
      eid: env,
      win: 'w',
      opts: { title: env },
      data: [{ type: 'text', content: env }],
    },
  });
  expect(res.ok()).toBe(true);

  try {
    await page.route('**/experiments/tags', async (route) => {
      if (
        route.request().method() === 'POST' ||
        route.request().method() === 'PUT'
      ) {
        saveCount += 1;
        if (saveCount === 1) {
          markFirstStarted();
          await heldFirstSave;
          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({ version: 'old' }),
          });
          return;
        }
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ version: 'new' }),
        });
        return;
      }
      await route.continue();
    });

    await page.goto(`/env/${env}`);
    await page.locator('button[title="Manage Environments"]').click();
    await page.getByRole('button', { name: 'Tags' }).click();
    await page.getByRole('button', { name: 'Add Tag' }).click();
    await page.getByLabel('Tag name 1').fill('version');
    await page.getByLabel('Tag value 1').fill('old');
    await page.getByRole('button', { name: 'Update Tags' }).click();
    await firstStarted;

    // Close and reopen to start a second save for the same environment.
    await page.getByRole('button', { name: 'Close dialog' }).click();
    await page.locator('button[title="Manage Environments"]').click();
    await page.getByRole('button', { name: 'Tags' }).click();
    await page.getByRole('button', { name: 'Add Tag' }).click();
    await page.getByLabel('Tag name 1').fill('version');
    await page.getByLabel('Tag value 1').fill('new');
    const secondResponse = page.waitForResponse(
      (r) =>
        r.url().includes('/experiments/tags') &&
        (r.request().method() === 'POST' || r.request().method() === 'PUT')
    );
    await page.getByRole('button', { name: 'Update Tags' }).click();
    await (await secondResponse).finished();
    await expect(page.locator('.env-tag-actions button')).toHaveText('Saved!');

    // Now let the first (older) response finish.
    const firstResponse = page.waitForResponse(
      (r) =>
        r.url().includes('/experiments/tags') &&
        (r.request().method() === 'POST' || r.request().method() === 'PUT')
    );
    releaseFirstSave();
    await (await firstResponse).finished();
    await page.evaluate(
      () =>
        new Promise((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(resolve))
        )
    );

    // The cached tags must still reflect the newer save.
    await expect(page.getByLabel('Tag value 1')).toHaveValue('new');
  } finally {
    releaseFirstSave();
    await page.unrouteAll({ behavior: 'wait' });
    await request.post('/delete_env', { data: { eid: env } });
  }
});

test('delayed earlier save does not overwrite newer unsaved draft for the same env', async ({
  page,
  request,
}) => {
  const stamp = Date.now();
  const env = `tagdraft-${stamp}`;
  let releaseSave;
  const heldSave = new Promise((resolve) => {
    releaseSave = resolve;
  });
  let markSaveStarted;
  const saveStarted = new Promise((resolve) => {
    markSaveStarted = resolve;
  });

  const res = await request.post('/events', {
    data: {
      eid: env,
      win: 'w',
      opts: { title: env },
      data: [{ type: 'text', content: env }],
    },
  });
  expect(res.ok()).toBe(true);

  try {
    await page.route('**/experiments/tags', async (route) => {
      if (
        route.request().method() === 'POST' ||
        route.request().method() === 'PUT'
      ) {
        markSaveStarted();
        await heldSave;
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ lr: '0.01' }),
        });
        return;
      }
      await route.continue();
    });

    await page.goto(`/env/${env}`);
    await page.locator('button[title="Manage Environments"]').click();
    await page.getByRole('button', { name: 'Tags' }).click();
    await page.getByRole('button', { name: 'Add Tag' }).click();
    await page.getByLabel('Tag name 1').fill('lr');
    await page.getByLabel('Tag value 1').fill('0.01');
    await page.getByRole('button', { name: 'Update Tags' }).click();
    await saveStarted;

    // Close and reopen for the same env, then edit a new unsaved draft.
    await page.getByRole('button', { name: 'Close dialog' }).click();
    await page.locator('button[title="Manage Environments"]').click();
    await page.getByRole('button', { name: 'Tags' }).click();
    await page.getByRole('button', { name: 'Add Tag' }).click();
    await page.getByLabel('Tag name 1').fill('lr');
    await page.getByLabel('Tag value 1').fill('0.05');

    // Let the earlier save complete and update cached tags for the same env.
    const saveResponse = page.waitForResponse(
      (r) =>
        r.url().includes('/experiments/tags') &&
        (r.request().method() === 'POST' || r.request().method() === 'PUT')
    );
    releaseSave();
    await (await saveResponse).finished();
    await page.evaluate(
      () =>
        new Promise((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(resolve))
        )
    );

    // The newer unsaved draft must remain intact.
    await expect(page.getByLabel('Tag name 1')).toHaveValue('lr');
    await expect(page.getByLabel('Tag value 1')).toHaveValue('0.05');
    await expect(page.locator('.env-tag-actions button')).toHaveText(
      'Update Tags'
    );
  } finally {
    releaseSave();
    await page.unrouteAll({ behavior: 'wait' });
    await request.post('/delete_env', { data: { eid: env } });
  }
});

test('failed tag save after closing modal shows an error toast', async ({
  page,
  request,
}) => {
  const stamp = Date.now();
  const env = `tagfail-${stamp}`;
  let releaseSave;
  const heldSave = new Promise((resolve) => {
    releaseSave = resolve;
  });
  let markSaveStarted;
  const saveStarted = new Promise((resolve) => {
    markSaveStarted = resolve;
  });

  const res = await request.post('/events', {
    data: {
      eid: env,
      win: 'w',
      opts: { title: env },
      data: [{ type: 'text', content: env }],
    },
  });
  expect(res.ok()).toBe(true);

  try {
    await page.route('**/experiments/tags', async (route) => {
      if (
        route.request().method() === 'POST' ||
        route.request().method() === 'PUT'
      ) {
        markSaveStarted();
        await heldSave;
        await route.fulfill({
          status: 500,
          statusText: 'Server Error',
          contentType: 'text/plain',
          body: 'Server Error',
        });
        return;
      }
      await route.continue();
    });

    await page.goto(`/env/${env}`);
    await page.locator('button[title="Manage Environments"]').click();
    await page.getByRole('button', { name: 'Tags' }).click();
    await page.getByRole('button', { name: 'Add Tag' }).click();
    await page.getByLabel('Tag name 1').fill('lr');
    await page.getByLabel('Tag value 1').fill('0.01');
    await page.getByRole('button', { name: 'Update Tags' }).click();
    await saveStarted;

    // Close the modal before the save fails.
    await page.getByRole('button', { name: 'Close dialog' }).click();
    releaseSave();

    await expect(
      page.getByText(`Unable to update tags for "${env}"`)
    ).toBeVisible();
  } finally {
    releaseSave();
    await page.unrouteAll({ behavior: 'wait' });
    await request.post('/delete_env', { data: { eid: env } });
  }
});

test('saving dirty draft preserves tags added externally while editing', async ({
  page,
  request,
}) => {
  const stamp = Date.now();
  const env = `tagmerge-${stamp}`;
  let savedPayload = null;

  const res = await request.post('/events', {
    data: {
      eid: env,
      win: 'w',
      opts: { title: env },
      data: [{ type: 'text', content: env }],
    },
  });
  expect(res.ok()).toBe(true);

  try {
    let markExternalReceived;
    const externalUpdateReceived = new Promise((resolve) => {
      markExternalReceived = resolve;
    });
    const matchesExternalUpdate = (text) =>
      typeof text === 'string' &&
      text.includes(env) &&
      text.includes('owner') &&
      text.includes('alice');

    const handleWebSocket = (ws) => {
      ws.on('framereceived', (frame) => {
        if (matchesExternalUpdate(String(frame.payload))) {
          markExternalReceived();
        }
      });
    };
    const handleResponse = async (response) => {
      if (
        response.url().includes('/socket_wrap') &&
        response.request().method() === 'POST'
      ) {
        const text = await response.text().catch(() => '');
        if (matchesExternalUpdate(text)) {
          markExternalReceived();
        }
      }
    };
    page.on('websocket', handleWebSocket);
    page.on('response', handleResponse);

    await page.route('**/experiments/tags', async (route) => {
      if (route.request().method() === 'POST') {
        const body = route.request().postDataJSON();
        if (body && body.eid === env && body.action === 'set') {
          savedPayload = body.tags;
        }
      }
      await route.continue();
    });

    await page.goto(`/env/${env}`);
    await page.locator('button[title="Manage Environments"]').click();
    await page.getByRole('button', { name: 'Tags' }).click();
    await page.getByRole('button', { name: 'Add Tag' }).click();
    await page.getByLabel('Tag name 1').fill('lr');
    await page.getByLabel('Tag value 1').fill('0.01');

    // Another user adds a tag while this draft is dirty.
    const externalUpdate = await request.post('/experiments/tags', {
      data: {
        action: 'set',
        eid: env,
        tags: { owner: 'alice' },
        append: true,
      },
    });
    expect(externalUpdate.ok()).toBe(true);
    // Wait until the live tag update arrives (WebSocket or polling) and React flushes it.
    await externalUpdateReceived;
    await page.evaluate(
      () =>
        new Promise((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(resolve))
        )
    );

    // Save the draft and verify both the external tag and the user's draft are kept.
    const saveResponse = page.waitForResponse(
      (r) =>
        r.url().includes('/experiments/tags') && r.request().method() === 'POST'
    );
    await page.getByRole('button', { name: 'Update Tags' }).click();
    await (await saveResponse).finished();

    expect(savedPayload).toEqual({ owner: 'alice', lr: '0.01' });
  } finally {
    await page.unrouteAll({ behavior: 'wait' });
    await request.post('/delete_env', { data: { eid: env } });
  }
});

test('removing a tag named constructor excludes it from saved tags', async ({
  page,
  request,
}) => {
  const env = `tagproto-${Date.now()}`;
  let savedPayload = null;

  const res = await request.post('/experiments/log', {
    data: { eid: env, tags: { constructor: 'keep-no-more' } },
  });
  expect(res.ok()).toBe(true);

  try {
    await page.route('**/experiments/tags', async (route) => {
      if (route.request().method() === 'POST') {
        const body = route.request().postDataJSON();
        if (body && body.eid === env && body.action === 'set') {
          savedPayload = body.tags;
        }
      }
      await route.continue();
    });

    await page.goto(`/env/${env}`);
    await page.locator('button[title="Manage Environments"]').click();
    await page.getByRole('button', { name: 'Tags' }).click();
    await expect(page.getByLabel('Tag name 1')).toHaveValue('constructor');
    await page.getByRole('button', { name: 'Remove tag 1' }).click();

    const saveResponse = page.waitForResponse(
      (r) =>
        r.url().includes('/experiments/tags') && r.request().method() === 'POST'
    );
    await page.getByRole('button', { name: 'Update Tags' }).click();
    await (await saveResponse).finished();

    expect(savedPayload).toEqual({});
  } finally {
    await page.unrouteAll({ behavior: 'wait' });
    await request.post('/delete_env', { data: { eid: env } });
  }
});

test('shows a limit error when merging concurrent tags exceeds MAX_TAGS_PER_ENV', async ({
  page,
  request,
}) => {
  const env = `taglimit-${Date.now()}`;
  const initialTags = {};
  for (let i = 1; i <= 19; i += 1) {
    initialTags[`k${i}`] = `v${i}`;
  }
  let postCount = 0;

  const res = await request.post('/experiments/log', {
    data: { eid: env, tags: initialTags },
  });
  expect(res.ok()).toBe(true);

  try {
    let markExternalReceived;
    const externalUpdateReceived = new Promise((resolve) => {
      markExternalReceived = resolve;
    });
    const matchesExternalUpdate = (text) =>
      typeof text === 'string' && text.includes(env) && text.includes('remote');

    page.on('websocket', (ws) => {
      ws.on('framereceived', (frame) => {
        if (matchesExternalUpdate(String(frame.payload))) {
          markExternalReceived();
        }
      });
    });
    page.on('response', async (response) => {
      if (
        response.url().includes('/socket_wrap') &&
        response.request().method() === 'POST'
      ) {
        const text = await response.text().catch(() => '');
        if (matchesExternalUpdate(text)) {
          markExternalReceived();
        }
      }
    });

    await page.route('**/experiments/tags', async (route) => {
      if (route.request().method() === 'POST') {
        postCount += 1;
      }
      await route.continue();
    });

    await page.goto(`/env/${env}`);
    await page.locator('button[title="Manage Environments"]').click();
    await page.getByRole('button', { name: 'Tags' }).click();
    await expect(page.getByText('(19/20)')).toBeVisible();
    await page.getByRole('button', { name: 'Add Tag' }).click();
    await page.getByLabel('Tag name 20').fill('local');
    await page.getByLabel('Tag value 20').fill('1');

    // Another user adds a 20th tag concurrently; merging would produce 21 tags.
    const externalUpdate = await request.post('/experiments/tags', {
      data: {
        action: 'set',
        eid: env,
        tags: { remote: '1' },
        append: true,
      },
    });
    expect(externalUpdate.ok()).toBe(true);
    await externalUpdateReceived;
    await page.evaluate(
      () =>
        new Promise((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(resolve))
        )
    );

    await page.getByRole('button', { name: 'Update Tags' }).click();
    await expect(
      page.getByText(
        'Saving with concurrent tag updates would result in 21 tags (maximum is 20).'
      )
    ).toBeVisible();
    expect(postCount).toBe(0);
    await expect(page.getByLabel('Tag name 20')).toHaveValue('local');
  } finally {
    await page.unrouteAll({ behavior: 'wait' });
    await request.post('/delete_env', { data: { eid: env } });
  }
});
