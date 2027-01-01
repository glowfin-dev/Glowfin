---
title: MCP tools
description: The tools glowfin mcp offers coding agents, with their arguments.
sidebar:
  order: 5
---

`glowfin mcp` runs an [MCP](https://modelcontextprotocol.io) server on stdio. Setting it up in
Claude Code, Cursor, VS Code and other clients is covered in
[Use Glowfin from coding agents](/docs/tutorials/coding-agents/). A call is about the
repository the client's workspace is in unless its `repo` argument names another. Search and
lookup run locally and cost no tokens; the tools that send code to your LLM provider say so.

<!-- generated:mcp-tools -->

### `search_code`

**Search code.** Find the code most related to a query (meaning, words or exact names), best first, as numbered lines with their file and symbol. Local, no tokens.

| Argument | Type | What it is |
|---|---|---|
| `query` | `string` | What to find: a behaviour, concept, name or error message. |
| `limit` (optional) | `integer` |  Default `8`. |
| `repo` (optional) | `string` | The repository: its name, id, folder or URL. Default: the repository the workspace is in. |

### `find_symbol`

**Find a definition.** Where a function, class, method or type is defined (`name` or `Class.method`), with its code, what calls it and what it calls. Local, no tokens.

| Argument | Type | What it is |
|---|---|---|
| `name` | `string` |  |
| `limit` (optional) | `integer` |  Default `3`. |
| `repo` (optional) | `string` | The repository: its name, id, folder or URL. Default: the repository the workspace is in. |

### `read_code`

**Read code.** Read numbered lines of a file in an indexed repository (up to 400 at a time). Local, no tokens.

| Argument | Type | What it is |
|---|---|---|
| `path` | `string` | File path relative to the repository root. |
| `start` (optional) | `integer` |  Default `1`. |
| `end` (optional) | `integer` |  |
| `repo` (optional) | `string` | The repository: its name, id, folder or URL. Default: the repository the workspace is in. |

### `ask`

**Ask about the code.** Answer a question from the repository's code. Every sentence cites file:line ranges and is checked against them; says so when the code doesn't answer it. Uses the LLM configured in Glowfin.

This tool can reach outside your machine, as its description says.

| Argument | Type | What it is |
|---|---|---|
| `question` | `string` |  |
| `deep` (optional) | `boolean` | Search wider and read twice as much code. Default `false`. |
| `path` (optional) | `string` | Focus on the definition at this file and `line`. |
| `line` (optional) | `integer` |  |
| `repo` (optional) | `string` | The repository: its name, id, folder or URL. Default: the repository the workspace is in. |

### `check_statement`

**Fact-check a statement.** Check one statement about the code (from docs, an issue, a pull request or your own reasoning): supported, contradicted, names something that doesn't exist, or not settled, with the code that shows it. Uses the LLM configured in Glowfin when the free checks can't settle it.

This tool can reach outside your machine, as its description says.

| Argument | Type | What it is |
|---|---|---|
| `statement` | `string` |  |
| `repo` (optional) | `string` | The repository: its name, id, folder or URL. Default: the repository the workspace is in. |

### `locate_issue`

**Locate an issue in the code.** Where a GitHub issue (its link) or bug report (its text) lives in the code: the definitions to read, in call order, each with why it was chosen (a stack trace frame, a name it mentions, its description), and the tests that call them. Local, no LLM; a link is read from GitHub.

This tool can reach outside your machine, as its description says.

| Argument | Type | What it is |
|---|---|---|
| `issue` | `string` | A GitHub issue or pull request link, or the issue's title and text (title on the first line). |
| `limit` (optional) | `integer` |  Default `6`. |
| `repo` (optional) | `string` | The repository: its name, id, folder or URL. Default: the repository the workspace is in. |

### `drift_report`

**Documentation drift.** Documentation that no longer matches the code: names, files, flags, commands and settings it mentions that no longer exist, and values it states that the code doesn't use. Returns the latest report, or runs the checks (local, no tokens) when there is none or `run` is set; `llm` also checks statements with the LLM.

This tool can reach outside your machine, as its description says.

| Argument | Type | What it is |
|---|---|---|
| `run` (optional) | `boolean` |  Default `false`. |
| `llm` (optional) | `boolean` |  Default `false`. |
| `min_confidence` (optional) | `low` \| `medium` \| `high` |  Default `"medium"`. |
| `limit` (optional) | `integer` |  Default `20`. |
| `repo` (optional) | `string` | The repository: its name, id, folder or URL. Default: the repository the workspace is in. |

### `list_repositories`

**List repositories.** The repositories Glowfin has indexed, and which one the workspace is in.

No arguments.

### `index_repository`

**Index a repository.** Index a folder or clone URL so it can be searched and asked about, or update an index after the code changed (only changed files are read again). Default: the `--repo` the server was started with, else the workspace. Takes seconds to update, minutes for a large repository the first time.

This tool can reach outside your machine, as its description says and changes Glowfin's own data (an index).

| Argument | Type | What it is |
|---|---|---|
| `path` (optional) | `string` | A folder, a clone URL or an indexed repository's name. |
| `full` (optional) | `boolean` | Rebuild from scratch. Default `false`. |

<!-- /generated -->
