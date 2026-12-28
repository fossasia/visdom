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

function runPython(script, env) {
  const result = spawnSync(getPythonExecutable(), ['-c', script, env], {
    encoding: 'utf-8',
  });
  expect(result.status, result.stderr).toBe(0);
}

const createScript = `
import sys, numpy as np, visdom
viz = visdom.Visdom(port=8098, env=sys.argv[1], use_incoming_socket=False, raise_exceptions=True)
viz.line(Y=np.arange(5), win='resized', opts=dict(
    title='Preserved title', xlabel='Time', legend=['Series'],
    width=600, height=400, marginleft=37, marginright=41, marginbottom=73,
))
`;

const resizeScript = `
import json, sys, visdom
viz = visdom.Visdom(port=8098, env=sys.argv[1], use_incoming_socket=False, raise_exceptions=True)
before = json.loads(viz.get_window_data(win='resized'))
viz.update_window_opts(win='resized', opts=dict(width=420, height=320))
after = json.loads(viz.get_window_data(win='resized'))
assert after['width'] == 420 and after['height'] == 320
assert after['content']['layout'] == before['content']['layout'], 'Resizing changed the stored layout'
`;

test('a size-only options update preserves the rendered plot layout', async ({
  page,
}) => {
  const env = `window_options_${Math.floor(Math.random() * 1e6)}`;
  runPython(createScript, env);
  await page.goto(`/env/${env}`);

  const plot = page.locator('.plotly-graph-div').first();
  const readLayout = () =>
    plot.evaluate((graph) => ({
      title: graph._fullLayout?.title.text,
      xlabel: graph._fullLayout?.xaxis.title.text,
      showlegend: graph._fullLayout?.showlegend,
      margin: {
        l: graph._fullLayout?.margin.l,
        r: graph._fullLayout?.margin.r,
        b: graph._fullLayout?.margin.b,
      },
    }));
  const expected = {
    title: 'Preserved title',
    xlabel: 'Time',
    showlegend: true,
    margin: { l: 37, r: 41, b: 73 },
  };
  await expect.poll(readLayout).toEqual(expected);
  const revision = await plot.evaluate((graph) => graph.layout.datarevision);

  runPython(resizeScript, env);

  await expect
    .poll(() => plot.evaluate((graph) => graph.layout.datarevision))
    .not.toBe(revision);
  await expect.poll(readLayout).toEqual(expected);
  // Check a fresh environment load as well as the live update.
  await page.reload();
  await expect.poll(readLayout).toEqual(expected);
  await expect(plot.locator('.gtitle')).toHaveText('Preserved title');
  await expect(plot.locator('.gtitle')).toBeVisible();
});
