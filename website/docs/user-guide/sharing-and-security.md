---
sidebar_position: 7
title: Sharing & Security
description: Share visualizations with collaborators and secure your server
---

# Sharing & Security

Visdom is designed for collaborative visualization. You can share environments via URL, set up authentication, and control access.

## Sharing via URL

Every environment is accessible at a unique URL:

```
http://<your-server>:8097/env/<environment_name>
```

Share this URL with collaborators to give them read/write access to that environment. Anyone who can reach the server can view and modify it.

## Authentication

By default, Visdom runs **without authentication**. For any shared or production deployment, enable login:

```bash
visdom -enable_login
```

The server will prompt you for a username and password on first launch.

### Non-interactive login

Set credentials via environment variables for automated or headless setups:

```bash
export VISDOM_USERNAME=myuser
export VISDOM_PASSWORD=mypass
export VISDOM_USE_ENV_CREDENTIALS=1
visdom -enable_login
```

:::warning
Never hardcode credentials in scripts or commit them to version control. Use a secrets manager or environment variables set outside your codebase.
:::

### Brute-force protection

Failed logins are counted per client address. Ten rejected attempts lock that client out for one fixed 60-second wait — the wait never grows, however many more failures arrive — and a successful login clears the count. Correct logins are never counted, so any number of clients starting at once with the right password all get in. While locked out the endpoint answers `429 Too Many Requests` with a `Retry-After` header, and the credentials are not even checked — the login form shows the advertised wait rather than reporting a wrong password.

Behind a reverse proxy the server sees every visitor as the proxy's own address, so their lockouts would pool into one shared budget. Start the server with `-use_forwarded_client_ip` and have the proxy forward the visitor's address, as in the [reverse proxy](#using-a-reverse-proxy) example, and each visitor's real address is counted separately.

### Connecting with credentials

```python
vis = visdom.Visdom(
    server='http://my-server',
    port=8097,
    username='myuser',
    password='mypass',
)
```

## Binding to localhost

To prevent access from other machines on the network:

```bash
visdom -enable_login -bind_local
```

With `-bind_local`, the server only accepts connections from `127.0.0.1`. Use an SSH tunnel for remote access:

```
# In your local ~/.ssh/config
Host myserver
    HostName remote-machine.example.com
    LocalForward 127.0.0.1:8097 127.0.0.1:8097
```

Then connect via `ssh myserver` and access `http://localhost:8097` locally.

## Cookie management

Visdom uses secure cookies for authenticated sessions. If you need to reset cookies:

```bash
visdom -enable_login -force_new_cookie
```

You can also provide cookies programmatically:

```bash
export VISDOM_COOKIE=<cookie_value>
```

## Read-only mode

Start the server in read-only mode to prevent modifications:

```bash
visdom -readonly
```

In read-only mode, users can view environments but cannot create, modify, or delete visualizations.

## Using a reverse proxy

For production deployments, place Visdom behind a reverse proxy (e.g., Nginx) with HTTPS:

```nginx
server {
    listen 443 ssl;
    server_name visdom.example.com;

    ssl_certificate /path/to/cert.pem;
    ssl_certificate_key /path/to/key.pem;

    location / {
        proxy_pass http://127.0.0.1:8097;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

:::note
The `Upgrade` and `Connection` headers are required for WebSocket support, which Visdom uses for real-time updates and callbacks.
`X-Forwarded-Proto` tells Visdom the browser connected over HTTPS, so the login cookie is marked `Secure`.
:::

:::warning
When the server is behind a proxy, start it with `visdom -use_forwarded_client_ip`. The proxy's own address then no longer stands in for every visitor, so the [brute-force protection](#brute-force-protection) counts each visitor's real address instead of pooling all of them into one budget. Only enable this flag when the server is reachable solely through a proxy that overwrites `X-Forwarded-For` and `X-Real-IP` rather than passing client-supplied values through — a client that could set those headers itself would otherwise claim a different address on every attempt and never be counted.
:::

## Custom base URL

If Visdom is served under a subpath:

```bash
visdom -base_url /visdom/
```

Then access at `http://your-server/visdom/`.
