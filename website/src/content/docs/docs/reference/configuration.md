---
title: Configuration
description: Where settings come from, and every key of .glowfin.toml with its default.
sidebar:
  order: 2
---

Glowfin is configured from these sources, highest precedence first:

1. Environment variables (and a `.env` file).
2. API keys saved from the web app's settings (`~/.glowfin/credentials.env`, readable only by
   you).
3. The project's `.glowfin.toml`, then your own `~/.glowfin/config.toml`. Both are read; a key
   set in the project file wins over the same key in yours.
4. Built-in defaults.

The `.env` file and `.glowfin.toml` in the folder you run Glowfin from may come from someone
else's repository, so they can't choose [where your key and code are
sent](#addresses-set-by-a-project) or [who may use `glowfin serve`](#server).

The web app's **Settings** and `glowfin config` write to `~/.glowfin/config.toml` and
`credentials.env`, keeping any comments and keys you wrote by hand. A setting fixed by an
environment variable or the project file is shown there as read-only. `GLOWFIN_CONFIG_DIR`
moves both files.

```bash
glowfin config show                        # every setting in effect, and what fixes it
glowfin config set generation.llm_model openai/gpt-oss-20b
glowfin config set budget 150000           # short names: backend, model, endpoint, budget, editor
glowfin config unset model                 # back to the default
glowfin config set-key groq                # save an API key (asked for, never echoed)
```

`glowfin config set` checks a value against the settings schema before writing it.

Commented examples of both files are in the repository:
[`.glowfin.toml.example`](https://github.com/glowfin-dev/Glowfin/blob/main/.glowfin.toml.example)
and [`.env.example`](https://github.com/glowfin-dev/Glowfin/blob/main/.env.example).

Environment variables are listed in [Environment variables](/docs/reference/environment/).

## `.glowfin.toml`

### `[index]`

| Key | Default | Purpose |
|---|---|---|
| `languages` | python, go, javascript, typescript, rust, c, cpp, java, ruby, php, csharp, kotlin, swift, objc, bash, ocaml, sql, dart, perl, julia, lua, solidity, scala, zig, elixir | Code languages to index; files in other languages are skipped. |
| `include_docs` | `true` | Also index docs, configuration and build files (README, `docs/`, `pyproject.toml`, Dockerfile, Makefile, CI workflows, notebooks), so setup questions can be answered. Code is still preferred for questions about behaviour. |
| `embedding_model` | `jinaai/jina-embeddings-v2-small-en` | Embedding model for search by meaning, run locally with ONNX Runtime. The default is small and fast; `jinaai/jina-embeddings-v2-base-code` (the default before v0.2) is trained on code and finds the right code slightly more often (159 vs 156 of 184 benchmark questions), but indexes about 3x slower. Any Hugging Face repo with `onnx/model.onnx` and `tokenizer.json` works (pin with `org/model@<commit>`, pick another ONNX file with `#<path>`). Changing it requires re-indexing. |
| `max_chunk_tokens` | `512` | Token budget per chunk. Bigger definitions are split into their parts; small neighbours are merged up to it. Changing it rebuilds the index. |
| `chunk_overlap_tokens` | `0` | For definitions too long for one chunk: a window's last lines, at least this many tokens of them, are repeated at the start of the next window. |
| `ignore_file` | `.glowfinignore` | Gitignore-style patterns applied before any file is read (lock files, dependencies and build output are always skipped). |
| `embed_tests` | `false` | Also make tests, fixtures and test data searchable by meaning. They are always indexed and found by words and names; in many projects they are half of the code, so embedding them doubles the indexing time. |

### `[retrieval]`

| Key | Default | Purpose |
|---|---|---|
| `top_k_dense` | `20` | Candidates from the dense vector index. |
| `top_k_bm25` | `20` | Candidates from the keyword (BM25 full-text) index. |
| `top_k_rerank` | `8` | Candidates kept after reranking. |
| `reranker` | `cross-encoder/ms-marco-MiniLM-L-6-v2` | Fast first-pass reranker: scores every candidate. |
| `precise_reranker` | `Alibaba-NLP/gte-reranker-modernbert-base` | Slower, more accurate reranker (trained on code) that re-scores the best `precise_rerank_top` candidates. On the retrieval benchmark it puts the answering code in the top 3 for 87% of questions instead of 71%, for about 2 s more per question. Set to `""` to skip it. |
| `precise_rerank_top` | `10` | How many of the first pass's best candidates the precise reranker re-scores. |
| `graph_expansion_hops` | `0` | `1` adds the callers and callees of the top candidates (resolved through imports) before reranking. Off by default: it found no extra answers on the retrieval benchmark and adds about 0.4 s per question. |
| `max_context_tokens` | `3000` | Upper bound on code sent to the LLM per question (estimated at 4 characters per token; real counts run higher for code). Lowering it to 2000 makes answers about a quarter cheaper, but on the answer benchmark 3 more of 18 answers then missed the code that answers the question. |

### `[generation]`

| Key | Default | Purpose |
|---|---|---|
| `llm_backend` | `groq` | `groq` / `anthropic` / `openai` / `openai-compatible` / `ollama`. `openai-compatible` is any server that speaks the OpenAI chat API: OpenRouter, Gemini's OpenAI endpoint, LM Studio, vLLM, llama.cpp. |
| `llm_model` | `openai/gpt-oss-120b` | Model id for the selected backend. |
| `base_url` | none | Endpoint for `openai-compatible` (for example `http://localhost:1234/v1`); also overrides the Groq or OpenAI endpoint when set. |
| `allowed_endpoints` | `[]` | Addresses a project's own files may set. Read from your own `~/.glowfin/config.toml` only. See [Addresses set by a project](#addresses-set-by-a-project). |
| `fallback_model` | `openai/gpt-oss-20b` on Groq | Model to switch to, with a notice, when the provider reports the daily quota for `llm_model` is used up. `""` turns it off. |
| `reasoning_effort` | provider default | `low` / `medium` / `high` for models that reason (gpt-oss, o-series). Reasoning tokens count against rate limits. |
| `max_answer_tokens` | `2048` | Maximum tokens per generated answer, reasoning included. |
| `max_retries` | `2` | Regenerations allowed when no sentence of an answer could be verified. |
| `grounding_threshold` | `0.5` | Answers scoring below this are flagged as low grounding. |
| `redact_secrets` | `true` | Mask API keys, tokens and private keys in code before it is sent to a hosted LLM (never applied to Ollama). |
| `daily_token_budget` | `0` | Stop calling the LLM once this many tokens were used today (`0`: no limit). Cached prompt tokens don't count. See `glowfin usage`. |

#### Addresses set by a project

A project's `.glowfin.toml` can set `base_url`, for a team that shares a model server, and a
`.env` file can set `GLOWFIN_LLM_BASE_URL` or `OLLAMA_BASE_URL`. In a repository you cloned,
those files are someone else's, and that address would receive your API key and the code. So
Glowfin sends nothing to an address from these files until you allow it, once per computer:

```sh
glowfin config set allowed_endpoints https://llm.example.com/v1
```

Separate several addresses with commas. The command replaces the list, so include the ones you
allowed before. You don't need to allow:

- servers on your own computer (`localhost`, `127.0.0.1`);
- the address in your own `~/.glowfin/config.toml`;
- one set by a real environment variable, which is how to set it in CI and containers.

### `[drift]`

| Key | Default | Purpose |
|---|---|---|
| `ci_mode` | `false` | `glowfin drift` always behaves as with `--ci`: it exits non-zero when documentation is stale or contradicted (at `fail_on` confidence or above). |
| `max_llm_statements` | `60` | Most statements the LLM check asks about per run that no earlier run settled. Names, commands, files and documented values are always checked, without the LLM. Statements the code is most likely to settle go first; verdicts are kept while the code they were judged on is unchanged, so each run checks the next ones. |
| `min_confidence` | `"medium"` | The least certain findings a report lists: `high`, `medium` or `low`. Less certain ones are counted. |
| `fail_on` | `"high"` | The least certain findings that fail `--ci`. `high` findings have hard evidence: the commit that removed a name, a default the code sets differently. |
| `exclude` | `[]` | Documentation never checked (globs, such as `docs/legacy/**`). Read from the checked repository's own `.glowfin.toml`. |
| `include` | `[]` | Documentation always checked, whatever its path suggests. |
| `roles` | `{}` | Glob to role, to correct how a file is classified (`"site/archive/**" = "versioned"`). See [Which documentation is checked](/docs/concepts/drift/#which-documentation-is-checked). |
| `dismissed` | `{}` | Findings the repository has reviewed and dismissed, as a `[drift.dismissed]` table of finding ID to reason (`"9718b996513b22d3" = "Quoted on purpose: the migration example."`), or a list of IDs. Read from the checked repository's own `.glowfin.toml`; dismissed findings stay in reports but never count as problems. See [Suppress findings](/docs/guides/drift-reports/#suppress-findings). |

`severity_threshold` from 0.1 had no effect and is now ignored.

### `[glossary]`

A project's own words for its code. Questions and issues say "KCP" or "admission check" where
the code says `KubeadmControlPlane` and `AdmissionCheck`, and search by meaning doesn't know a
project's abbreviations. A term in the glossary is searched as the names it stands for, and the
answer prompt says what it means. Read from the indexed repository's own `.glowfin.toml`:

```toml
[glossary]
KCP = "KubeadmControlPlane"
"admission check" = ["AdmissionCheck", "AdmissionCheckController"]
```

Abbreviations (2 to 6 capitals) match as written, plural included (`KCPs`); other terms match in
any case. A name the code doesn't define is ignored, with a warning in the log.

Most projects need no `[glossary]`. Glowfin also reads:

- **Glossary pages**: `GLOSSARY.md`, `glossary.md` and `terminology.md` anywhere, and a
  "Glossary" or "Terminology" section in `README.md`, `CONTRIBUTING.md` or `AGENTS.md`. An entry
  counts when its definition names code in backticks, or its leading words are a type
  ("KCP: Kubeadm Control plane Provider" is `KubeadmControlPlane`).
- **The code**: an abbreviation is the type whose variables the code names that way
  (`cq *ClusterQueue`, `wl *Workload`), or else the one type with those initials that the code
  uses far more than any other. Abbreviations the code uses as words of their own
  (`TASFlavorSnapshot`) and general ones (API, HTTP, PR, CPU) are left alone.

The `[glossary]` table wins over the pages, and the pages over the code.

### `[server]`

| Key | Default | Purpose |
|---|---|---|
| `allowed_hosts` | `[]` | Extra `Host` names accepted by `glowfin serve` (localhost is always accepted). |
| `allowed_origins` | `[]` | Browser origins allowed to call the API from a separately hosted frontend. |

These are read from your own `~/.glowfin/config.toml` only, never from a project's
`.glowfin.toml`: a repository you cloned can't decide who may use your server.

By default the server only answers requests from this machine's own web app: other web pages
can't call it, and DNS-rebinding tricks are refused.

### `[ui]`

| Key | Default | Purpose |
|---|---|---|
| `editor` | `"vscode"` | Where "Open in editor" links (web app) and clickable citations (CLI) open files: `vscode`, `cursor`, `windsurf`, `zed`, `idea`, `pycharm`, `sublime` or `none`. |

### `[links]`

| Key | Default | Purpose |
|---|---|---|
| `forge` | Detect from the host | Choose the citation link format: `github`, `gitlab`, `bitbucket`, `gitea` or `azure` (Azure DevOps). `forgejo` is an alias for `gitea`. |

The checkout's setting takes precedence over host detection. To set a fallback for hosts
Glowfin doesn't recognise, run `glowfin config set links.forge gitlab`. This leaves links
for recognised hosts such as `github.com` unchanged.

For example, if `git.example.com` runs GitLab, add this to `.glowfin.toml` at the root of
the checkout, even when indexing a subfolder. The host and repository path still come from
the Git remote named `origin`.

```toml
[links]
forge = "gitlab"
```

## Ignoring files

`.glowfinignore` uses gitignore syntax and is applied before any file is read. What is always
skipped, and how to add your own patterns, is in
[Ignore files and folders](/docs/guides/ignore-files/).
