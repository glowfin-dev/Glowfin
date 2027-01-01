---
title: Architecture
description: "A tour of the code: every module, what it does and how data flows between them."
sidebar:
  order: 20
---

## System Overview

Glowfin has five modes sharing the same storage layer:

| Mode | Trigger | Flow |
|---|---|---|
| **Index** | `glowfin index <path>` or the app's "Add repository" | walk → parse → embed → store |
| **Ask** | `glowfin ask` / `chat` / `explain` or the app's question box | retrieve → generate → verify → stream |
| **Explore** | `glowfin tour` / `diagram` or the app's "Tour a feature" / "Map the code" | retrieve or symbol table → order → notes (verified) or diagram |
| **Drift** | `glowfin drift` / `check`, the GitHub Action or the app's "Doc drift" page | docs → statements → names, values, LLM judge → report |
| **Agents** | `glowfin mcp`, started by Claude Code, Cursor, VS Code or another MCP client | the same search, symbols, answers, fact-checks and drift as tools |

```mermaid
flowchart TB
    Browser["🖥️ Browser: React SPA<br/>Chat · Repositories · Doc drift · Settings"]
    Browser <-->|"HTTP requests / SSE stream"| Server

    subgraph App["FastAPI server (server.py) · single process · localhost:8000"]
        Server["API routers + AppState<br/>(config, storage handles, local models loaded once)"]

        subgraph Ingest["Ingestion (index time)"]
            direction LR
            ING["walker → parser / doc splitter → chunker →<br/>embedder + keywords + symbol table"]
        end

        subgraph Retrieve["Retrieval (query time)"]
            direction LR
            RET["router → dense + keywords + symbols →<br/>RRF + graph neighbours → reranker"]
        end

        subgraph Gen["Generation + Verification"]
            direction LR
            GEN["grounded prompt → LLM →<br/>citation validator → grounding scorer"]
        end

        subgraph Explore["Explore"]
            direction LR
            EXP["tours: retrieve → stops in reading order →<br/>verified notes · diagrams: symbol table"]
        end

        subgraph Drift["Drift detector (drift mode)"]
            direction LR
            DRF["statements → stale names + values →<br/>LLM judge (cached) → report"]
        end
    end

    subgraph Storage["💾 Local storage: ~/.glowfin/&lt;repo_id&gt;/"]
        direction LR
        Lance[("LanceDB<br/>chunks · vectors · full-text")]
        Symbols[("SQLite<br/>symbols + repo map")]
        SQLite[("SQLite<br/>metadata")]
    end

    Server --> Ingest
    Server --> Retrieve
    Server --> Gen
    Server --> Explore
    Server --> Drift

    Ingest -->|"writes"| Storage
    Retrieve -->|"reads"| Storage
    Explore -->|"reads"| Storage
    Drift -->|"reads"| Storage
    Retrieve --> Gen
```

> The web endpoints, the CLI and the MCP server construct the same `AppState` (`src/glowfin/api/engine.py`)
> and call the same orchestration functions, so they behave identically. When a
> `glowfin serve` of the same version is running on the same data folder, `glowfin ask` answers
> through it (`cli/warm.py`) instead of loading the local models itself.

---

## Layer 1: Web Interface

### Browser (React frontend)
A single-page application built around briefs: every answer is shown claim by claim, each
sentence beside the code it cites.
- **Top bar**: the repository (and the commit it was indexed at), the command bar (Ctrl K or
  ⌘K: ask, check a statement, tour a feature, jump to a definition, file or brief) and the
  sections below.
- **Briefs** (`/r/{id}` and `/r/{id}/c/{conversation}`): a brief is one question and its
  follow-ups. A new brief starts from a question, a statement to check or a feature to tour,
  with starting points from the repo map. Answers stream with their search and verification
  steps; each claim sits in a row beside its cited lines, highlighted, with its check label.
  Open briefs are tabs; all briefs are searchable, renamable, exportable and deletable.
- **Tours** (`/r/{id}/tours`): a reading path for a feature, each stop beside its code;
  exported to CodeTour or Markdown.
- **Map** (`/r/{id}/map`): the module map or the call flow of one definition, drawn from the
  index; a box opens its code.
- **Doc drift** (`/r/{id}/drift`): run a drift check with live progress; each finding shows what
  the docs say beside what the code says, grouped into needs attention / not settled /
  supported / dismissed, filtered by check and documentation file; dismiss or restore.
- **Code drawer**: any citation, tour stop, diagram box, definition or file opens beside the
  page (highlighted lines, step through with `[` and `]`, open in editor, permalink, ask about
  it, call flow).
- **Repositories** and **Settings**: add by local path or clone URL, progress with time left,
  index again, remove; LLM backend, model, endpoint and key, daily token budget, editor, local
  models. A first-run guide walks through the same steps.

### FastAPI server (`src/glowfin/server.py`)
- Mounts all API routers under `/api/`
- Serves the React build as static files at `/` from `src/glowfin/static/` (`scripts/build.sh`
  copies `frontend/dist/` there)
- Refuses cross-site requests and unknown `Host` headers (`api/security.py`); optional API token
- Background tasks for indexing and drift detection (FastAPI `BackgroundTasks`)

### Streaming (SSE)
All long-running operations use Server-Sent Events (SSE) via `sse-starlette`:
- Index progress: `event: progress data: {"file": "...", "done": 23, "total": 847}`
- Ask stream: `conversation` → `status` (searching, reading, drafting, verifying) → a `token`
  and its `citation`s for each sentence as it is verified → `grounding` → `usage` → `done`
- Tour stream: `status` → `usage` → `tour` (see the [API reference](/docs/reference/http-api/))
- Drift progress: `event: progress data: {"stage": "claims", "message": "...", "current": 10, "total": 42}`,
  then `notice` / `usage` when relevant, then `done` with the report

