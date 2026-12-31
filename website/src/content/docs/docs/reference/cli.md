---
title: CLI
description: Every glowfin command, its arguments and options, with defaults.
sidebar:
  order: 1
---

Commands that work on a repository take `--repo` (`-r`): its name, its id, a folder inside it,
a clone URL or `owner/repo`. A folder inside a repository counts only when nothing else has that
name, and `glowfin remove` doesn't accept one. Without `--repo`, the repository is the one the
current folder is in, and Glowfin offers to index it if it isn't yet. `glowfin <command> --help`
prints the same information in the terminal.

<!-- generated:cli -->

Every command, generated from `glowfin --help`.

## Options for every command

| Option | What it does | Default |
|---|---|---|
| `--verbose`, `-v` | Show full tracebacks and debug logging. |  |
| `--version`, `-V` | Show the installed version and exit. |  |
| `--install-completion` | Install completion for the current shell. |  |
| `--show-completion` | Show completion for the current shell, to copy it or customize the installation. |  |

## Repositories

### `glowfin index`

Index a repository (again: only files that changed are re-read).

```sh
glowfin index [OPTIONS] [target]
```

| Argument or option | What it does | Default |
|---|---|---|
| `TARGET` (optional) | A folder, a clone URL, or an indexed repository's name. Default: the repository the current folder is in. |  |
| `--name`, `-n` | Display name for the repository. |  |
| `--full` | Rebuild everything instead of updating only changed files. |  |
| `--ref` | Index this tag, branch or commit instead of the working tree. |  |
| `--json` | Print the repository as JSON. |  |

### `glowfin list`

List the indexed repositories.

```sh
glowfin list [OPTIONS]
```

| Argument or option | What it does | Default |
|---|---|---|
| `--json` | Print the repositories as JSON. |  |

### `glowfin status`

Show a repository's index: what it holds, whether it is up to date, and its history.

```sh
glowfin status [OPTIONS] [repo]
```

| Argument or option | What it does | Default |
|---|---|---|
| `REPO` (optional) | The repository: its name, id (the first characters are enough), folder or URL. Default: the repository the current folder is in. |  |
| `--json` | Print the status as JSON. |  |

### `glowfin remove`

Remove a repository's index, conversations and drift reports. Your files stay as they are.

```sh
glowfin remove [OPTIONS] [repo]
```

| Argument or option | What it does | Default |
|---|---|---|
| `REPO` (optional) | The repository: its name, id (the first characters are enough), folder or URL. Default: the repository the current folder is in. |  |
| `--yes`, `-y` | Remove without asking first. |  |

## Questions

### `glowfin ask`

Ask a question; the answer cites the lines it comes from, each one checked.

```sh
glowfin ask [OPTIONS] {question}
```

| Argument or option | What it does | Default |
|---|---|---|
| `QUESTION` | The question about the repository. |  |
| `--repo`, `-r` | The repository: its name, id (the first characters are enough), folder or URL. Default: the repository the current folder is in. |  |
| `--deep` | Search wider and read twice as much code (about twice the tokens). |  |
| `--json` | Print the answer, citations and checks as JSON. |  |
| `--local` | Answer in this process even when `glowfin serve` is running. |  |

### `glowfin chat`

Have a conversation about a repository: follow-up questions know what came before.

Conversations are saved and also appear in the web app (glowfin serve).

```sh
glowfin chat [OPTIONS] [repo]
```

| Argument or option | What it does | Default |
|---|---|---|
| `REPO` (optional) | The repository: its name, id (the first characters are enough), folder or URL. Default: the repository the current folder is in. |  |
| `--continue`, `-c` | Continue the latest conversation about the repository. |  |
| `--deep` | Start with Deep search on. |  |

### `glowfin explain`

Explain the function, method or class at FILE:LINE, with its callers and callees.

```sh
glowfin explain [OPTIONS] {location}
```

| Argument or option | What it does | Default |
|---|---|---|
| `LOCATION` | FILE:LINE, relative to the repository root. |  |
| `--repo`, `-r` | The repository: its name, id (the first characters are enough), folder or URL. Default: the repository the current folder is in. |  |

### `glowfin guide`

Write a verified tour of a repository: what it does, where it starts, how to run it.

Each section is a grounded answer; every sentence cites the code that supports it, and sentences that can't be verified are left out. Costs one LLM call per section.

```sh
glowfin guide [OPTIONS]
```

| Argument or option | What it does | Default |
|---|---|---|
| `--repo`, `-r` | The repository: its name, id (the first characters are enough), folder or URL. Default: the repository the current folder is in. |  |
| `--out`, `-o` | Write the guide to this Markdown file (default: print it). |  |

