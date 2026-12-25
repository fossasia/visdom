/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { spawnSync } = require('child_process');
const fs = require('fs');
const path = require('path');
const { test, expect } = require('@playwright/test');
const { getPythonExecutable } = require('../support/helpers');

const setupPlotsScript = `
import sys, numpy as np, visdom
env = sys.argv[1]
viz = visdom.Visdom(port=8098, env=env, raise_exceptions=True)
viz.line(
    X=np.array([0.0, 1.0, 2.0]),
    Y=np.array([1.0, 0.5, 0.25]),
    win='metric1',
    opts=dict(title='Metric 1', legend=['train_loss']),
)
viz.line(
    X=np.array([0.0, 1.0, 2.0]),
    Y=np.array([0.2, 0.6, 0.85]),
    win='metric2',
    opts=dict(title='Metric 2', legend=['val_acc']),
)
viz.line(
    X=np.array([0.0, 1.0]),
    Y=np.array([0.3, 0.4]),
    win='metric3',
    opts=dict(title='Metric 3', legend=['lr']),
)
viz.save([env])
`;

const setupDisambiguationScript = `
import sys, numpy as np, visdom
env = sys.argv[1]
viz = visdom.Visdom(port=8098, env=env, raise_exceptions=True)
viz.line(
    X=np.array([0.0, 1.0]),
    Y=np.array([1.0, 2.0]),
    win='num_a',
    opts=dict(title='Run A'),
)
viz.line(
    X=np.array([0.0, 1.0]),
    Y=np.array([2.0, 1.0]),
    win='num_b',
    opts=dict(title='Run B'),
)
viz.save([env])
`;

const setupReorderScript = `
import sys, numpy as np, visdom
env = sys.argv[1]
viz = visdom.Visdom(port=8098, env=env, raise_exceptions=True)
viz.line(
    X=np.column_stack([np.array([0.0, 1.0]), np.array([0.0, 1.0])]),
    Y=np.column_stack([np.array([1.0, 2.0]), np.array([10.0, 20.0])]),
    win='multi',
    opts=dict(title='Multi', legend=['drop_me', 'keep_me']),
)
viz.line(
    X=np.array([0.0, 1.0]),
    Y=np.array([5.0, 6.0]),
    win='single',
    opts=dict(title='Single', legend=[1.0]),
)
viz.save([env])
`;

const setupCollidingTitlesScript = `
import sys, numpy as np, visdom
env = sys.argv[1]
viz = visdom.Visdom(port=8098, env=env, raise_exceptions=True)
viz.line(
    X=np.array([0.0, 1.0]),
    Y=np.array([1.0, 2.0]),
    win='dup1',
    opts=dict(title='Loss', legend=['train'], linecolor=np.array([[255, 0, 0]])),
)
viz.line(
    X=np.array([0.0, 1.0]),
    Y=np.array([3.0, 4.0]),
    win='dup2',
    opts=dict(title='Loss', legend=['train'], linecolor=np.array([[0, 0, 255]])),
)
viz.save([env])
`;

const deleteFirstTraceScript = `
import sys, visdom
env = sys.argv[1]
viz = visdom.Visdom(port=8098, env=env, raise_exceptions=True)
viz.line(X=None, Y=None, win='multi', name='drop_me', update='remove')
`;

const appendMetric1Script = `
import sys, numpy as np, visdom
env = sys.argv[1]
viz = visdom.Visdom(port=8098, env=env, raise_exceptions=True)
viz.line(
    X=np.array([3.0]),
    Y=np.array([0.1]),
    win='metric1',
    update='append',
)
`;

const cleanupEnvScript = `
import sys, visdom
env = sys.argv[1]
viz = visdom.Visdom(port=8098, use_incoming_socket=False)
viz.delete_env(env)
`;

function runPython(script, args) {
  const pyDir = path.join(__dirname, '..', '..', 'py');
  const existingPyPath = process.env.PYTHONPATH;
  const pythonPath = existingPyPath
    ? `${pyDir}${path.delimiter}${existingPyPath}`
    : pyDir;
  const result = spawnSync(getPythonExecutable(), ['-c', script, ...args], {
    encoding: 'utf-8',
    env: { ...process.env, PYTHONPATH: pythonPath },
  });
  if (result.status !== 0) {
    throw new Error(
      `Python script failed (${result.status}):\n${result.stderr}\n${result.stdout}`
    );
  }
}

