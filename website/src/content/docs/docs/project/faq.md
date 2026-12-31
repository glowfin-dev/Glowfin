---
title: FAQ
description: Short answers to common questions about privacy, models and cost, answers, integrations and security, with links to the pages that cover each one.
sidebar:
  order: 30
---

## Privacy and data

### Does my code leave my machine?

Only what a task needs, and only to the language model provider you configure. For a question,
Glowfin sends its fixed instructions, the code excerpts it picked (up to `max_context_tokens`,
3,000 by default, twice that with `--deep`), your question and, in a conversation, the last two
questions and the start of their answers; tours and drift checks send the code they are about.
Secrets in the excerpts (API keys, tokens, private keys) are replaced with `[REDACTED]` first. With
the `ollama` backend the model runs on your machine, so your code doesn't leave it. See
[What is sent to the provider](/docs/getting-started/models/#what-is-sent-to-the-provider) and
[Privacy](/docs/concepts/privacy/).

### Does Glowfin collect telemetry?

No. Glowfin has no telemetry, analytics or update check, and the web app loads nothing from the
internet. Its only network requests are calls to your language model provider, downloading the
local models from Hugging Face once, cloning repositories you add by URL, reading GitHub issues you
give `glowfin issue`, and `glowfin doctor` asking your provider for its list of models. The token
counts `glowfin usage` shows are kept in your data folder. See [Privacy](/docs/concepts/privacy/).

### Where is my data stored, and how do I remove everything?

Indexes, conversations, drift reports and caches are in `~/.glowfin` (or `GLOWFIN_DATA_DIR`), with
your settings and saved API keys in the same folder by default. The local models are in the
Hugging Face cache, `~/.cache/huggingface/hub`. `glowfin remove <name>` deletes one repository's
index, conversations, drift reports and any clone Glowfin made, and never touches a folder of
yours. To remove everything, uninstall the package, delete `~/.glowfin` and the model folders in
the Hugging Face cache, as [Uninstall](/docs/guides/upgrading/#uninstall) describes;
[Data directory](/docs/reference/data-directory/) lists every file.

## Models and cost

### Which language models work?

Groq (the default), Anthropic, OpenAI, Ollama on your own machine, and any server with an
OpenAI-compatible API, such as Google Gemini, OpenRouter, LM Studio, vLLM or llama.cpp. Any model
the provider serves works: set the backend and the model with `glowfin config set`, and the key
with `glowfin config set-key`. Changing the model never means indexing again. See
[Choosing a language model](/docs/getting-started/models/).

### What does it cost?

Glowfin is free and open source (MIT). Only the language model costs tokens: indexing, search,
diagrams, `glowfin issue` and the checks behind every answer run on your machine. Groq's free tier
(the default) gives each gpt-oss model 200,000 tokens a day, Gemini's API has a free tier, and
Ollama costs nothing. A question usually takes one LLM call; `glowfin usage` shows what you used
today, and `glowfin config set budget <tokens>` caps it. See
[Stay within free-tier limits](/docs/guides/free-tier/).

### Does it work offline?

Yes. Download the local models once (`glowfin models pull`), run the language model with Ollama,
and you can index a repository on disk and ask about it with the network off. Without any
language model, diagrams, `glowfin issue`, `glowfin tour --no-llm`, `glowfin drift --no-llm` and
the search tools of the [MCP server](/docs/tutorials/coding-agents/) still work. See
[Run fully offline](/docs/tutorials/offline/).

### Do I need a GPU?

No. The search and checking models run on the CPU with ONNX Runtime, without PyTorch. They take
about 1 GB of disk, downloaded once. See [Local models](/docs/reference/models/) and
[Speed and token use](/docs/concepts/performance/).

## What Glowfin is

### Is Glowfin an agent?

No. An answer follows fixed steps: Glowfin searches the index on your machine, sends the excerpts
it picked to the language model, and checks every sentence that comes back. The model doesn't
choose files to open or commands to run; when it says the excerpts lack something, Glowfin
searches once more for the names it gave. Glowfin never runs code from the repository and
doesn't change your code. See [Citations and verification](/docs/concepts/answers/).

### How is it different from asking a general chatbot?

A general chatbot answers from what its model learned in training, which may describe another
version of the project. Glowfin's model sees only excerpts of your checkout, at the commit you
indexed, and every sentence must cite lines that Glowfin re-reads from disk and checks. Sentences
that fail are left out, and when the code doesn't answer, you get "Not found in this codebase."
rather than a guess. To fact-check a chatbot's claim, pass it to `glowfin check`. See
[Reading an answer](/docs/getting-started/first-question/).

### How is it different from the assistant in my editor?

Glowfin doesn't write or edit code. It answers questions about the code, finds where an issue
lives, draws call flows and checks documentation, and ties every claim to lines you can open.
Assistants that support MCP, such as Claude Code, Cursor and VS Code, can use Glowfin as a set of
tools while they work. See [Use Glowfin from coding agents](/docs/tutorials/coding-agents/).

### Which languages does it support?

Python, Go, JavaScript, TypeScript, Rust, C, C++, Java, Ruby, PHP, C#, Kotlin, Swift,
Objective-C, Dart, Scala, Elixir, Bash, OCaml, Julia, Perl, Lua, Solidity, Zig and SQL, split by their syntax tree into functions, classes
and methods. Markdown, reStructuredText, TOML, YAML, JSON, INI, Makefiles, Dockerfiles and Jupyter
notebooks are indexed too, so questions
about setup and configuration can be answered. Files in other languages are skipped. See
[Supported languages](/docs/reference/languages/).

### How large a repository can it handle?

Glowfin indexes large repositories as they are. Prometheus, at 13,600 chunks, indexes in about
five minutes on 16 cores, and questions work once the text is indexed (about 25 seconds for 12,000
chunks), while search by meaning fills in. On a monorepo, index the part you work on or leave
folders out with `.glowfinignore`. Code files over 1 MB are skipped. See
[Index a large repository or monorepo](/docs/guides/large-repos/).

## Answers

### Why does an answer say it found nothing?

"No relevant code found in this repository." means the search came back empty, and no language
model was called. "Not found in this codebase." means the code Glowfin found doesn't answer the
question, even after a second search with the names the model asked for. Use the names the code
uses (in backticks), search wider with `--deep`, and check with `glowfin status` that the files
and languages you expect are indexed. See
[When the code doesn't answer](/docs/getting-started/first-question/#when-the-code-doesnt-answer).

### What do the verification labels and the grounding score mean?

After the answer, a local model checks each sentence against the lines it cites and labels it
verified (a score of 0.5 or more: the lines support it), weak (0.2 to 0.5: read the lines before
relying on it) or not supported (below 0.2: treat it as unconfirmed); the web app says Partly
supported and Not confirmed for the last two. The grounding score is the mean over the sentences,
shown as high (0.75 or more), medium (0.5 or more), low (0.25 or more) or none. The check is good
at catching a citation that points at the wrong code, but a wrong value in the right place is
harder for it, so read the cited lines of any sentence that matters. See
[Labels and the grounding score](/docs/concepts/answers/#labels-and-the-grounding-score) and
[Limitations](/docs/concepts/limitations/).

## Integrations

### How do I use it from Claude Code, Cursor or another MCP client?

Run it as an MCP server: in Claude Code, `claude mcp add glowfin -- glowfin mcp`; in Cursor, add a
`glowfin` server with the command `glowfin` and the argument `mcp` to `.cursor/mcp.json`. Any
other client can start `glowfin mcp` over stdio. The agent gets search, definitions with their call
sites, file reading, checked answers, fact-checks, issue lookup and the drift report. Search and
lookup run locally at no token cost; answers and fact-checks use Glowfin's own model and key. See
[Use Glowfin from coding agents](/docs/tutorials/coding-agents/).

### Can I use it in CI?

Yes. `glowfin drift --ci` exits with 1 when documentation is stale or contradicted with high
confidence. The GitHub Action checks every pull request for the documentation it makes stale, with
annotations and a comment, and needs no LLM or API key. A separate workflow, the GitHub bot,
answers `/glowfin where`, `ask` and `check` in issues, pull requests and discussions. See
[Check docs on every pull request](/docs/tutorials/drift-in-ci/) and
[Answer /glowfin commands on GitHub](/docs/guides/github-bot/).

## Security

### Does Glowfin run code from the repositories it indexes?

No. It reads the files and parses them with tree-sitter, and never runs code from the repository
it indexes. The local models are ONNX files loaded with ONNX Runtime, so no model code runs either.
See the [threat model](/docs/project/security/#glowfins-threat-model).

### Can other people reach my `glowfin serve`?

Not from other computers, by default. The server listens on `127.0.0.1` only, and refuses API
requests from other web pages. It has no user accounts, so set `GLOWFIN_API_TOKEN` before anyone
else can reach it. See
[Expose the server safely](/docs/guides/exposing-the-server/).

### How do I report a security problem?

Report it privately through GitHub's
[private vulnerability reporting](https://github.com/glowfin-dev/Glowfin/security/advisories/new),
not in a public issue. Include the Glowfin version (`pip show glowfin`), how you run it, the steps
to reproduce it and the impact you expect. You get an acknowledgement within 3 working days and an
initial assessment within 7. See the [Security policy](/docs/project/security/).