### `glowfin check`

Fact-check a statement (from docs, a chat answer, a pull request) against the code.

Exits with 1 when the code contradicts the statement or it names something that doesn't exist, so scripts can act on it.

```sh
glowfin check [OPTIONS] {statement}
```

| Argument or option | What it does | Default |
|---|---|---|
| `STATEMENT` | A statement about the code to verify. |  |
| `--repo`, `-r` | The repository: its name, id (the first characters are enough), folder or URL. Default: the repository the current folder is in. |  |
| `--json` | Print the verdict as JSON. |  |

### `glowfin usage`

Show today's LLM token use per model (and the daily budget, if one is set).

```sh
glowfin usage [OPTIONS]
```

| Argument or option | What it does | Default |
|---|---|---|
| `--json` | Print today's use as JSON. |  |

### `glowfin eval`

Check that the code your good answers cited is still found (no LLM).

Rate answers in the web app. Each answer rated good is searched for again, and its cited code should still be among the code an answer is written from. Run it after an upgrade, a re-index or a change of settings; answers rated bad are listed to look at again.

```sh
glowfin eval [OPTIONS]
```

| Argument or option | What it does | Default |
|---|---|---|
| `--repo`, `-r` | The repository: its name, id (the first characters are enough), folder or URL. Default: the repository the current folder is in. |  |
| `--export` | Also write the good answers as a retrieval benchmark suite (.json). |  |
| `--json` | Print the results as JSON. |  |

## Exploring the code

### `glowfin diagram`

Draw what calls a function and what it calls, or how the main modules depend on each other.

Built from the index, so it is instant and costs no LLM tokens. Names defined in several places (like `get`) aren't guessed: those calls are left out.

```sh
glowfin diagram [OPTIONS] [target]
```

| Argument or option | What it does | Default |
|---|---|---|
| `TARGET` (optional) | A function, class or method: its name (Parent.name works) or FILE:LINE. Leave it out for a map of the main modules. |  |
| `--repo`, `-r` | The repository: its name, id (the first characters are enough), folder or URL. Default: the repository the current folder is in. |  |
| `--depth` | Levels of calls to follow down. | `2` |
| `--path` | Module map: only files under this folder. |  |
| `--limit` | Module map: how many files. | `18` |
| `--mermaid` | Print the diagram as Mermaid instead of a tree. |  |
| `--out`, `-o` | Save the diagram: .md (Mermaid in Markdown, renders on GitHub) or .mmd. |  |
| `--json` | Print nodes, edges and Mermaid as JSON. |  |

### `glowfin tour`

Walk through the code behind a feature, stop by stop, in the order to read it.

Each stop is a function or class; the notes cite the lines they describe and were checked against them (unsupported sentences are left out). Costs one LLM call.

```sh
glowfin tour [OPTIONS] {topic}
```

| Argument or option | What it does | Default |
|---|---|---|
| `TOPIC` | The feature or flow to tour, e.g. "how a request is authenticated". |  |
| `--repo`, `-r` | The repository: its name, id (the first characters are enough), folder or URL. Default: the repository the current folder is in. |  |
| `--steps` | How many stops, at most. | `6` |
| `--out`, `-o` | Save the tour: .tour (VS Code CodeTour; put it in .tours/) or .md (Markdown). |  |
| `--no-llm` | Only the reading path, without notes (no LLM tokens). |  |
| `--fresh` | Write the notes again even if this tour was written before. |  |
| `--json` | Print the tour as JSON. |  |

### `glowfin issue`

Where an issue lives in the code: the places to read, in order, and the tests to run.

Uses the issue's stack traces, the names and files it mentions and its text, with no LLM. A link is fetched with the GitHub CLI when it is installed, else with GITHUB_TOKEN.

```sh
glowfin issue [OPTIONS] {issue}
```

| Argument or option | What it does | Default |
|---|---|---|
| `ISSUE` | A GitHub issue or pull request link, the issue's text, or - to read the text from stdin. |  |
| `--repo`, `-r` | The repository: its name, id (the first characters are enough), folder or URL. Default: the repository the current folder is in. |  |
| `--steps` | How many places, at most. | `6` |
| `--out`, `-o` | Save it as Markdown (.md). |  |
| `--json` | Print it as JSON. |  |

## Documentation

### `glowfin check-pr`

Check a pull request description against its committed changes.

```sh
glowfin check-pr [OPTIONS] {base}
```

| Argument or option | What it does | Default |
|---|---|---|
| `BASE` | Base branch, tag or commit to compare with HEAD. |  |
| `--description-file` | UTF-8 PR description, or - for standard input. |  |
| `--path` | Repository directory. | `.` |
| `--fail-on-warning` | Exit 1 for warnings. |  |

