---
title: Environment variables
description: Every environment variable Glowfin reads, with its default.
sidebar:
  order: 3
---

Environment variables (and a `.env` file in the current folder) take precedence over every
configuration file. See [Configuration](/docs/reference/configuration/) for the full order.
A server address in a `.env` file has to be
[allowed](/docs/reference/configuration/#addresses-set-by-a-project) first.

| Variable | Default | Purpose |
|---|---|---|
| `GROQ_API_KEY` | none | Required for the default Groq backend. |
| `ANTHROPIC_API_KEY` | none | Required when `llm_backend = "anthropic"`. |
| `OPENAI_API_KEY` | none | Required when `llm_backend = "openai"`. |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Used when `llm_backend = "ollama"`. |
| `GLOWFIN_DATA_DIR` | `~/.glowfin` | Where all indexes are stored on disk. |
| `GLOWFIN_LOG_LEVEL` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR`. |
| `GLOWFIN_API_TOKEN` | none | Require this token on every API call of `glowfin serve`. Set it whenever the server listens on a network address. Not read from a `.env` file. |
| `GLOWFIN_LLM_BACKEND`, `GLOWFIN_LLM_MODEL`, `GLOWFIN_LLM_BASE_URL` | none | Override `llm_backend`, `llm_model` and `base_url` from `[generation]`, for one shell or container. |
| `GLOWFIN_LLM_API_KEY` | none | API key for the `openai-compatible` backend (local servers don't need one). |
| `GLOWFIN_CONFIG_DIR` | `~/.glowfin` | Where your own `config.toml` and saved API keys (`credentials.env`) live. |
| `GLOWFIN_SERVER_URL` | `http://127.0.0.1:8000` | The `glowfin serve` that `glowfin ask` answers through when it runs the same version on the same data. |
| `HF_HOME` | `~/.cache/huggingface` | Where the local model files are cached (standard Hugging Face location). |

The names used before the rename to Glowfin (`REPOLENS_DATA_DIR`, `REPOLENS_LOG_LEVEL`,
`.repolens.toml`, `.repolensignore`, `~/.repolens`) are still read when the new ones are absent.

`GITHUB_TOKEN` (or `GH_TOKEN`) is used by `glowfin issue` to read an issue when the GitHub CLI
isn't installed. For a GitHub Enterprise server, `GH_HOST` names the server and
`GH_ENTERPRISE_TOKEN` holds its token. In GitHub Actions, the [docs check](/docs/tutorials/drift-in-ci/) and the
[bot](/docs/guides/github-bot/) also read the variables Actions sets for every job
(`GITHUB_REPOSITORY`, `GITHUB_EVENT_NAME`, `GITHUB_EVENT_PATH`).
