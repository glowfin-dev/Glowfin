---
title: HTTP API
description: The REST and server-sent-event endpoints of glowfin serve.
sidebar:
  order: 4
---

The `glowfin serve` process exposes a JSON + SSE API under `/api` and serves the web UI from `/`.
Base URL in development: `http://localhost:8000`.

## Server

### `GET /api/health`

`{"name": "Glowfin", "version": "...", "data": "<16 hex characters>"}`. `data` identifies the
data folder without revealing its path; `glowfin ask` answers through a running server only when
the version and data folder match its own.

### `POST /api/session`

`{"token": "..."}`: for a server started with `GLOWFIN_API_TOKEN`, sets the `glowfin_token`
cookie when the token is right (`204`), so a browser can use the API without an `Authorization`
header. `401` for a wrong token. The web app calls it when the server first refuses a request;
see [Expose the server](/docs/guides/exposing-the-server/#require-an-api-token). Every other
`/api` endpoint answers `401` without the token.

## Repositories

### `POST /api/repos`

Register a repository and start background indexing.

```json
{ "path": "/abs/path/to/repo", "name": "my-repo" }
```

`path` (local directory) or `url` (clone URL) is required; `name` is optional. Returns the created
repo record (`201`).

### `GET /api/repos`

List all repositories with their status and stats. Besides the stored record, each has
`web_url` and `forge` (`github`, `gitlab`, `bitbucket`, `gitea` for Gitea and Forgejo hosts such
as Codeberg, `azure` for Azure DevOps, or `other`) when its `origin` remote is a web host, `progress` (the latest indexing
event) while an indexing run is going on, also while a ready repository is still being embedded,
and `vectors_pending`: how many chunks can't be searched by meaning yet (0 once embedding is
complete).

### `GET /api/repos/{id}`

Get a single repository record. `404` if unknown.

### `DELETE /api/repos/{id}`

Remove a repository and its on-disk index (`204`). A running indexing job is stopped first.

### `POST /api/repos/{id}/reindex`

Index the repository again; only files that changed are parsed and embedded (`202`). Follow
progress with `GET /api/repos/{id}/index`. `409` while it is already being indexed.

### `GET /api/repos/{id}/index`

SSE stream of indexing progress. Stages run `scan` → `parse` → `store` → `ready` → `embed` →
`done` (only changed files are parsed and embedded on a re-index). At `ready` the repository's
status is `ready` and it can be asked about, found by words and names; `total` is the number of
chunks still to embed, the code first, then docs and configuration, then tests. While embedding,
`eta_seconds` estimates the time left.

```
event: progress   data: {"stage": "ready", "message": "Searchable by words and names", "current": 0, "total": 480}
event: progress   data: {"stage": "embed", "message": "Embedding 120/480 sections", "current": 120, "total": 480, "eta_seconds": 96.5}
event: done        data: {"stage": "done", "message": "Indexing complete"}
```

Adding a path that is already registered (`POST /api/repos`) re-indexes it in place. Add
`"ref": "v1.2.0"` (a tag, branch or commit) with a local `path` to index that version instead of
the working tree, as its own repository.

## Ask

### `POST /api/repos/{id}/ask`

```json
{ "query": "and where is it called?", "conversation_id": "optional, to continue a conversation",
  "focus": { "file": "pkg/router.go", "line": 42 }, "deep": false, "regenerate": false }
```

`conversation_id` continues a conversation: the model sees the last two turns, and a short
follow-up ("and where is it called?") is searched together with the previous question. `focus`
(optional) puts the definition at that line, and the code it calls and is called by, first.
`deep` searches wider and gives the LLM twice as much code (about twice the tokens).
`regenerate` (with `conversation_id`) answers the conversation's last question again, without
the answer cache, and replaces its last answer; `query` is ignored.

Returns an SSE stream. Progress is reported from the start, and each sentence of the answer is
sent as soon as it has been checked against the code it cites; sentences that can't be verified
are left out.

```
event: conversation data: {"id": "..."}
event: status       data: {"stage": "searching" | "reading" | "drafting" | "verifying", "message": "Reading 6 excerpts from 4 files"}
event: token        data: {"text": "The router strips trailing slashes [pkg/router.go:42-44]. "}
event: citation     data: {"file": "pkg/router.go", "start": 42, "end": 44, "symbol": "handleRoute"}
event: notice       data: {"message": "The daily limit for ... is used up, so this answer comes from ..."}
event: grounding    data: {"score": 0.94, "verdict": "high", "below_threshold": false,
                           "sentences": [{"text": "...", "score": 0.94, "label": "verified" | "weak" | "unsupported"}]}
event: usage        data: {"prompt_tokens": 2310, "cached_tokens": 1024, "completion_tokens": 140, "calls": 1, "cached_answer": false}
event: done         data: {"total_citations": 3, "dropped_sentences": 0, "cached": false}
event: message      data: {"id": 42}
event: error        data: {"message": "...", "type": "not_found" | "token_limit" | "validation_failed" | "budget_exhausted" | "reindex_required" | "rate_limited" | "llm_unconfigured" | "llm_model_unavailable" | "llm_error"}
```