---

## Layer 2: Ingestion Pipeline

All ingestion is managed through `src/glowfin/ingestion/` and driven by
`storage/pipeline.py`. The pipeline runs in a background task; progress (with an estimated time
left while embedding) is streamed to the CLI progress bar and to the frontend via SSE.

Indexing runs in two phases. Scanning, parsing and chunking take seconds even on large
repositories (12,000 chunks in about 25 s), so the chunks, symbol table and repo map are stored
first and the repository is marked ready: it can be asked about at once, found by words and names.
Embedding, the slow part on a CPU, follows in batches: the code people ask about first, then docs
and configuration. Tests are not embedded unless `embed_tests` is on: they are often half of a
project's chunks, and the words and names channels still find them. Search by meaning covers
whatever is embedded so far, and `vectors_pending` on the repository record says how much is
left. Stopping a run (Ctrl-C, removing the repository, closing the server) keeps what was stored;
the next run embeds only the chunks without a vector. One run per repository at a time: a lock
file under `~/.glowfin/locks/` turns away a second `glowfin index` or server job.

Re-indexing is incremental: each file's content hash is compared with the one stored last time,
and only new or changed files are parsed, chunked and embedded; the rows of changed and deleted
files are replaced. A full rebuild happens only when the index format, the embedding model or the
chunking settings change, or with `glowfin index --full`.

### walker.py: Git walker
- In a git checkout, lists candidate files with `git ls-files --cached --others
  --exclude-standard`, so `.gitignore`, nested ignore files and `.git/info/exclude` apply;
  outside git it walks the filesystem
- When git refuses the checkout (another user owns it), lists the files through an empty
  repository of its own: the ignore files apply, and the checkout's git configuration, which can
  name programs to run, is never read
- Applies the ignore file (`[index] ignore_file`, default `.glowfinignore`) plus built-in
  defaults (dependencies, build output, generated code, lock files) before any file is read
- Yields code in the configured languages and, with `[index] include_docs` (default on), docs,
  configuration and build files: Markdown/RST, TOML/YAML/JSON/INI, Dockerfiles, Makefiles,
  `.env.example`, READMEs and notebooks
- Skips binary files, files over 1 MB (256 KB for docs and config), and minified or generated
  files (any line over 2,000 characters)

### parser.py: Tree-sitter parser
- One parse per file returns a `ParsedFile`: the **definitions** as a tree (name, kind, line span,
  signature, doc comment, enclosing definition), every **call site** (name and what it was called
  on) and the **imports** (local name, module, imported name)
- Languages: Python, Go, JavaScript, TypeScript (and TSX), Rust, C, C++, Java, Ruby, PHP, C#,
  Kotlin, Swift, Objective-C, Dart, Scala, Elixir, Bash, OCaml, Julia, Perl, Lua, Solidity and Zig. JS/TS functions bound to a `const` count as functions
- A definition's span includes its decorators and the doc comment directly above it

### documents.py: Docs, config and build files
- Splits non-code files into named sections that behave like definitions: Markdown/RST
  headings, TOML/INI tables, YAML/JSON keys (two levels), Makefile targets, Dockerfile stages,
  SQL statements that create objects, and notebook cells (located by their lines in the `.ipynb`
  JSON, so citations to them can be checked like any other)
- Each chunk carries a category (`code`, `docs` or `config`) that retrieval uses

### chunker.py: Syntax-tree chunker
- Follows the cAST recipe: a definition that fits the budget (`max_chunk_tokens`, default 512)
  is one chunk; a bigger one is opened up into its header and its nested definitions,
  recursively; code between definitions forms chunks of its own, named after the constants and
  variables it declares (so a search for `DEFAULT_TIMEOUT` finds the chunk that sets it)
- Neighbouring small pieces in the same scope are merged up to the budget, so runs of one-line
  helpers or constants become one meaningful chunk
- A single definition that is still too big is cut into consecutive windows, without overlap
  (`chunk_overlap_tokens`, default 0). Each window ends at the shallowest statement boundary
  (bracket depth) in its back half, so a window never ends mid-expression or leaves a doc
  comment stranded on its own
- No line is in two chunks, so no code is embedded twice. Pieces too small to search on their
  own (a few tokens, such as a lone closing bracket) are left out after merging
- Each chunk gets a one-line **context header** (path, enclosing definition, kind; for later
  windows of a long definition, its signature and the first sentence of its doc comment too)
  that is embedded, keyword-indexed and shown to the reranker with the code

### embedder.py: Dense embedder
- Runs `jinaai/jina-embeddings-v2-small-en` on ONNX Runtime (`glowfin/models/`), one chunk per
  forward pass (faster than batches on a CPU). On the retrieval benchmark (8 repositories, 184
  questions) it brings the right code to the LLM for 156 questions, against 159 for the
  code-trained `jina-embeddings-v2-base-code` (the default before v0.2, still available), and
  indexes 3.1x faster
- Embeds each chunk's header and code (truncated at 1024 tokens), longest first, reporting
  progress as it goes
- A disk cache keyed by `sha256(model + text)` means unchanged chunks are never re-embedded,
  even on a full rebuild

### keywords.py: Identifier-aware tokens
- Code identifiers are indexed whole and split into their parts (`camelCase`, `snake_case`,
  digits), lowercased: "handle route" finds `handleRoute`, and a question naming
  `select_context` prefers the chunk that contains that exact identifier

---

## Layer 3: Storage

All data is stored in `~/.glowfin/` by default (`storage/paths.py`).