function newEnv() {
  return `compare_plots_${Math.floor(Math.random() * 1e6)}`;
}

const modalSelector = 'div[aria-label="Compare Plots Modal"]';
const compareBtnSelector = 'button[title="Compare Plots"]';

test.describe('In-Env Plot Comparison Pane', () => {
  test('creates, updates live, persists across reload, edits, and keeps closed snapshot', async ({
    page,
  }) => {
    const env = newEnv();
    runPython(setupPlotsScript, [env]);

    try {
      await page.goto(`/env/${env}`);
      await page.locator('text=online').first().waitFor({ state: 'visible' });
      await expect(page.locator('.layout .window')).toHaveCount(3);

      // Open Compare Plots modal and verify validation hint & filter
      await page.locator(compareBtnSelector).click();
      const modal = page.locator(modalSelector);
      await expect(modal).toBeVisible();

      const submitBtn = modal.locator('button', {
        hasText: 'Create Compare Pane',
      });
      await expect(submitBtn).toBeDisabled();

      await modal
        .locator('input[aria-label="Filter plot traces"]')
        .fill('Metric 1');
      await expect(modal.locator('.compare-modal-group')).toHaveCount(1);
      await modal
        .locator('.compare-modal-trace', { hasText: 'train_loss' })
        .locator('input[type="checkbox"]')
        .check();
      await expect(submitBtn).toBeDisabled();

      await modal.locator('input[aria-label="Filter plot traces"]').fill('');
      await modal
        .locator('.compare-modal-trace', { hasText: 'val_acc' })
        .locator('input[type="checkbox"]')
        .check();
      await expect(submitBtn).toBeEnabled();

      await modal
        .locator('input[aria-label="Compare plot title"]')
        .fill('Loss vs Acc');
      await submitBtn.click();
      await expect(modal).toHaveCount(0);

      // Compare pane renders with both selected traces
      const comparePane = page.locator('.window-compare_plot');
      await expect(comparePane).toHaveCount(1);
      await expect(comparePane.locator('.bar')).toContainText('Loss vs Acc');
      await expect
        .poll(async () => {
          return await comparePane
            .locator('.plotly-graph-div')
            .evaluate((el) => ({
              names: (el.data || []).map((t) => t.name),
              lengths: (el.data || []).map((t) => (t.y || []).length),
            }));
        })
        .toEqual({ names: ['train_loss', 'val_acc'], lengths: [3, 3] });

      // Live append to Metric 1 propagates automatically to the compare pane
      runPython(appendMetric1Script, [env]);
      await expect
        .poll(async () => {
          return await comparePane
            .locator('.plotly-graph-div')
            .evaluate((el) => (el.data?.[0]?.y || []).length);
        })
        .toBe(4);

      // Persists across full page reload (with updated traces)
      await page.reload();
      await page.locator('text=online').first().waitFor({ state: 'visible' });
      await expect(page.locator('.window-compare_plot')).toHaveCount(1);
      await expect(page.locator('.window-compare_plot .bar')).toContainText(
        'Loss vs Acc'
      );
      await expect
        .poll(async () => {
          return await page
            .locator('.window-compare_plot .plotly-graph-div')
            .evaluate((el) => ({
              names: (el.data || []).map((t) => t.name),
              lengths: (el.data || []).map((t) => (t.y || []).length),
            }));
        })
        .toEqual({ names: ['train_loss', 'val_acc'], lengths: [4, 3] });

      // Close source Metric 1 pane and verify ComparePane retains the appended point
      await page
        .locator('.window-plot')
        .filter({ has: page.locator('.bar', { hasText: 'Metric 1' }) })
        .locator('button.pane-close')
        .click();
      await expect(page.locator('.window-plot')).toHaveCount(2);
      await page.reload();
      await page.locator('text=online').first().waitFor({ state: 'visible' });
      await expect
        .poll(async () => {
          return await page
            .locator('.window-compare_plot .plotly-graph-div')
            .evaluate((el) => ({
              names: (el.data || []).map((t) => t.name),
              lengths: (el.data || []).map((t) => (t.y || []).length),
            }));
        })
        .toEqual({ names: ['train_loss', 'val_acc'], lengths: [4, 3] });

      // Editing after closing Metric 1 keeps unavailable snapshot visible and checked
      await page
        .locator('.window-compare_plot button[title="edit compared plots"]')
        .click();
      await expect(modal).toBeVisible();
      const unavailableGroup = modal.locator(
        '.compare-modal-unavailable-group'
      );
      await expect(unavailableGroup).toContainText('train_loss');
      await expect(
        unavailableGroup.locator('input[type="checkbox"]')
      ).toBeChecked();
      await modal
        .locator('input[aria-label="Compare plot title"]')
        .fill('With Closed Snapshot');
      await modal
        .locator('.compare-modal-trace', { hasText: 'lr' })
        .locator('input[type="checkbox"]')
        .check();
      await modal.locator('button', { hasText: 'Update Compare Pane' }).click();
      await expect(modal).toHaveCount(0);

      await expect
        .poll(async () => {
          return await page
            .locator('.window-compare_plot .plotly-graph-div')
            .evaluate((el) => ({
              names: (el.data || []).map((t) => t.name),
              lengths: (el.data || []).map((t) => (t.y || []).length),
            }));
        })
        .toEqual({
          names: ['val_acc', 'lr', 'train_loss'],
          lengths: [3, 2, 4],
        });

      // Explicitly unchecking the unavailable snapshot removes it
      await page
        .locator('.window-compare_plot button[title="edit compared plots"]')
        .click();
      await expect(modal).toBeVisible();
      await modal
        .locator('input[aria-label="Compare plot title"]')
        .fill('Acc vs LR');
      await modal
        .locator('.compare-modal-unavailable-group input[type="checkbox"]')
        .uncheck();
      await modal.locator('button', { hasText: 'Update Compare Pane' }).click();
      await expect(modal).toHaveCount(0);

      await expect(page.locator('.window-compare_plot .bar')).toContainText(
        'Acc vs LR'
      );
      await expect
        .poll(async () => {
          return await page
            .locator('.window-compare_plot .plotly-graph-div')
            .evaluate((el) => (el.data || []).map((t) => t.name));
        })
        .toEqual(['val_acc', 'lr']);

      // HTML export includes the compare pane
      const [download] = await Promise.all([
        page.waitForEvent('download'),
        page.locator('button[title="Export as HTML"]').click(),
      ]);
      const downloadPath = await download.path();
      const html = fs.readFileSync(downloadPath, 'utf-8');
      expect(html).toContain('Acc vs LR');
      expect(html).toContain('"type":"compare_plot"');

      // Close and Undo restores the compare pane and its traces
      await page.locator('.window-compare_plot button.pane-close').click();
      await expect(page.locator('.window-compare_plot')).toHaveCount(0);
      await page.locator('button[title="Undo Close"]').click();
      await expect(page.locator('.window-compare_plot')).toHaveCount(1);
      await expect(page.locator('.window-compare_plot .bar')).toContainText(
        'Acc vs LR'
      );
      await expect
        .poll(async () => {
          return await page
            .locator('.window-compare_plot .plotly-graph-div')
            .evaluate((el) => (el.data || []).map((t) => t.name));
        })
        .toEqual(['val_acc', 'lr']);
    } finally {
      runPython(cleanupEnvScript, [env]);
    }
  });

  test('tracks selected trace by name across source trace deletion', async ({
    page,
  }) => {
    const env = newEnv();
    runPython(setupReorderScript, [env]);

    try {
      await page.goto(`/env/${env}`);
      await page.locator('text=online').first().waitFor({ state: 'visible' });
      await expect(page.locator('.layout .window')).toHaveCount(2);

      await page.locator(compareBtnSelector).click();
      const modal = page.locator(modalSelector);
      await modal
        .locator('.compare-modal-trace', { hasText: 'keep_me' })
        .locator('input[type="checkbox"]')
        .check();
      await modal
        .locator('.compare-modal-group', { hasText: 'Single' })
        .locator('input[type="checkbox"]')
        .check();
      await modal.locator('button', { hasText: 'Create Compare Pane' }).click();
      await expect(modal).toHaveCount(0);

      await expect
        .poll(async () => {
          return await page
            .locator('.window-compare_plot .plotly-graph-div')
            .evaluate((el) => (el.data || []).map((t) => t.name));
        })
        .toEqual(['keep_me', 'Single (1)']);

      // Remove drop_me so keep_me shifts from index 1 to index 0.
      runPython(deleteFirstTraceScript, [env]);
      await expect
        .poll(async () => {
          return await page
            .locator('.window-plot')
            .filter({ has: page.locator('.bar', { hasText: 'Multi' }) })
            .locator('.plotly-graph-div')
            .evaluate((el) => (el.data || []).map((t) => t.name));
        })
        .toEqual(['keep_me']);
      await expect
        .poll(async () => {
          return await page
            .locator('.window-compare_plot .plotly-graph-div')
            .evaluate((el) => ({
              names: (el.data || []).map((t) => t.name),
              y0: el.data?.[0]?.y,
            }));
        })
        .toEqual({ names: ['keep_me', 'Single (1)'], y0: [10, 20] });
    } finally {
      runPython(cleanupEnvScript, [env]);
    }
  });

  test('does not preselect shifted trace when named trace is removed before editing', async ({
    page,
  }) => {
    const env = newEnv();
    runPython(setupReorderScript, [env]);

    try {
      await page.goto(`/env/${env}`);
      await page.locator('text=online').first().waitFor({ state: 'visible' });
      await expect(page.locator('.layout .window')).toHaveCount(2);

      await page.locator(compareBtnSelector).click();
      const modal = page.locator(modalSelector);
      await modal
        .locator('.compare-modal-trace', { hasText: 'drop_me' })
        .locator('input[type="checkbox"]')
        .check();
      await modal
        .locator('.compare-modal-group', { hasText: 'Single' })
        .locator('input[type="checkbox"]')
        .check();
      await modal.locator('button', { hasText: 'Create Compare Pane' }).click();
      await expect(modal).toHaveCount(0);

      runPython(deleteFirstTraceScript, [env]);
      await expect
        .poll(async () => {
          return await page
            .locator('.window-plot')
            .filter({ has: page.locator('.bar', { hasText: 'Multi' }) })
            .locator('.plotly-graph-div')
            .evaluate((el) => (el.data || []).map((t) => t.name));
        })
        .toEqual(['keep_me']);
      await expect
        .poll(async () => {
          return await page
            .locator('.window-compare_plot .plotly-graph-div')
            .evaluate((el) => ({
              names: (el.data || []).map((t) => t.name),
              y0: el.data?.[0]?.y,
            }));
        })
        .toEqual({ names: ['drop_me', 'Single (1)'], y0: [1, 2] });

      await page
        .locator('.window-compare_plot button[title="edit compared plots"]')
        .click();
      await expect(modal).toBeVisible();
      await expect(
        modal
          .locator('.compare-modal-group:not(.compare-modal-unavailable-group)')
          .filter({ hasText: 'Multi' })
          .locator('input[type="checkbox"]')
      ).not.toBeChecked();
      await expect(
        modal.locator('.compare-modal-unavailable-group')
      ).toContainText('drop_me');
      await expect(
        modal.locator('.compare-modal-unavailable-group input[type="checkbox"]')
      ).toBeChecked();
      await modal.locator('button', { hasText: 'Cancel' }).click();
      await expect(modal).toHaveCount(0);
    } finally {
      runPython(cleanupEnvScript, [env]);
    }
  });

  test('disambiguates default trace names, auto-titles, and disables in multi-env compare', async ({
    page,
  }) => {
    const envA = newEnv();
    const envB = newEnv();
    runPython(setupDisambiguationScript, [envA]);
    runPython(setupDisambiguationScript, [envB]);

    try {
      await page.goto(`/env/${envA}`);
      await page.locator('text=online').first().waitFor({ state: 'visible' });
      await expect(page.locator('.layout .window')).toHaveCount(2);

      await page.locator(compareBtnSelector).click();
      const modal = page.locator(modalSelector);
      await expect(modal).toBeVisible();

      const checkboxes = modal.locator(
        '.compare-modal-trace input[type="checkbox"]'
      );
      await expect(checkboxes).toHaveCount(2);
      await checkboxes.nth(0).check();
      await checkboxes.nth(1).check();
      await modal.locator('button', { hasText: 'Create Compare Pane' }).click();
      await expect(modal).toHaveCount(0);

      await expect(page.locator('.window-compare_plot .bar')).toContainText(
        'Compare: Run A, Run B'
      );
      await expect
        .poll(async () => {
          return await page
            .locator('.window-compare_plot .plotly-graph-div')
            .evaluate((el) => (el.data || []).map((t) => t.name));
        })
        .toEqual(['Run A (1)', 'Run B (1)']);

      // In multi-env compare view, Compare Plots button is disabled
      await page.goto(`/compare/${envA}+${envB}`);
      await page.locator('text=online').first().waitFor({ state: 'visible' });
      await expect(page.locator(compareBtnSelector)).toBeDisabled();
    } finally {
      runPython(cleanupEnvScript, [envA]);
      runPython(cleanupEnvScript, [envB]);
    }
  });

  test('disambiguates colliding window titles and isolates trace properties', async ({
    page,
  }) => {
    const env = newEnv();
    runPython(setupCollidingTitlesScript, [env]);

    try {
      await page.goto(`/env/${env}`);
      await page.locator('text=online').first().waitFor({ state: 'visible' });
      await expect(page.locator('.layout .window')).toHaveCount(2);

      await page.locator(compareBtnSelector).click();
      const modal = page.locator(modalSelector);
      await expect(modal).toBeVisible();

      await expect(
        modal.locator('.compare-modal-group-header', { hasText: 'Loss [dup1]' })
      ).toBeVisible();
      await expect(
        modal.locator('.compare-modal-group-header', { hasText: 'Loss [dup2]' })
      ).toBeVisible();

      const checkboxes = modal.locator(
        '.compare-modal-trace input[type="checkbox"]'
      );
      await checkboxes.nth(0).check();
      await checkboxes.nth(1).check();
      await modal.locator('button', { hasText: 'Create Compare Pane' }).click();
      await expect(modal).toHaveCount(0);

      const comparePane = page.locator('.window-compare_plot');
      await expect
        .poll(async () => {
          return await comparePane
            .locator('.plotly-graph-div')
            .evaluate((el) => (el.data || []).map((t) => t.name));
        })
        .toEqual(['Loss [dup1]: train', 'Loss [dup2]: train']);

      // Editing nested line.color in ComparePane Properties does not mutate dup1
      await comparePane.locator('button[title="properties"]').click();
      const cmpLineColorInput = comparePane
        .locator('tr', {
          has: page.locator('td.table-properties-name', {
            hasText: /^line\.color$/,
          }),
        })
        .first()
        .locator('td.table-properties-value input');
      await expect(cmpLineColorInput).toHaveValue('#ff0000');
      await cmpLineColorInput.fill('#00ff00');
      await cmpLineColorInput.press('Enter');
      await expect(cmpLineColorInput).toHaveValue('#00ff00');

      const firstPlot = page.locator('.window-plot').first();
      await firstPlot.locator('button[title="properties"]').click();
      const srcLineColorInput = firstPlot
        .locator('tr', {
          has: page.locator('td.table-properties-name', {
            hasText: /^line\.color$/,
          }),
        })
        .first()
        .locator('td.table-properties-value input');
      await expect(srcLineColorInput).toHaveValue('#ff0000');
    } finally {
      runPython(cleanupEnvScript, [env]);
    }
  });

  test('keeps live pane named unavailable separate from saved snapshot keys and tracks live deletions in modal', async ({
    page,
  }) => {
    const env = newEnv();
    const setupScript = `
import sys, numpy as np, visdom
env = sys.argv[1]
viz = visdom.Visdom(port=8098, env=env, raise_exceptions=True)
viz.line(
    X=np.column_stack([np.array([0.0, 1.0]), np.array([0.0, 1.0])]),
    Y=np.column_stack([np.array([1.0, 2.0]), np.array([10.0, 20.0])]),
    win='multi',
    opts=dict(title='Multi', legend=['drop_me', 'keep_me']),
)
viz.line(
    X=np.array([0.0, 1.0]),
    Y=np.array([5.0, 6.0]),
    win='unavailable',
    opts=dict(title='Live Unavailable Pane', legend=['live_trace']),
)
viz.line(
    X=np.array([0.0, 1.0]),
    Y=np.array([7.0, 8.0]),
    win='other',
    opts=dict(title='Other Pane', legend=['other_trace']),
)
viz.save([env])
`;
    runPython(setupScript, [env]);

    try {
      await page.goto(`/env/${env}`);
      await page.locator('text=online').first().waitFor({ state: 'visible' });
      await expect(page.locator('.layout .window')).toHaveCount(3);

      // 1) In create modal, check drop_me while modal is open, delete drop_me,
      //    and verify modal blocks submit and flags drop_me as unavailable instead
      //    of selecting keep_me.
      await page.locator(compareBtnSelector).click();
      const modal = page.locator(modalSelector);
      await expect(modal).toBeVisible();
      await modal
        .locator('.compare-modal-trace', { hasText: 'drop_me' })
        .locator('input[type="checkbox"]')
        .check();
      await modal
        .locator('.compare-modal-trace', { hasText: 'other_trace' })
        .locator('input[type="checkbox"]')
        .check();
      const createBtn = modal.locator('button', {
        hasText: 'Create Compare Pane',
      });
      await expect(createBtn).toBeEnabled();

      runPython(deleteFirstTraceScript, [env]);
      await expect(modal.locator('[role="alert"]')).toContainText(
        'no longer available'
      );
      await expect(createBtn).toBeDisabled();
      await expect(
        modal
          .locator('.compare-modal-group', { hasText: 'Multi' })
          .locator('.compare-modal-trace', { hasText: 'keep_me' })
          .locator('input[type="checkbox"]')
      ).not.toBeChecked();

      // Unchecking vanished drop_me removes it and checking keep_me creates the compare pane.
      const missingGroup = modal.locator('.compare-modal-group', {
        hasText: 'No Longer Available',
      });
      await missingGroup.locator('input[type="checkbox"]').click();
      await expect(missingGroup).toHaveCount(0);
      await modal
        .locator('.compare-modal-trace', { hasText: 'keep_me' })
        .locator('input[type="checkbox"]')
        .check();
      await expect(createBtn).toBeEnabled();
      await createBtn.click();
      await expect(modal).toHaveCount(0);

      // 2) Close Other Pane so its entry becomes unavailable::[1] in edit mode;
      //    live pane with win='unavailable' (live_trace) must remain unchecked!
      await page
        .locator('.window-plot')
        .filter({ has: page.locator('.bar', { hasText: 'Other Pane' }) })
        .locator('button.pane-close')
        .click();
      await expect(page.locator('.window-plot')).toHaveCount(2);

      await page
        .locator('.window-compare_plot button[title="edit compared plots"]')
        .click();
      await expect(modal).toBeVisible();
      await expect(
        modal
          .locator('.compare-modal-trace', { hasText: 'live_trace' })
          .locator('input[type="checkbox"]')
      ).not.toBeChecked();
      await expect(
        modal
          .locator('.compare-modal-unavailable-group')
          .locator('input[type="checkbox"]')
      ).toBeChecked();
      await modal.locator('button', { hasText: 'Cancel' }).click();
      await expect(modal).toHaveCount(0);
    } finally {
      runPython(cleanupEnvScript, [env]);
    }
  });

  test('tracks unnamed trace across source trace deletion without shifting to other trace', async ({
    page,
  }) => {
    const env = newEnv();
    const setupUnnamedScript = `
import sys, numpy as np, visdom
env = sys.argv[1]
viz = visdom.Visdom(port=8098, env=env, raise_exceptions=True)
viz.line(
    X=np.column_stack([np.array([0.0, 1.0]), np.array([0.0, 1.0]), np.array([0.0, 1.0])]),
    Y=np.column_stack([np.array([1.0, 2.0]), np.array([10.0, 20.0]), np.array([90.0, 99.0])]),
    win='multi',
    opts=dict(title='Multi', legend=['drop_me', '', 'other']),
)
viz.line(
    X=np.array([0.0, 1.0]),
    Y=np.array([5.0, 6.0]),
    win='single',
    opts=dict(title='Single', legend=[1.0]),
)
viz.save([env])
`;
    runPython(setupUnnamedScript, [env]);

    try {
      await page.goto(`/env/${env}`);
      await page.locator('text=online').first().waitFor({ state: 'visible' });
      await expect(page.locator('.layout .window')).toHaveCount(2);

      await page.locator(compareBtnSelector).click();
      const modal = page.locator(modalSelector);
      await modal
        .locator('.compare-modal-group', { hasText: 'Multi' })
        .locator('.compare-modal-trace', { hasText: 'trace 1' })
        .locator('input[type="checkbox"]')
        .check();
      await modal
        .locator('.compare-modal-group', { hasText: 'Single' })
        .locator('input[type="checkbox"]')
        .check();
      await modal.locator('button', { hasText: 'Create Compare Pane' }).click();
      await expect(modal).toHaveCount(0);

      await expect
        .poll(async () => {
          return await page
            .locator('.window-compare_plot .plotly-graph-div')
            .evaluate((el) => ({
              names: (el.data || []).map((t) => t.name),
              y0: el.data?.[0]?.y,
            }));
        })
        .toEqual({ names: ['Multi (trace 1)', 'Single (1)'], y0: [10, 20] });

      // Remove drop_me so 'other' shifts into index 1 while the unnamed trace
      // shifts to index 0; compare pane must stay bound to the unnamed trace.
      runPython(deleteFirstTraceScript, [env]);
      await expect
        .poll(async () => {
          return await page
            .locator('.window-plot')
            .filter({ has: page.locator('.bar', { hasText: 'Multi' }) })
            .locator('.plotly-graph-div')
            .evaluate((el) => (el.data || []).map((t) => t.name));
        })
        .toEqual(['', 'other']);

      await expect
        .poll(async () => {
          return await page
            .locator('.window-compare_plot .plotly-graph-div')
            .evaluate((el) => ({
              names: (el.data || []).map((t) => t.name),
              y0: el.data?.[0]?.y,
            }));
        })
        .toEqual({ names: ['Multi (trace 0)', 'Single (1)'], y0: [10, 20] });

      // Edit modal must keep the shifted unnamed trace selected, not 'other'.
      await page
        .locator('.window-compare_plot button[title="edit compared plots"]')
        .click();
      await expect(modal).toBeVisible();
      const multiGroup = modal.locator('.compare-modal-group', {
        hasText: 'Multi',
      });
      await expect(
        multiGroup
          .locator('.compare-modal-trace', { hasText: 'trace 0' })
          .locator('input[type="checkbox"]')
      ).toBeChecked();
      await expect(
        multiGroup
          .locator('.compare-modal-trace', { hasText: 'other' })
          .locator('input[type="checkbox"]')
      ).not.toBeChecked();

      await modal.locator('#compare-pane-title').fill('Unnamed Kept');
      await modal.locator('button', { hasText: 'Update Compare Pane' }).click();
      await expect(modal).toHaveCount(0);

      await expect
        .poll(async () => {
          return await page
            .locator('.window-compare_plot .plotly-graph-div')
            .evaluate((el) => ({
              names: (el.data || []).map((t) => t.name),
              y0: el.data?.[0]?.y,
            }));
        })
        .toEqual({ names: ['Multi (trace 0)', 'Single (1)'], y0: [10, 20] });
    } finally {
      runPython(cleanupEnvScript, [env]);
    }
  });
});