### `glowfin drift`

Find documentation that no longer matches the code.

```sh
glowfin drift [OPTIONS] [path]
```

| Argument or option | What it does | Default |
|---|---|---|
| `PATH` (optional) | Repository folder to check (indexed first if needed). | `.` |
| `--repo`, `-r` | Check an indexed repository instead of a folder. The repository: its name, id (the first characters are enough), folder or URL. |  |
| `--ci` | Exit with code 1 if any documentation is stale or contradicted (at the --fail-on confidence or above). |  |
| `--min-confidence` | List findings at least this certain: high, medium (default) or low. Less certain ones are only counted. |  |
| `--fail-on` | With --ci, the least certain findings that fail: high (default: hard evidence only), medium or low. |  |
| `--no-llm` | Only the checks that need no LLM, models or index (names, commands, flags, environment variables, files and documented values). |  |
| `--format`, `-f` | markdown, json, sarif or github (annotations). | `markdown` |
| `--out`, `-o` | Write the report to this file (repeat for several). The format comes from the extension (.md, .json, .sarif), else from --format. |  |
| `--baseline` | A previous JSON report: findings already in it are not reported. |  |
| `--changed-since` | Only report drift in docs changed, or caused by code changed, since this git ref (previous-release: the newest tag before HEAD). |  |
| `--fix` | Edit the docs where the fix is certain: a name the code renamed, a file it moved, a default it changed. Review the result with git diff. |  |
| `--fix-confidence` | With --fix, the least certain findings to fix: high (default) or medium. | `high` |
| `--dismiss` | Dismiss the finding with this ID (repeat for several). To keep it dismissed, add it to [drift.dismissed] in .glowfin.toml with the reason. |  |

## Setup

### `glowfin serve`

Start the web app and API (http://127.0.0.1:8000 by default).

```sh
glowfin serve [OPTIONS]
```

| Argument or option | What it does | Default |
|---|---|---|
| `--host` | Address to listen on. | `127.0.0.1` |
| `--port`, `-p` | Port to listen on. | `8000` |

### `glowfin doctor`

Check the setup: settings, API key, local models, disk, indexes and the web app.

```sh
glowfin doctor [OPTIONS]
```

| Argument or option | What it does | Default |
|---|---|---|
| `--fix` | Download missing models, rebuild out-of-date indexes and finish embedding. |  |
| `--offline` | Skip the online checks (the API key and a running server). |  |
| `--json` | Print the checks as JSON. |  |

### `glowfin models pull`

Download the models now (for example before going offline, or in a CI cache step).

```sh
glowfin models pull [OPTIONS]
```

### `glowfin models list`

Show the models Glowfin uses, their pinned revisions, and whether they are downloaded.

```sh
glowfin models list [OPTIONS]
```

### `glowfin config show`

Show the settings in effect, what sets the ones you can't change, and the API keys.

```sh
glowfin config show [OPTIONS]
```

| Argument or option | What it does | Default |
|---|---|---|
| `--json` | Print the settings as JSON. |  |

### `glowfin config set`

Save a setting to your settings file (validated first).

```sh
glowfin config set [OPTIONS] {key} {value}
```

| Argument or option | What it does | Default |
|---|---|---|
| `KEY` | section.key, for example generation.llm_model, or a short name: allowed_endpoints, backend, base_url, budget, editor, endpoint, model. |  |
| `VALUE` | The new value. |  |

### `glowfin config unset`

Remove a setting from your settings file, so the default applies again.

```sh
glowfin config unset [OPTIONS] {key}
```

| Argument or option | What it does | Default |
|---|---|---|
| `KEY` | section.key, for example generation.llm_model, or a short name: allowed_endpoints, backend, base_url, budget, editor, endpoint, model. |  |

### `glowfin config set-key`

Save an API key. You are asked for it (it isn't shown, and stays out of your shell history); a key piped on stdin works too. Only you can read the file it is saved in.

```sh
glowfin config set-key [OPTIONS] [backend]
```

| Argument or option | What it does | Default |
|---|---|---|
| `BACKEND` (optional) | groq, anthropic, openai or openai-compatible. Default: the backend in use. |  |
| `--remove` | Forget the saved key. |  |

## Integrations

### `glowfin mcp`

Run as an MCP server on stdio, for Claude Code, Cursor, VS Code and other agents.

Add it to Claude Code with: claude mcp add glowfin -- glowfin mcp

```sh
glowfin mcp [OPTIONS]
```

| Argument or option | What it does | Default |
|---|---|---|
| `--repo`, `-r` | The repository tools use when a call names none. Default: the one the client's workspace is in. |  |

<!-- /generated -->
