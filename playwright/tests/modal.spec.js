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

  test('Rapid saves/deletes stay consistent on stale acked echoes', async ({
    page,
    context,
  }, testInfo) => {
    const isPolling = testInfo.config.metadata.transport === 'polling';
    const tab = await context.newPage();
    const held = { first: null, latest: null };
    let resolveFirst;
    let resolveLatest;
    const firstCaptured = new Promise((r) => (resolveFirst = r));
    const latestCaptured = new Promise((r) => (resolveLatest = r));
    let wsClient = null;
    const pollQueue = [];

    const handleServerMsg = (raw, deliverNow) => {
      try {
        const msg = JSON.parse(raw);
        if (msg.command === 'layout_update') {
          expect(msg.save_acks).toBeUndefined();
        }
        const acked =
          msg.command === 'layout_update' && typeof msg.save_id === 'number'
            ? msg.save_id
            : null;
        if (acked === 1 && !held.first) {
          held.first = raw;
          resolveFirst();
          return false;
        }
        if (acked === 3 && !held.latest) {
          held.latest = raw;
          resolveLatest();
          return false;
        }
        // Hold intermediate ack (save 2) so stale ack 1 is processed first.
        if (acked === 2) {
          return false;
        }
      } catch (_err) {
        // pass through unrelated or malformed payloads
      }
      if (deliverNow) deliverNow(raw);
      return true;
    };

    if (isPolling) {
      await tab.route('**/socket_wrap', async (route) => {
        const req = route.request();
        const postData = req.method() === 'POST' ? req.postDataJSON() : null;
        if (!postData || postData.message_type !== 'query') {
          await route.continue();
          return;
        }
        let response;
        try {
          response = await route.fetch();
        } catch (_err) {
          return;
        }
        const body = await response.json();
        if (body.success && Array.isArray(body.messages)) {
          const delivered = pollQueue.splice(0);
          body.messages = body.messages
            .filter((raw) => handleServerMsg(raw))
            .concat(delivered);
        }
        try {
          await route.fulfill({ response, json: body });
        } catch (_err) {
          // tab closed during teardown
        }
      });
    } else {
      await tab.routeWebSocket('**/socket', (ws) => {
        wsClient = ws;
        const wsServer = ws.connectToServer();
        ws.onMessage((msg) => wsServer.send(msg));
        wsServer.onMessage((msg) =>
          handleServerMsg(msg, (out) => ws.send(out))
        );
      });
    }

    const deliver = (raw) => {
      if (isPolling) {
        pollQueue.push(raw);
      } else {
        wsClient.send(raw);
      }
    };

    const saveView = async (name) => {
      await tab.locator(viewbutton).click();
      await tab.locator(viewmodal + 'input').fill(name);
      await tab.locator(viewmodal + 'button', { hasText: 'fork' }).click();
      await tab.locator(viewmodal).press('Escape');
      await expect(tab.locator(currentView)).toHaveText(name);
    };

    try {
      await tab.goto(`/env/${alpha}`);
      await expect(tab.locator('.layout .react-grid-item')).toHaveCount(2);

      // Op 1: save `first`; Op 2: save `second`; Op 3: delete `first`
      await saveView('first');
      await firstCaptured;
      await saveView('second');
      await tab.locator(viewbutton).click();
      const tabSection = tab.locator(viewmodal);
      const tabSavedView = tabSection.getByRole('combobox', {
        name: 'Saved view',
      });
      await tabSavedView.selectOption('first');
      await tabSection.getByRole('button', { name: 'Delete view' }).click();
      await tab.keyboard.press('Escape');
      await latestCaptured;

      // Stamp an observable marker onto the stale ack=1 echo: since save 3 is
      // still unanswered, the client must ignore ack=1 (no stale_marker,
      // `second` stays selected, `first` stays deleted).
      const staleMsg = JSON.parse(held.first);
      const staleData = JSON.parse(staleMsg.data);
      staleData[alpha].stale_marker = {};
      staleMsg.data = JSON.stringify(staleData);
      deliver(JSON.stringify(staleMsg));

      // Deliver ack=3 with final_marker right after: proving ack=3 IS
      // processed while stale_marker (from ignored ack=1) never appeared.
      const latestMsg = JSON.parse(held.latest);
      const latestData = JSON.parse(latestMsg.data);
      latestData[alpha].final_marker = {};
      latestMsg.data = JSON.stringify(latestData);
      deliver(JSON.stringify(latestMsg));

      await tab.locator(currentView).click();
      await expect(
        tab.locator(viewselect + "a[href='#final_marker']")
      ).toHaveCount(1);
      await expect(
        tab.locator(viewselect + "a[href='#stale_marker']")
      ).toHaveCount(0);
      await expect(tab.locator(viewselect + "a[href='#second']")).toHaveCount(
        1
      );
      await expect(tab.locator(viewselect + "a[href='#first']")).toHaveCount(0);
      await tab.keyboard.press('Escape');
      await expect(tab.locator(currentView)).toHaveText('second');

      // Remote deletion of `second` now resets `tab` back to `current`.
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
    } finally {
      await tab.unrouteAll({ behavior: 'ignoreErrors' });
      await tab.close();
    }
  });

  test('Concurrent saves from two tabs both persist without overwriting', async ({
    page,
    context,
  }) => {
    const tab = await context.newPage();
    try {
      await tab.goto(`/env/${alpha}`);
      await expect(tab.locator('.layout .react-grid-item')).toHaveCount(2);

      // Save different views from both tabs simultaneously.
      const saveIn = async (target, name) => {
        await target.locator(viewbutton).click();
        await target.locator(viewmodal + 'input').fill(name);
        await target.locator(viewmodal + 'button', { hasText: 'fork' }).click();
        await target.locator(viewmodal).press('Escape');
      };
      await Promise.all([saveIn(page, 'view_a'), saveIn(tab, 'view_b')]);

      await page.locator(currentView).click();
      await expect(page.locator(viewselect + "a[href='#view_a']")).toHaveCount(
        1
      );
      await expect(page.locator(viewselect + "a[href='#view_b']")).toHaveCount(
        1
      );
      await page.keyboard.press('Escape');

      await tab.locator(currentView).click();
      await expect(tab.locator(viewselect + "a[href='#view_a']")).toHaveCount(
        1
      );
      await expect(tab.locator(viewselect + "a[href='#view_b']")).toHaveCount(
        1
      );
      await tab.keyboard.press('Escape');
    } finally {
      await tab.close();
    }
  });

  test('Saving in one env keeps save enabled in envs without views', async ({
    page,
  }) => {
    await page.getByTitle('Next Environment').click();
    await expect(page.getByText(`two ${beta}`, { exact: true })).toBeVisible();
    await expect(page.locator(currentView)).toHaveText('current');

    await page.locator(viewbutton).click();
    await page.locator(viewmodal + 'input').fill('beta_view');
    const saveBtn = page.locator(viewmodal + 'button', { hasText: 'fork' });
    await expect(saveBtn).toBeEnabled();
    await saveBtn.click();
    await page.locator(viewmodal).press('Escape');
    await expect(page.locator(currentView)).toHaveText('beta_view');
  });

  test('Refused first save on empty layouts removes optimistic view', async ({
    context,
  }, testInfo) => {
    const isPolling = testInfo.config.metadata.transport === 'polling';
    const tab = await context.newPage();

    const rewriteIfSaveAck = (raw) => {
      try {
        const msg = JSON.parse(raw);
        if (msg.command === 'layout_update' && msg.save_id === 1) {
          return JSON.stringify({
            command: 'layout_update',
            data: '',
            rejected_save_id: 1,
          });
        }
      } catch (_err) {
        // pass through unrelated payloads
      }
      return raw;
    };

    if (isPolling) {
      await tab.route('**/socket_wrap', async (route) => {
        const req = route.request();
        const postData = req.method() === 'POST' ? req.postDataJSON() : null;
        if (!postData || postData.message_type !== 'query') {
          await route.continue();
          return;
        }
        let response;
        try {
          response = await route.fetch();
        } catch (_err) {
          return;
        }
        const body = await response.json();
        if (body.success && Array.isArray(body.messages)) {
          body.messages = body.messages.map(rewriteIfSaveAck);
        }
        try {
          await route.fulfill({ response, json: body });
        } catch (_err) {
          // tab closed during teardown
        }
      });
    } else {
      await tab.routeWebSocket('**/socket', (ws) => {
        const wsServer = ws.connectToServer();
        ws.onMessage((msg) => wsServer.send(msg));
        wsServer.onMessage((msg) => ws.send(rewriteIfSaveAck(msg)));
      });
    }

    try {
      await tab.goto(`/env/${alpha}`);
      await expect(tab.locator('.layout .react-grid-item')).toHaveCount(2);

      await tab.locator(viewbutton).click();
      await tab.locator(viewmodal + 'input').fill('refused_view');
      await tab.locator(viewmodal + 'button', { hasText: 'fork' }).click();
      await tab.locator(viewmodal).press('Escape');

      // Rejection with empty data must clear the optimistic view and reset.
      await expect(tab.locator(currentView)).toHaveText('current');
      await tab.locator(currentView).click();
      await expect(
        tab.locator(viewselect + "a[href='#refused_view']")
      ).toHaveCount(0);
      await tab.keyboard.press('Escape');
    } finally {
      await tab.unrouteAll({ behavior: 'ignoreErrors' });
      await tab.close();
    }
  });
});
