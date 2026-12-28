/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');
const {
  runDemo,
  closeEnvs,
  openEnv,
  expandAllEnvGroups,
  closeEnvDropdown,
} = require('../support/helpers');

const envmodal = '[role="dialog"][aria-labelledby="env-manager-title"] ';
const envbutton = 'button[title="Manage Environments"] ';
const envselectpanel = envmodal + '#env-select-panel';
const viewmodal = envmodal + 'section[aria-label="Views"] ';
const viewbutton = 'button[title="Manage Views"] ';
const viewselect = 'div[aria-label="View:"] ';

async function dragMouse(page, locator, clientX, clientY) {
  const box = await locator.boundingBox();
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(clientX, clientY);
  await page.mouse.up();
}

function paneByTitle(page, title) {
  return page.locator('.react-grid-item').filter({
    has: page.locator('.bar .pull-right', { hasText: title }),
  });
}

test.describe.serial('Test Env Modal', () => {
  const env = 'text_fork_' + Math.floor(Math.random() * 1e6);

  test.beforeEach(async ({ page }) => {
    await page.goto('/');
  });

  test('Env Modal opens & closes', async ({ page }) => {
    await expect(page.locator(envmodal)).toHaveCount(0);
    await page.locator(envbutton).click();
    await expect(page.locator(envmodal)).toBeVisible();
    await page.locator(envmodal).press('Escape');
    await expect(page.locator(envmodal)).toHaveCount(0);
  });

  test('tag rows fit a narrow dialog and identify missing names', async ({
    page,
  }) => {
    await page.locator(envbutton).click();
    await page.setViewportSize({ width: 360, height: 640 });
    const dialog = page.locator(envmodal);
    await dialog.getByRole('button', { name: 'Tags', exact: true }).click();
    await dialog.getByRole('button', { name: 'Add Tag' }).click();
    const name = dialog.getByLabel(/^Tag name /).last();
    await dialog
      .getByLabel(/^Tag value /)
      .last()
      .fill('1234');
    await expect(name).toHaveAttribute('aria-invalid', 'true');
    await expect(dialog.getByRole('alert')).toContainText('without a tag name');
    await expect(
      dialog.getByRole('button', { name: 'Update Tags' })
    ).toBeDisabled();
    expect(
      await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth)
    ).toBe(true);
    await name.fill('run');
    await expect(dialog.getByRole('alert')).toHaveCount(0);
    await dialog.getByRole('button', { name: 'Add Tag' }).click();
    await dialog
      .getByLabel(/^Remove tag /)
      .last()
      .click();
    await expect(name).toHaveValue('run');
    await dialog.getByRole('button', { name: 'Close dialog' }).click();
    await expect(dialog).toHaveCount(0);
  });

  test('Env Modal forks envs', async ({ page }) => {
    // initialize any env
    await runDemo(page, 'text_fork_part1', { env: env });
    await expect(
      page.locator('.layout .react-grid-item').first()
    ).toContainText('This text will change. Fork to the rescue!');

    // fork the env at this point
    await page.locator(envbutton).click();
    const forkInput = page.locator(envmodal + 'input[type="text"]');
    const currentEnvName = await forkInput.inputValue();
    await forkInput.fill(currentEnvName + '_fork');
    await page.locator('button', { hasText: 'fork' }).click();
    await page.locator(envmodal).press('Escape');

    // apply a change to the same env
    await runDemo(page, 'text_fork_part2', { env: env });
    await expect(
      page.locator('.layout .react-grid-item').first()
    ).toContainText('Changed text.');

    // create a second fork for batch delete testing
    await page.locator(envbutton).click();
    await page.locator(envmodal + 'input[type="text"]').fill(env + '_fork2');
    await page.locator('button', { hasText: 'fork' }).click();
    await page.locator(envmodal).press('Escape');

    // create a third fork for filtered Select All testing
    await page.locator(envbutton).click();
    await page.locator(envmodal + 'input[type="text"]').fill(env + '_fork3');
    await page.locator('button', { hasText: 'fork' }).click();
    await page.locator(envmodal).press('Escape');

    // check if fork is still the old one
    await closeEnvs(page);
    await openEnv(page, env + '_fork');
    await expect(
      page.locator('.layout .react-grid-item').first()
    ).toContainText('This text will change. Fork to the rescue!');

    // check again original just to be sure
    await closeEnvs(page);
    await openEnv(page, env);
    await expect(
      page.locator('.layout .react-grid-item').first()
    ).toContainText('Changed text.');
  });

  test('Delete shows the list and keeps selections across filters', async ({
    page,
  }) => {
    await page.locator(envbutton).click();

    await page.getByRole('button', { name: 'Delete', exact: true }).click();

    await expect(page.locator(envselectpanel)).toBeVisible();
    await expect(
      page.getByRole('checkbox', { name: /main.*protected/i })
    ).toBeDisabled();
    const filterInput = page.getByLabel('Filter environments');

    // a pick made under one filter survives a different filter
    await filterInput.fill(env + '_fork2');
    await page
      .locator(envmodal + `input[type="checkbox"][value="${env}_fork2"]`)
      .check();
    await filterInput.fill(env + '_fork3');
    await expect(
      page.locator(envmodal + `input[type="checkbox"][value="${env}_fork2"]`)
    ).toHaveCount(0);
    await page
      .locator(envmodal + `input[type="checkbox"][value="${env}_fork3"]`)
      .check();
    await expect(page.locator(envselectpanel)).toContainText('2 selected');
    await expect(page.locator(envselectpanel)).toContainText(
      '1 hidden by the filter'
    );

    await page.setViewportSize({ width: 360, height: 640 });
    await expect(
      page.getByRole('button', { name: 'Delete Selected' })
    ).toBeInViewport();
    expect(
      await page
        .locator(envmodal)
        .evaluate((el) => el.scrollWidth <= el.clientWidth)
    ).toBe(true);

    // arrow keys step through Select All as well as the options
    await filterInput.press('ArrowDown');
    await expect(page.getByLabel('Select All')).toBeFocused();
    await page.keyboard.press('ArrowDown');
    await expect(
      page.locator(envmodal + `input[type="checkbox"][value="${env}_fork3"]`)
    ).toBeFocused();
    await page.keyboard.press('ArrowUp');
    await expect(page.getByLabel('Select All')).toBeFocused();

    await page.locator(envmodal).press('Escape');
    await expect(page.locator(envmodal)).toHaveCount(0);
  });

  test('Remove Env', async ({ page }) => {
    // filter to one environment and delete it individually
    await page.locator(envbutton).click();
    await page.getByRole('button', { name: 'Delete', exact: true }).click();
    const filterInput = page.getByLabel('Filter environments');
    await filterInput.fill(env + '_fork2');
    await expect(
      page.locator(envmodal + `input[type="checkbox"][value="${env}_fork2"]`)
    ).toBeVisible();
    await expect(
      page.locator(envmodal + `input[type="checkbox"][value="${env}_fork"]`)
    ).toHaveCount(0);
    await page
      .locator(envmodal + `input[type="checkbox"][value="${env}_fork2"]`)
      .check();
    await page.locator('button', { hasText: 'Delete Selected' }).click();
    await expect(page.locator(envmodal)).toBeVisible();
    await expect(
      page.locator('.visdom-toast-success', {
        hasText: `Successfully deleted environment "${env}_fork2".`,
      })
    ).toBeVisible();

    // Select env before filtering to verify it remains checked across filter
    // operations.
    await filterInput.fill('');
    await page
      .locator(envmodal + `input[type="checkbox"][value="${env}"]`)
      .check();

    // Select All applies only to the remaining filtered environments
    await filterInput.fill(env + '_fork');
    await page.getByLabel('Select All').check();
    await expect(
      page.locator(envmodal + `input[type="checkbox"][value="${env}_fork"]`)
    ).toBeChecked();
    await expect(
      page.locator(envmodal + `input[type="checkbox"][value="${env}_fork3"]`)
    ).toBeChecked();
    await expect(
      page.locator(envmodal + `input[type="checkbox"][value="${env}"]`)
    ).toHaveCount(0);

    // Unchecking Select All deselects only the visible filtered environments
    await page.getByLabel('Select All').uncheck();
    await expect(
      page.locator(envmodal + `input[type="checkbox"][value="${env}_fork"]`)
    ).not.toBeChecked();
    await expect(
      page.locator(envmodal + `input[type="checkbox"][value="${env}_fork3"]`)
    ).not.toBeChecked();

    // Filter back to env and assert its checkbox remains checked
    await filterInput.fill(env);
    await expect(
      page.locator(envmodal + `input[type="checkbox"][value="${env}"]`)
    ).toBeChecked();
    await page
      .locator(envmodal + `input[type="checkbox"][value="${env}"]`)
      .uncheck();

    // Verify selections persist across filter changes
    await page
      .locator(envmodal + `input[type="checkbox"][value="${env}_fork"]`)
      .check();
    await filterInput.fill(env + '_fork3');
    await page.getByLabel('Select All').check();
    await expect(
      page.locator(envmodal + `input[type="checkbox"][value="${env}_fork3"]`)
    ).toBeChecked();
    await filterInput.fill('');
    await expect(
      page.locator(envmodal + `input[type="checkbox"][value="${env}_fork"]`)
    ).toBeChecked();
    await expect(
      page.locator(envmodal + `input[type="checkbox"][value="${env}_fork3"]`)
    ).toBeChecked();
    await expect(
      page.locator(envmodal + `input[type="checkbox"][value="${env}"]`)
    ).not.toBeChecked();

    await page.locator('button', { hasText: 'Delete Selected' }).click();
    await expect(page.locator(envmodal)).toBeVisible();
    await expect(
      page.locator('.visdom-toast-success', {
        hasText: 'Successfully deleted 2 environments.',
      })
    ).toBeVisible();

    // deleting the active environment falls back to main without closing
    await filterInput.fill(env);
    const activeEnvCheckbox = page.locator(
      envmodal + `input[type="checkbox"][value="${env}"]`
    );
    await expect(activeEnvCheckbox).toBeVisible();
    await activeEnvCheckbox.check();
    await page.locator('button', { hasText: 'Delete Selected' }).click();
    await expect(page.locator(envmodal)).toBeVisible();
    await expect(page.getByLabel('Environment name')).toHaveValue('main');
    await expect(
      page.locator('.visdom-toast-success', {
        hasText: `Successfully deleted environment "${env}".`,
      })
    ).toBeVisible();

    await page.locator(envmodal).press('Escape');
    await expect(page.locator(envmodal)).toHaveCount(0);

    await page.locator('.rc-tree-select').click();
    await expandAllEnvGroups(page);
    const tree = page.locator('.rc-tree-select-tree');
    await expect(tree.locator('span[title="main"]')).toBeVisible({
      timeout: 5000,
    });
    await expect(tree.locator(`span[title="${env}"]`)).toHaveCount(0, {
      timeout: 5000,
    });
    await expect(tree.locator(`span[title="${env}_fork"]`)).toHaveCount(0, {
      timeout: 5000,
    });
    await expect(tree.locator(`span[title="${env}_fork2"]`)).toHaveCount(0, {
      timeout: 5000,
    });
    await expect(tree.locator(`span[title="${env}_fork3"]`)).toHaveCount(0, {
      timeout: 5000,
    });
    await closeEnvDropdown(page);
  });
});

