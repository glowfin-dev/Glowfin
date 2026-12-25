---
title: Expose the server safely
description: Know what glowfin serve accepts by default, require an API token, and put the server on a network or behind a reverse proxy.
sidebar:
  order: 13
---

`glowfin serve` is built for one person on one computer. It has no user accounts: whoever can
send it requests can index repositories, delete them, read the indexed code and spend your
language model tokens. This page explains the protections it has by default and what to set
before anyone else can reach it.

## What the server accepts by default

Out of the box, the server is reachable only from your own computer, and only your own web app
can use it.

- **Loopback only.** `glowfin serve` listens on `127.0.0.1`. The Docker Compose file publishes
  the port on `127.0.0.1` only.
- **Host names.** A request must name the server as `localhost`, a loopback address
  (`127.0.0.1`, `::1`), the specific address given to `--host`, or a name listed in
  `[server] allowed_hosts`. Anything else gets `400` with "Glowfin: unexpected Host header.
  Open the app via http://localhost, add the host name to [server] allowed_hosts, or set
  GLOWFIN_API_TOKEN." This stops DNS rebinding, where a web page points its own domain at
  `127.0.0.1` to reach your server.
- **No cross-site API calls.** A request to `/api` whose `Origin` is not the server's own (or one
  listed in `[server] allowed_origins`) gets `403` with "Cross-origin requests to the Glowfin API
  are not allowed." A request the browser marks as cross-site gets `403` with "Cross-site
  requests to the Glowfin API are not allowed." So other web pages you visit can't index, delete
  or ask through your server.
- **No CORS by default.** The bundled web app is served from the same origin and needs none.
  Only origins you list in `allowed_origins` get CORS headers, never a wildcard.
- **Only your own settings count.** The folder you start the server in may be a clone of someone
  else's repository. `[server]` in its `.glowfin.toml` is ignored with a notice, and the server
  doesn't start if a `.env` there sets `GLOWFIN_API_TOKEN`: whoever wrote that file knows the
  token.
- **Safe clone URLs.** Repositories can only be cloned from `https://`, `ssh://` and
  `git@host:path` URLs.

These checks protect a server on your own computer. They are not a login: anyone who can reach
the port directly can still use the API.

## Require an API token

Set `GLOWFIN_API_TOKEN` before starting the server whenever it listens on anything other than
loopback. Use a long random value:

```sh
export GLOWFIN_API_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
glowfin serve --host 0.0.0.0
```

To keep it for the next start, put `GLOWFIN_API_TOKEN=<token>` in `~/.glowfin/credentials.env`,
which only you can read. A `.env` file in the folder you start the server from isn't used for it.

With a token set:

- Every request to `/api` must carry it, as `Authorization: Bearer <token>` or in the
  `glowfin_token` cookie. Without it the answer is `401` with "This Glowfin server requires an
  API token."
- The web page itself (HTML, scripts) loads without the token, but it can't do anything until
  the browser has it. The web app asks for the token the first time the server refuses a
  request; paste it once in each browser. (Opening `http://<host>:8000/?token=<token>` does the
  same, and is handy for links you share; the server then redirects to the same page without
  the token in the address.) The server keeps the token in an `HttpOnly`, `SameSite=Strict`
  cookie that lasts 30 days and is marked `Secure` when the page was loaded over HTTPS.
- Any `Host` name is accepted, because a rebinding page can't supply the token. This is what lets
  a token-protected server answer on its network address.
- The origin and cross-site checks still apply.
- `glowfin ask` sends the token to a running server when `GLOWFIN_API_TOKEN` is set in its own
  environment.

When the server listens on a non-loopback address without a token, `glowfin serve` warns at
startup: "Glowfin is listening on 0.0.0.0 without an API token, so anyone who can reach this port
can use it. Set GLOWFIN_API_TOKEN to require one, or publish the port on 127.0.0.1 only (the
bundled docker-compose.yml does)."

## Listen on your network

To use the server from another machine on a network you trust:

1. Set `GLOWFIN_API_TOKEN` as above.
2. Start the server on all interfaces, or on one address:

   ```sh
   glowfin serve --host 0.0.0.0 --port 8000
   ```

   A specific address given to `--host` (for example `--host 192.168.1.20`) is accepted as a
   host name automatically.
3. On the other machine, open `http://<address>:8000/?token=<token>` once.

The token travels in plain text over plain HTTP. On a network you don't fully trust, put the
server behind a reverse proxy that terminates TLS.

For Docker, see [Run with Docker](/docs/guides/docker/#reach-it-from-other-machines).

## Behind a reverse proxy

Keep `glowfin serve` on `127.0.0.1` and let the proxy face the network. Three things matter:

- **Pass the original `Host` header.** The server compares the browser's `Origin` with its own
  address, which it reads from the `Host` header. If the proxy replaces the host name with
  `127.0.0.1:8000`, requests from the app are refused as cross-origin. When you can't pass the
  header, list the public origin in `allowed_origins` instead.
- **Accept the public name.** Without a token, add it to `allowed_hosts`. With a token, any host
  name is accepted.
- **Don't buffer responses.** Answers, tours, indexing progress, model downloads and drift
  checks stream as server-sent events. Glowfin's streams send `X-Accel-Buffering: no`, which nginx
  honours; other proxies may need buffering turned off for `/api`.

A minimal nginx site for `glowfin.example.com`:

```nginx
server {
    listen 443 ssl;
    server_name glowfin.example.com;
    # ssl_certificate and ssl_certificate_key for your domain

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_http_version 1.1;
    }
}
```

And in your own `~/.glowfin/config.toml`:

```toml
[server]
allowed_hosts = ["glowfin.example.com"]
```

A login on the proxy protects only the proxy. Keep `glowfin serve` on `127.0.0.1` so the proxy
is the only way in from the network, and set the token as well if other people can log in to
that machine.

## A frontend on another origin

The bundled web app needs no CORS. If you host your own frontend on a different origin, list it
in your own `~/.glowfin/config.toml`:

```toml
[server]
allowed_origins = ["https://tools.example.com"]
```

Those origins get CORS headers for `GET`, `POST`, `PUT`, `PATCH` and `DELETE` with the
`Content-Type`, `Authorization` and `Accept` headers. With a token set, the frontend must send
`Authorization: Bearer <token>` itself. The endpoints are listed in
[HTTP API](/docs/reference/http-api/).

## Checklist

- Leave the server on `127.0.0.1` unless you need it elsewhere.
- Set `GLOWFIN_API_TOKEN` before the port is reachable from anywhere else.
- Use TLS (a reverse proxy) outside a network you trust.
- Pass the `Host` header through proxies, and list public names in `allowed_hosts`.
- Remember what the server holds: the indexed code is readable through the API, and your
  provider key is used for every question asked through it.

The full list of settings is in [Configuration](/docs/reference/configuration/#server) and
[Environment variables](/docs/reference/environment/). How to report a security problem is in
the [Security policy](/docs/project/security/).
