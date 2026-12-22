---
title: Quickstart
description: Index a repository, ask a question, open the web app and check the docs, in about five minutes.
sidebar:
  order: 2
---

This page takes you from a fresh install to a checked answer about a repository of your choice.
It assumes Glowfin is [installed](/docs/getting-started/installation/) and has an API key
(`glowfin config set-key groq`).

## 1. Index a repository

Go to any Git checkout and index it:

```sh
cd path/to/a/repository
glowfin index
```

Glowfin reads the code, docs and configuration files Git doesn't ignore, splits them by their
syntax into functions, classes and sections, and builds the search indexes under `~/.glowfin`.
On a large repository you can ask questions (from another terminal) as soon as the text is
indexed, after a few seconds, while `glowfin index` goes on preparing search by meaning, code
first. `glowfin status` shows how far it has got. Ctrl-C stops safely, and the next
`glowfin index` carries on.

You can also index a clone URL, which is cloned first (indexing it again pulls the latest
commits):

```sh
glowfin index https://github.com/pallets/flask
```

Run `glowfin index` again after you change the code: only the files that changed are read again.

## 2. Ask a question

```sh
glowfin ask "where are sessions saved to the cookie?"
```

Commands work on the repository the current folder is in. From anywhere else, name it with
`--repo` (its name, a folder in it, its URL or `owner/repo`).

Each sentence of the answer appears once it has been checked against the lines it cites, and the
citations open the cited line in your editor in terminals that support links. Below the answer,
Glowfin says how many sentences were verified, lists the cited code, and shows the tokens the
answer cost. [Reading an answer](/docs/getting-started/first-question/) explains each part.

For follow-up questions, start a conversation:

```sh
glowfin chat
```

## 3. Open the web app

```sh
glowfin serve
```

Open `http://localhost:8000`. The web app shows every answer as a brief: each claim beside the
code it cites, with its check. It also has code tours, a map of the codebase and the
documentation report. Press Ctrl K (⌘K on a Mac) to ask, and `?` for the keyboard shortcuts. See
[Use the web app](/docs/guides/web-app/).

## 4. Check the documentation

```sh
glowfin drift --no-llm
```

This finds documentation that no longer matches the code: names, commands, flags and settings
that don't exist any more, and documented defaults the code sets differently. It needs no
language model. Without `--no-llm`, statements in the docs are checked against the code with the
model too. See [Drift detection](/docs/concepts/drift/).

## 5. Find your way around

```sh
glowfin tour "how a request is routed"          # the code behind a feature, in order
glowfin diagram Flask.dispatch_request          # what calls it and what it calls
glowfin issue https://github.com/o/r/issues/1   # the code an issue is about
```

Diagrams and issue lookup use no language model. See
[Tour a feature and draw its diagrams](/docs/guides/tours-and-diagrams/) and
[Find the code an issue is about](/docs/guides/issues/).

## Where to go next

- [Onboard onto a new project](/docs/tutorials/onboarding/): a guided first hour in an
  unfamiliar codebase.
- [Use Glowfin from coding agents](/docs/tutorials/coding-agents/): give Claude Code, Cursor or
  VS Code Glowfin's search and checked answers.
- [Check docs on every pull request](/docs/tutorials/drift-in-ci/) with the GitHub Action.
- [CLI reference](/docs/reference/cli/) for every command and option.

Stuck, or want to talk about what you're building? Ask in the
[community Slack](/slack/) or [Discussions](https://github.com/glowfin-dev/Glowfin/discussions).