test.describe.serial('Test View Modal', () => {
  let env;

  test.beforeEach(async ({ page }) => {
    await page.goto('/');
  });

  test('View Modal opens & closes', async ({ page }) => {
    await expect(page.locator(viewmodal)).toHaveCount(0);
    await expect(page.locator(viewbutton)).toBeEnabled();
    await page.locator(viewbutton).click();
    const dialog = page.locator(envmodal);
    await expect(dialog).toHaveAccessibleName('Manage Views');
    await expect(
      dialog.getByRole('navigation').getByRole('button').last()
    ).toHaveText('Views');
    await expect(
      page.locator(envmodal).getByRole('button', { name: 'Views' })
    ).toHaveAttribute('aria-current', 'page');
    await page.locator(viewmodal).press('Escape');
    await page.locator(envbutton).click();
    await expect(dialog).toHaveAccessibleName('Manage Environments');
    await expect(
      page.locator(envmodal).getByRole('button', { name: 'General' })
    ).toHaveAttribute('aria-current', 'page');
    await page.locator(envmodal).getByRole('button', { name: 'Views' }).click();
    await expect(page.locator(viewmodal)).toBeVisible();
    await page.locator(viewmodal).press('Escape');
    await expect(page.locator(viewmodal)).toHaveCount(0);
  });

  test('View Modal save view', async ({ page }) => {
    env = 'view_modal_' + Math.floor(Math.random() * 1e6);

    const paneCount = page.locator('.layout .react-grid-item');

    // initialize any env
    await runDemo(page, 'text_basic', { env: env, args: ['"Text Pane"'] });
    await expect(paneCount).toHaveCount(1);
    await runDemo(page, 'image_basic', { env: env, open: false });
    await expect(paneCount).toHaveCount(2);
    await runDemo(page, 'plot_line_basic', {
      env: env,
      open: false,
      args: ['"Line Plot"'],
    });
    await expect(paneCount).toHaveCount(3);
    await runDemo(page, 'plot_bar_basic', {
      env: env,
      open: false,
      args: ['"Bar Plot"'],
    });
    await expect(paneCount).toHaveCount(4);

    // save the view at this point
    await page.locator(viewbutton).click();
    await page.locator(viewmodal + '#view-name').fill('first');
    await page.locator(viewmodal).getByRole('button', { name: 'Fork' }).click();
    await page.locator(viewmodal).press('Escape');

    // capture the pane's position before dragging, so the post-drag check
    // doesn't depend on knowing/hardcoding its exact starting coordinates
    const textPane = paneByTitle(page, 'Text Pane');
    const initialTransform = await textPane.evaluate(
      (el) => getComputedStyle(el).transform
    );

    // apply a change to the same view
    await dragMouse(page, textPane.locator('.bar'), 1000, 300);
    // wait for the drag to actually reposition the pane before saving the
    // view, instead of guessing a fixed delay
    await expect(textPane).not.toHaveCSS('transform', initialTransform);

    // save the view at this point
    await page.locator(viewbutton).click();
    await page.locator(viewmodal + '#view-name').fill('second');
    await page.locator(viewmodal).getByRole('button', { name: 'Fork' }).click();
    await page.locator(viewmodal).press('Escape');

    // check first view positions
    await page.locator(viewselect + 'button#viewDropdown').click();
    await page.locator(viewselect + "a[href='#first']").click();
    await expect(paneByTitle(page, 'Text Pane')).toHaveCSS(
      'transform',
      'matrix(1, 0, 0, 1, 10, 10)'
    );
    await expect(paneByTitle(page, 'Random!')).toHaveCSS(
      'transform',
      'matrix(1, 0, 0, 1, 264, 10)'
    );
    await expect(paneByTitle(page, 'Line Plot')).toHaveCSS(
      'transform',
      'matrix(1, 0, 0, 1, 530, 10)'
    );
    await expect(paneByTitle(page, 'Bar Plot')).toHaveCSS(
      'transform',
      'matrix(1, 0, 0, 1, 10, 565)'
    );

    // check second view positions
    await page.locator(viewselect + 'button#viewDropdown').click();
    await page.locator(viewselect + "a[href='#second']").click();
    await expect(paneByTitle(page, 'Text Pane')).toHaveCSS(
      'transform',
      'matrix(1, 0, 0, 1, 657, 10)'
    );
    await expect(paneByTitle(page, 'Random!')).toHaveCSS(
      'transform',
      'matrix(1, 0, 0, 1, 10, 10)'
    );
    await expect(paneByTitle(page, 'Line Plot')).toHaveCSS(
      'transform',
      'matrix(1, 0, 0, 1, 276, 10)'
    );
    await expect(paneByTitle(page, 'Bar Plot')).toHaveCSS(
      'transform',
      'matrix(1, 0, 0, 1, 10, 565)'
    );

    // check first view positions
    await page.locator(viewselect + 'button#viewDropdown').click();
    await page.locator(viewselect + "a[href='#first']").click();
    await expect(paneByTitle(page, 'Text Pane')).toHaveCSS(
      'transform',
      'matrix(1, 0, 0, 1, 10, 10)'
    );
    await expect(paneByTitle(page, 'Random!')).toHaveCSS(
      'transform',
      'matrix(1, 0, 0, 1, 264, 10)'
    );
    await expect(paneByTitle(page, 'Line Plot')).toHaveCSS(
      'transform',
      'matrix(1, 0, 0, 1, 530, 10)'
    );
    await expect(paneByTitle(page, 'Bar Plot')).toHaveCSS(
      'transform',
      'matrix(1, 0, 0, 1, 10, 565)'
    );
  });

  test('Remove additional View again', async ({ page }) => {
    // the view select modal only lists the currently active env's views,
    // so switch back to the env from the previous test
    await closeEnvs(page);
    await openEnv(page, env);

    // delete view first and second
    await page.locator(viewbutton).click();
    const section = page.locator(viewmodal);
    const savedView = section.getByRole('combobox', { name: 'Saved view' });
    const remove = section.getByRole('button', { name: 'Delete view' });
    await savedView.selectOption('first');
    await remove.click();
    await expect(savedView.getByRole('option', { name: 'first' })).toHaveCount(
      0
    );
    await savedView.selectOption('second');
    await remove.click();
    await expect(savedView.getByRole('option')).toHaveCount(1);
    await expect(savedView).toHaveValue('current');
    await expect(remove).toBeDisabled();
    await section.press('Escape');
  });
});

