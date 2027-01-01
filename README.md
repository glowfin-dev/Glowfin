<div align="center">

<img src="https://raw.githubusercontent.com/glowfin-dev/Glowfin/main/website/src/assets/glowfin.svg" alt="Glowfin logo" width="96">

# Glowfin

**The codebase assistant that shows its work.**

Ask about any repository and get answers taken only from its checked-out code,<br>
with every sentence cited and checked against the lines it cites.

[![PyPI](https://img.shields.io/pypi/v/glowfin?color=7B61FF)](https://pypi.org/project/glowfin/)
[![Python](https://img.shields.io/pypi/pyversions/glowfin)](https://pypi.org/project/glowfin/)
[![CI](https://img.shields.io/github/actions/workflow/status/glowfin-dev/Glowfin/ci.yml?branch=main&label=CI)](https://github.com/glowfin-dev/Glowfin/actions/workflows/ci.yml)
[![Coverage](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/glowfin-dev/Glowfin/badges/coverage.json)](https://github.com/glowfin-dev/Glowfin/actions/workflows/ci.yml)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/18200/badge)](https://www.bestpractices.dev/projects/18200)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/glowfin-dev/Glowfin/badge)](https://scorecard.dev/viewer/?uri=github.com/glowfin-dev/Glowfin)
[![Platforms](https://img.shields.io/badge/platforms-Linux%20%7C%20macOS%20%7C%20Windows-lightgrey)](https://glowfin-dev.github.io/Glowfin/docs/getting-started/installation/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](https://github.com/glowfin-dev/Glowfin/blob/main/LICENSE)

[Website](https://glowfin-dev.github.io/Glowfin/) ·
[Documentation](https://glowfin-dev.github.io/Glowfin/docs/) ·
[Quickstart](https://glowfin-dev.github.io/Glowfin/docs/getting-started/quickstart/) ·
[Changelog](https://github.com/glowfin-dev/Glowfin/blob/main/CHANGELOG.md) ·
[Contributing](https://github.com/glowfin-dev/Glowfin/blob/main/CONTRIBUTING.md) ·
[Slack](https://glowfin-dev.github.io/Glowfin/slack/)

<br>

<img src="https://raw.githubusercontent.com/glowfin-dev/Glowfin/main/website/public/screenshots/brief.png" alt="A Glowfin answer in the web app about how the flask command finds an application: each numbered claim sits beside the lines of Flask's code it cites, labelled verified or partly supported" width="100%">

<sub>A real answer about <a href="https://github.com/pallets/flask">Flask</a>, unedited. Each claim sits beside the code it comes from, and Glowfin says how well that code supports it.</sub>

</div>

## Why Glowfin

AI assistants answer questions about code confidently, and often from memory of some other version
of the project. Glowfin is built so that you never have to take its word for anything.

- **Answers come from your checkout, not from memory.** Glowfin searches the code you have on disk,
  at the commit you have checked out, uncommitted changes included, and the model writes only from
  the excerpts it is shown.
- **Every sentence is checked.** Each citation is re-read from disk before you see it, and local
  models label each sentence as verified, partly supported or not supported by the lines it cites.
- **It says what it couldn't find.** When the code doesn't hold the answer, Glowfin says what is
  missing instead of filling the gap.
- **It catches stale documentation.** Glowfin compares your docs with the code and lists the names,
  commands, flags, files and defaults that no longer match, in your terminal or on every pull
  request.
- **It is cheap and private.** Indexing, search and checking run on your machine. An answer is one
  model call of a few thousand tokens, so free tiers go a long way, and with Ollama nothing leaves
  your machine at all.

## Quick start

```bash
# Install, and connect a model (Groq has a free tier: https://console.groq.com/keys)
pipx install glowfin
glowfin config set-key groq

# Index a repository, then ask about it
git clone https://github.com/pallets/flask && cd flask
glowfin index
glowfin ask "How does the flask command find the application to run?"
```

<img src="https://raw.githubusercontent.com/glowfin-dev/Glowfin/main/website/public/screenshots/ask.svg" alt="Terminal output of glowfin ask: a four-sentence answer with a file and line range after each sentence, a note that 3 of 4 sentences are verified, the one weak sentence, and the list of cited code" width="100%">

You can also install with `uv tool install glowfin` or `pip install glowfin`. Next, try
`glowfin chat` for follow-up questions, or `glowfin serve` for the web app at
`http://localhost:8000`. Groq is the default provider; Anthropic, OpenAI, Ollama and any
OpenAI-compatible server (Gemini, OpenRouter, LM Studio, vLLM) work as well. See
[Choosing a language model](https://glowfin-dev.github.io/Glowfin/docs/getting-started/models/).

## What you can do

| Task | How |
|---|---|
| **Ask and chat** | `glowfin ask` and `glowfin chat` answer with citations; `glowfin explain src/app.py:120` explains one function with its callers and callees. |
| **Get your bearings** | `glowfin guide` writes a verified tour of a whole repository: what it does, where it starts and how to run it. |
| **Follow a feature** | `glowfin tour "authentication"` walks through the code behind a feature in reading order, and exports to VS Code CodeTour. |
| **See the structure** | `glowfin diagram handle_request` draws what calls a function and what it calls, in the terminal or as Mermaid, with no model call. |
| **Start on an issue** | `glowfin issue <url>` lists the places an issue lives in the code, in the order to read them, and the tests to run. |
| **Fact-check a statement** | `glowfin check "The default timeout is 30 seconds"` verifies a claim from docs, a review or another AI's answer against the code. |
| **Keep docs honest** | `glowfin drift .` finds documentation the code no longer matches; the GitHub Action runs it on every pull request. |
| **Ask about any version** | `glowfin index --ref v2.0.0` indexes a tag, branch or commit next to your working copy. |
| **Work from your agent** | `glowfin mcp` gives Claude Code, Cursor, VS Code and other MCP clients the same search, lookups, checked answers and fact-checks. |

The [documentation](https://glowfin-dev.github.io/Glowfin/docs/) covers every command, setting and
integration, with tutorials for
[onboarding onto a new codebase](https://glowfin-dev.github.io/Glowfin/docs/tutorials/onboarding/)
and [running fully offline](https://glowfin-dev.github.io/Glowfin/docs/tutorials/offline/).

## How it works

```text
your checkout ─► index ─► search ─► language model ─► check ─► answer with citations
                 local     local      one call          local
```

1. **Index.** Code is parsed with tree-sitter into functions, classes and methods, docs and config
   are split by heading and key, and a symbol table records definitions, calls and imports. Indexing
   again reads only the files that changed.
2. **Search.** Each question is searched four ways at once: by meaning, by keywords, by definition
   names and by exact text. Two local reranking models put the code that answers it first, and the
   best excerpts that fit about 3,000 tokens are kept.
3. **Answer.** The language model writes from those numbered excerpts only, citing one for every
   sentence.
4. **Check.** Glowfin maps each citation to exact lines and re-reads them from disk, narrows a
   wide one to the lines holding the names the sentence mentions, and labels each sentence with a
   local checking model.

Everything except the model call runs on your CPU; no GPU and no PyTorch are needed. The details are
in [How it works](https://glowfin-dev.github.io/Glowfin/docs/concepts/how-it-works/).

## Documentation drift in CI

Most of the drift checks need no language model: they compare the names, commands, flags, files and
default values your docs mention with the code. Add the Action to a workflow and every pull request
gets one comment listing what no longer matches:

```yaml
- uses: actions/checkout@v7
  with:
    fetch-depth: 0   # the history is how renamed and removed names are recognised
- uses: glowfin-dev/Glowfin@main
  with:
    comment: "true"
```

Findings can be dismissed with a reason, compared against a baseline, and exported as SARIF for code
scanning. See [Keep docs honest in CI](https://glowfin-dev.github.io/Glowfin/docs/tutorials/drift-in-ci/).

## Use it from your coding agent

```bash
claude mcp add glowfin -- glowfin mcp
```

Your agent gets tools to search the code, look up definitions, read exact lines, ask checked
questions, fact-check statements, find the code behind an issue and check the docs for drift. Setups for Cursor, VS Code and
Claude Desktop are in [Coding agents](https://glowfin-dev.github.io/Glowfin/docs/tutorials/coding-agents/).

## Supported languages and platforms

**Code:** Python, Go, JavaScript, TypeScript, Rust, C, C++, Java, Ruby, PHP, C#, Kotlin, Swift,
Objective-C, Dart, Scala, Elixir, Bash, OCaml, Julia, Perl, Lua, Solidity, Zig and SQL, split by syntax tree. **Docs and config:** Markdown,
reStructuredText, TOML, YAML, JSON, INI, makefiles and Jupyter notebooks. See
[Supported languages](https://glowfin-dev.github.io/Glowfin/docs/reference/languages/).

**Platforms:** Linux (x86-64 and ARM64), macOS on Apple Silicon and 64-bit Windows, with Python 3.11
or newer. CI runs the full test suite on all three.

## Your code stays on your machine

Indexes, search, reranking and the checks on every answer run locally, and everything is stored in
`~/.glowfin`. Only the language model call leaves your machine: it carries the code excerpts
Glowfin picked for the question, with secrets masked. Glowfin has no telemetry. See
[Privacy](https://glowfin-dev.github.io/Glowfin/docs/concepts/privacy/).

## Coming from RepoLens

Glowfin was called **RepoLens** (`pip install repolens-rag`) before 0.2. Existing settings, ignore
files and indexes keep working, and the `repolens` command still runs for now. See
[Upgrading](https://glowfin-dev.github.io/Glowfin/docs/guides/upgrading/).

## Contributing

Bug reports, ideas and pull requests are welcome; questions go to
[Discussions](https://github.com/glowfin-dev/Glowfin/discussions) or the
[community Slack](https://glowfin-dev.github.io/Glowfin/slack/).
[CONTRIBUTING.md](https://github.com/glowfin-dev/Glowfin/blob/main/CONTRIBUTING.md) covers the
development setup, the checks CI runs and the commit convention. Please follow the
[Code of Conduct](https://github.com/glowfin-dev/Glowfin/blob/main/CODE_OF_CONDUCT.md), and report
security problems privately as
[SECURITY.md](https://github.com/glowfin-dev/Glowfin/blob/main/SECURITY.md) describes.
[GOVERNANCE.md](https://github.com/glowfin-dev/Glowfin/blob/main/GOVERNANCE.md) says how the
project is run and how contributors become reviewers and maintainers.

## License

[MIT](https://github.com/glowfin-dev/Glowfin/blob/main/LICENSE)
