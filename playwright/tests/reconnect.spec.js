/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { spawn } = require('child_process');
const { once } = require('events');
const { mkdtemp, rm } = require('fs/promises');
const net = require('net');
const os = require('os');
const path = require('path');
const { test, expect, errors } = require('@playwright/test');
const { getPythonExecutable } = require('../support/helpers');

async function freePort() {
  const listener = net.createServer();
  listener.listen(0, '127.0.0.1');
  await once(listener, 'listening');
  const { port } = listener.address();
  listener.close();
  await once(listener, 'close');
  return port;
}

test('reconnects after a drop but respects manual disconnect', async ({
  page,
  request,
}, testInfo) => {
  test.setTimeout(60000);
  const polling = testInfo.config.metadata.transport === 'polling';
  const port = await freePort();
  const url = `http://127.0.0.1:${port}`;
  const online = page.getByRole('button', { name: 'online' });
  const offline = page.getByRole('button', { name: 'offline' });
  const envPath = await mkdtemp(path.join(os.tmpdir(), 'visdom-reconnect-'));
  let server;

  async function isReachable() {
    const res = await request.get(url, { timeout: 1000 }).catch(() => null);
    return res?.ok() || false;
  }

  async function startServer() {
    const args = [
      '-m',
      'visdom.server',
      '-port',
      String(port),
      '-env_path',
      envPath,
    ];
    if (polling) args.push('-use_frontend_client_polling');
    server = spawn(getPythonExecutable(), args, { stdio: 'ignore' });
    await once(server, 'spawn');
    await expect.poll(isReachable, { timeout: 15000 }).toBe(true);
  }

  async function stopServer() {
    if (server?.kill('SIGKILL')) {
      await once(server, 'exit');
    }
  }

  try {
    await startServer();
    // Registration triggers the environment request on both transports.
    await Promise.all([
      page.waitForResponse(url + '/env/main'),
      page.goto(url),
    ]);
    await expect(online).toBeVisible();

    await stopServer();
    await expect(offline).toBeVisible();
    await Promise.all([
      page.waitForResponse(url + '/env/main', { timeout: 25000 }),
      startServer(),
    ]);
    await expect(online).toBeVisible();

    await online.click();
    await expect(offline).toBeVisible();
    expect(await isReachable()).toBe(true);
    // Watch for a new connection beyond the first retry plus jitter.
    await expect(
      page.waitForEvent(polling ? 'request' : 'websocket', {
        predicate: (event) =>
          !polling ||
          (event.method() === 'GET' && event.url() === url + '/socket_wrap'),
        timeout: 2000,
      })
    ).rejects.toThrow(errors.TimeoutError);
    await expect(offline).toBeVisible();
  } finally {
    await stopServer().finally(() =>
      rm(envPath, { recursive: true, force: true })
    );
  }
});
