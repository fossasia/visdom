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

  test('Default layout current cannot be deleted when another view exists', async ({
    page,
  }) => {
    const testEnv = 'view_modal_default_' + Math.floor(Math.random() * 1e6);
    await runDemo(page, 'text_basic', { env: testEnv, args: ['"Text Pane"'] });
    await expect(page.locator('.layout .react-grid-item')).toHaveCount(1);

    // create another saved layout
    await page.locator(viewbutton).click();
    const section = page.locator(viewmodal);
    const savedView = section.getByRole('combobox', { name: 'Saved view' });
    const remove = section.getByRole('button', { name: 'Delete view' });
    await page.locator(viewmodal + '#view-name').fill('saved_view');
    await section.getByRole('button', { name: 'Fork' }).click();
    await expect(
      savedView.getByRole('option', { name: 'saved_view' })
    ).toHaveCount(1);

    // selecting 'current' disables Delete view; selecting 'saved_view' enables it
    await savedView.selectOption('current');
    await expect(remove).toBeDisabled();

    await savedView.selectOption('saved_view');
    await expect(remove).toBeEnabled();

    // confirm 'current' remains available
    await expect(
      savedView.getByRole('option', { name: 'current' })
    ).toHaveCount(1);
    await section.press('Escape');
  });

  test('Restores default layout current when missing from saved layouts', async ({
    page,
  }) => {
    const testEnv = 'view_modal_restore_' + Math.floor(Math.random() * 1e6);
    await runDemo(page, 'text_basic', { env: testEnv, args: ['"Text Pane"'] });
    await expect(page.locator('.layout .react-grid-item')).toHaveCount(1);

    const readServerLayouts = async () => {
      return await page.evaluate(async () => {
        return await new Promise((resolve, reject) => {
          const ws = new WebSocket(`ws://${window.location.host}/socket`);
          ws.onmessage = (ev) => {
            const msg = JSON.parse(ev.data);
            if (msg.command === 'layout_update') {
              ws.close();
              resolve(msg.data || '');
            }
          };
          ws.onerror = reject;
        });
      });
    };

    const saveServerLayouts = async (rawLayouts) => {
      await page.evaluate(async (payload) => {
        await new Promise((resolve, reject) => {
          const ws = new WebSocket(`ws://${window.location.host}/socket`);
          let sent = false;
          ws.onopen = () => {
            sent = true;
            ws.send(
              JSON.stringify({
                cmd: 'save_layouts',
                data: payload,
              })
            );
          };
          ws.onmessage = (ev) => {
            if (!sent) {
              return;
            }
            const msg = JSON.parse(ev.data);
            // broadcast_layouts runs after await save_layouts_off_loop(self)
            if (msg.command === 'layout_update' && msg.data === payload) {
              ws.close();
              resolve();
            }
          };
          ws.onerror = reject;
        });
      }, rawLayouts);
    };

    // Capture the existing server layouts so we preserve unrelated envs and
    // can restore the original state in finally even if an assertion fails
    const originalLayoutsRaw = await readServerLayouts();
    const originalLayouts = originalLayoutsRaw
      ? JSON.parse(originalLayoutsRaw)
      : {};
    const unrelatedSavedViewFixture = { pane_1: [0, 10, 12] };

    try {
      // Push a saved layout snapshot with 'current' missing for testEnv
      // and an explicit main.unrelated_saved_view fixture, while preserving
      // all other environments and layouts
      const updated = {
        ...originalLayouts,
        main: {
          ...(originalLayouts.main || {}),
          unrelated_saved_view: unrelatedSavedViewFixture,
        },
        [testEnv]: {
          saved_view: {},
        },
      };
      await saveServerLayouts(JSON.stringify(updated));

      // Reload and reopen the environment so layouts are loaded from server
      await page.reload();
      await closeEnvs(page);
      await openEnv(page, testEnv);

      // Both 'current' and 'saved_view' should be available in the view section
      await page.locator(viewbutton).click();
      const section = page.locator(viewmodal);
      const savedView = section.getByRole('combobox', { name: 'Saved view' });
      const remove = section.getByRole('button', { name: 'Delete view' });
      await expect(
        savedView.getByRole('option', { name: 'current' })
      ).toHaveCount(1);
      await expect(
        savedView.getByRole('option', { name: 'saved_view' })
      ).toHaveCount(1);

      // 'current' cannot be deleted, while 'saved_view' can be deleted
      await savedView.selectOption('current');
      await expect(remove).toBeDisabled();

      await savedView.selectOption('saved_view');
      await expect(remove).toBeEnabled();
      await remove.click();

      await expect(
        savedView.getByRole('option', { name: 'saved_view' })
      ).toHaveCount(0);
      await expect(
        savedView.getByRole('option', { name: 'current' })
      ).toHaveCount(1);
      await section.press('Escape');

      // Verify persisted server state still retains main.unrelated_saved_view
      await page.reload();
      const persistedAfterDeleteRaw = await readServerLayouts();
      const persistedAfterDelete = persistedAfterDeleteRaw
        ? JSON.parse(persistedAfterDeleteRaw)
        : {};
      expect(persistedAfterDelete.main?.unrelated_saved_view).toEqual(
        unrelatedSavedViewFixture
      );
    } finally {
      await saveServerLayouts(originalLayoutsRaw);
    }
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

  function createDeferred() {
    let resolve;
    const promise = new Promise((r) => {
      resolve = r;
    });
    return { promise, resolve };
  }

  async function waitForReactFlush(targetPage) {
    await targetPage.evaluate(
      () =>
        new Promise((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(resolve))
        )
    );
  }

  async function saveViewInTab(targetPage, name) {
    await targetPage.locator(viewbutton).click();
    await targetPage.locator(viewmodal + '#view-name').fill(name);
    await targetPage
      .locator(viewmodal)
      .getByRole('button', { name: /^(Fork|Save)$/ })
      .click();
    await targetPage.locator(viewmodal).press('Escape');
    await expect(targetPage.locator(currentView)).toHaveText(name);
  }

  async function interceptLayoutUpdates(tab, isPolling, onServerMessage) {
    let wsClient = null;
    let wsServer = null;
    const pollQueue = [];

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
        let response;
        try {
          response = await route.fetch();
        } catch (_err) {
          // Request aborted while closing the tab during teardown.
          return;
        }
        const body = await response.json();
        if (body.success && Array.isArray(body.messages)) {
          const kept = [];
          for (const raw of body.messages) {
            if (onServerMessage(raw)) {
              kept.push(raw);
            }
          }
          const delivered = pollQueue.splice(0);
          body.messages = kept.concat(delivered.map((entry) => entry.raw));
          try {
            await route.fulfill({ response, json: body });
          } catch (_err) {
            return;
          }
          delivered.forEach((entry) => entry.onDelivered());
          return;
        }
        try {
          await route.fulfill({ response, json: body });
        } catch (_err) {
          return;
        }
      });
    } else {
      await tab.routeWebSocket('**/socket', (ws) => {
        wsClient = ws;
        wsServer = ws.connectToServer();
        ws.onMessage((msg) => wsServer.send(msg));
        wsServer.onMessage((msg) => {
          onServerMessage(msg, (out) => ws.send(out));
        });
      });
    }

    return {
      deliver(raw) {
        const delivered = createDeferred();
        if (isPolling) {
          pollQueue.push({ raw, onDelivered: delivered.resolve });
        } else {
          wsClient.send(raw);
          delivered.resolve();
        }
        return delivered.promise;
      },
      async cleanup() {
        await tab.unrouteAll({ behavior: 'ignoreErrors' });
      },
    };
  }

  function parseLayoutUpdateForEnv(raw, envID) {
    if (typeof raw !== 'string') return null;
    let msg;
    try {
      msg = JSON.parse(raw);
    } catch (_err) {
      return null;
    }
    if (msg.command !== 'layout_update' || !msg.data) return null;
    try {
      return JSON.parse(msg.data)[envID] || null;
    } catch (_err) {
      return null;
    }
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

    const firstCaptured = createDeferred();
    const secondCaptured = createDeferred();
    let heldFirst = null;
    let heldSecond = null;
    let firstReleased = false;
    let secondReleased = false;

    const interceptor = await interceptLayoutUpdates(
      tab,
      isPolling,
      (raw, deliverNow) => {
        const envLayouts = parseLayoutUpdateForEnv(raw, alpha);
        if (envLayouts) {
          const hasFirst = Object.prototype.hasOwnProperty.call(
            envLayouts,
            'first'
          );
          const hasSecond = Object.prototype.hasOwnProperty.call(
            envLayouts,
            'second'
          );
          if (hasFirst && !hasSecond && !firstReleased) {
            heldFirst = raw;
            firstCaptured.resolve();
            return false;
          }
          if (hasFirst && hasSecond && !secondReleased) {
            heldSecond = raw;
            secondCaptured.resolve();
            return false;
          }
        }
        if (deliverNow) deliverNow(raw);
        return true;
      }
    );

    try {
      await tab.goto(`/env/${alpha}`);
      await expect(tab.locator('.layout .react-grid-item')).toHaveCount(2);
      await tab.locator(currentView).click();
      await expect(tab.locator(viewselect + "a[href='#myview']")).toHaveCount(
        1
      );
      await tab.keyboard.press('Escape');

      // save `first` and hold its broadcast until after `second` is saved
      await saveViewInTab(tab, 'first');
      await firstCaptured.promise;

      await saveViewInTab(tab, 'second');
      await secondCaptured.promise;

      // deliver the stale `first`-only update first
      firstReleased = true;
      await interceptor.deliver(heldFirst);
      await waitForReactFlush(tab);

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
      await interceptor.deliver(heldSecond);
      await waitForReactFlush(tab);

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
      await interceptor.cleanup();
      await tab.close();
    }
  });

  test('Older same-name echo does not overwrite newer pending layout', async ({
    page,
    context,
  }, testInfo) => {
    const isPolling = testInfo.config.metadata.transport === 'polling';
    const pageErrors = [];
    page.on('pageerror', (err) => pageErrors.push(err));
    const tab = await context.newPage();
    tab.on('pageerror', (err) => pageErrors.push(err));

    const firstCaptured = createDeferred();
    const secondCaptured = createDeferred();
    let firstSig = null;
    let heldFirst = null;
    let heldSecond = null;
    let firstReleased = false;
    let secondReleased = false;

    const interceptor = await interceptLayoutUpdates(
      tab,
      isPolling,
      (raw, deliverNow) => {
        const entry = parseLayoutUpdateForEnv(raw, alpha)?.overwrite_test;
        if (entry) {
          const sig = JSON.stringify(entry);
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
      }
    );

    try {
      await tab.goto(`/env/${alpha}`);
      await expect(tab.locator('.layout .react-grid-item')).toHaveCount(2);
      // Wait until beforeEach's `myview` save has reached the server.
      await tab.locator(currentView).click();
      await expect(tab.locator(viewselect + "a[href='#myview']")).toHaveCount(
        1
      );
      await tab.keyboard.press('Escape');

      // Save layout X under `overwrite_test` and hold its echo.
      await saveViewInTab(tab, 'overwrite_test');
      await firstCaptured.promise;

      // Reorder panes so layout Y differs from layout X, then overwrite.
      const paneOne = paneByTitle(tab, 'one');
      const paneTwo = paneByTitle(tab, 'two');
      const firstSlotTransform = await paneOne.evaluate(
        (el) => getComputedStyle(el).transform
      );
      const secondSlotTransform = await paneTwo.evaluate(
        (el) => getComputedStyle(el).transform
      );
      await dragMouse(tab, paneOne.locator('.bar'), 1000, 300);
      await expect(paneOne).not.toHaveCSS('transform', firstSlotTransform);

      await saveViewInTab(tab, 'overwrite_test');
      await secondCaptured.promise;

      // Deliver the stale layout X echo first; exact layout Y order must remain active.
      firstReleased = true;
      await interceptor.deliver(heldFirst);
      await waitForReactFlush(tab);

      await expect(tab.locator(currentView)).toHaveText('overwrite_test');
      await tab.getByTitle('Repack', { exact: true }).click();
      await expect(paneTwo).toHaveCSS('transform', firstSlotTransform);
      await expect(paneOne).toHaveCSS('transform', secondSlotTransform);

      // Deliver layout Y echo so pending state clears cleanly.
      secondReleased = true;
      await interceptor.deliver(heldSecond);
      await waitForReactFlush(tab);

      await expect(tab.locator(currentView)).toHaveText('overwrite_test');
      await tab.getByTitle('Repack', { exact: true }).click();
      await expect(paneTwo).toHaveCSS('transform', firstSlotTransform);
      await expect(paneOne).toHaveCSS('transform', secondSlotTransform);
      expect(pageErrors).toEqual([]);
    } finally {
      await interceptor.cleanup();
      await tab.close();
    }
  });

  test('Failed layout save leaves view list and selection unchanged', async ({
    page,
  }, testInfo) => {
    const isPolling = testInfo.config.metadata.transport === 'polling';
    if (isPolling) {
      test.skip(true, 'Synchronous send failure only occurs on WebSocket');
    }
    const pageErrors = [];
    page.on('pageerror', (err) => pageErrors.push(err));

    await page.evaluate(() => {
      const origSend = WebSocket.prototype.send;
      WebSocket.prototype.send = function (data) {
        if (typeof data === 'string' && data.includes('"save_layouts"')) {
          WebSocket.prototype.send = origSend;
          throw new Error('simulated send failure');
        }
        return origSend.call(this, data);
      };
    });

    await page.locator(viewbutton).click();
    await page.locator(viewmodal + '#view-name').fill('unsent');
    await page.locator(viewmodal).getByRole('button', { name: 'Fork' }).click();

    await expect(
      page.locator('.visdom-toast-error', {
        hasText:
          'Unable to save view because the server connection is unavailable.',
      })
    ).toBeVisible();
    await page.locator(viewmodal).press('Escape');
    await expect(page.locator(currentView)).toHaveText('myview');
    await page.locator(currentView).click();
    await expect(page.locator(viewselect + "a[href='#unsent']")).toHaveCount(0);
    await expect(page.locator(viewselect + "a[href='#myview']")).toHaveCount(1);
    await page.keyboard.press('Escape');
    expect(pageErrors).toEqual([]);
  });

  test('Repeated same-name X -> Y -> X echoes preserve newest pending layout', async ({
    page,
    context,
  }, testInfo) => {
    const isPolling = testInfo.config.metadata.transport === 'polling';
    const pageErrors = [];
    page.on('pageerror', (err) => pageErrors.push(err));
    const tab = await context.newPage();
    tab.on('pageerror', (err) => pageErrors.push(err));

    const firstCaptured = createDeferred();
    const secondCaptured = createDeferred();
    const thirdCaptured = createDeferred();
    const otherCaptured = createDeferred();
    let firstSig = null;
    let secondSig = null;
    let heldFirst = null;
    let heldSecond = null;
    let heldThird = null;
    let otherUpdate = null;
    let firstReleased = false;
    let secondReleased = false;
    let thirdReleased = false;

    const interceptor = await interceptLayoutUpdates(
      tab,
      isPolling,
      (raw, deliverNow) => {
        const envLayouts = parseLayoutUpdateForEnv(raw, alpha);
        if (envLayouts) {
          if (
            Object.prototype.hasOwnProperty.call(envLayouts, 'other_view') &&
            !otherUpdate
          ) {
            otherUpdate = envLayouts;
            otherCaptured.resolve();
            if (deliverNow) deliverNow(raw);
            return true;
          }
          const entry = envLayouts.aba_test;
          if (entry) {
            const sig = JSON.stringify(entry);
            if (!firstReleased && firstSig === null) {
              firstSig = sig;
              heldFirst = raw;
              firstCaptured.resolve();
              return false;
            }
            if (!secondReleased && sig !== firstSig && secondSig === null) {
              secondSig = sig;
              heldSecond = raw;
              secondCaptured.resolve();
              return false;
            }
            if (!thirdReleased && secondSig !== null && sig === firstSig) {
              heldThird = raw;
              thirdCaptured.resolve();
              return false;
            }
          }
        }
        if (deliverNow) deliverNow(raw);
        return true;
      }
    );

    try {
      await tab.goto(`/env/${alpha}`);
      await expect(tab.locator('.layout .react-grid-item')).toHaveCount(2);
      await tab.locator(currentView).click();
      await expect(tab.locator(viewselect + "a[href='#myview']")).toHaveCount(
        1
      );
      await tab.keyboard.press('Escape');

      const paneOne = paneByTitle(tab, 'one');
      const paneTwo = paneByTitle(tab, 'two');
      const firstSlotTransform = await paneOne.evaluate(
        (el) => getComputedStyle(el).transform
      );
      const secondSlotTransform = await paneTwo.evaluate(
        (el) => getComputedStyle(el).transform
      );

      // Save X under `aba_test` and hold its echo.
      await saveViewInTab(tab, 'aba_test');
      await firstCaptured.promise;

      // Reorder panes to Y, overwrite `aba_test`, and hold its echo.
      await dragMouse(tab, paneOne.locator('.bar'), 1000, 300);
      await tab.getByTitle('Repack', { exact: true }).click();
      await expect(paneTwo).toHaveCSS('transform', firstSlotTransform);
      await expect(paneOne).toHaveCSS('transform', secondSlotTransform);
      await saveViewInTab(tab, 'aba_test');
      await secondCaptured.promise;

      // Reorder panes back to X, overwrite `aba_test`, and hold its echo.
      await dragMouse(tab, paneTwo.locator('.bar'), 1000, 300);
      await tab.getByTitle('Repack', { exact: true }).click();
      await expect(paneOne).toHaveCSS('transform', firstSlotTransform);
      await expect(paneTwo).toHaveCSS('transform', secondSlotTransform);
      await saveViewInTab(tab, 'aba_test');
      await thirdCaptured.promise;

      // Deliver first X echo: only the oldest X should be acknowledged.
      firstReleased = true;
      await interceptor.deliver(heldFirst);
      await waitForReactFlush(tab);

      // Deliver stale Y echo: newest pending X must remain overlaid.
      secondReleased = true;
      await interceptor.deliver(heldSecond);
      await waitForReactFlush(tab);

      await expect(tab.locator(currentView)).toHaveText('aba_test');
      await tab.getByTitle('Repack', { exact: true }).click();
      await expect(paneOne).toHaveCSS('transform', firstSlotTransform);
      await expect(paneTwo).toHaveCSS('transform', secondSlotTransform);

      // Saving another view during this window must send X, not stale Y.
      await saveViewInTab(tab, 'other_view');
      await otherCaptured.promise;
      expect(JSON.stringify(otherUpdate.aba_test)).toBe(firstSig);

      // Deliver final X echo so pending state clears cleanly.
      thirdReleased = true;
      await interceptor.deliver(heldThird);
      await waitForReactFlush(tab);
      expect(pageErrors).toEqual([]);
    } finally {
      await interceptor.cleanup();
      await tab.close();
    }
  });

  test('Deleting an environment clears its pending view saves', async ({
    page,
    context,
  }, testInfo) => {
    const isPolling = testInfo.config.metadata.transport === 'polling';
    const pageErrors = [];
    page.on('pageerror', (err) => pageErrors.push(err));
    const tab = await context.newPage();
    tab.on('pageerror', (err) => pageErrors.push(err));

    const pendingCaptured = createDeferred();
    const fallbackCaptured = createDeferred();
    let fallbackAllLayouts = null;

    const interceptor = await interceptLayoutUpdates(
      tab,
      isPolling,
      (raw, deliverNow) => {
        if (typeof raw === 'string') {
          try {
            const msg = JSON.parse(raw);
            if (msg.command === 'layout_update' && msg.data) {
              const allLayouts = JSON.parse(msg.data);
              if (
                allLayouts[alpha] &&
                Object.prototype.hasOwnProperty.call(
                  allLayouts[alpha],
                  'pending_env_view'
                )
              ) {
                pendingCaptured.resolve();
                return false;
              }
              if (
                allLayouts[beta] &&
                Object.prototype.hasOwnProperty.call(
                  allLayouts[beta],
                  'fallback_view'
                )
              ) {
                fallbackAllLayouts = allLayouts;
                fallbackCaptured.resolve();
              }
            }
          } catch (_err) {
            // ignore non-JSON messages
          }
        }
        if (deliverNow) deliverNow(raw);
        return true;
      }
    );

    try {
      await tab.goto(`/env/${alpha}`);
      await expect(tab.locator('.layout .react-grid-item')).toHaveCount(2);
      await tab.locator(currentView).click();
      await expect(tab.locator(viewselect + "a[href='#myview']")).toHaveCount(
        1
      );
      await tab.keyboard.press('Escape');

      // Save a view in `alpha` and keep its echo pending.
      await saveViewInTab(tab, 'pending_env_view');
      await pendingCaptured.promise;

      // Delete `alpha` from the environment modal.
      await tab.locator(envbutton).click();
      await tab
        .locator(envmodal)
        .getByRole('button', { name: 'Delete', exact: true })
        .click();
      await tab
        .locator(envmodal + 'input[placeholder*="Filter" i]')
        .fill(alpha);
      const alphaCheckbox = tab.locator(
        envmodal + `input[type="checkbox"][value="${alpha}"]`
      );
      await expect(alphaCheckbox).toBeVisible();
      await alphaCheckbox.check();
      await tab
        .locator(envmodal + 'button', { hasText: 'Delete Selected' })
        .click();
      await expect(
        tab.locator('.visdom-toast-success', {
          hasText: `Successfully deleted environment "${alpha}".`,
        })
      ).toBeVisible();
      await tab.locator(envmodal).press('Escape');

      // Switch to `beta` without reloading so pendingLayoutSaves ref is preserved.
      await closeEnvs(tab);
      await openEnv(tab, beta);
      await expect(tab.getByText(`one ${beta}`, { exact: true })).toBeVisible();

      // Saving a view in `beta` must not restore deleted `alpha`.
      await saveViewInTab(tab, 'fallback_view');
      await fallbackCaptured.promise;
      expect(
        Object.prototype.hasOwnProperty.call(fallbackAllLayouts, alpha)
      ).toBe(false);
      expect(pageErrors).toEqual([]);
    } finally {
      await interceptor.cleanup();
      await tab.close();
    }
  });

  test('Failed layout deletion leaves view list and selection unchanged', async ({
    page,
  }, testInfo) => {
    const isPolling = testInfo.config.metadata.transport === 'polling';
    if (isPolling) {
      test.skip(true, 'Synchronous send failure only occurs on WebSocket');
    }
    const pageErrors = [];
    page.on('pageerror', (err) => pageErrors.push(err));

    await page.evaluate(() => {
      const origSend = WebSocket.prototype.send;
      WebSocket.prototype.send = function (data) {
        if (typeof data === 'string' && data.includes('"save_layouts"')) {
          WebSocket.prototype.send = origSend;
          throw new Error('simulated send failure');
        }
        return origSend.call(this, data);
      };
    });

    await page.locator(viewbutton).click();
    const section = page.locator(viewmodal);
    const savedView = section.getByRole('combobox', { name: 'Saved view' });
    await savedView.selectOption('myview');
    await section.getByRole('button', { name: 'Delete view' }).click();

    await expect(
      page.locator('.visdom-toast-error', {
        hasText:
          'Unable to delete view because the server connection is unavailable.',
      })
    ).toBeVisible();
    await expect(savedView).toHaveValue('myview');
    await expect(savedView.getByRole('option', { name: 'myview' })).toHaveCount(
      1
    );
    await section.press('Escape');
    await expect(page.locator(currentView)).toHaveText('myview');
    await page.locator(currentView).click();
    await expect(page.locator(viewselect + "a[href='#myview']")).toHaveCount(1);
    await page.keyboard.press('Escape');
    expect(pageErrors).toEqual([]);
  });

  test('Repeated Y echoes retire earlier queued X save', async ({
    page,
    context,
  }, testInfo) => {
    const isPolling = testInfo.config.metadata.transport === 'polling';
    const pageErrors = [];
    page.on('pageerror', (err) => pageErrors.push(err));
    const tab = await context.newPage();
    tab.on('pageerror', (err) => pageErrors.push(err));

    const firstCaptured = createDeferred();
    const secondCaptured = createDeferred();
    const otherCaptured = createDeferred();
    let firstSig = null;
    let secondSig = null;
    let heldSecond = null;
    let otherUpdate = null;

    const interceptor = await interceptLayoutUpdates(
      tab,
      isPolling,
      (raw, deliverNow) => {
        const envLayouts = parseLayoutUpdateForEnv(raw, alpha);
        if (envLayouts) {
          if (
            Object.prototype.hasOwnProperty.call(envLayouts, 'other_yy_view') &&
            !otherUpdate
          ) {
            otherUpdate = envLayouts;
            otherCaptured.resolve();
            if (deliverNow) deliverNow(raw);
            return true;
          }
          const entry = envLayouts.coalesced_test;
          if (entry) {
            const sig = JSON.stringify(entry);
            if (firstSig === null) {
              firstSig = sig;
              firstCaptured.resolve();
              return false;
            }
            if (secondSig === null && sig !== firstSig) {
              secondSig = sig;
              heldSecond = raw;
              secondCaptured.resolve();
              return false;
            }
            if (secondSig !== null && sig === firstSig) {
              return false;
            }
          }
        }
        if (deliverNow) deliverNow(raw);
        return true;
      }
    );

    try {
      await tab.goto(`/env/${alpha}`);
      await expect(tab.locator('.layout .react-grid-item')).toHaveCount(2);
      await tab.locator(currentView).click();
      await expect(tab.locator(viewselect + "a[href='#myview']")).toHaveCount(
        1
      );
      await tab.keyboard.press('Escape');

      const paneOne = paneByTitle(tab, 'one');
      const paneTwo = paneByTitle(tab, 'two');
      const firstSlotTransform = await paneOne.evaluate(
        (el) => getComputedStyle(el).transform
      );
      const secondSlotTransform = await paneTwo.evaluate(
        (el) => getComputedStyle(el).transform
      );

      // Save X under `coalesced_test` and hold its broadcast.
      await saveViewInTab(tab, 'coalesced_test');
      await firstCaptured.promise;

      // Overwrite with Y and hold its broadcast.
      await dragMouse(tab, paneOne.locator('.bar'), 1000, 300);
      await tab.getByTitle('Repack', { exact: true }).click();
      await expect(paneTwo).toHaveCSS('transform', firstSlotTransform);
      await expect(paneOne).toHaveCSS('transform', secondSlotTransform);
      await saveViewInTab(tab, 'coalesced_test');
      await secondCaptured.promise;

      // Simulate overlapping polling broadcasts returning Y, then Y.
      await interceptor.deliver(heldSecond);
      await waitForReactFlush(tab);
      await interceptor.deliver(heldSecond);
      await waitForReactFlush(tab);

      // Y must remain saved locally and must not revert to X.
      await expect(tab.locator(currentView)).toHaveText('coalesced_test');
      await tab.getByTitle('Repack', { exact: true }).click();
      await expect(paneTwo).toHaveCSS('transform', firstSlotTransform);
      await expect(paneOne).toHaveCSS('transform', secondSlotTransform);

      // Saving another view must send Y, not stale X.
      await saveViewInTab(tab, 'other_yy_view');
      await otherCaptured.promise;
      expect(JSON.stringify(otherUpdate.coalesced_test)).toBe(secondSig);
      expect(pageErrors).toEqual([]);
    } finally {
      await interceptor.cleanup();
      await tab.close();
    }
  });
});