The same question about the same code is answered from a local cache (`cached: true`, no tokens).
`message` carries the saved answer's id (for feedback).

Returns `409` if the repo is not `ready`, `404` if unknown, `422` for an empty query.

## Conversations

Every question and answer is saved per repository.

| Request | Does |
|---|---|
| `GET /api/repos/{id}/conversations?q=` | Conversations, most recent first; `q` searches titles and messages. |
| `GET /api/repos/{id}/conversations/{cid}` | One conversation with its messages (answers keep their citations, grounding, usage and feedback in `meta`). |
| `PATCH /api/repos/{id}/conversations/{cid}` | Rename: `{"title": "..."}`. |
| `GET /api/repos/{id}/conversations/{cid}/export` | The conversation as Markdown, citations linked to the indexed commit on the forge. |
| `POST /api/repos/{id}/conversations/{cid}/messages/{mid}/feedback` | Rate an answer: `{"rating": "up" \| "down" \| null, "note": "optional"}`. Stored only on this machine. |
| `DELETE /api/repos/{id}/conversations/{cid}` | Delete (`204`). |

## Code

| Request | Does |
|---|---|
| `GET /api/repos/{id}/file?path=&start=&end=&context=8` | Lines `start`-`end` of a file with `context` lines around them: `{path, language, start, end, first, total_lines, lines, links: {editor, permalink}}`. Paths outside the checkout, `.git`, and files that `.gitignore` (in a git checkout) or `.glowfinignore` hides are `404`; a start past the end is `416`. |
| `GET /api/repos/{id}/files?q=` | Indexed files whose path contains every word of `q`. |
| `GET /api/repos/{id}/symbols?q=` | Definitions whose name contains `q` (exact names first): `[{name, kind, file, start, end, signature}]`. Pass one as `focus` to `/ask` to ask about it. |
| `GET /api/repos/{id}/suggestions` | Starter questions about the most central definitions (from the repo map; no LLM). |
| `POST /api/repos/{id}/check` | Fact-check a statement: `{"text": "..."}`. Returns a [drift finding](#drift); `503` if only an unavailable LLM could settle it. |

`links.editor` opens the file in the editor chosen in settings (`[ui] editor`); `links.permalink`
points at the indexed commit when the repository has a web `origin` remote.

## Tours and diagrams

### `GET /api/repos/{id}/diagram/calls`

The call flow of one definition, from the symbol table (no LLM). Name it with `symbol` (a name
or `Parent.name`) or with `file` and `line`; `depth` (1-4, default 2) is how many levels of
callees to follow.

Returns `{kind: "calls", title, nodes, edges, notes, truncated, mermaid}`. Each node is
`{id, name, kind, file, start, end, role}` with `role` `focus`, `caller` or `callee` (a caller
of kind `file` is top-level code); each edge is `{source, target, count}`, `count` being the
number of call sites. `notes` explain what was left out. `mermaid` is the diagram as a Mermaid
flowchart whose boxes link to the code at the indexed commit when there is a web remote.

Errors: `422` without `symbol` or `file`+`line`; `404` when nothing is defined there; `409`
when the name is defined in several places (`detail.candidates` lists them as `file:line`) or
the repository has no symbol table yet (re-index it).

### `GET /api/repos/{id}/diagram/modules?path=&limit=18`

The most central code files (from the repo map, tests left out) and how they depend on each
other: `{kind: "modules", ...}` as above, with one node per file (`role` `module`) and edges
weighted by calls and imports. `path` limits it to one folder; `limit` is 2-60.

### `POST /api/repos/{id}/tour`

Body: `{"topic": "how a request is authenticated", "steps": 6, "fresh": false}` (`steps` 2-12;
`fresh` skips the cached notes). Answers with an SSE stream:

```
event: status   data: {"stage": "searching" | "ordering" | "drafting" | "verifying", "message": "..."}
event: usage    data: {"prompt_tokens": 3841, "completion_tokens": 412, ..., "cached_answer": false}
event: notice   data: {"message": "Today's LLM token budget ... Here is the reading path without notes."}
event: tour     data: {topic, repo, commit, overview, steps, dropped, written, codetour, markdown}
event: error    data: {"message": "...", "type": "not_found" | "reindex_required"}
```

Each step is `{file, start, end, symbol, kind, language, signature, summary, note, checks,
lines}`: `note` holds the verified sentences, each ending with its `[path:start-end]`
citation, and `checks` labels each one `verified` or `weak`. `dropped` counts the sentences left
out. When no LLM is available (no key, budget spent) the tour still arrives, without notes,
after a `notice`. `codetour` is a [CodeTour](https://aka.ms/codetour) file and `markdown` the
tour as Markdown with permalinks.

### `POST /api/repos/{id}/issue`

Body: `{"issue": "https://github.com/org/repo/issues/123", "steps": 6}`. `issue` is a GitHub
issue or pull request link, or the issue's text (its first line is the title); `steps` is 1-12.
No LLM is used.

Returns `{repo, commit, issue: {title, url, number}, start, places, tests, test_files, missing,
markdown}`. `start` (`{file, start, symbol}`) is where to begin. Each place is `{file, start,
end, symbol, kind, signature, why, score, permalink}`, in reading order (callers before what
they call); `why` lists what led to it (a stack frame, a name in the title, a file the issue
mentions, a search match). Each test is `{file, line, name, covers, permalink}`, a test that
calls one of the places (`covers` names it); `test_files` are test files named after the
places' files. `missing` lists names and files the issue mentions that the repository doesn't
have. `markdown` is the same as Markdown with permalinks.

Errors: `409` when the repository isn't indexed or needs re-indexing; `502` when the link can't
be read (not found, private, or rate-limited: paste the text instead).

## Settings, usage and models

### `GET /api/settings`

The LLM setup and the editor, which settings are fixed by an environment variable or the
project's `.glowfin.toml` (`locked`), and for each backend whether its API key is set and from
where (`environment`, `saved` or `config`). Keys themselves are never returned. `llm_ready` says
whether the configured backend can answer. `llm_refused` is the reason when the project's own
files set an address you haven't
[allowed](/docs/reference/configuration/#addresses-set-by-a-project), otherwise `null`.

### `PUT /api/settings`

```json
{ "generation": { "llm_backend": "groq", "llm_model": "openai/gpt-oss-120b", "base_url": "",
                  "daily_token_budget": 150000 },
  "editor": "vscode", "api_key": "gsk_...", "api_key_backend": "groq" }
```

Every field is optional. Settings are saved to `~/.glowfin/config.toml` (comments and other
keys are kept) and take effect at once; an API key is saved to `~/.glowfin/credentials.env`,
readable only by you. `GLOWFIN_CONFIG_DIR` moves both files. Returns the new settings; `400`
for a value the config doesn't accept.

### `GET /api/usage`

Today's LLM tokens (UTC day) per backend and model, `billed_tokens` (cached prompt tokens
excluded) and the daily `budget` (`0` for none).

### `GET /api/models` and `POST /api/models/pull`

The local models with whether each is downloaded; `pull` downloads the missing ones, streaming a
`progress` event per model, then `done` (or `error`).

## Drift

See [Documentation drift](/docs/concepts/drift/) for what the checks find.

### `POST /api/repos/{id}/drift`

Run drift detection and return the full report (also saved as the latest report). The report
is the same as `glowfin drift --format json` writes; every field is described in
[Report formats](/docs/reference/reports/#json). Shortened:

```json
{
  "repo": "drifty",
  "counts": { "contradicted": 1, "stale": 0, "not_found": 0, "supported": 1, "suppressed": 0,
              "hidden": 0, "low": 0, "medium": 0, "high": 1 },
  "has_contradictions": true,
  "min_confidence": "medium",
  "skipped_docs": {},
  "notes": [],
  "statements": 3,
  "findings": [
    {
      "claim": "| `request_timeout` | `30` | Seconds before a request is abandoned. |",
      "doc_file": "README.md", "doc_line": 5,
      "status": "contradicted", "kind": "value", "score": 1.0, "confidence": "high",
      "reason": "The docs say `request_timeout` defaults to `30`; the code sets `10`.",
      "suggestion": "10", "subject": "request_timeout",
      "code_file": "router.py", "code_start": 2, "code_end": 2,
      "code_symbol": "Settings", "code_excerpt": "request_timeout: int = 10",
      "evidence": { "binding": "field", "sites": 1, "documented": "30" },
      "doc_role": "current",
      "fix": [{ "line": 5,
                "before": "| `request_timeout` | `30` | Seconds before a request is abandoned. |",
                "after": "| `request_timeout` | `10` | Seconds before a request is abandoned. |" }],
      "fingerprint": "8e59f38758b616a2", "suppressed": false, "repo_dismissal": null
    }
  ],
  "notice": "Only present when something went differently, e.g. no LLM was available."
}
```

Without an LLM (no key, or the provider stops answering partway) the checks that need none still
run and `notice` says what was skipped. `409` if the repo is not `ready` or its index must be
rebuilt, `404` if unknown.

### `GET /api/repos/{id}/drift/latest`

Return the most recent drift report. `404` if no check has been run.

### `GET /api/repos/{id}/drift/stream`

Run drift detection, streaming its progress. Events:

| Event | Data |
|---|---|
| `progress` | `{"stage": "references" \| "values" \| "claims" \| "done", "message": "...", "current": 10, "total": 42}` |
| `notice` | `{"message": "..."}`: something went differently (no LLM, rate limit). |
| `usage` | Tokens used by the run: `{"prompt_tokens", "cached_tokens", "completion_tokens", "calls"}`. |
| `done` | The full report, as returned by `POST /drift`. |
| `error` | `{"message": "...", "type": "reindex_required" \| "llm_error"}` |

### `POST /api/repos/{id}/drift/suppress`

Dismiss a finding, or restore it. It stays dismissed in later runs (findings are matched by
`fingerprint`, which doesn't change when lines move). Returns the updated latest report; `404` if
no check has been run.

```json
{ "fingerprint": "8a7b6c5d4e3f2a1b", "suppressed": true }
```
