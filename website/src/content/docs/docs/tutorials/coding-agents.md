---
title: Use Glowfin from coding agents
description: Give Claude Code, Cursor, VS Code and other MCP clients Glowfin's search, symbol lookup and checked answers.
sidebar:
  order: 3
---

`glowfin mcp` runs Glowfin as a [Model Context Protocol](https://modelcontextprotocol.io) server,
so Claude Code, Cursor, VS Code, Claude Desktop and other MCP clients can use it as a set of
tools. The agent gets search by meaning and by name across a large codebase, definitions with
their real call sites, answers whose every sentence cites the lines it comes from and is checked
against them, a fact-check for any statement about the code, and the documentation drift report.

The search, symbol and reading tools are local and cost no tokens. Answers and fact-checks use
the LLM configured in Glowfin, with Glowfin's own key and budget, not the agent's.

## Set it up

Index the repository once (or let the agent call `index_repository`):

```bash
glowfin index ./path/to/repo
```

Then add the server to your client. The client starts `glowfin mcp` itself; you never run it by
hand.

**Claude Code**

```bash
claude mcp add glowfin -- glowfin mcp
```

Add `--scope user` to have it in every project. Inside Claude Code, `/mcp` shows the server and
its tools.

**Cursor**: `.cursor/mcp.json` in the project (or `~/.cursor/mcp.json` for all projects):

```json
{
  "mcpServers": {
    "glowfin": { "command": "glowfin", "args": ["mcp"] }
  }
}
```

**VS Code**: `.vscode/mcp.json` in the project:

```json
{
  "servers": {
    "glowfin": { "type": "stdio", "command": "glowfin", "args": ["mcp"] }
  }
}
```

**Claude Desktop**: `claude_desktop_config.json`. Desktop has no project folder, so name the
repository with `--repo` (its name, folder or URL as `glowfin list` shows it):

```json
{
  "mcpServers": {
    "glowfin": { "command": "glowfin", "args": ["mcp", "--repo", "my-project"] }
  }
}
```

**Other clients**: the command is `glowfin mcp` over stdio. If the client can't find `glowfin`,
give the full path (`which glowfin`). If you set your LLM key in your shell rather than in
`.glowfin.toml`, pass it in the client's `env` setting too (for example
`"env": {"GROQ_API_KEY": "gsk_..."}`), since clients don't always start servers with your
shell's environment.

## Which repository a call is about

Every tool takes an optional `repo` (a name, id, folder or URL). Without one, Glowfin uses, in
this order:

1. the `--repo` the server was started with;
2. the repository that contains one of the client's workspace folders (its MCP roots);
3. the repository that contains the folder the client started the server in.

If none of these is indexed, the tool says so and suggests `index_repository`. It never falls
back to some other repository.

## The tools

Every argument of every tool is in the [MCP tools reference](/docs/reference/mcp-tools/).

| Tool | What it does | Cost |
|---|---|---|
| `search_code` | The code most related to a query (a behaviour, concept, name or error message), best first, as numbered lines with file and symbol | Local |
| `find_symbol` | Where a function, class, method or type is defined (`name` or `Class.method`), its code, the lines that call it, and what it calls | Local |
| `read_code` | Numbered lines of a file in the repository, up to 400 at a time | Local |
| `ask` | An answer from the code; every sentence cites `file:line` ranges and is checked against them, and it says so when the code doesn't answer the question | LLM |
| `check_statement` | Checks one statement (from docs, an issue, a pull request, or the agent's own conclusion): supported, contradicted, names something that doesn't exist, or not settled, with the code that shows it | Local first, LLM if needed |
| `locate_issue` | The code a GitHub issue (link or pasted text) is about: where to start, the places to read in order, the tests that call them, and names the issue mentions that the checkout doesn't have | Local; reads a linked issue from GitHub |
| `drift_report` | Documentation that no longer matches the code. Returns the latest report, or runs the checks; `llm: true` also checks statements with the LLM | Local; LLM with `llm` |
| `list_repositories` | What is indexed, and which repository the workspace is in | Local |
| `index_repository` | Indexes a folder or clone URL, or updates an index after edits (only changed files are read again) | Local; clones over the network |

Each result is Markdown for the model to read, plus the same facts as structured data for
clients that use it. Every location has its file and line numbers, and a permalink when the
repository has a GitHub, GitLab or Bitbucket remote.

`find_symbol` ranks exact matches first and code before tests. Its callers are the call sites
themselves (`src/app.py:1078 in Flask.finalize_request`), with code before tests. A call is
listed only when Glowfin can tell which definition it reaches: through imports, the object's
type or the enclosing class. A call on an object of another library's type that happens to
share a method name is left out rather than guessed.

`ask` reports how well its answer is supported. If a sentence isn't backed by the lines it
cites, the result names that sentence, so the agent knows what to check before relying on it.
A question the code doesn't answer gets "Not found in <repo>", not an error.

## Keeping the index current

Search and answers read the last index. When a result comes from a file that changed after it
was indexed, the result says so, because the line numbers refer to the indexed text. Call
`index_repository` (or run `glowfin index`) to update; it reads only the changed files and
takes seconds.

## What leaves your machine

- `search_code`, `find_symbol`, `read_code`, `list_repositories`, `drift_report` (by default)
  and `index_repository` for a folder run entirely on your machine.
- `ask`, `check_statement` (when the local checks can't settle it) and `drift_report` with
  `llm: true` send excerpts of the code to the LLM provider configured in Glowfin. API keys and
  tokens in those excerpts are masked first (`[generation] redact_secrets`). With Ollama nothing
  leaves your machine.
- `index_repository` with a URL clones that repository.
- `locate_issue` with a link reads that issue and its first comments from GitHub (with the
  GitHub CLI when it is installed, else with `GITHUB_TOKEN`). With pasted text it runs locally.
- If the local models are missing, the first call downloads them from Hugging Face, once.
- Whatever a tool returns is read by the agent's own model, as with any file the agent opens.

`read_code` reads only files inside the repository's folder. It refuses paths that lead outside
it, anything under `.git`, files that `.gitignore` or `.glowfinignore` hides (a local `.env`, for
example), binary files and files over 2 MB.

## Troubleshooting

- **The tools don't appear.** Check the client's MCP log: Glowfin writes its log to stderr, and
  clients show it there. `GLOWFIN_LOG_LEVEL=DEBUG` in the server's `env` shows more.
- **The first call is slow.** The local models load on first use (a second or two), and are
  downloaded once if they are missing. Run `glowfin models pull` ahead of time to avoid the
  download.
- **"isn't in an indexed repository"**. Index it (`glowfin index .`), have the agent call
  `index_repository`, or start the server with `--repo`.
- **`ask` fails with a key or quota error.** It uses Glowfin's LLM settings; `glowfin doctor`
  checks them.

## Protocol support

Glowfin implements MCP over stdio (JSON-RPC 2.0, one message per line) for protocol versions
2024-11-05 to 2025-11-25: tools with annotations (read-only, open-world), structured results
(from 2025-06-18), progress notifications while indexing, searching and answering, cancellation,
and the client's roots. It has no resources or prompts. Tools are checked against their input
schemas before they run, and a tool's failure comes back as an error result the model can read
and act on.
