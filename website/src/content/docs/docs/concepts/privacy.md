---
title: Privacy and data flow
description: What Glowfin keeps on your machine, what it sends and to whom, and how to keep everything local.
sidebar:
  order: 6
---

Glowfin runs on your machine. Your code, its index and your conversations stay there. The one
thing that leaves is what a language model needs to answer: the question and the code excerpts
chosen for it, sent to the provider you configured. With a local model through Ollama, nothing
leaves at all.

## In short

- Indexing, search, diagrams, `glowfin issue` and the drift checks that need no language model
  send nothing anywhere.
- Questions, tours and the language-model drift checks send short code excerpts to your
  provider, with secrets masked first.
- There is no telemetry: Glowfin doesn't report usage, errors or anything else to anyone.

## What stays on your machine

Everything Glowfin builds or records is in its data folder (`~/.glowfin` unless
`GLOWFIN_DATA_DIR` says otherwise): the search index and embeddings, the symbol table, clones of
repositories added by URL, conversations with their questions, answers and ratings, drift
reports, the answer and verdict caches, and token counts. Your settings and saved API keys are
in the settings folder. [Data directory](/docs/reference/data-directory/) lists every file.

The local models (for embedding, ranking and checking answers) run in-process on your CPU. They
are downloaded once from Hugging Face and then loaded from the local cache without network
access.

The web app is served by `glowfin serve` from your machine, fonts included, and loads nothing
from other sites. Its few preferences are kept in the browser's local storage.

## What goes to the language model provider

Only features that write text use the language model. Each call carries Glowfin's
instructions and what the feature needs, nothing more:

| Feature | What is sent |
|---|---|
| Questions: `glowfin ask`, `chat`, `explain`, `guide`, briefs in the web app, the MCP `ask` tool | The question, the code excerpts chosen for it (about 3,000 tokens by default, twice that with Deep search), and in a conversation the two previous questions with their answers, shortened and without citations. |
| Tours: `glowfin tour`, the web app's tours | The topic and the excerpts of the definitions on the reading path. |
| Drift checks with the language model: `glowfin drift`, `glowfin check`, the MCP `check_statement` tool | Each documentation statement checked, with its paragraph, and the code that can settle it. |
| Indexing, search, diagrams, `glowfin issue`, drift checks of names, files and values | Nothing. |

Which code is sent is decided locally: the retrieval step picks the excerpts, and the model sees
only those. When it can't answer from them, it may name definitions to look for; Glowfin looks
them up in its own index and sends what it finds the same way. The model can't open files or
browse the repository.

A repository you cloned can't redirect any of this: if its `.glowfin.toml` or `.env` names a
server, Glowfin sends nothing there until you
[allow the address](/docs/reference/configuration/#addresses-set-by-a-project).

What a provider does with what it receives is set by its own terms. Some free tiers let the
provider use your inputs to improve its models; read your provider's data policy before sending
code you can't share.

## Secrets are masked first

Code can hold real credentials: a committed key, a test fixture with a live token, a private
key. Before excerpts go to a hosted provider, Glowfin replaces keys and tokens in well-known
formats, private key blocks, and long random-looking values assigned to names such as `password`
or `api_key` with `[REDACTED]`. Line numbers don't change, so citations still point at the right
lines. Masking is on by default (`redact_secrets` under `[generation]`) and is not applied with
Ollama, which runs on your machine. [Secrets in the code](/docs/concepts/answers/#secrets-in-the-code)
has the details.

## Other network use

Apart from the language model, Glowfin reaches out only when you ask for something that needs
it:

- downloading its local models the first time (`glowfin models pull`, or the first command that
  needs one);
- cloning a repository you add by URL, and pulling its new commits when you index it again;
- reading an issue you link to with `glowfin issue` (through the GitHub CLI when it is installed,
  else the GitHub API, with `GITHUB_TOKEN` when set).

[Run fully offline](/docs/tutorials/offline/) shows how to avoid each of these.

## API keys

Keys come from environment variables, or from `credentials.env` in your settings folder, which
`glowfin config set-key` and the web app write readable only by you. A key is sent only to the
provider it belongs to. The web app never shows a saved key again, and `glowfin config show`
shows only whether each key is set and where it comes from.

## The local server

`glowfin serve` listens on `127.0.0.1` by default and refuses requests from other web pages, so
a site you visit can't read your code through it. To use it from other machines, require an
access token first: see [Expose the server](/docs/guides/exposing-the-server/).

## On GitHub Actions

The drift Action and the GitHub bot run on GitHub's runners, not on your machine. They index
the repository there; when you give them a language model key, they send excerpts and
statements to that provider in the same way. Without a key they do only what needs no language
model (finding where an issue lives, checking names, files and values in the docs), and nothing
is sent.

## Keep everything local

Use Ollama for the language model, index folders on disk rather than URLs, and download the
models once while online. From then on Glowfin works without a network connection, and no code
leaves your machine. [Run fully offline](/docs/tutorials/offline/) walks through it.

## Remove your data

- `glowfin remove <repository>` deletes a repository's index, conversations and drift reports,
  and the clone Glowfin made of it. Your own folders are never touched.
- Deleting the data folder removes everything Glowfin built and recorded.
- `glowfin config set-key <provider> --remove` forgets a saved key; deleting `credentials.env`
  forgets them all.
- The models are in the Hugging Face cache (`~/.cache/huggingface/hub`); delete their
  `models--...` folders to remove them.

[Upgrade, move or uninstall](/docs/guides/upgrading/) covers removing Glowfin itself.
