---
title: Changelog
description: Every change to Glowfin, release by release.
sidebar:
  order: 90
editUrl: https://github.com/glowfin-dev/Glowfin/edit/main/CHANGELOG.md
---

<!-- Copied from CHANGELOG.md by scripts/gen_docs.py; edit that file instead. -->

All notable changes to Glowfin (called RepoLens before 0.2) are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

Changes waiting for the next release are in [`changelog.d/`](https://github.com/glowfin-dev/Glowfin/tree/main/changelog.d/).

## [0.3.2]

### Added

- OCaml files (`.ml` and `.mli`) are indexed, with their functions, types, modules and calls. ([#70](https://github.com/glowfin-dev/Glowfin/issues/70))
- `glowfin drift` now checks Windsurf rules in `.windsurf/rules/` as agent instructions, even ones
  named like a changelog or a licence. In `trigger: glob` rules, it reports `globs` that match no
  file. ([#133](https://github.com/glowfin-dev/Glowfin/issues/133))
- `glowfin drift` checks Copilot's path-specific instructions
  (`.github/instructions/**/*.instructions.md`), including `applyTo` globs that match no file. ([#134](https://github.com/glowfin-dev/Glowfin/issues/134))

### Fixed

- `glowfin drift --no-llm` avoids importing model and indexing dependencies when checking a local project. ([#26](https://github.com/glowfin-dev/Glowfin/issues/26))
- Dart indexing and call diagrams now follow barrel exports and `part` directives, handle deferred and conditional imports, resolve local packages by declared pubspec names, recognise const and redirecting factory constructors and extension types, preserve docs across line comments, trace constructor/cascade/initializer calls with full expression receivers, and avoid spurious links to common Flutter members. If you have already indexed a Dart project, run `glowfin index --full` once to rebuild links in unchanged files. ([#103](https://github.com/glowfin-dev/Glowfin/issues/103))
- `glowfin drift --ci` now fails when git refuses to read a repository because another user owns
  it, instead of passing without checking its history. The report shows the command that fixes it. ([#124](https://github.com/glowfin-dev/Glowfin/issues/124))
- Links to cited lines now open the right page for repositories on Codeberg and on Gitea and
  Forgejo hosts, instead of a page that doesn't exist. ([#131](https://github.com/glowfin-dev/Glowfin/issues/131))
- `glowfin drift` no longer reports the file types a project doesn't use (`**/*.c`) when another glob
  of the same agent rule matches. In `globs` and in `.glowfin.toml`, each `**/` now stands for zero or
  more folders on its own, so `**/src/**/*.ts` matches `packages/web/src/index.ts`. ([#133](https://github.com/glowfin-dev/Glowfin/issues/133))
- In Cursor rules, `globs` written as a YAML list without an indent or over several lines are now
  checked, and a leading `/` is read as the repository root. ([#134](https://github.com/glowfin-dev/Glowfin/issues/134))
- `glowfin drift` skips Python files it cannot parse, such as Python 2 scripts or template files, instead of stopping with a traceback. ([#141](https://github.com/glowfin-dev/Glowfin/issues/141))
- Rust `///` doc comments are now indexed with the code they describe, as part of its lines and
  docstring. Indexes rebuild in full once, at the next `glowfin index`. ([#143](https://github.com/glowfin-dev/Glowfin/issues/143))
- LLM drift checks and `glowfin check` work again with Claude models that no longer accept a
  temperature, and with version 1.0 or later of the `anthropic` package. ([#144](https://github.com/glowfin-dev/Glowfin/issues/144))
- Empty environment variables no longer hide saved API keys or provider URLs from `.env`.
  Docker Compose users can now use keys saved in the web app without setting them again. ([#145](https://github.com/glowfin-dev/Glowfin/issues/145))
- Glowfin now keeps short cited answers and recognises claims and sentence boundaries in Russian, Chinese, Japanese, Hindi and Arabic. ([#146](https://github.com/glowfin-dev/Glowfin/issues/146))
- `glowfin diagram --mermaid` and `glowfin guide` no longer cut long lines at 80 columns, so what they
  print matches the file `--out` saves. `glowfin list`, `glowfin models list` and `glowfin usage` show
  folders and model names in full when their output is piped, and diagrams of functions with
  backticks in their names now render. ([#173](https://github.com/glowfin-dev/Glowfin/issues/173))

### Security

- The GitHub Actions no longer import Python files from the repository they check. Before, a file such as
  `json.py` in its root ran inside the Action, with the job's token and LLM key.
- Nobody can make the GitHub bot post a link or mention someone any more. HTML, reference links, bare
  addresses and some mentions passed through in answers, and in `/glowfin where`, which anyone may
  run, through a file name in the issue. Code in answers also keeps its brackets:
  `handlers[name](https://github.com/glowfin-dev/Glowfin/tree/main/event)` was posted as `handlersname`.
- Files that `.gitignore` hides are no longer indexed or checked when git refuses to read a repository, for
  example a folder mounted in Docker that another user owns. Before, Glowfin read every file there, so local
  secrets in ignored files could end up in the index. If that applies to you, run `glowfin index --full` on
  the repository to clear them.
- `glowfin issue`, the web app and the MCP tool `locate_issue` send a GitHub token only to github.com and to
  the GitHub Enterprise server you name in `GH_HOST`. Before, a link to another site that looked like a
  GitHub issue could get the token in `GITHUB_TOKEN` or `GH_TOKEN` (without the GitHub CLI) or in
  `GH_ENTERPRISE_TOKEN` (with it). If you opened such a link, replace the token. For an Enterprise server
  without the GitHub CLI, now set `GH_HOST` and `GH_ENTERPRISE_TOKEN`.
- `glowfin drift` no longer reads documentation that is a symbolic link to a file outside the repository, or
  to one git ignores, and `--fix` no longer changes such a file.
- The MCP tool `read_code` no longer reads files that `.gitignore` or `.glowfinignore` hides, such
  as a local `.env` with real keys. Coding agents got them, and so did the agent's model provider.
- A repository's own `.glowfin.toml` or `.env` can no longer send your API key and code to a server
  you didn't choose. Glowfin stops with an explanation when these files set `base_url` or
  `OLLAMA_BASE_URL`, until you allow the address with
  `glowfin config set allowed_endpoints <url>`. Addresses on your own computer still work without
  it. If your project shares a server this way, each person allows it once; in CI, set
  `GLOWFIN_LLM_BASE_URL` or the action's `llm-base-url` input.
- Secrets are masked in more places before code goes to the language model provider: in JSON and
  dictionaries, typed constants, `getenv` defaults, XML, `Bearer` and `Basic` headers, passwords in
  addresses, and hexadecimal keys. Ordinary code is no longer masked by mistake, such as
  `api_key=settings.OPENAI_API_KEY` or everything after a mention of a private key header.
- A repository's own files can no longer decide who may use `glowfin serve`. `allowed_hosts` and
  `allowed_origins` are read from your own `~/.glowfin/config.toml` only, and `GLOWFIN_API_TOKEN`
  no longer from a `.env` file in the current folder: export it, or put it in
  `~/.glowfin/credentials.env`. Docker Compose setups don't change.

## [0.3.1]

### Added

- Glowfin can now index Dart (`.dart`) files, for search, answers and diagrams. ([#19](https://github.com/glowfin-dev/Glowfin/issues/19))
- `glowfin drift` now checks the instruction files that AI coding agents read: `AGENTS.md`, `GEMINI.md`, the
  Claude Code file (CLAUDE.md), `.github/copilot-instructions.md`, `.cursor/rules/`, `.windsurfrules` and
  `.clinerules`. It finds names, commands, paths and files the code no longer has, and Cursor `globs` that
  match no file, and lists these problems first in the report. ([#22](https://github.com/glowfin-dev/Glowfin/issues/22))
- Docker images for `linux/amd64` and `linux/arm64` are now published to `ghcr.io/glowfin-dev/glowfin` with each release, tagged with the version and `latest`. The Docker guide explains how to pull the image instead of building it. ([#31](https://github.com/glowfin-dev/Glowfin/issues/31))
- Glowfin now has a [pre-commit](https://pre-commit.com/) hook, `glowfin-drift`, that stops a commit
  when the documentation no longer matches the code. It needs no LLM and no API key. See
  [Check locally before each commit](https://glowfin-dev.github.io/Glowfin/docs/tutorials/drift-in-ci/#check-locally-before-each-commit). ([#34](https://github.com/glowfin-dev/Glowfin/issues/34))
- Glowfin can now index Objective-C (`.m`) files, and links message sends to the methods they call. ([#73](https://github.com/glowfin-dev/Glowfin/issues/73))

### Changed

- `glowfin index` now skips more build, cache, and downloaded dependency folders created by
  common development tools. ([#81](https://github.com/glowfin-dev/Glowfin/issues/81))

### Fixed

- The Docker image now starts: it was missing `git`, which Glowfin needs to clone repositories and read their
  history.
- A fresh install works again: indexing no longer stops with "Tokenizer object has no attribute token_to_id". Glowfin now stays below version 1.0 of `tokenizers`, which removed functions it uses.

## [0.3.1rc1]

### Added

- Glowfin can now index Dart (`.dart`) files, for search, answers and diagrams. ([#19](https://github.com/glowfin-dev/Glowfin/issues/19))
- `glowfin drift` now checks the instruction files that AI coding agents read: `AGENTS.md`, `GEMINI.md`, the
  Claude Code file (CLAUDE.md), `.github/copilot-instructions.md`, `.cursor/rules/`, `.windsurfrules` and
  `.clinerules`. It finds names, commands, paths and files the code no longer has, and Cursor `globs` that
  match no file, and lists these problems first in the report. ([#22](https://github.com/glowfin-dev/Glowfin/issues/22))
- Docker images for `linux/amd64` and `linux/arm64` are now published to `ghcr.io/glowfin-dev/glowfin` with each release, tagged with the version and `latest`. The Docker guide explains how to pull the image instead of building it. ([#31](https://github.com/glowfin-dev/Glowfin/issues/31))
- Glowfin now has a [pre-commit](https://pre-commit.com/) hook, `glowfin-drift`, that stops a commit
  when the documentation no longer matches the code. It needs no LLM and no API key. See
  [Check locally before each commit](https://glowfin-dev.github.io/Glowfin/docs/tutorials/drift-in-ci/#check-locally-before-each-commit). ([#34](https://github.com/glowfin-dev/Glowfin/issues/34))
- Glowfin can now index Objective-C (`.m`) files, and links message sends to the methods they call. ([#73](https://github.com/glowfin-dev/Glowfin/issues/73))

### Changed

- `glowfin index` now skips more build, cache, and downloaded dependency folders created by
  common development tools. ([#81](https://github.com/glowfin-dev/Glowfin/issues/81))

### Fixed

- A fresh install works again: indexing no longer stops with "Tokenizer object has no attribute token_to_id". Glowfin now stays below version 1.0 of `tokenizers`, which removed functions it uses.

## [0.3.0]

### Added

- Releases come with signed attestations: on PyPI (Trusted Publishing) and on GitHub
  (`gh attestation verify <file> -R glowfin-dev/Glowfin`).
- The GitHub bot Action can say where to start when an issue is assigned to a contributor
  (`locate-on-assign`), and can post as a GitHub App instead of `github-actions` (`token`).

### Changed

- The project moved to [glowfin-dev/Glowfin](https://github.com/glowfin-dev/Glowfin) and the website to
  [glowfin-dev.github.io/Glowfin](https://glowfin-dev.github.io/Glowfin/). Old links redirect, but update
  `uses: sumanthd032/Glowfin@...` in workflows to `uses: glowfin-dev/Glowfin@...`.

### Security

- `glowfin serve` no longer returns files from outside the web app when a request path holds `../`; anyone who could reach the server could read files the Glowfin process can read. Upgrade if you run `glowfin serve`.

## [0.2.1]

### Added

- `glowfin --version` (or `-V`) prints the installed version.
- CI runs the test suite on Windows and macOS as well as Linux, and type-checks the code paths
  only those platforms take.

### Fixed

- Windows: running `glowfin index` twice on the same repository at once is now refused, as on
  Linux and macOS (the indexing lock used a Unix-only call and was skipped).
- Windows: removing a repository, or replacing a version of one, deletes its clone. Git's
  read-only object files used to stay behind without a word; anything that still can't be
  deleted is now reported.
- Windows: output from `git` and `gh` (issue text, commit messages, remote names) is read as
  UTF-8 instead of the system code page, which broke on text outside it.
- Windows: suggested commands quote paths with double quotes, which Command Prompt and
  PowerShell read, instead of single quotes, and `glowfin chat` no longer looks for `readline`.

### Changed

- The installation guide names the supported platforms: Linux (x86-64 and ARM64), macOS on
  Apple Silicon and 64-bit Windows. Intel Macs and Windows on ARM need Docker, because LanceDB
  has no builds for them.

## [0.2.0]

**RepoLens is now Glowfin.** The package is published as `glowfin` (formerly `repolens-rag`)
and the command is `glowfin`. Existing setups keep working: `repolens` remains as a deprecated
alias, and `.repolens.toml`, `.repolensignore`, `~/.repolens` and `REPOLENS_*` variables are
still read when the new names are absent.

### Added
- `glowfin models pull` downloads the local models once (also done automatically, with a
  message, on first use) and `glowfin models list` shows what is cached. After that Glowfin
  runs offline apart from calls to the LLM provider.
- Conversations are saved: every question and answer (with citations and grounding) is
  stored, the `/ask` stream opens with a `conversation` event, and
  `GET`/`DELETE /api/repos/{id}/conversations[/{conversation_id}]` list, read and delete them.
  Drift reports are saved too and survive restarts.
- API keys, tokens and private keys in retrieved code are masked before it is sent to a
  hosted LLM (`[generation] redact_secrets`, on by default; never applied to Ollama).
- `GLOWFIN_API_TOKEN` and `[server] allowed_hosts` / `allowed_origins` for exposing
  `glowfin serve` beyond this machine.
- The package ships a `py.typed` marker, so type checkers pick up Glowfin's inline annotations.
- Docs, configuration and build files are indexed alongside code (README, `docs/`,
  `pyproject.toml`, `package.json`, Dockerfiles, Makefiles, CI workflows, `.env.example`,
  notebooks), split into sections by heading, table, key, target or stage, so questions like
  "how do I run the tests?" can be answered. Code still comes first for questions about
  behaviour. Turn it off with `[index] include_docs = false`.
- Ruby, PHP, C#, Kotlin, Swift, Bash and SQL are indexed, and TypeScript/JavaScript functions
  written as `const f = () => {}` and React components in `.tsx` files are now recognised.
- A repo map: files ranked by how much the rest of the code depends on them, with their key
  definitions. Questions about how a project is organised start from its most central files.
- `glowfin index` shows a progress bar with the time left, and `--full` forces a rebuild; the
  web app shows the time left too.
- A retrieval benchmark (`scripts/eval.sh`): 105 questions over Glowfin and three well-known
  projects in Python, Go and TypeScript (requests, cobra, ky), pinned to exact commits, scored
  without spending LLM tokens. With the changes below, the code that answers a question reaches
  the LLM for 91% of questions (was 76%) and ranks in the top 3 for 86% (was 59%); docs and setup
  questions went from 0 of 11 to 10 of 11.
- Two-stage reranking: the fast reranker scores every candidate, then
  `Alibaba-NLP/gte-reranker-modernbert-base` (trained on code) re-scores the best 10
  (`[retrieval] reranker`, `precise_reranker`, `precise_rerank_top`). It adds about 2 s per
  question; set `precise_reranker = ""` to skip it.
- Any ONNX file in a model repository can be selected with `#<path>`, for example
  `jinaai/jina-embeddings-v2-base-code#onnx/model.onnx` for full precision.
- Answers stream as they are verified: progress (`status` events) appears at once, and each
  sentence is shown as soon as its citations check out. Sentences that can't be verified are
  dropped instead of regenerating the whole answer; only an answer with no verifiable sentence
  is regenerated.
- Follow-up questions: the web app and API keep a conversation, the model sees the last two
  turns, and a short follow-up ("and where is it called?") is searched with the previous question.
- `glowfin explain FILE:LINE` explains the definition at that line with its callers and callees
  (API: `focus` on `/ask`).
- `glowfin guide` writes a verified tour of a repository (what it does, where it starts, how to
  run it, configuration, key parts) as Markdown.
- `glowfin index <path> --ref <tag|branch|commit>` indexes another version of a repository, as
  its own repository, from a snapshot that borrows the original's git objects (API: `ref`).
- Token accounting: every answer reports the tokens it cost (and how many the provider served
  from its prompt cache), `glowfin usage` shows today's use per model, and
  `[generation] daily_token_budget` stops new questions once it is spent.
- The same question about the same code is answered from a local cache, without an LLM call.
- An `openai-compatible` backend for any server that speaks the OpenAI chat API (OpenRouter,
  Gemini, LM Studio, vLLM, llama.cpp), and `GLOWFIN_LLM_BACKEND`, `GLOWFIN_LLM_MODEL`,
  `GLOWFIN_LLM_BASE_URL` to switch backend or model without editing the config.
- When the daily quota for the model is used up, Groq answers come from
  `openai/gpt-oss-20b` (its own quota) for the rest of the day, with a notice
  (`[generation] fallback_model`).
- Per-sentence verification labels (`verified`, `weak`, `unsupported`) in the `grounding` event,
  calibrated on real answers; the CLI lists sentences that aren't verified.
- Code of conduct, security policy, and issue / pull-request templates.
- `glowfin drift <path>` checks a repository directly (indexing it first if needed), and
  `glowfin drift --no-llm` runs the checks that need no LLM, models or index in seconds.
- Drift reports as SARIF 2.1.0 and GitHub annotations (`--format sarif|github`); `--out` can be
  repeated, with each file's format taken from its extension.
- `glowfin drift --changed-since <ref>` reports only the drift a change caused, and
  `--baseline <report.json>` hides findings that are already known.
- A GitHub Action (`action.yml`) for documentation drift on pull requests: annotations, job
  summary, an optional pull-request comment kept up to date, optional code-scanning upload, and
  a cache for the index, models and verdicts.
- `glowfin check "<statement>" --repo <id>` fact-checks any statement against the code.
- `<!-- glowfin-ignore -->`, `<!-- glowfin-ignore-start -->` / `-end` and
  `<!-- glowfin-ignore-file -->` exclude documentation from drift checks; dismissed findings in
  the web app stay dismissed in later runs (`POST /api/repos/{id}/drift/suppress`).
- The drift report page streams progress, filters findings by check and file, and lets you
  dismiss and restore findings.
- `[drift] max_llm_statements` caps the statements one drift run asks the LLM about that no
  earlier run settled. Each verdict is kept with the code lines it was judged on and reused
  while they are unchanged, so repeated runs work through all of a large project's
  documentation, and each report carries every verdict known so far.
- A contradiction the LLM reports now has to survive the opposite question ("is this statement
  right?", asked with the code in both orders), and the confirming calls see the code calling the
  cited lines and where a value they compute is used next. Contributor guidelines, advice
  ("Always include ...") and paragraphs about the past ("Traditionally, ...") are no longer
  treated as statements about the current code, and code that builds the docs site is no
  longer used as evidence, nor is example code in a folder of mostly documentation. A statement
  about defaults is shown the code that fills the setting in, and code that uses a name comes
  before code that only mentions it in a message.
- An LLM error for a used-up daily quota says when it clears and how to switch models, instead
  of "wait and try again".
- Settings without editing files: `PUT /api/settings` saves the LLM backend, model, endpoint,
  daily budget, editor and API keys (keys go to `~/.glowfin/credentials.env`, readable only by
  you, and are never sent back); `GLOWFIN_CONFIG_DIR` moves these files.
- API for the app: code excerpts with "open in editor" links and permalinks to the indexed
  commit, file search, suggested questions from the repo map, fact-checks
  (`POST /api/repos/{id}/check`), token usage, model downloads with progress, re-indexing, and
  conversation search, rename, Markdown export and answer feedback.
- `"deep": true` on `/ask` searches wider and reads twice as much code; `"regenerate": true`
  answers a conversation's last question again.
- A new web app built around briefs. Every answer is laid out sentence by sentence, each
  claim beside the lines of code it cites, highlighted, with its check (Verified, Partly
  supported, Not confirmed). Follow-up questions extend the same brief; open briefs sit in tabs
  and all of them are searchable, renamable, exportable as Markdown and deletable. One command
  bar (Ctrl K or ⌘K) asks a question, checks a statement, starts a tour or jumps to a
  definition, file or brief. Any code opens in a drawer with Open in editor, a permalink, "Ask
  about" and Call flow. Tours put each stop beside its code, the Map section draws the module
  map and call flows, and Doc drift shows each finding as what the docs say beside what the
  code says. There is also a first-run setup guide, a repositories page with progress and
  time left, settings for the model, API keys, daily budget, editor and local models, and
  keyboard shortcuts (press `?`). Old `/repos/{id}/chat` and `/repos/{id}/drift` links
  redirect.
- `GET /api/repos/{id}/symbols?q=` finds definitions by name.
- CLI commands find their repository by name, folder, clone URL, `owner/repo` or the first
  characters of its id, and without one, from the current folder. Inside a git checkout that
  isn't indexed yet, they offer to index it.
- `glowfin index <url>` clones a repository (indexing it again pulls the latest commits), and
  `glowfin index <name>` re-indexes a known one.
- `glowfin list`, `glowfin status` (commit, contents, whether the checkout moved on,
  conversations, last docs check) and `glowfin remove` (asks first; a folder of yours is never
  deleted).
- `glowfin chat`: a conversation in the terminal with follow-up questions, Deep search
  (`/deep`), new conversations (`/new`) and `--continue`. Questions from `ask`, `chat` and
  `explain` are saved as conversations and appear in the web app.
- `glowfin doctor` checks the settings, the API key (against the provider's model list, no
  tokens), local models, disk space, every index and the web app; `--fix` downloads missing
  models and rebuilds out-of-date indexes.
- `glowfin config show`, `set`, `unset` and `set-key` (asks for the key without showing it).
- `--json` on `ask`, `check`, `index`, `list`, `status`, `usage`, `doctor` and `config show`.
- Citations in the terminal are links that open the cited line in your editor.
- Shell completion of repository names (`glowfin --install-completion`).
- `glowfin ask` answers through a running `glowfin serve` with the same version and data,
  skipping model loading (about 4 s instead of 9 s for a cached answer); `--local` opts out and
  `GLOWFIN_SERVER_URL` points at another port. `GET /api/health` supports this.
- Code tours: `glowfin tour "<feature>"` finds the code behind a feature, orders it for reading
  (callers before what they call) and adds a short note per stop whose sentences cite the code
  and are checked like answers. One LLM call, cached; `--no-llm` gives the reading path alone.
  Export with `--out` as a VS Code CodeTour (`.tour`) or Markdown (`.md`), or use `--json`.
  API: `POST /api/repos/{id}/tour` (SSE).
- Diagrams from the index, with no LLM: `glowfin diagram <name|FILE:LINE>` shows what calls a
  definition and what it calls (`--depth`), and `glowfin diagram --path <folder>` maps how the
  most central files depend on each other. `--mermaid` prints, and `--out diagram.md` saves, a
  Mermaid diagram whose boxes link to the code. API:
  `GET /api/repos/{id}/diagram/calls` and `/diagram/modules`.
- In the web app, **Tour a feature** and **Map the code** under the question box; tours show
  each stop with its verified note, open the code beside it and download as CodeTour or
  Markdown. Diagrams open in a dialog (zoom, drag to pan, copy as Mermaid) and a box opens its
  code; the code panel has a **Call flow** button for the definition it shows.
- `glowfin mcp`: an MCP server for coding agents (Claude Code, Cursor, VS Code, Claude Desktop
  and other clients), on stdio. Tools: `search_code`, `find_symbol` (the definition, the lines
  that call it and what it calls), `read_code`, `ask` (checked answers with citations),
  `check_statement`, `drift_report`, `list_repositories` and `index_repository`. A call is
  about the repository the client's workspace is in unless it names another; search and lookup
  are local and cost no tokens. Setup: `claude mcp add glowfin -- glowfin mcp`; guide in
  `docs/mcp.md`.
- `glowfin issue <link or text>`: where a GitHub issue lives in the code, with no LLM. It reads
  the issue's stack traces, the names and files it mentions and its error messages, and lists
  where to start, the places to read in order, the tests that call them, and what the issue
  names that the checkout doesn't have. Also `POST /api/repos/{id}/issue` and the MCP tool
  `locate_issue`. On 88 closed issues of 15 projects, where to start is in a file the fix
  changed for 68% of them (searching the title: 53%); benchmark in `tests/eval/issue_eval.py`.
- A project's own terms and abbreviations ("KCP", "CQ", "admission check") are searched as the
  code names they stand for, and answers are told what they mean. Glowfin reads them from a
  `[glossary]` table in the repository's `.glowfin.toml`, from its glossary pages, and from the
  code itself (what it calls variables of each type, or a type's initials).
- A GitHub bot (`bot/action.yml`): `/glowfin where`, `/glowfin ask <question>` and
  `/glowfin check <statement>` in issues, pull requests and discussions, answered from the code
  with permalinks to the lines, by the workflow's own token and no server. Who may run each
  command is configurable; `auto-locate` answers every new issue. Guide in
  `docs/github-bot.md`.
- `glowfin eval`: your rated answers as a check that costs no tokens. Each answer rated good in
  the web app is searched for again, and the command reports whether the code it cited is
  still among the code an answer would be written from (citations follow their definition when
  the code moved); answers rated bad are listed to look at again. `--export` writes the good
  ones as a retrieval benchmark suite.

### Changed
- The documentation moved to the website, https://glowfin-dev.github.io/Glowfin/docs/: tutorials,
  how-to guides, concepts, a reference partly generated from the code (CLI, configuration,
  environment variables, MCP tools), and the project pages, with search, light and dark themes and
  plain-text copies for language models (`llms.txt`, `llms-full.txt`, each page as Markdown). The
  `docs/` folder and the `docs` extra (MkDocs) are gone.
- A project's `.glowfin.toml` and the user's `~/.glowfin/config.toml` are both read, the project
  file winning key by key; before, only the first file found was used.
- Re-indexing is incremental: only files whose content changed are parsed and embedded, and
  the chunks of changed and deleted files are replaced. Unchanged repositories re-index in
  seconds. Indexes built by earlier versions are rebuilt once (`glowfin index <path>`).
- Search is rebuilt around three channels fused by rank: meaning (embeddings), exact words
  (BM25 full-text search inside LanceDB, with identifiers split and kept whole, names boosted)
  and exact symbol names from a symbol table. The pickled BM25 index, `rank-bm25` and `networkx`
  are gone.
- Chunks follow the syntax tree: a definition that fits is one chunk, a bigger class is split
  into its header and methods, small neighbours are merged, and no line is indexed twice (code
  used to be embedded once in its class chunk and again in each method chunk). Each chunk is
  embedded and searched with a header naming its file and enclosing definition.
- Graph expansion follows calls resolved through imports and the same file instead of bare
  names (a call to `get` no longer pulls in every function called `get`), and a caller or callee
  reaches the prompt only if the reranker finds it relevant to the question.
- Citations name the exact definition they point into.
- Call resolution is stricter where a method name alone decided it: in Go, a method called on some
  object only reaches a method of a package the caller's package is or imports (not `t.Cleanup()`
  in a test, not another library's `w.Flush()`, never a type), the language's own globals
  (`JSON.parse()`, `System.exit()`) never reach repository code, and Rust standard methods such as
  `as_deref` and `is_file` need an object named after the type. Over 16 large repositories this
  drops about 3,300 links (44 of 46 hand-checked were wrong; the other two were interface calls
  linked to their only implementation), and Go imports of a folder whose name repeats elsewhere
  (`rules/` in Prometheus) or of a module's root package now resolve, adding about 280 links.
  Diagrams, tours, `explain` and the drift checks' callers use the same resolution.
- The embedder runs its 8-bit export by default: on the retrieval benchmark it finds the same
  answers as full precision while indexing 1.4x faster in 0.6 GB less memory. Indexing a
  repository from scratch is about 1.65x faster overall (Glowfin: 166 s to 100 s), re-indexing
  after a one-file change takes about 2 s, and the models to download shrink from 1.3 GB to 1 GB.
- Questions no longer spend an extra LLM call on query expansion (HyDE): the three search
  channels find the code without it.
- Measured on 18 real questions (Gemini 3.5 Flash-Lite, same retrieval): every question is
  answered (16 before), 17 answers cite the code that answers the question (16 before),
  citations span a median of 3 lines (4.5), and 79% of sentences are verified against the lines
  they cite (70%), with half as many unsupported (8% vs 16%). Progress shows immediately; a
  model that used to regenerate whole answers (up to 8,300 tokens and 160 s for one question on
  Gemini 3.6 Flash) now drops the one bad sentence instead.
- The model cites short excerpt ids (`[C2:41-44]`) that Glowfin maps to `file:line` spans
  itself: fewer output tokens, and no invented paths. Citations are clamped to the lines shown,
  wide ones are narrowed to the lines naming what the sentence talks about, and a sentence
  without a citation gets one when its evidence is unambiguous.
- Sentences naming an identifier that appears nowhere in the code shown to the model are
  dropped as unverifiable.
- Answers are written in the language of the question; citations are unchanged.
- The system prompt is identical for every question, so providers with prompt caching serve it
  from cache. Reasoning text is no longer streamed back from Groq's gpt-oss models.
- Tests and docs no longer crowd code out of the context for questions about behaviour: they
  count less when ranking, and at most two of each reach the prompt unless the question is about
  tests or setup.
- Caller/callee graph expansion is off by default (`graph_expansion_hops = 0`): it found no
  extra answers on the benchmark and cost about 0.4 s per question.
- The local models (embedder, reranker, NLI checker) run on ONNX Runtime from their
  official ONNX exports, pinned to exact revisions, with identical results. PyTorch,
  transformers and sentence-transformers are gone: a fresh install is 650 MB instead of
  5.3 GB, `glowfin --help` answers in 0.25 s instead of 2.3 s, and a question reaches the
  LLM about 3 s after a cold start instead of about 25 s (models no longer contact
  Hugging Face on every run, load in the background, and LLM SDKs load only when used).
- Indexing a path that is already indexed rebuilds that repository in place (same id,
  conversations and drift history kept) instead of registering a duplicate.
- Every index records its format version and the exact embedding model that built it. An
  index that no longer matches is reported with the command to rebuild it, instead of
  silently returning poor results.
- The nightly self-index check reports a skip instead of failing when the LLM provider is
  unreachable or rejects the API key; indexing and retrieval are still verified.
- The release workflow refuses to publish when the git tag and `pyproject.toml` version differ.
- Every sentence of an answer must now carry a citation. Previously only one citation per answer
  was required, and about 1 in 10 sentences went out uncited.
- Citations must point at lines the model was actually shown, and answers cite precise line
  ranges: excerpts are now line-numbered, instead of the model copying whole-chunk headers
  (a median of 21 lines per citation, up to 64).
- A rejected answer is regenerated with the validator's reasons as feedback rather than the
  same prompt again; if the last attempt's only problem is uncited filler, that filler is
  dropped instead of failing the whole answer.
- The code sent per question is capped (`max_context_tokens`, default 3000) so a question fits
  free-tier rate limits; overlapping chunks are no longer sent twice.
- The grounding score is meaningful: sentences were previously split at every dot (including
  `validator.py` and `0.5`), and scored against whole chunks. Each sentence is now scored against
  the lines it cites, combining NLI with whether the identifiers it names appear in those lines.
- The CLI showed answers with their inline citations stripped (Rich treated `[file:1-5]` as
  markup). Citations are now shown and highlighted, with a warning below `grounding_threshold`.
- Drift detection is rebuilt (see
  [Documentation drift](https://glowfin-dev.github.io/Glowfin/docs/concepts/drift/)). Documentation is read
  as statements without an LLM, and two checks that need no LLM, models or index run first:
  names, commands, flags, environment variables and files the docs mention that the code
  doesn't have (with "did you mean" from near matches and git's rename record), and documented
  defaults that differ from the literal the code assigns. Only concrete statements those leave
  open go to the LLM, which is asked whether each is incorrect, judges several per call against
  the definitions of the names they mention, must cite the lines behind an "incorrect" verdict,
  and has it confirmed by a second call. Verdicts are cached, so an unchanged run costs no
  tokens. On Glowfin's own docs with nine planted errors it finds eight (previously one) and the
  two real errors already there, with no false alarms, and a first full run uses about a third
  of the tokens.
- Drift findings have a new status, `stale` (names something that isn't in the code), and say
  which check decided them (`kind`), what the code has instead (`suggestion`) and a fingerprint
  that doesn't change when lines move. `--ci` fails on stale as well as contradicted docs.
- Without an LLM key, or when the provider stops answering partway, drift still reports what the
  checks that need no LLM found, with a notice, instead of failing.
- `glowfin drift` prints progress and messages to standard error, so a JSON or SARIF report on
  standard output stays valid.

### Fixed
- Small models sometimes answered "Not found" twice while naming the very code they were shown,
  because the question assumed something no code states ("why does this create a bottleneck
  under high concurrency"). When every name the model asks for is shown, it is now told so once
  and answers from the code, with a "Not shown:" note for the premise. Questions about features
  a project lacks are still answered "Not found" (9 of 12 in a check, the other 3 saying the
  feature isn't there).
- Questions about the code that used words like "configuration", "dependency", "formatting",
  "installation" or "architecture" were searched as setup or project-overview questions, so
  docs and build files crowded out the code. These words now mean setup only when someone asks
  how to do something, and overview only when they are about the whole project. Questions that
  describe code instead of naming it ("the option value formatter", "the pytester fixture's
  getitem method") now find it by name, and a question about tests keeps room for the code the
  tests exercise. On SWE-QA's flask, pylint, pytest and requests questions, the file a
  reference answer relies on most now reaches the model for 80% of questions instead of 74%.
- Questions asking why, how safe or how fast something is were often answered "Not found"
  even with the code in front of the model, because no comment stated the reason. Glowfin now
  answers from what the code does and says in a "Not shown:" note what it doesn't show; a
  question about speed, memory, a design reason, a guarantee or a change to make is no longer
  a reason to answer "Not found" when the code it is about was shown. When the model still
  finds nothing, the definitions it names are added to the excerpts (the method of a class
  whose other parts were shown, say), and when they were shown already it is told where they
  are and to answer from them before trying once more. Names to look for may also be listed
  one per line.
- A sentence naming the file it cites (`test_pprint` in `testing/io/test_pprint.py`) was
  dropped as naming code the model had not been shown; the paths of the files shown count now.
- Versions indexed with `--ref` were named after a clone's folder (an id) when the repository
  was a clone, and lost the `@ref` part for a URL that wasn't indexed; they are now named
  `<repository>@<ref>`. A URL's version no longer leaves its clone behind after
  `glowfin remove`, and indexing the same version again after its branch moved updates it
  instead of adding a second repository with the same name.
- Links to GitHub, GitLab or Bitbucket from an index of a subfolder now include the subfolder's
  path in the checkout.
- A repository read right after its indexing finished could still show the finished job as
  in progress.
- A glossary page's title and its section headings ("## Control plane terms") are no longer
  read as glossary entries.
- The web app asks for the server's access token when the server was started with
  `GLOWFIN_API_TOKEN` (it used to show only errors). The token goes to the new
  `POST /api/session` and comes back as an HttpOnly cookie that lasts 30 days and is marked
  Secure over HTTPS. A list that can't be read no longer sends you to first-run setup, and
  requests that fail with a 4xx are not retried.
- The shortcuts dialog lists `g r` (repositories) and `j`/`k` in tours and drift reports.
- Saving a setting no longer switches a pre-rename install from `~/.repolens` to an empty
  `~/.glowfin`: the folder that holds the indexes is the one used.
- Clones and versions Glowfin made are found again after the data folder is moved or restored
  somewhere else.
- The Docker image keeps settings and API keys saved from the web app on the `/data` volume.
- "Index again" in the web app pulls the latest commits of a repository added from a URL, as
  `glowfin index <url>` does.
- `glowfin remove --help` shows the repository as optional (it defaults to the current folder).
- A missing API key now says which variable is missing and how to save it, instead of "not
  configured on the server".
- Docs that mention `glowfin-ignore-file` in inline code or a code block (as docs about the
  markers do) were skipped entirely by the docs check; markers now count only as comments
  (`<!-- glowfin-ignore -->`, or `.. glowfin-ignore` in reStructuredText, now supported too). A
  start and an end marker on one line skip just that line instead of the rest of the file.
- The GitHub Action no longer fails a pull request from a fork because its read-only token
  can't post the report comment; it leaves a notice and the report stays in the job summary.
- Indexing a folder inside a Git checkout now applies the checkout's `.gitignore` files and
  records its commit, as indexing the checkout's root does.
- Folder rules in ignore files (`dist/`) now stop the walk at that folder outside Git, instead
  of reading every file in it and dropping them one by one.
- Gemini's daily quota errors (`...PerDay...`) now switch to the fallback model like other
  providers' daily limits.
- Indexing a repository again by id (the web app's Index again, `glowfin index <name>` or a
  clone URL) renamed it after its folder; it now keeps its name.
- Log lines went to stdout, mixing with JSON and report output; they go to stderr, and CLI
  commands only show warnings unless `--verbose` or `GLOWFIN_LOG_LEVEL` is set.
- Some models mark inline code with invisible characters instead of backticks; answers now
  show it as code.
- `[index] ignore_file` was never read; a custom ignore file name now takes effect.
- Citations written as line numbers without an excerpt id (`[C155-160]`, a slip seen with
  Gemini) showed up as text; they now count when exactly one excerpt holds those lines.
- A call was linked to a definition in another language when the name was unique (a TypeScript
  `text.replace()` to a Python function named `replace`), skewing the repo map, starter
  questions and related code. Calls now resolve within their own language.
- Starter questions no longer suggest helpers nested inside other functions.
- `[drift] severity_threshold` never had an effect; it is no longer documented and is ignored
  if set.
- About a third of all source lines were never indexed: only functions, classes and methods
  became chunks, so module docstrings, constants, configuration tables and prompt templates
  (such as the default ignore patterns) could not be retrieved. Top-level code is now indexed
  as `module` chunks.
- Answers from gpt-oss models sometimes cited code as `【path:1-5】` or with Unicode dashes, which
  the validator didn't recognise; citations are now normalised to `[path:start-end]`.
- Indexing ignored `.gitignore`, so build output in a working checkout (such as a 900 KB bundled
  JavaScript file) was indexed. Files now come from `git ls-files` in a git checkout, and
  minified files are skipped.
- `glowfin ask` and drift detection failed on a fresh install with "The language model is
  currently unavailable": Groq retired the default model `llama-3.3-70b-versatile`. The default
  is now `openai/gpt-oss-120b`.
- A retired or unknown model now produces a message telling you to set `llm_model` (new
  `llm_model_unavailable` error type) instead of a generic "please try again", and a rejected
  API key is reported as such.
- `glowfin ask` exits with status 1 when no answer could be produced.
- A failed HyDE expansion no longer prints a full traceback; use `--verbose` to see it.
- CLI messages containing square brackets (such as `[generation]`) were swallowed by Rich markup.
- Indexing a changed repository could fail after a few updates with a LanceDB panic while
  merging new rows into the keyword index. The keyword index is now rebuilt when that happens.
- A folder named `metadata.db` in the data directory stopped every command with "unable to open
  database file", and in `~/.repolens` it was mistaken for indexes from before the rename. It
  no longer counts as indexes, and Glowfin says which folder is in the way.

### Security
- The local server only answers its own web app: requests with a foreign `Origin`,
  `Sec-Fetch-Site: cross-site` or an unknown `Host` (DNS rebinding) are refused, and CORS no
  longer allows every origin. Previously any web page could list, index or delete
  repositories through `localhost:8000`.
- Repositories can only be cloned from `https://`, `ssh://` and `git@host:path` URLs.
- `docker-compose.yml` publishes the port on 127.0.0.1 only.
- A citation such as `[../../etc/passwd:1]` could make the validator read files outside the
  repository.

## [0.1.2]

### Fixed
- `DELETE /api/repos/{id}` crashed `repolens serve` on startup: FastAPI resolved its `-> None`
  return annotation to a truthy `response_model`, which fails an internal assertion for a
  204 status code. The route now passes `response_model=None` explicitly.
- Unexpected CLI errors (e.g. the crash above, or any other unhandled exception) were dumped
  as a full Rich traceback exposing internal file paths. The CLI now catches them at the
  entry point and prints a one-line `<ErrorType>: <message>` summary; the full traceback is
  still available via `--verbose` or `REPOLENS_LOG_LEVEL=DEBUG`.
- `repolens drift` and `GET /drift/stream` did not translate LLM backend failures (missing
  API key, rate limits) into a friendly message the way `ask` already did, so they could
  crash with a raw provider exception instead of a clear one-liner.
- An empty `ANTHROPIC_API_KEY` (or other backend key) environment variable is now treated as
  missing rather than passed to the provider SDK as an empty credential.
- `uv sync` (editable install, no built frontend) failed with `FileNotFoundError` because the
  wheel config required `src/repolens/static/`. Switched to hatch `artifacts`, which still bakes
  the built SPA into published sdists/wheels but doesn't error when it's absent locally.

## [0.1.1]

### Fixed
- LLM backend failures (missing API key, provider rate-limits such as Groq 429) now surface as
  a structured `error` event on the ask stream (`rate_limited` / `llm_unconfigured` /
  `llm_error`) and a `502` with a clear message on the drift endpoint, instead of an unhandled
  500 with a stack trace.

## [0.1.0]

### Added
- Monorepo scaffolding, configuration, and tooling.
- Ingestion: git walker, tree-sitter parser, semantic chunker, symbol graph, code embedder,
  BM25 indexer.
- Storage: LanceDB vector store, SQLite metadata store, symbol-graph store, and the wired
  end-to-end indexing pipeline.
- Retrieval: HyDE hybrid (dense + BM25) search with RRF fusion, cross-encoder reranking, and
  caller/callee graph expansion.
- Generation: Groq / OpenAI / Anthropic / Ollama backends, the grounded prompt, citation
  validator, and NLI grounding scorer.
- Drift detection: claim extractor, NLI checker, and markdown/JSON reporter with a `--ci` mode.
- FastAPI server with SSE endpoints, a typer CLI (`index` / `ask` / `drift` / `serve`), and the
  Observatory web UI (streaming chat, grounding ring, drift report).
- CI/CD workflows, multi-stage Docker build, documentation, and an evaluation harness.

[Unreleased]: https://github.com/glowfin-dev/Glowfin/compare/v0.3.2...HEAD
[0.3.2]: https://github.com/glowfin-dev/Glowfin/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/glowfin-dev/Glowfin/compare/v0.3.1rc1...v0.3.1
[0.3.1rc1]: https://github.com/glowfin-dev/Glowfin/compare/v0.3.0...v0.3.1rc1
[0.3.0]: https://github.com/glowfin-dev/Glowfin/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/glowfin-dev/Glowfin/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/glowfin-dev/Glowfin/compare/v0.1.2...v0.2.0
[0.1.2]: https://github.com/glowfin-dev/Glowfin/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/glowfin-dev/Glowfin/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/glowfin-dev/Glowfin/releases/tag/v0.1.0