### chunks.py: LanceDB
- Two LanceDB tables per repo. `chunks`: every chunk field, its category, and two search-text
  columns, `keywords` (header and code as identifier-aware tokens) and `names` (path and symbol
  names). `vectors`: each chunk's embedding by chunk id, filled after the chunks are searchable
- LanceDB's native full-text index (BM25) covers both text columns and updates incrementally; rows
  not yet folded into the index are still searched
- Dense search runs over `vectors` (whatever is embedded so far) and is skipped while it is
  empty; indexes from before the split, with the embedding in `chunks`, are still searched
- Dense search, keyword search and id lookups all accept a filter (drift uses code only)

### symbols.py: Symbol table (SQLite)
- Per file: definitions (with the chunk holding each), call sites and imports
- Loaded into memory as a `SymbolTable`, which resolves a call to its definition: a call on
  the enclosing method's own receiver first (`self.run()`, Go's `db.Compact()` inside
  `func (db *DB) run()`: the method of the same type, in the same file or Go package), then
  the same file, then through the file's imports (Python modules and re-exports, relative
  JS/TS paths, Go packages, Java classes), then an object named exactly after one of the
  types that define the method (`gson.toJson()` on `Gson`, `db.head.Compact()` on `Head`,
  `searcher::Encoding::new` in a `searcher` module), then a name defined exactly once in the
  repository. Overloads (one name defined several times on one type of one file) count as one
  definition, the first. It follows each language's rules, so a link is left out rather than
  guessed:
  - ambiguous names (`get`, `run`) stay unresolved instead of linking to every function that
    shares the name;
  - an import of another project's code (Go's standard library or another module, a Python,
    Java or JS package the repository doesn't contain) never resolves to a definition here;
    the repository's Go module paths are learned from its own imports, and an import of a
    module path maps to exactly that folder (the module's root package to the root);
  - a bare call never reaches a method in Go, Python, JS/TS or Rust (Go's `len(x)` is not a
    `len` method), and in Python and JS/TS it reaches other files only through imports (and
    pytest's `conftest.py`);
  - calls on literals, and methods every standard type has (`value.length()`,
    `entry.getKey()`, `x.as_ref()`, `path.is_file()`), link only when the object is named
    after the class;
  - a method called on some object in Go reaches a method (never a type or function), of a
    package that the caller's package is, or imports: `w.Flush()` on another library's writer
    is not the repository's only `Flush`, and `t.Cleanup()` in a test is the testing
    package's. A variable declared in another file of the package carries that file's imports;
  - the language's own global objects (`JSON.parse()`, `Promise.all()`, `System.exit()`) never
    reach the repository's code;
  - a shared last word is not a type's name (`listener` is not a `pipeListener`), a module is
    not an object (`flask.url_for()` is the module's function), and a type reached through
    another module (`io::Error::new`) is not this repository's `Error`;
  - code never calls a config key or a docs heading, though such a key still makes a name too
    common to follow on an unknown object
- Go methods are named after their receiver type (`Command.AddCommand`), as other languages'
  methods are after their class
- `call_sites` lists the calls that reach one definition, each with its line and the definition
  it sits in; `calls_in` what one definition calls (for the MCP `find_symbol` tool)
- Powers the exact-symbol search channel, graph neighbours, citation labels and the repo map

### repomap.json: Repo map
- Files ranked with PageRank over the dependency graph from the symbol table (tests and examples
  count less), each with its most-referenced definitions, rendered in about 1,000 tokens
- A type's uses count the lines that call it, its methods or through it
  (`SearcherBuilder::new()`); its size includes Rust `impl` blocks
- The app's starting points come from it: substantial, widely used definitions in central files,
  types first, helpers and logging discounted, spread across folders
- Rebuilt after every (re-)index

### metadata.py: SQLite
- Repos (status, stats, index format version, embedder, chunking settings), per-file content
  hashes (for incremental re-indexing), conversations and messages, saved drift reports
- Migrated in place with `PRAGMA user_version`

---

## Layer 4: Retrieval Engine

`api/engine.py:retrieve_context` runs the whole path; `glowfin ask`, the web app and the
retrieval benchmark (`scripts/eval.sh`) all go through it.

### router.py: Question routing
- Rules, no model call: **lookup** (the question names code), **setup** (install, run, test,
  configure, deploy, contribute), **overview** (how the project is organised, where to start) or
  **code** (everything else)
- Sets how much docs and config count against code: code is preferred for questions about
  behaviour, since docs may be out of date

### glossary.py: The project's own terms
- Maps the abbreviations and terms people use ("KCP", "CQ", "admission check") to the code names
  they stand for, from the repository's `[glossary]` in `.glowfin.toml`, its glossary pages and
  sections (an entry's backticked names, or its leading words joined into a type name), and
  the code: the type whose variables, parameters and receivers carry that name
  (`cq *ClusterQueue`; variants such as `ClusterQueueSnapshot` count for their base type), or
  else the one type with those initials used three times more than any other. Abbreviations
  that are words of the code's own names, general acronyms and defined names are left alone
- Built once per index build (and per change to `.glowfin.toml`); abbreviations are worked out
  from the code when first seen, at most four per text
- `retrieve_context` searches a question with the names its terms stand for, and the answer
  prompt gets one line saying what they mean; the issue navigator counts them as names

### hybrid.py: Four channels, weighted RRF
- **Dense**: nearest neighbours of the question's embedding (top 20)
- **Keywords**: BM25 over the `keywords` column plus boosted matches on `names` (top 20)
- **Symbols**: definitions whose name the question spells out, as written (`select_context`,
  `NonError.wrap`) or as words ("statement judge" finds `StatementJudge`)
- **Exact text**: when the question quotes text the code would hold character for character (a
  route such as `/federate`, a message in quotes, a `--flag`, backticked text that isn't a plain
  name), the chunks holding it (a scan, about 30 ms over 14,000 chunks), code before tests and
  docs. A route registered halfway down a long function is the one line that answers "where is
  `/federate` handled", yet neither its words nor its meaning stand out
- Fused with weighted Reciprocal Rank Fusion (`Σ weight / (60 + rank)`), then scaled by the
  category weight for the question's kind
- HyDE (an LLM-drafted code snippet embedded with the question) is available but costs an LLM
  call, so it is off in the default path

### expander.py: Graph neighbours
- With `graph_expansion_hops = 1`, callers and callees (resolved through the symbol table) of
  the top 5 candidates join the candidate pool before reranking, so a neighbour reaches the
  prompt only if the reranker also finds it relevant. Off by default: on the retrieval benchmark
  it found no extra answers and added about 0.4 s per question
- Overview questions also pull in the README's opening and the opening chunks of the repo map's
  most central files

### reranker.py: Two-stage reranking
- First `cross-encoder/ms-marco-MiniLM-L-6-v2` (22M parameters, about 50 ms per pair) scores
  every candidate; then `Alibaba-NLP/gte-reranker-modernbert-base` (149M, trained on code as well
  as text, 8-bit, about 230 ms per pair on the first 1,000 characters) re-scores the best 10.
  Both run on ONNX Runtime (`glowfin/models/`)
- Each scores (question, header + code) pairs. The question's weight for each kind of chunk is
  added to the score as a prior (docs, config and tests count less for questions about
  behaviour), and for those questions at most two docs/config chunks and two test chunks make the
  final selection
- A long definition is indexed in parts, and the first reranker, reading each part's start,
  often misses the part that holds the logic (the loop after the set-up). The parts just before
  and after a part among the best 10 go to the precise reranker too (3 at most, about 0.15 s
  each), without taking another candidate's place
- When the question quotes exact text and no chosen chunk holds it, the best chunk that does is
  read second (the rerankers read only the start of each chunk)
- The top 8 go to `select_context`, which fits them into the prompt budget
  (`max_context_tokens`, default 3,000)

---

## Layer 5: Generation + Verification

### prompt.py: Grounded prompt
- `select_context` turns the ranked chunks into excerpts: chunks already covered by an earlier
  excerpt are skipped, chunks over 80 lines are trimmed, and the total stays within
  `max_context_tokens` (default 3,000) so a question fits free-tier rate limits
- The system prompt never changes between questions, so providers with prompt caching (Groq on
  gpt-oss, OpenAI) serve it from cache; the excerpts, earlier turns and the question follow in the
  user message
- Each excerpt is shown with line numbers under a short id: `### C2: path lines 40-61, ...`
- The LLM answers **only** from the excerpts, in 2 to 6 sentences of prose in the question's
  language, ending every sentence with a citation like `[C2:41-44]`
- Only if the excerpts show none of the code the question names or describes, the LLM replies
  `NOT_FOUND_IN_CODEBASE` and names up to three things to look for (on its line or one per line). Before giving a structured
  `not_found`, the engine looks once more: it searches with the question and those names, puts
  the definitions of the names no excerpt shows first (`named_definitions`: in a file already
  shown, or defined in at most two places), and appends to the question where the excerpts show
  each name (`where_named`: "`load_app` is defined in C2 at line 333"), telling the model to
  answer from that code. A reply that rewrites
  the marker ("Not found in codebase.", even with a citation on it) counts as the marker
- A question asking why, how safe or how fast (or about memory, a design reason or a change to
  make) is answered with what the code does that bears on it, rather than "not found" because no
  comment states the reason; a premise the code doesn't show (a bottleneck, a guarantee) is
  neither confirmed nor assumed
- If the excerpts answer only part of the question, the LLM answers that part and ends with one
  uncited sentence starting "Not shown:" naming the part of the question they don't show, rather
  than filling it in. The note is not a claim (no citation, no check); it is held until the end
  of the answer, shown apart from the claims ("Not in the code read", with a deeper search in the
  web app), and a reply made only of notes is treated as not found, searching once more with
  what the note names

### llm/: LLM clients
- `BaseLLMClient.stream()` is the one contract; every client also records the tokens of each
  call (prompt, cached prompt, completion)
- `OpenAIClient` speaks to OpenAI and any compatible server (`openai-compatible`: OpenRouter,
  Gemini, LM Studio, vLLM, llama.cpp); `GroqClient` points it at Groq with reasoning settings
  (`reasoning_effort`, reasoning text hidden). When the provider reports the *daily* quota is used
  up, the client switches once to `fallback_model` and the answer carries a notice
- `AnthropicClient`, `OllamaClient` (fully local)

### citations.py and answering.py: Verified sentences
The answer is checked sentence by sentence while it streams:
1. Split complete sentences off the stream (`split_answer`; a dot only ends a sentence when
   whitespace follows, so `validator.py` or `0.5` never split one)
2. Turn `[C2:41-44]` into `[path:41-44]`: line numbers are clamped to the excerpt, and a citation
   of a whole excerpt (or more than 12 lines) is narrowed to the lines holding the identifiers
   the sentence names
3. A sentence without a citation gets one when its identifiers appear in exactly one place in
   the excerpts
4. Validate (`validator.py`): the file exists (never outside the repository), the lines exist,
   the lines were shown to the model, and the sentence names no identifier that appears nowhere
   in the excerpts
5. A sentence that passes is sent to the user immediately; one that fails is dropped with its
   reason. Only if no sentence passes is the answer regenerated (up to `max_retries`) with the
   reasons as feedback, and if none ever passes the result is a `validation_failed` error

### Conversations, cache and budget
- Follow-ups: the last two turns go into the prompt, and a short follow-up ("and where is it
  called?") is searched together with the previous question
- The same prompt (question, excerpts, earlier turns) for the same model is answered from a local
  cache, without an LLM call
- Every call's tokens are stored (`glowfin usage`); `daily_token_budget` stops new questions once
  the day's budget is spent

### scorer.py: Grounding scorer
- Loads `cross-encoder/nli-deberta-v3-small`
- For each answer sentence (citations stripped), runs NLI against the exact lines that sentence
  cites and takes the best entailment probability
- Identifier evidence: the share of code identifiers the sentence names (`backticks`,
  `snake_case`, `camelCase`) that literally appear in its cited lines. NLI models are trained on
  prose and miss support that is obvious in code; a symbol missing from the cited lines flags a
  hallucinated or misattributed claim
- A sentence that names identifiers scores the mean of the two signals, otherwise NLI alone; the
  answer scores the mean over sentences
- Returns `{"score": float, "verdict": "high"|"medium"|"low"|"none", "below_threshold": bool,
  "sentences": [...]}`
  - high: ≥ 0.75   medium: ≥ 0.5   low: ≥ 0.25   none: < 0.25
  - each sentence is labelled `verified` (≥ 0.5), `weak` (≥ 0.2) or `unsupported`; the CLI
    lists the sentences that aren't verified. Calibrated on real answers against the same
    sentences paired with another answer's citations: 75% of real sentences are verified and 4%
    of misattributed ones; 92% of misattributed ones are unsupported. It catches citations that
    point at the wrong code; a wrong value in the right place is a harder case
  - `below_threshold` compares the score with `grounding_threshold`; the CLI warns when it's set
- The score is streamed to the frontend as the final SSE event before `done`

---

## Explore: tours and diagrams

`src/glowfin/explore/` builds on retrieval and the symbol table; diagrams need no LLM.

### tours.py: Code tours
- Retrieval (wide, as in Deep search) finds the code behind the feature; `choose_stops` turns
  the chunks into definitions (the best one per chunk, plus siblings the chosen stops call or
  that match the topic), never docs or tests (test files, or an inline `mod tests`); a part of
  a definition split across chunks stands for the whole definition, so it is one stop
- `reading_order` puts callers before what they call (a topological order over the call graph,
  following the thread of earlier stops), then reads each stop's lines from disk
- One LLM call writes an overview and a short note per stop, citing `[Cn:a-b]`; each sentence
  goes through the same `SentenceStream` checks as answers plus the NLI checker, and sentences
  that fail are left out. Citations that name the wrong stop but give the right lines are
  pointed back at their stop. Replies are cached by prompt and excerpts
- Exports: a CodeTour file (`$schema` `https://aka.ms/codetour-schema`) and Markdown with
  permalinks

### diagrams.py: Call flows and module maps
- `find_definition` takes a name, `Parent.name` (also `Parent::name`, `Parent#name`) or
  `FILE:LINE` (the innermost definition there); a name defined in several places is reported
  with its candidates instead of guessed, except overloads, which are drawn as one definition
  (callers of any overload, calls from all of them) with a note saying so
- `call_flow`: callers one level up (top-level code becomes a file box), callees breadth-first
  for `depth` levels, keeping the busiest at each level; calls to names defined in several
  places are counted and left out
- `module_map`: the repo map's most central code files and the strongest dependencies between
  them (resolved calls plus imports)
- Output as data (nodes, edges, notes) and as a Mermaid flowchart whose boxes link to the code;
  the web app lays the data out itself (dagre) and draws it as SVG

### issues.py: from an issue to the code
- An issue comes as a link (read with the GitHub CLI when installed, else the REST API with
  `GITHUB_TOKEN`; title, text and the first comments) or as pasted text
- `extract_signals` reads, with no LLM: stack frames (Python, JVM, JavaScript, Go, Rust, Ruby
  and `path:line`; Python's innermost frame is last, the others' first), links to lines of the
  same repository (`/blob/<ref>/path#L10`), code names (in the title, in prose, called in code
  blocks), file paths, and the words of error lines (searched as exact text). Trace lines, file
  names, URLs, @mentions and domain names don't count as names; the project's glossary terms
  count as the names they stand for
- `FileIndex.find` maps a path as written elsewhere (absolute, another machine, an installed
  package) to the file here: the longest matching suffix, which must include the file's folder
  when it has one, and nothing when several files tie
- Each candidate definition collects weighted evidence: its frame (the innermost frame in this
  repository counts most), a linked line, a name (worth less the more files use it, from one
  exact-text scan; a name narrowed by its class or module counts fully; a constant or setting
  the symbol table doesn't hold is found where the code declares it), the issue's files (the
  part of a named file that matches the issue best), and retrieval on the title and error text
  (decaying with rank), plus a bonus when different kinds of evidence agree on its file. The
  best few, tests left out and overlaps merged, are put in reading order (`reading_order` from
  tours); the best is where to start
- `related_tests`: the test functions that call the chosen definitions (from the symbol
  table's call sites) and test files named after their files. Frames and paths under the
  repository that the checkout doesn't have are reported as missing (often another version)

## The GitHub bot

`bot/action.yml` (a composite Action) runs `python -m glowfin.bot` (`src/glowfin/bot.py`) on
`issue_comment`, `discussion_comment` and, with `auto-locate`, `issues` events. A gate step reads
the comment with `jq` and stops before installing anything unless it holds a `/glowfin` command.
`parse_command` takes the first command at the start of a line outside code blocks and quotes;
`target_of` turns the event into where to reply, skipping bots and the bot's own replies (a
hidden marker); `may_use` applies the per-command policy (everyone, collaborators by
`author_association`, nobody). The index and models are cached per commit with
`actions/cache`, and `where` needs no LLM. Replies go through `gh` (REST for issues and pull
requests, GraphQL for discussion threads); every `@` in them is escaped so nobody is notified.

## Agents: the MCP server

`glowfin mcp` (`src/glowfin/mcp/`) serves Glowfin to coding agents over the Model Context
Protocol: JSON-RPC 2.0 on stdin/stdout, one message per line. Guide: [mcp.md](/docs/tutorials/coding-agents/).

### protocol.py: the protocol
- `initialize` answers with the client's protocol version when Glowfin speaks it (2024-11-05 to
  2025-11-25), else the newest; then `tools/list` and `tools/call`, `ping`, batches
  (2025-03-26), `notifications/cancelled` and `notifications/progress`
- Tool calls run as tasks, so a long one doesn't hold up others and can be cancelled; when the
  client closes stdin, calls still running get a grace period to send their results, then are
  cancelled (an indexing run stops cleanly at its next step)
- Arguments are checked against the tool's input schema before it runs; a tool's failure is an
  `isError` result the model can read, an unknown tool or method a JSON-RPC error
- Progress values only increase and repeat messages are throttled per stage
- The server asks for the client's roots (its workspace folders) when the client offers them,
  and again when they change
- `run_stdio` moves the process's own stdout to stderr before anything runs, so a stray print
  or a library's progress bar can't corrupt the protocol stream; the log goes to stderr, which
  clients show

### tools.py: the tools
- `Engine` loads the local models and the `AppState` on the first call (the server starts in a
  fraction of a second) and finds the repository a call means: the `repo` argument, `--repo`,
  the client's roots, then the folder it started in, using the CLI's lookup
  (`storage/lookup.py`); it never falls back to another repository
- `search_code` and `find_symbol` use retrieval and the symbol table with no LLM; `ask` streams
  the same verified answer events as the web app and returns the answer, its check and its
  citations; `check_statement` and `drift_report` use the drift engine
- Results are Markdown for the model plus structured content (from 2025-06-18), with numbered
  lines, permalinks, and a note when a file changed after it was indexed
- `read_code` is confined to the repository folder (no `..`, no `.git`, no ignored files, no binaries, 2 MB)

---

## Drift Detection Mode

```mermaid
flowchart LR
    D(["glowfin drift / Action / UI"]) --> Docs["docset.py<br/>each doc file's role:<br/>current, process, versioned,<br/>translation, design, history..."]
    Docs -->|"current, process"| St["statements.py<br/>sentences, list items,<br/>table rows, example lines"]
    St --> Men["mentions.py<br/>names in code formatting,<br/>typed and attributed"]
    Proj["project.py<br/>own programs, Make targets,<br/>scripts, env prefix"] --> Men
    Men --> Refs["references.py<br/>gone, removed, owned?"]
    Hist["history.py<br/>words now, words at<br/>sampled revisions,<br/>removing commit, rename"] --> Refs
    St --> Vals["values.py<br/>documented defaults<br/>vs code defaults"]
    Refs -->|"gone"| Stale["stale + evidence<br/>+ confidence"]
    Vals -->|"differs / same"| CV["contradicted / supported"]
    St -->|"left open, concrete"| Judge{"judge.py<br/>LLM: is it incorrect?<br/>batched, confirmed, cached"}
    Judge --> CV
    Judge -->|"unverifiable"| NF["not_found"]
    Stale --> Rep["reporter.py<br/>Markdown · JSON · SARIF ·<br/>GitHub annotations"]
    CV --> Rep
    NF --> Rep
```

`runner.py` runs the checks cheapest first; each only sees what the previous ones left open. The
zero-token findings are handed to the caller (`on_findings`) before the LLM starts, so the web
app shows them within seconds.

### docset.py: which documentation describes the code
- Every documentation file gets a role from its path (and, for generated files, its first
  lines): current, process, versioned (older releases), translation (only beside an English
  sibling), design (KEPs, RFCs, ADRs, roadmaps), history (changelogs, migration guides), blog,
  generated (a "do not edit" marker or a `.gotmpl` beside it), template, fixture, vendored,
  legal, or excluded.
- Only current and process docs are checked; the rest are counted by role in the report.
- A repository corrects the classification with `[drift] exclude`, `include` and `roles` in its
  own `.glowfin.toml`.

### statements.py: documentation as statements
- Reads each checked file without an LLM: every sentence and list item, every table row (with
  the table's column headers as context), and every line of a fenced example block (tagged with
  its language). Diagram and sample-output blocks are skipped.
- Each statement keeps its line, the headings above it and its code spans.
- `<!-- glowfin-ignore -->` (a line), `-start` / `-end` (a block) and `-file` markers exclude text.

### mentions.py and project.py: what the docs name
- Only code-formatted text is read. Each mention is typed: identifier, flag, subcommand,
  environment variable, Make target, package script or path.
- Flags and subcommands are checked only for the project's own programs, read from the build
  files of every common ecosystem (`pyproject.toml`, `package.json`, `Cargo.toml`, Go
  `cmd/<name>/`, CMake, Automake, Meson, `bin/`), never another tool's (`kubectl --namespace`).
- Placeholders, links to other sites, sentences about the past on purpose ("renamed to",
  "deprecated") and sections like *Migration* are left out.

### history.py: what the code contains now, and when a name left it
- Words now: every word of every tracked file that isn't documentation (`git grep`), so a name
  kept in a Makefile, CI file or manifest still exists.
- Words then: revisions read with `git ls-tree` and `git cat-file --batch`, cached by blob id,
  at exponentially spaced first-parent commits; the removing commit is found by binary search.
- The removal comes with the commit (sha, date, subject, whether it is on the remote), the
  lines the name was on just before, whether the project defined it there, and the rename the
  same commit made, found by voting on what replaced the old token on its lines.
- Case rules: `UPPER_SNAKE` exact, `CamelCase` only against words with inner capitals (or any
  word of a dependency manifest), everything else ignoring case.

### references.py: names that are gone (no LLM)
- Reported only when absent now, present in an earlier revision, and (for high confidence)
  defined by the project just before the removal. A name the project only used is low
  confidence; a flag the docs don't tie to a program, an environment variable without the
  project's prefix and anything in process docs are medium.
- A respelled flag (`--resource-name` gone while `resourceName` stays) is stale when the old
  code spelled the flag as a literal and nothing derives it now (clap `#[arg(long)]` fields,
  typer parameters, kong tags).

### values.py: documented values (no LLM)
- Pairs names with defaults from *Default* table columns, prose ("`x` defaults to 30"),
  definition lists (the default belongs to the term) and commented config examples.
- Compares them with defaults the code sets in Python, Go, Rust, JavaScript, Ruby, shell, Make,
  Docker and Helm, narrowed to the docs' sub-project and heading class. Go defaults that name a
  constant are resolved within the package.
- Contradicted only when the code agrees with itself on one other value and that value isn't an
  "unset" placeholder.

### contradictions.py: pages that disagree (no LLM)
- Compares the values `values.py` read from two pages when the code doesn't settle the default.
- Leaves out flags, one-word names, dotted paths, names the code defines more than once, values for
  one case ("10 on the free plan") and pages of one release, since two pages may then mean different settings.
- Medium confidence: nothing says which page is right.

### judge.py: statements (LLM)
- Candidates are concrete statements the first checks couldn't settle (numbers, names, quoted
  strings). `selection.py` scores them with no LLM: +3 for naming this repository's code (a
  name defined here, reached through its own modules or types, not another project's), +2 when
  only the headings, the list item or the sentence it leans on do, +1 each for a value and a
  behaviour word (default, returns, raises, at most...), and against narration, advice ("Use",
  "Always include") and history (version notes, a paragraph opening with "Traditionally").
  Those scoring at least 2 go, best first and spread over the doc files, each text once.
  Contributor guides (`needs_llm`: CONTRIBUTING, coding and style guidelines, `community/`
  folders) only get the name checks. Statements the user asks about (`glowfin check`) skip the
  scoring.
- `memo.py` keeps each verdict with the code lines it was judged on (path, range, digest of the
  lines, checked against the working tree). A later run reuses it while the statement, its
  surroundings and those lines are unchanged, and `[drift] max_llm_statements` caps only the
  statements no run settled (a verdict cached for the same evidence doesn't count either), so
  repeated runs cover all of them.
- A sentence that leans on the one before it ("It is set to 1000 by default.") carries it
  (`Statement.lead`), for the search, the definitions it names and the judge.
- Evidence per statement (`evidence.py`): the definitions of the names it mentions (overloads in
  one class are one place; a qualified name looks in its class, parameter types pick the
  overload), the code holding its rare exact texts (anchors: names as code writes them, flags as
  flag libraries declare them, a route's last segment, a path prefix opening a string, quoted
  messages; code lines ranked before
  comments and docstrings; `raise X` / `throw new X` for a statement about raising), for a
  statement about defaults the code assigning the settings it names (`setting_anchors`:
  `.name = ` and its exported Go form, code that sets defaults first), the code
  holding most of the values it lists as strings (`ChunkStore.search_together`), then what the
  hybrid retriever and reranker find most related. Anchor hits rank names used as code above
  names inside string literals. Product code only (`is_product_code`: no tests unless the docs
  are about tests, nothing under a top-level `docs/`, `doc/`, `documentation/` or `website/`
  folder or a top-level folder of mostly documentation, `doc_folders`), long chunks cut to the
  40 lines around what the statement names, about 900 tokens in all, secrets masked.
- Several statements share a call. The model is asked whether each is *incorrect*, verdict
  first, with "unverifiable" allowed; an "incorrect" verdict must cite lines outside tests and
  is confirmed by a second, narrower call that reads the statement's whole paragraph, states both
  sides, quotes the code and says whether it runs in the statement's case. The quote must be in
  the excerpts shown and not only comments or docstrings (`documentation_lines`, also for
  excerpts that start inside one), the case must match, the code shown must rule the
  statement out rather than merely not show it, and the two sides must differ. The second call
  also sees the callers of the cited definition (`_callers_of`: the lines around each call from
  the symbol table, not tests) and the next use of a specific name the cited lines assign
  (`_uses_after`). A last call (`_DEFEND_SYSTEM`) asks the opposite question, whether the
  statement is right, with all the statement's evidence plus those excerpts, once in each
  order; only "wrong" with a quote from the code shown, both times, keeps the finding. Replies
  that aren't valid JSON are read verdict by verdict; statements a reply leaves out are asked
  once more.
  Its findings are medium confidence at most.
- Verdicts are cached (DiskCache `drift`) by statement, context, evidence and model. If the LLM
  stops answering, the run keeps what it has and the report carries a notice.

### fixes.py and github.py: certain fixes, and where they go
- `fixes.py` turns a finding into exact line edits when its fix is certain: a rename from the
  removing commit (the new name must exist now), a moved file, or a default of the same form,
  replaced once in the statement (in a table, in the *Default* cell). Edits replace the name only
  in code spans or example lines; `apply_fixes` re-checks each line before writing.
- `github.py` is what the Action runs: suggested changes on a pull request's diff lines (marked
  by fingerprint, so they aren't repeated), the description of the fix pull request, and one
  tracking issue that is opened, updated and closed with the drift.

### findings.py, reporter.py, changes.py
- A `DriftFinding` has a status (`stale` / `contradicted` / `supported` / `not_found`), a
  confidence (`high` / `medium` / `low`), the check that decided it (`reference` / `value` /
  `claim`), a reason, a suggestion, its evidence and a fingerprint that doesn't depend on the
  line.
- Reports list findings at `min_confidence` or above (default medium), grouped by confidence,
  and count the rest; they also carry the files skipped by role and notes such as a shallow
  clone. Formats: Markdown, JSON, SARIF 2.1.0 (with the code as a related location),
  GitHub annotations.
- `--changed-since <ref>` keeps the findings a change caused; `--baseline` hides known ones;
  dismissed findings are stored per repository (`drift_suppressions`) by fingerprint.
- `--ci`: exit code 1 when any documentation is stale or contradicted at `--fail-on`
  confidence or above (default high).

---

## Data Flow Diagrams

### Index time

```mermaid
flowchart LR
    Start(["glowfin index ./myrepo"]) --> Walker["walker.py<br/>git walk + ignore file<br/>code, docs, config"]
    Walker -->|"changed files only"| Parser["parser.py / documents.py<br/>definitions, calls, imports"]
    Parser -->|"ParsedFile"| Chunker["chunker.py<br/>syntax-tree chunks + headers"]
    Chunker -->|"IndexChunk"| Embedder["embedder.py<br/>jina-v2-small (cached)"]
    Chunker -->|"IndexChunk"| Keywords["keywords.py<br/>identifier-aware tokens"]
    Parser -->|"defs, calls, imports"| Symbols["symbols.py<br/>symbol table"]
    Symbols --> RepoMap["repomap.py<br/>PageRank over files"]

    Embedder --> Lance[("LanceDB<br/>vectors + full-text")]
    Keywords --> Lance
    Symbols --> SG[("SQLite symbols")]
    RepoMap --> RM[("repomap.json")]
    Walker -.->|"content hashes, stats"| Meta[("SQLite repos/files")]
```

### Query time

```mermaid
flowchart TB
    Q(["User question"]) --> Router["router.py<br/>lookup · setup · overview · code"]

    Router --> Dense["dense<br/>LanceDB vectors · top-20"]
    Router --> Kw["keywords<br/>BM25 full-text · top-20"]
    Router --> Sym["symbols<br/>names in the question"]
    Router --> Exact["exact text<br/>quoted text, routes, flags"]
    Dense --> RRF["hybrid.py: weighted RRF<br/>top-20 candidates"]
    Kw --> RRF
    Sym --> RRF
    Exact --> RRF
    RRF --> Rerank["reranker.py<br/>fast pass on all, precise on top 10<br/>+ priors · top-8"]
    Rerank --> Expand["prompt budget<br/>select_context"]

    Expand -->|"no relevant chunks"| NF["error: not_found<br/>(LLM never called)"]
    Expand -->|"chunks found"| Prompt["prompt.py<br/>grounded system prompt"]
    Prompt --> LLM["LLM<br/>llm.stream()"]
    LLM -->|"streamed text"| Validate{"answering.py<br/>per sentence: resolve C-ids,<br/>re-open files, check"}
    Validate -->|"no sentence passes · retry ≤2"| Prompt
    Validate -->|"model found nothing · once"| Again["search again with the names it gave,<br/>add their definitions, say where they are"]
    Again --> Prompt
    Validate -->|"each passing sentence, at once"| SSE
    Validate -->|"answer done"| Scorer["scorer.py<br/>NLI grounding + labels"]
    Scorer --> SSE(["SSE stream → browser"])
    NF --> SSE
```

---

## Key Design Decisions

### Why src layout for the Python package?
The `src/` layout prevents the package from being accidentally importable from the project root
during testing. `pip install -e .` (or `uv sync`) installs the package properly, ensuring tests
run against the installed version, not the raw source tree.

### Why LanceDB over ChromaDB or Qdrant?
LanceDB is embedded (no server process), columnar (efficient for batch operations), and supports
hybrid search natively. ChromaDB is simpler but slower at scale. Qdrant requires a server.
For a local-first tool where a developer runs it on their laptop, embedded is the right choice.

### Why SSE over WebSockets?
SSE is unidirectional (server → client), which matches the answer streaming pattern perfectly.
It's simpler than WebSockets (no handshake, no keep-alive management), works through proxies and
firewalls without special configuration, and is natively supported by browsers via `EventSource`.

### Why no HyDE by default?
HyDE (embedding an LLM-drafted code snippet instead of the question) narrows the gap between
questions and code in embedding space, but it costs an LLM call on every question, and it mostly
helps when the model already knows the answer from training, the case Glowfin is built not to
rely on. Context headers on every chunk, the keyword and symbol channels and the code-trained
reranker work on the same gap without tokens, and the retrieval benchmark is measured without
HyDE. It stays available but off.

### Why diagrams without an LLM?
Who calls what is already in the symbol table, so a diagram can be exact, instant and free. Where
the table can't tell which definition a call means (a name defined in several places), the
diagram says so and leaves the call out; an LLM would guess.

### Why a hand-written MCP server?
A stdio server that offers tools needs a small part of the protocol: a few JSON-RPC methods,
progress, cancellation and roots. The official Python SDK brings a web stack (Starlette,
uvicorn, an HTTP client), JWT and cryptography libraries and OpenTelemetry with it, which would
undo much of the install-size work. The protocol layer is about 450 lines with its own tests,
and it is checked against the official SDK's client.

### Why NLI for grounding scoring?
NLI (Natural Language Inference) models are trained to determine whether a "hypothesis" is
entailed by, contradicts, or is neutral to a "premise". By treating the answer sentence as the
hypothesis and the cited code chunk as the premise, we get a well-calibrated grounding signal
without any task-specific fine-tuning.
