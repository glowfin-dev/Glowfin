---
title: Answer /glowfin commands on GitHub
description: Set up the GitHub bot so /glowfin where, ask and check work in issues, pull requests and discussions.
sidebar:
  order: 9
---

The Glowfin bot answers `/glowfin` commands in issues, pull requests and discussions from the
repository's own code. Every reply links to the exact lines at the commit it read, so readers
can check it. It runs as a GitHub Action in your repository's workflows, with the job's own
token: there is no server, app or account to set up.

| Command | What it posts | LLM |
|---|---|---|
| `/glowfin where` | On an issue: the code it is about, in the order to read it, with the tests that call it | no |
| `/glowfin ask <question>` | An answer whose every sentence cites the lines it comes from and was checked against them | yes |
| `/glowfin check <statement>` | Whether the code supports, contradicts or doesn't settle a statement, with the code | yes |
| `/glowfin help` | The commands and who may use them | no |

`locate` and `find` work as `where`; `verify` works as `check`.

## Set it up

Add this workflow as `.github/workflows/glowfin-bot.yml`:

```yaml
name: Glowfin bot

on:
  issue_comment:
    types: [created]
  discussion_comment:
    types: [created]

permissions:
  contents: read
  issues: write # replies and reactions on issues
  pull-requests: write # replies and reactions on pull requests
  discussions: write # replies and reactions in discussions

jobs:
  bot:
    # Skip runners for comments that don't mention the bot.
    if: contains(github.event.comment.body, '/glowfin')
    runs-on: ubuntu-latest
    concurrency:
      group: glowfin-bot-${{ github.event.issue.number || github.event.discussion.number }}
    steps:
      - uses: actions/checkout@v7
      - uses: glowfin-dev/Glowfin/bot@main
        with:
          llm-backend: groq
          llm-api-key: ${{ secrets.GROQ_API_KEY }}
```

Then comment `/glowfin where` on an issue. The bot puts an 👀 reaction on the comment when it
starts and posts one reply, or a 😕 reaction if it couldn't answer (the job's log says why).

Without `llm-api-key`, `where` and `help` still work; `ask` and `check` reply that no LLM is set
up.

### Answer every new issue

To post *where to look* on each new issue without anyone asking, add the `issues` event and
turn on `auto-locate`:

```yaml
on:
  issues:
    types: [opened]
  issue_comment:
    types: [created]

jobs:
  bot:
    if: github.event_name == 'issues' || contains(github.event.comment.body, '/glowfin')
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: glowfin-dev/Glowfin/bot@main
        with:
          auto-locate: "true"
```

### Say where to start when an issue is assigned

To post *where to look* when an issue is assigned to a contributor (someone without write
access), as a place to start, add the `issues` event with `assigned` and turn on
`locate-on-assign`. The bot skips issues where it has said where to look already.

```yaml
on:
  issues:
    types: [assigned]
  issue_comment:
    types: [created]

jobs:
  bot:
    if: github.event_name == 'issues' || contains(github.event.comment.body, '/glowfin')
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: glowfin-dev/Glowfin/bot@main
        with:
          locate-on-assign: "true"
```

Assignments made with the workflow's own token start no workflows, so an assignment made by
another bot reaches this one only if that bot uses a GitHub App token; pass the same kind of
token in `token` to post as the App.

## What a reply looks like

`/glowfin where` on an issue about a crash reads the issue's title, text, stack trace, the
names in code spans and code blocks, and the file paths it mentions, then replies with:

- **Start with** the place most likely to need the change, and why (for example *the
  innermost frame of the trace in this repository* or *named in the title*);
- a **reading path**: the places in the order to read them (callers before what they call),
  each a permalink to the lines at the commit the bot read;
- **tests**: the test functions that call those places, and test files named after them;
- names the issue mentions that this checkout doesn't have (often a sign the issue is about
  another version).

`/glowfin ask` replies with the answer, each sentence followed by links to the lines it cites,
and how many sentences were checked against those lines. `/glowfin check` replies with the
verdict, the reason, the code that settles it and, when the statement is wrong, a corrected
version.

## Who may use what

| Input | Default | Who may run it |
|---|---|---|
| `where` | `everyone` | `everyone`, `collaborators` or `nobody` |
| `ask` | `collaborators` | the same |
| `check` | `collaborators` | the same |

`collaborators` means the repository's owners, organisation members and outside collaborators
(GitHub's `OWNER`, `MEMBER` and `COLLABORATOR` author associations). `ask` and `check` spend your
LLM budget, so they are for maintainers by default; `where` uses no LLM and is open to anyone.
A command someone may not run is ignored without a reply, and `help` answers only people who
may run at least one command, so nobody else can make the bot post.

## How it behaves

- It answers commands written at the start of a line. Commands quoted (`> /glowfin ask`) or
  inside code blocks are ignored, so quoting someone's command doesn't run it again.
- It never answers a bot, its own replies included.
- A reply never notifies anyone, whatever the question, the issue or the code says: it escapes
  every `@` and issue number outside code.
- Its only links are the permalinks it makes to cited lines. Links, images, HTML and web
  addresses in text that others or the LLM wrote are shown as plain text, so nobody can make the
  bot post a link of theirs. Code is shown as it is.
- `/glowfin dismiss` and `/glowfin restore` belong to the
  [drift Action](/docs/guides/drift-reports/);
  the bot leaves them alone, and both can run in the same repository.
- Replies in discussions are threaded under the comment that asked.

## Speed and cost

The first command indexes the repository and downloads the local models, which takes minutes
for a large repository (Prometheus, 13.6k chunks, indexes in about five minutes on 16 cores;
GitHub's standard runners have 4). The index and the models are cached with `actions/cache`,
so later commands on the same commit start in seconds, and commands after a push re-index only
the files that changed.

`where` and `help` use no LLM. `ask` uses one or two LLM calls (about 4.5k tokens), and `check`
one or two. Comments that aren't commands cost nothing beyond the job's `if` check: the Action
reads the comment before installing anything.

## Security

- The bot runs with the job's `GITHUB_TOKEN` and the permissions the workflow grants. It needs
  write access only to issues, pull requests and discussions, to comment and react; it never
  pushes code.
- Comment text is read from the event file and passed to Glowfin as data. It is never put into
  a shell command.
- The LLM sees the question and the code excerpts it is answering from, as with
  `glowfin ask` locally. For a private repository, use a provider you trust with that code, or
  set `ask: nobody` and `check: nobody` to keep the bot LLM-free.
- `issue_comment` and `discussion_comment` workflows run the workflow file from the default
  branch, so a pull request can't change what the bot does.

## Inputs

| Input | Default | Purpose |
|---|---|---|
| `path` | `.` | Repository directory (checked out with `actions/checkout`). |
| `where`, `ask`, `check` | `everyone`, `collaborators`, `collaborators` | Who may run each command: `everyone`, `collaborators` or `nobody`. |
| `auto-locate` | `false` | Reply to every new issue with where it lives in the code (needs the `issues` event). |
| `locate-on-assign` | `false` | Reply with where it lives in the code when an issue is assigned to someone without write access (needs the `issues` event with `assigned`). |
| `token` | the workflow's token | Token to post with; a GitHub App token posts as the App. |
| `llm-backend`, `llm-model`, `llm-base-url`, `llm-api-key` | | The LLM for `ask` and `check` (see [Configuration](/docs/reference/configuration/)). Pass the key from a secret. |
| `version` | | Glowfin version to install from PyPI; empty uses the action's own version. |
| `python-version` | `3.12` | Python to run Glowfin with. |
