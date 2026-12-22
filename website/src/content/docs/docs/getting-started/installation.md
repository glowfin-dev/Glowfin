---
title: Installation
description: Install Glowfin with pipx, uv, pip or Docker, connect a language model and check the setup.
sidebar:
  order: 1
---

Glowfin is one Python package. It installs the `glowfin` command, and the same command serves
the web app and the MCP server for coding agents. It runs on the CPU: no GPU and no PyTorch are
needed.

## Requirements

- **Linux, macOS on Apple Silicon, or 64-bit Windows** on an Intel or AMD processor. Linux works
  on both x86-64 and ARM64. Macs with an Intel processor and Windows on ARM can't install the
  package, because LanceDB, the database Glowfin keeps its indexes in, has no builds for them;
  on those machines, use [Docker](#docker), which runs Glowfin in Linux.
- **Python 3.11 or newer.**
- **Git**, to read repositories and their history.
- **About 1 GB of disk** for the local search and checking models, downloaded once, plus an index
  for each repository you add (in `~/.glowfin`, which on Windows is `%USERPROFILE%\.glowfin`).
- **A language model for answers**: an API key for a hosted provider (the default, Groq, has a
  free tier) or [Ollama](https://ollama.com) on your own machine. Search, diagrams, issue lookup
  and most documentation checks work without one.

## Install the package

Glowfin is a command-line tool, so an isolated install keeps its dependencies apart from your
projects. With [pipx](https://pipx.pypa.io):

```sh
pipx install glowfin
```

With [uv](https://docs.astral.sh/uv/):

```sh
uv tool install glowfin
```

Or with pip, inside a virtual environment:

```sh
pip install glowfin
```

## Connect a language model

Glowfin uses [Groq](https://console.groq.com/keys) by default. Create a free key there and save
it:

```sh
glowfin config set-key groq
```

The key is asked for without being shown, and saved in `~/.glowfin/credentials.env`, readable
only by you. Setting `GROQ_API_KEY` in your environment works too. To use Anthropic, OpenAI,
Gemini, a local model or any OpenAI-compatible server instead, see
[Choosing a language model](/docs/getting-started/models/).

## Download the local models

Search, reranking and answer checking run on four small models on your machine. The first
command that needs them downloads them from Hugging Face and says so. To download them up front
(before going offline, for example):

```sh
glowfin models pull
glowfin models list    # which models are downloaded
```

After that, Glowfin needs no network access except for calls to your language model provider.
The models and their exact versions are listed in [Local models](/docs/reference/models/).

## Check the setup

```sh
glowfin doctor
```

`glowfin doctor` checks your settings, the API key (against the provider's list of models, which
costs no tokens), the local models, free disk space, your indexes and the web app. Each problem
comes with the command that fixes it. `glowfin doctor --fix` downloads missing models and rebuilds
indexes made by an older version; `--offline` skips the checks that need the network.

## Shell completion

Commands, options and the names of your indexed repositories complete with Tab after:

```sh
glowfin --install-completion
```

Restart the shell afterwards.

## Docker

The repository includes a `Dockerfile` and a `docker-compose.yml` that run the web app on
port 8000, reachable only from your own machine:

```sh
git clone https://github.com/glowfin-dev/Glowfin
cd Glowfin
GROQ_API_KEY=gsk_... docker compose up
```

Then open `http://localhost:8000`. Indexes and models are kept in a Docker volume between
restarts.

Every release is also published as an image for `linux/amd64` and `linux/arm64`, so you can run
Glowfin without cloning the repository or installing Python:

```sh
docker run --rm -p 127.0.0.1:8000:8000 \
  -v glowfin-data:/data \
  -e GROQ_API_KEY \
  ghcr.io/glowfin-dev/glowfin
```

Then open `http://localhost:8000`. `-e GROQ_API_KEY` passes the key from your shell, so make sure it's set there before the command is run.

Indexing your own folders from the container and other options are covered in
[Run with Docker](/docs/guides/docker/).

## From source

To work on Glowfin itself, clone the repository and install it with its development tools:

```sh
git clone https://github.com/glowfin-dev/Glowfin
cd Glowfin
uv sync --extra dev
./scripts/build.sh    # builds the web app (needs Node.js)
```

[Contributing](/docs/project/contributing/) covers the tests, the quality checks and the
development server.

## Next

- [Quickstart](/docs/getting-started/quickstart/): index a repository and ask your first
  question.
- [Upgrade, move or uninstall](/docs/guides/upgrading/)
