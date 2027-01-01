---
sidebar_position: 3
title: Command Line Options
description: Server command line options and configuration
---

# Command Line Options

The following options can be provided to the server:

| Option | Description |
|--------|-------------|
| `-port` | The port to run the server on |
| `-hostname` | The hostname to run the server on |
| `-base_url` | The base server url (default = `/`) |
| `-env_path` | The path to the serialized session to reload |
| `-logging_level` | Logging level (default = INFO). Accepts both standard text and numeric logging values |
| `-readonly` | Flag to start server in readonly mode |
| `-enable_login` | Flag to setup authentication for the server, requiring a username and password to login |
| `-force_new_cookie` | Flag to reset the secure cookie used by the server, invalidating current login cookies. Requires `-enable_login` |
| `-bind_local` | Flag to make the server accessible only from localhost |
| `-eager_data_loading` | By default visdom loads environments lazily upon user request. Setting this flag lets visdom pre-fetch all environments upon startup |
| `-save_interval` | Seconds between automatic saves of changed environments (default = 30). Set to 0 to disable the timer |
| `-save_threshold` | Save an environment early once it has taken this many updates (default = 50), so a busy one is not left unsaved for a whole interval. Set to 0 to disable |
| `-use_forwarded_client_ip` | Flag to trust the client address a reverse proxy forwards (`X-Forwarded-For` / `X-Real-IP`), so per-client limits such as the login lockout count each visitor separately instead of pooling everyone behind the proxy. Only enable it when the server is reachable solely through a proxy that overwrites those headers, since a client that could set them itself would otherwise send a new address on every attempt and never be counted |
| `-env_idle_seconds` | Drop a saved environment from memory once nothing has touched it for this many seconds; it is read back from disk on next use (default = 0, keep every loaded environment in memory; otherwise at least 10) |
| `-max_poll_queue_bytes` | Maximum queued payload bytes per HTTP polling session (default 0, unlimited) |
| `-max_poll_queue_messages` | Maximum queued messages per HTTP polling session (default 0, unlimited) |

## Polling queues

For example, `visdom -max_poll_queue_bytes 16777216 -max_poll_queue_messages 1000`
allows each polling viewer or Python source up to 16 MiB of encoded message
payloads and 1,000 messages between polls. The byte count excludes Python object
overhead and the HTTP response envelope. Each successful poll drains the queue.

If the next message would exceed either limit, the server clears the queue and
closes that session. A poll on the old session reports `closed`. A viewer can
reconnect and reload the latest environment. Unread source events cannot be
replayed. Other sessions and WebSockets are unaffected.

The initial handshake and environment load also count. A single oversized pane
can close a fresh session. Set limits high enough for a complete dashboard load
and normal traffic between polls, or leave either limit at zero to disable it.

## Saving

Environments are held in memory and written to `-env_path` automatically: every
`-save_interval` seconds, and immediately once an environment has taken
`-save_threshold` updates. Only environments that changed since the last write are
saved. The write runs on a background storage thread, so a large environment
reaching disk does not hold up the requests arriving while it is written.

Loaded environments stay in memory until the server stops. On a long-running
server, set `-env_idle_seconds` to let environments that are saved and untouched
fall back to disk. An environment is never dropped while it has unsaved changes,
is being written or deleted, is displayed by a connected browser, or is in use
by a request. An environment nobody has opened
since startup (for example under `-eager_data_loading`) stays where it is. An
evicted environment reloads transparently when next used.

Setting both to 0 restores the older behaviour of saving only when asked, and once
more at shutdown.

### Stopping the server

`Ctrl-C` or `docker stop` (`SIGTERM`) shuts down in order: the listening socket
closes, queued writes finish, and every changed environment is saved before the
process exits. Nothing you plotted is lost by stopping the server normally, so
there is no need to call `vis.save()` first. A `SIGKILL` still cannot be caught,
and loses whatever the last autosave did not cover.

Under `docker stop` that guarantee lasts only as long as the stop timeout:
Docker sends `SIGKILL` once it expires, which can interrupt the final save if
the queued writes have not finished. Give deployments holding large environments
a grace period to match, with `docker stop -t` or `stop_grace_period` in Compose.

## Authentication

:::danger Security
By default, Visdom runs **without authentication**. Anyone who can reach the server can view and modify your environments. For any shared or production deployment, always use `-enable_login` and `-bind_local`:

```bash
visdom -enable_login -bind_local
```
:::

When the `-enable_login` flag is provided, the server asks user to input credentials using terminal prompt. Alternatively, you can setup environment variables for non-interactive login:

```bash
VISDOM_USERNAME=<your-username>
VISDOM_PASSWORD=<your-password>
VISDOM_USE_ENV_CREDENTIALS=1 visdom -enable_login
```

:::warning
Never hardcode real credentials in scripts or commit them to version control. Use a secrets manager or environment variables set outside your codebase.
:::

This setup is useful when launching `visdom` server from a bash script or from a Jupyter notebook.

You can also use the `VISDOM_COOKIE` variable to provide cookies value if the cookie file wasn't generated, or the flag `-force_new_cookie` was set.