test.describe('Saved view when the environment changes', () => {
  const currentView = viewselect + 'button#viewDropdown';
  let alpha;
  let beta;
  let forked;

  // open an env that has the view "myview" selected, next to an env without it
  test.beforeEach(async ({ page, request }) => {
    const prefix = 'view_switch_' + Math.floor(Math.random() * 1e6);
    alpha = prefix + '_alpha';
    beta = prefix + '_beta';
    forked = prefix + '_forked';

    async function createEnv(eid) {
      for (const title of ['one', 'two']) {
        const response = await request.post('/events', {
          data: {
            eid,
            win: title,
            opts: { title },
            data: [{ type: 'text', content: `${title} ${eid}` }],
          },
        });
        expect(response.ok()).toBe(true);
      }
    }

    await createEnv(alpha);
    await page.goto(`/env/${alpha}`);
    await expect(page.locator('.layout .react-grid-item')).toHaveCount(2);
    await expect(
      page.locator('.navbar-form .rc-tree-select-selection-item')
    ).toHaveAttribute('title', alpha);

    await createEnv(beta);
    await page
      .locator('.navbar-form .rc-tree-select')
      .first()
      .click({ position: { x: 5, y: 10 }, force: true });
    await expandAllEnvGroups(page);
    await expect(
      page.locator('.rc-tree-select-tree').getByText(beta, { exact: true })
    ).toBeVisible();
    await closeEnvDropdown(page);

    await page.locator(viewbutton).click();
    await page.locator(viewmodal + 'input').fill('myview');
    await page.locator(viewmodal + 'button', { hasText: 'fork' }).click();
    await page.locator(viewmodal).press('Escape');
    await expect(page.locator(currentView)).toHaveText('myview');
  });

  test.afterEach(async ({ request }) => {
    for (const eid of [alpha, beta, forked]) {
      await request.post('/delete_env', { data: { eid } });
    }
  });

  async function expectRepackKeepsPanes(page, eid) {
    await page.getByTitle('Repack', { exact: true }).click();
    await expect(page.locator('.visdom-title')).toBeVisible();
    await expect(page.locator('.layout .react-grid-item')).toHaveCount(2);
    await expect(page.getByText(`one ${eid}`, { exact: true })).toBeVisible();
    await expect(page.getByText(`two ${eid}`, { exact: true })).toBeVisible();
  }

  test('Switching env resets the selected view', async ({ page }) => {
    await page.getByTitle('Next Environment').click();
    await expect(page.getByText(`two ${beta}`, { exact: true })).toBeVisible();
    await expect(page.locator(currentView)).toHaveText('current');
    await expectRepackKeepsPanes(page, beta);
  });

  test('Forking env resets the selected view', async ({ page }) => {
    await page.locator(envbutton).click();
    await page.getByLabel('Environment name').fill(forked);
    await page.locator(envmodal + 'button', { hasText: 'fork' }).click();
    await page.locator(envmodal).press('Escape');
    await expect(
      page.locator(`.rc-tree-select [title="${forked}"]`)
    ).toBeVisible();
    await expect(
      page.locator(`.rc-tree-select [title="${alpha}"]`)
    ).toHaveCount(0);
    await expect(page.locator(currentView)).toHaveText('current');
    await expectRepackKeepsPanes(page, alpha);
  });

  test('Remote view deletion resets the selected view without crashing', async ({
    page,
    context,
  }) => {
    const pageErrors = [];
    page.on('pageerror', (err) => pageErrors.push(err));
    const peer = await context.newPage();
    peer.on('pageerror', (err) => pageErrors.push(err));
    try {
      await peer.goto(`/env/${alpha}`);
      await expect(peer.locator('.layout .react-grid-item')).toHaveCount(2);

      // select the view created by `beforeEach` in the second tab
      await peer.locator(currentView).click();
      await peer.locator(viewselect + "a[href='#myview']").click();
      await expect(peer.locator(currentView)).toHaveText('myview');

      // delete the view from the first tab
      await page.locator(viewbutton).click();
      const section = page.locator(viewmodal);
      const savedView = section.getByRole('combobox', { name: 'Saved view' });
      await savedView.selectOption('myview');
      await section.getByRole('button', { name: 'Delete view' }).click();
      await expect(savedView).toHaveValue('current');
      await section.press('Escape');

      // second tab must fall back to the default view, remove the deleted
      // option, and repack cleanly
      await expect(peer.locator(currentView)).toHaveText('current');
      await peer.locator(currentView).click();
      await expect(peer.locator(viewselect + "a[href='#myview']")).toHaveCount(
        0
      );
      await expect(peer.locator(viewselect + "a[href='#current']")).toHaveCount(
        1
      );
      await peer.keyboard.press('Escape');
      await expectRepackKeepsPanes(peer, alpha);
      expect(pageErrors).toEqual([]);
    } finally {
      await peer.close();
    }
  });

  test('Rapid consecutive saves preserve selection when first response arrives', async ({
    page,
    context,
  }, testInfo) => {
    const isPolling = testInfo.config.metadata.transport === 'polling';
    const pageErrors = [];
    page.on('pageerror', (err) => pageErrors.push(err));
    const tab = await context.newPage();
    tab.on('pageerror', (err) => pageErrors.push(err));

    // Classify server layout_update messages for `alpha` so we can hold the
    // first save's response until after the second save is selected.
    const classifyLayoutUpdate = (raw) => {
      if (typeof raw !== 'string') return null;
      let msg;
      try {
        msg = JSON.parse(raw);
      } catch (_err) {
        return null;
      }
      if (msg.command !== 'layout_update' || !msg.data) return null;
      let layouts;
      try {
        layouts = JSON.parse(msg.data);
      } catch (_err) {
        return null;
      }
      const envLayouts = layouts[alpha];
      if (!envLayouts) return null;
      const hasFirst = Object.prototype.hasOwnProperty.call(
        envLayouts,
        'first'
      );
      const hasSecond = Object.prototype.hasOwnProperty.call(
        envLayouts,
        'second'
      );
      if (hasFirst && !hasSecond) return 'first';
      if (hasFirst && hasSecond) return 'second';
      return null;
    };

    const deferred = () => {
      let resolve;
      const promise = new Promise((r) => {
        resolve = r;
      });
      return { promise, resolve };
    };

    const firstCaptured = deferred();
    const secondCaptured = deferred();
    const firstDelivered = deferred();
    const secondDelivered = deferred();
    let heldFirst = null;
    let heldSecond = null;
    let firstReleased = false;
    let secondReleased = false;
    let wsServer = null;
    let wsClient = null;
    const pollQueue = [];

    const handleServerMessage = (raw, deliverNow) => {
      const kind = classifyLayoutUpdate(raw);
      if (kind === 'first' && !firstReleased) {
        heldFirst = raw;
        firstCaptured.resolve();
        return false;
      }
      if (kind === 'second' && !secondReleased) {
        heldSecond = raw;
        secondCaptured.resolve();
        return false;
      }
      if (deliverNow) deliverNow(raw);
      return true;
    };

    const saveView = async (name) => {
      await tab.locator(viewbutton).click();
      await tab.locator(viewmodal + '#view-name').fill(name);
      await tab
        .locator(viewmodal)
        .getByRole('button', { name: 'Fork' })
        .click();
      await tab.locator(viewmodal).press('Escape');
      await expect(tab.locator(currentView)).toHaveText(name);
    };

    const waitForReactFlush = async () => {
      await tab.evaluate(
        () =>
          new Promise((resolve) =>
            requestAnimationFrame(() => requestAnimationFrame(resolve))
          )
      );
    };

    try {
      if (isPolling) {
        await tab.route('**/socket_wrap', async (route) => {
          const req = route.request();
          if (req.method() !== 'POST') {
            await route.continue();
            return;
          }
          const postData = req.postDataJSON();
          if (!postData || postData.message_type !== 'query') {
            await route.continue();
            return;
          }
          const response = await route.fetch();
          const body = await response.json();
          if (body.success && Array.isArray(body.messages)) {
            const kept = [];
            for (const raw of body.messages) {
              if (handleServerMessage(raw)) {
                kept.push(raw);
              }
            }
            let deliveredFirstNow = false;
            let deliveredSecondNow = false;
            const queued = pollQueue.map((entry) => entry.raw);
            for (const entry of pollQueue) {
              if (entry.kind === 'first') deliveredFirstNow = true;
              if (entry.kind === 'second') deliveredSecondNow = true;
            }
            pollQueue.length = 0;
            body.messages = kept.concat(queued);
            await route.fulfill({ response, json: body });
            if (deliveredFirstNow) firstDelivered.resolve();
            if (deliveredSecondNow) secondDelivered.resolve();
            return;
          }
          await route.fulfill({ response, json: body });
        });
      } else {
        await tab.routeWebSocket('**/socket', (ws) => {
          wsClient = ws;
          wsServer = ws.connectToServer();
          ws.onMessage((msg) => wsServer.send(msg));
          wsServer.onMessage((msg) => {
            handleServerMessage(msg, (out) => ws.send(out));
          });
        });
      }

      await tab.goto(`/env/${alpha}`);
      await expect(tab.locator('.layout .react-grid-item')).toHaveCount(2);
      await tab.locator(currentView).click();
      await expect(tab.locator(viewselect + "a[href='#myview']")).toHaveCount(
        1
      );
      await tab.keyboard.press('Escape');

      // save `first` and hold its broadcast until after `second` is saved
      await saveView('first');
      await firstCaptured.promise;

      await saveView('second');
      await secondCaptured.promise;

      // deliver the stale `first`-only update first
      firstReleased = true;
      if (isPolling) {
        pollQueue.push({ kind: 'first', raw: heldFirst });
      } else {
        wsClient.send(heldFirst);
        firstDelivered.resolve();
      }
      await firstDelivered.promise;
      await waitForReactFlush();

      await expect(tab.locator(currentView)).toHaveText('second');
      await tab.locator(currentView).click();
      await expect(tab.locator(viewselect + "a[href='#first']")).toHaveCount(1);
      await expect(tab.locator(viewselect + "a[href='#second']")).toHaveCount(
        1
      );
      await tab.keyboard.press('Escape');
      await expectRepackKeepsPanes(tab, alpha);
      await expect(tab.locator(currentView)).toHaveText('second');

      // now deliver the `second` update so pending state clears
      secondReleased = true;
      if (isPolling) {
        pollQueue.push({ kind: 'second', raw: heldSecond });
      } else {
        wsClient.send(heldSecond);
        secondDelivered.resolve();
      }
      await secondDelivered.promise;
      await waitForReactFlush();

      await expect(tab.locator(currentView)).toHaveText('second');
      await tab.locator(currentView).click();
      await expect(tab.locator(viewselect + "a[href='#first']")).toHaveCount(1);
      await expect(tab.locator(viewselect + "a[href='#second']")).toHaveCount(
        1
      );
      await tab.keyboard.press('Escape');

      // after confirmation, deleting `second` remotely must still reset `tab`
      await page.locator(viewbutton).click();
      const section = page.locator(viewmodal);
      const savedView = section.getByRole('combobox', { name: 'Saved view' });
      await expect(
        savedView.getByRole('option', { name: 'second' })
      ).toHaveCount(1);
      await savedView.selectOption('second');
      await section.getByRole('button', { name: 'Delete view' }).click();
      await section.press('Escape');

      await expect(tab.locator(currentView)).toHaveText('current');
      await tab.locator(currentView).click();
      await expect(tab.locator(viewselect + "a[href='#second']")).toHaveCount(
        0
      );
      await tab.keyboard.press('Escape');
      expect(pageErrors).toEqual([]);
    } finally {
      await tab.close();
    }
  });

  test('Older same-name echo does not overwrite newer pending layout', async ({
    context,
  }, testInfo) => {
    const isPolling = testInfo.config.metadata.transport === 'polling';
    const pageErrors = [];
    const tab = await context.newPage();
    tab.on('pageerror', (err) => pageErrors.push(err));

    const deferred = () => {
      let resolve;
      const promise = new Promise((r) => {
        resolve = r;
      });
      return { promise, resolve };
    };

    const firstCaptured = deferred();
    const secondCaptured = deferred();
    const firstDelivered = deferred();
    const secondDelivered = deferred();
    let firstSig = null;
    let heldFirst = null;
    let heldSecond = null;
    let firstReleased = false;
    let secondReleased = false;
    let wsClient = null;
    let wsServer = null;
    const pollQueue = [];

    const readOverwriteSig = (raw) => {
      if (typeof raw !== 'string') return null;
      let msg;
      try {
        msg = JSON.parse(raw);
      } catch (_err) {
        return null;
      }
      if (msg.command !== 'layout_update' || !msg.data) return null;
      let layouts;
      try {
        layouts = JSON.parse(msg.data);
      } catch (_err) {
        return null;
      }
      const entry = layouts[alpha]?.overwrite_test;
      return entry ? JSON.stringify(entry) : null;
    };

    const handleServerMessage = (raw, deliverNow) => {
      const sig = readOverwriteSig(raw);
      if (sig !== null) {
        if (!firstReleased && firstSig === null) {
          firstSig = sig;
          heldFirst = raw;
          firstCaptured.resolve();
          return false;
        }
        if (!firstReleased && sig === firstSig) {
          heldFirst = raw;
          return false;
        }
        if (!secondReleased && sig !== firstSig) {
          heldSecond = raw;
          secondCaptured.resolve();
          return false;
        }
      }
      if (deliverNow) deliverNow(raw);
      return true;
    };

    const saveView = async (name) => {
      await tab.locator(viewbutton).click();
      await tab.locator(viewmodal + '#view-name').fill(name);
      const saveBtn = tab
        .locator(viewmodal)
        .getByRole('button', { name: /^(Fork|Save)$/ });
      await saveBtn.click();
      await tab.locator(viewmodal).press('Escape');
      await expect(tab.locator(currentView)).toHaveText(name);
    };

    const waitForReactFlush = async () => {
      await tab.evaluate(
        () =>
          new Promise((resolve) =>
            requestAnimationFrame(() => requestAnimationFrame(resolve))
          )
      );
    };

    try {
      if (isPolling) {
        await tab.route('**/socket_wrap', async (route) => {
          const req = route.request();
          if (req.method() !== 'POST') {
            await route.continue();
            return;
          }
          const postData = req.postDataJSON();
          if (!postData || postData.message_type !== 'query') {
            await route.continue();
            return;
          }
          const response = await route.fetch();
          const body = await response.json();
          if (body.success && Array.isArray(body.messages)) {
            const kept = [];
            for (const raw of body.messages) {
              if (handleServerMessage(raw)) {
                kept.push(raw);
              }
            }
            let deliveredFirstNow = false;
            let deliveredSecondNow = false;
            const queued = pollQueue.map((entry) => entry.raw);
            for (const entry of pollQueue) {
              if (entry.kind === 'first') deliveredFirstNow = true;
              if (entry.kind === 'second') deliveredSecondNow = true;
            }
            pollQueue.length = 0;
            body.messages = kept.concat(queued);
            await route.fulfill({ response, json: body });
            if (deliveredFirstNow) firstDelivered.resolve();
            if (deliveredSecondNow) secondDelivered.resolve();
            return;
          }
          await route.fulfill({ response, json: body });
        });
      } else {
        await tab.routeWebSocket('**/socket', (ws) => {
          wsClient = ws;
          wsServer = ws.connectToServer();
          ws.onMessage((msg) => wsServer.send(msg));
          wsServer.onMessage((msg) => {
            handleServerMessage(msg, (out) => ws.send(out));
          });
        });
      }

      await tab.goto(`/env/${alpha}`);
      await expect(tab.locator('.layout .react-grid-item')).toHaveCount(2);

      // Save layout X under `overwrite_test` and hold its echo.
      await saveView('overwrite_test');
      await firstCaptured.promise;

      // Reorder panes so layout Y differs from layout X, then overwrite.
      const paneOne = paneByTitle(tab, 'one');
      const initialTransform = await paneOne.evaluate(
        (el) => getComputedStyle(el).transform
      );
      await dragMouse(tab, paneOne.locator('.bar'), 1000, 300);
      await expect(paneOne).not.toHaveCSS('transform', initialTransform);

      await saveView('overwrite_test');
      await secondCaptured.promise;

      // Deliver the stale layout X echo first; layout Y must remain active.
      firstReleased = true;
      if (isPolling) {
        pollQueue.push({ kind: 'first', raw: heldFirst });
      } else {
        wsClient.send(heldFirst);
        firstDelivered.resolve();
      }
      await firstDelivered.promise;
      await waitForReactFlush();

      await expect(tab.locator(currentView)).toHaveText('overwrite_test');
      await tab.getByTitle('Repack', { exact: true }).click();
      await expect(paneOne).not.toHaveCSS('transform', initialTransform);

      // Deliver layout Y echo so pending state clears cleanly.
      secondReleased = true;
      if (isPolling) {
        pollQueue.push({ kind: 'second', raw: heldSecond });
      } else {
        wsClient.send(heldSecond);
        secondDelivered.resolve();
      }
      await secondDelivered.promise;
      await waitForReactFlush();

      await expect(tab.locator(currentView)).toHaveText('overwrite_test');
      await tab.getByTitle('Repack', { exact: true }).click();
      await expect(paneOne).not.toHaveCSS('transform', initialTransform);
      expect(pageErrors).toEqual([]);
    } finally {
      await tab.close();
    }
  });
});
