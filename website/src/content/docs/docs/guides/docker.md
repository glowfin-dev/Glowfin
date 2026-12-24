---
title: Run with Docker
description: Run the Glowfin image with Docker or Docker Compose, keep its data in a volume and index folders from your computer.
sidebar:
  order: 12
---

Every release is published as a Docker image for `linux/amd64` and `linux/arm64`, so you can run
`glowfin serve` (the web app and the API) in a container with no Python setup on your machine.
The repository also has a `Dockerfile` and a `docker-compose.yml` if you would rather build the
image yourself.

## Start it with Docker Compose

```sh
git clone https://github.com/glowfin-dev/Glowfin.git
cd Glowfin
GROQ_API_KEY=gsk_... docker compose up
```

Then open [http://localhost:8000](http://localhost:8000). Instead of passing the key on the
command line, you can put `GROQ_API_KEY=gsk_...` in a `.env` file next to `docker-compose.yml`;
Docker Compose reads it.

The first `docker compose up` builds the image, which takes a few minutes. The first start of
the container then downloads the local models (about 1 GB) into the data volume. Later starts
reuse them and work offline, apart from calls to your language model provider.

## What the image contains

The `Dockerfile` builds in three stages: the React web app, then a Python wheel with the web app
inside it, then a slim `python:3.12-slim` runtime image with only git and that wheel installed.
The container:

- runs as a user named `app` with uid 1000;
- keeps all data in `/data` (`GLOWFIN_DATA_DIR=/data`), declared as a volume;
- keeps settings and API keys saved from the web app in `/data/config`
  (`GLOWFIN_CONFIG_DIR`), so they outlive the container too;
- keeps the model cache in `/data/.cache/huggingface` (`HF_HOME`), so models survive restarts;
- runs `glowfin serve --host 0.0.0.0 --port 8000`.

The build context leaves out `.env`, `.glowfin.toml` and other local files (see
[`.dockerignore`](https://github.com/glowfin-dev/Glowfin/blob/main/.dockerignore)), so no key
or local setting is baked into the image.

## What the compose file sets up

| Setting | Value | Why |
|---|---|---|
| Port | `127.0.0.1:8000:8000` | Published on the loopback interface only, so other machines can't reach it. |
| Volume | `glowfin-data` mounted at `/data` | Indexes, briefs, drift reports, caches and models persist across restarts and rebuilds. |
| `GLOWFIN_DATA_DIR` | `/data` | Where Glowfin keeps its data. |
| `GLOWFIN_LOG_LEVEL` | `INFO` | Request and progress logs in `docker compose logs`. |
| `GROQ_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` | from your shell or `.env` | Keys for the hosted backends. Empty when unset. |
| `GLOWFIN_API_TOKEN` | from your shell or `.env` | Requires a token on every API call. Empty (no token) when unset. |
| Restart policy | `unless-stopped` | The container comes back after a reboot unless you stopped it. |

What's in `/data` is described in [Data directory](/docs/reference/data-directory/).

## Settings saved in the web app

Settings and API keys saved from the web app's **Settings** page go to `config.toml` and
`credentials.env` in `/data/config`, inside the volume, so a recreated container (for example
after `docker compose down` or a rebuild) keeps them. Environment variables take precedence over
the saved files (see [Environment variables](/docs/reference/environment/)), so you can also keep
every setting in the compose file or `.env`.

## Choose another backend

The compose file passes the Groq, Anthropic and OpenAI keys. To pick the backend and model
without the web app, add the `GLOWFIN_LLM_*` variables to the override file:

```yaml
services:
  glowfin:
    environment:
      - GLOWFIN_LLM_BACKEND=anthropic
      - GLOWFIN_LLM_MODEL=claude-sonnet-5-5
```

For an OpenAI-compatible server, set `GLOWFIN_LLM_BACKEND=openai-compatible`,
`GLOWFIN_LLM_BASE_URL` and, if the server needs one, `GLOWFIN_LLM_API_KEY`.

For Ollama running on the host, remember that `localhost` inside the container is the container
itself. Point `OLLAMA_BASE_URL` at the host, for example:

```yaml
services:
  glowfin:
    environment:
      - GLOWFIN_LLM_BACKEND=ollama
      - OLLAMA_BASE_URL=http://host.docker.internal:11434
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

The `extra_hosts` line is needed on Linux; Docker Desktop defines `host.docker.internal` on its
own. Ollama must listen on an address the container can reach. See
[Choosing a language model](/docs/getting-started/models/) for the backends.

## Index folders from your computer

The container only sees its own file system. A clone URL works as it is: Glowfin clones it into
`/data/clones`. To index a folder from your computer, mount it into the container and add it by
its path inside the container:

```yaml
services:
  glowfin:
    volumes:
      - ~/code:/projects
```

Then add `/projects/my-project` as a **Folder on this computer** in the web app. The files must
be readable by uid 1000, the container's user. Citations show paths relative to the repository,
but **Open in editor** links use the path inside the container, so they only open on your
computer if the folder has the same path there (mount `~/code` at the same absolute path to get
that).

If a mounted repository belongs to another uid, git refuses to read it and `glowfin drift --ci`
fails. If you trust the repository, run the `git config --global --add safe.directory` command
from the message inside the container.

## Run CLI commands in the container

Every `glowfin` command is available inside the running container and uses the same data:

```sh
docker compose exec glowfin glowfin doctor
docker compose exec glowfin glowfin index https://github.com/pallets/flask.git
docker compose exec glowfin glowfin list
```

## Run without Compose

```sh
docker run --rm -p 127.0.0.1:8000:8000 \
  -v glowfin-data:/data \
  -e GROQ_API_KEY \
  ghcr.io/glowfin-dev/glowfin
```

`-e GROQ_API_KEY` passes the variable from your shell. Keep `127.0.0.1:` in the port mapping
unless you have set an API token.

## Reach it from other machines

The server has no login. Inside the container it listens on all interfaces, so the published
port decides who can reach it. Before publishing it beyond `127.0.0.1`:

1. Set `GLOWFIN_API_TOKEN` to a long random value (in `.env` or your shell).
2. Change the port mapping in an override file, for example `- "8000:8000"`.
3. Open `http://<host>:8000/?token=<token>` once in each browser. The page stores the token in
   a cookie and removes it from the address.

Without a token, `glowfin serve` prints a warning at startup that anyone who can reach the port
can use it. Read [Expose the server safely](/docs/guides/exposing-the-server/) before you do
this, especially for TLS and reverse proxies.

## Update

With Docker Compose, from your clone:

```sh
git pull
docker compose build
docker compose up -d
```

If you run the published image, pull the new one, then stop the container and start it again with
the same `docker run` command as above:

```sh
docker pull ghcr.io/glowfin-dev/glowfin
```

The volume keeps your indexes. If the new version needs them rebuilt, the web app says "This
repository needs indexing again" with an **Index again** button, or run:

```sh
docker compose exec glowfin glowfin doctor --fix
```

See [Upgrade, move or uninstall](/docs/guides/upgrading/).

## Remove it

```sh
docker compose down        # stop and remove the container, keep the volume
docker compose down -v     # also delete the volume: every index, brief, report and model
```
