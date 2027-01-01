---
title: Contributing
description: Set up a development checkout, the quality gates, and how changes are reviewed.
sidebar:
  order: 10
editUrl: https://github.com/glowfin-dev/Glowfin/edit/main/CONTRIBUTING.md
---

<!-- Copied from CONTRIBUTING.md by scripts/gen_docs.py; edit that file instead. -->

Thanks for your interest in improving Glowfin! This guide covers local setup, the commit
convention, and how to get a pull request merged.

By participating you agree to follow the [Code of Conduct](https://github.com/glowfin-dev/Glowfin/blob/main/CODE_OF_CONDUCT.md). How the project
is run, and how contributors become reviewers and maintainers, is in [GOVERNANCE.md](/docs/project/governance/).

## Before you start

- **Questions and early ideas:** ask in
  [Discussions](https://github.com/glowfin-dev/Glowfin/discussions) or on the
  [community Slack](https://glowfin-dev.github.io/Glowfin/slack/). Issues are for bugs and
  work that's ready to be picked up.
- **Bugs and feature ideas:** open an [issue](https://github.com/glowfin-dev/Glowfin/issues/new/choose)
  using one of the templates. For anything larger than a small fix, please agree on the approach
  in an issue before writing the code. It saves everyone a rewrite.
- **Looking for something to work on?** The
  [roadmap issue](https://github.com/glowfin-dev/Glowfin/issues/35) lists the open work by size,
  and issues labelled
  [`good first issue`](https://github.com/glowfin-dev/Glowfin/labels/good%20first%20issue) are
  good entry points. Claim one before you start (see below).
- **Using AI tools?** They're welcome. Read the [AI policy](https://github.com/glowfin-dev/Glowfin/blob/main/AI_POLICY.md): say in your pull
  request which tools you used and what they did, and read and understand every line you submit.
  Pull requests made with AI tools are labelled `ai-assisted` automatically. Agents are never
  allowed to comment, answer a review or write a description for you: do that yourself.
- **Security problems** must not be reported in public issues; see [SECURITY.md](/docs/project/security/).

## Working on an issue

Pilotfish, the project's bot, keeps track of who works on what. It answers commands written on a
line of their own in an issue or pull request comment.

1. **Claim the issue** by commenting `/assign`. Pilotfish assigns it to you if nobody holds it.
   You can hold two open issues at a time, but only one of them labelled `good first issue`.
   Issues labelled `needs-decision` can't be claimed until the approach is agreed. For choices
   that are hard to undo, that takes a short [architecture decision record](https://github.com/glowfin-dev/Glowfin/blob/main/adr/README.md).
2. **Keep it moving.** If there's no update from you for 7 days, Pilotfish asks how it's going;
   with no answer 3 days later, the issue goes back to the pool. A comment from you, or an open
   pull request of yours that links the issue, counts as an update. Ask questions on the issue at
   any time. If you can't continue, comment `/unassign`.
3. **Open a pull request** whose description says `Fixes #<issue>`.
4. **Take your time.** We'd rather get one pull request you really understand than five quick
   ones. AI tools are welcome, but AI slop isn't: read every line, and be ready to explain it in
   your own words. That's why you can open 2 pull requests in 4 hours and 3 in a day, and claim 3
   issues in a day. Pilotfish closes a pull request over the limit, and you can `/reopen` it later.

Comment `/help` for every command. The main ones:

| Command | Who | What it does |
|---|---|---|
| `/assign`, `/unassign` | anyone | Take an issue, or give it back |
| `/retest` | the pull request's author, reviewers | Run its failed checks again |
| `/update` | the pull request's author | Bring its branch up to date with `main` |
| `/hold`, `/unhold` | the pull request's author | Stop Pilotfish merging it, or let it go ahead |
| `/close`, `/reopen` | the author | Close or reopen your issue or pull request |
| `/glowfin where` | anyone | Where an issue lives in the code, from Glowfin itself |
| `/test`, `/lgtm` | maintainers and reviewers | Run CI, and say the code is right (see below) |
| `/approve`, `/merge` | maintainers | Accept and merge a change (see below) |
| `/label`, `/duplicate #12`, `/backport 0.2`, `/release` | maintainers | Triage and releases |

## Development setup

Glowfin is a monorepo: the Python package (`src/glowfin/`), the React web app (`frontend/`) and
the website with the documentation (`website/`). You need [uv](https://docs.astral.sh/uv/), and
Node.js 22.23.4 or later for the web app and the website.

```bash
# 1. Clone and enter the repo
git clone https://github.com/glowfin-dev/Glowfin.git
cd Glowfin

# 2. Install Python dependencies (creates a .venv automatically)
uv sync --extra dev

# 3. Install frontend dependencies
cd frontend && npm install && cd ..

# 4. Copy the environment template, then uncomment only the values you need.
#    Do not copy .glowfin.toml.example whole: create .glowfin.toml with only
#    the lines you want to change, or the project file locks every setting.
cp .env.example .env

# 5. Install git hooks
uv run pre-commit install --hook-type pre-commit --hook-type commit-msg
```

## Running the app in development

```bash
./scripts/dev.sh        # runs FastAPI (:8000) and Vite (:5173) together
```

The Vite dev server proxies `/api/*` to the FastAPI server on port 8000.

## Quality gates

Before pushing, make sure these pass (CI runs the same checks):

```bash
uv run ruff check src/         # lint
uv run ruff format --check src/  # formatting
uv run mypy src/               # type checking
uv run pytest                  # tests
cd frontend && npm run lint && npm run typecheck && npm run build
```

`pre-commit run --all-files` runs the backend checks plus prettier and commitlint.

To see which lines your tests reach, run `uv run pytest --cov`; the report lists the lines no
test runs. CI shows the same report on each pull request's summary page (the Linux Python 3.12
tests job), and the README badge shows the total on `main`.

CI runs the tests on Linux (Python 3.11 and 3.12) and Windows for every pull request. macOS
(Apple Silicon) runners are scarce, so the macOS tests run on `main` and on the release pull
request instead; a macOS-only failure there is fixed before the release.

Workflows pin every action to a commit SHA, with its version in a comment
(`uses: actions/checkout@<sha> # v7.0.1`), so a moved tag can't change what runs. Dependabot
updates both each month. Pin any action you add the same way.

CI also looks up every version in `uv.lock` and the `package-lock.json` files in the
[OSV database](https://osv.dev). A pull request that adds a version with a known vulnerability
fails the **Vulnerable dependencies** check, which names the package, the advisory and the version
that fixes it. `main` is checked in full on each push and once a week. If there's no fix yet, or
Glowfin isn't affected, add the advisory to `osv-scanner.toml` with a reason and an end date.

## Documentation

The documentation is part of the website in `website/` (Astro + Starlight), one Markdown file per
page under `website/src/content/docs/docs/`. Preview it while you write:

```bash
cd website && npm ci && npm run dev    # http://localhost:4321/Glowfin/
```

The CLI, configuration, environment and MCP reference tables are generated from the code, and the
changelog, security and contributing pages are copied from the files at the repository root. After
changing any of those, run `uv run python scripts/gen_docs.py`; CI fails when they are stale
(`--check`), when the site doesn't build, when one of its links leads nowhere, and when Glowfin's
own drift check finds documentation the code no longer matches.

## Commit convention

We use [Conventional Commits](https://www.conventionalcommits.org/). Each commit message is:

```
<type>(<scope>): <description>
```

Allowed types: `feat`, `fix`, `test`, `docs`, `refactor`, `chore`, `style`, `perf`, `ci`,
`build`, `revert`.

Examples:

```
feat(ingestion): add tree-sitter parser with semantic chunking
test(retrieval): add hybrid RRF fusion unit tests
chore(scaffold): initialise monorepo structure and dependencies
```

`commitlint` enforces this on every commit via the `commit-msg` hook. The pull request's title
follows the same format, since it becomes the commit message on `main` when the pull request is
squash-merged; `!` after the type or scope (`feat(cli)!: ...`) marks a breaking change.

## Changelog entries

A change users will notice gets a changelog entry: one small file in `changelog.d/`, named
`<issue>.<type>.md` (for example `changelog.d/123.fixed.md`), holding a sentence or two written
for users. The types are `breaking`, `added`, `changed`, `deprecated`, `removed`, `fixed` and
`security`; use `+<name>` instead of the number when there's no issue. `feat`, `fix` and `perf`
pull requests, and breaking ones, need an entry, and the pull request check says so if it's
missing. [`changelog.d/README.md`](https://github.com/glowfin-dev/Glowfin/blob/main/changelog.d/README.md) has the details.

Entries in separate files never conflict with each other, and they're assembled into
`CHANGELOG.md` only when a release is prepared. Don't edit `CHANGELOG.md` directly.

## The pull request check

The **Pilotfish / pull request** check runs on every pull request and says in one comment
(updated as you push) that all is in order, or what needs fixing:

- the title follows the commit convention;
- the description links the issue it fixes (`Fixes #12`), and that issue isn't assigned to
  someone else (maintainers can skip the link with the `no-issue` label);
- a changelog entry is there when one is needed (or the `skip-changelog` label);
- the "AI use" section is filled in (see the [AI policy](https://github.com/glowfin-dev/Glowfin/blob/main/AI_POLICY.md));
- if you open several pull requests in a day, you've explained the big AI-assisted ones in a
  comment: a few lines in your own words, written without AI, on what was wrong and how you
  fixed it.

It also labels the pull request by area and size, and says whose turn it is: `needs-review` or
`waiting-for-author`. When a test fails or your branch gets conflicts, Pilotfish tells you in a
comment.

## Review and merging

CI doesn't start by itself on pull requests from contributors: a maintainer or reviewer looks at
the changes first and comments **`/test`** to run it. Each new push waits for another `/test`.
Maintainers' own pull requests run CI straight away.

Pilotfish squash-merges a pull request once it has:

1. **`/lgtm`** ("looks good to me") from someone other than its author: a maintainer or one of
   the project's reviewers read the code and found it right. Pushing new commits clears it,
   since the new code hasn't been reviewed. GitHub's "Update branch" button doesn't;
2. **`/approve`** from one maintainer: the project wants the change;
3. no **`/hold`**, no review by a maintainer that still requests changes, and every check
   passing. Your `/lgtm` also takes back your own request for changes.

One of each is enough. A maintainer reviewing someone else's pull request can comment `/merge`,
which gives both at once; `/test` and `/merge` in one comment run CI and merge when it passes.
The **Pilotfish / review** status on the pull request shows what's still missing.

`main` is protected: changes reach it only through pull requests, merged as one squashed commit,
and only when CI and the Pilotfish / review status have passed. Release tags (`v*`) can only be
made by Pilotfish and the organisation's owners, since a tag publishes to PyPI.

## Pull request checklist

- [ ] The issue is assigned to you, and the description says `Fixes #<issue>`.
- [ ] All quality gates pass locally.
- [ ] New behaviour has tests.
- [ ] The title and commit messages follow the convention.
- [ ] A changelog entry in `changelog.d/` if the change is user-facing.
- [ ] The "AI use" section of the pull request template is filled in.

## Where things live

| Path | What it holds |
|---|---|
| `src/glowfin/ingestion/` | git walker, tree-sitter parser, chunker, doc splitter, embedder |
| `src/glowfin/storage/` | LanceDB tables and full-text index, SQLite metadata, symbol table, indexing pipeline |
| `src/glowfin/retrieval/` | question routing, hybrid search, fusion, rerankers, repo map, glossary |
| `src/glowfin/generation/` | prompt, LLM backends, citation checks, grounding labels |
| `src/glowfin/models/` | the local ONNX models and their download cache |
| `src/glowfin/drift/` | documentation checks: statements, stale names and values, the LLM judge, reports |
| `src/glowfin/explore/` | code tours, diagrams and issue lookup |
| `src/glowfin/mcp/` | the MCP server for coding agents |
| `src/glowfin/api/`, `src/glowfin/cli/` | the FastAPI server and the command line |
| `frontend/` | React + Vite web app |
| `website/` | the website and documentation (Astro + Starlight) |
| `tests/unit`, `tests/integration`, `tests/e2e` | fast tests, pipeline tests, full-server tests |
| `tests/eval/` | the retrieval, answer, drift and issue benchmarks |
| `adr/` | architecture decision records: big decisions and their reasons |

[Architecture](https://glowfin-dev.github.io/Glowfin/docs/project/architecture/) explains how the
pieces fit together.

## Releasing (maintainers)

Pilotfish keeps a pull request named `chore(release): X.Y.Z` open whenever changelog entries are
waiting, and rebuilds it each time something lands on `main`: the next version (from the entries'
types), the version in every file that holds it, and the entries moved into `CHANGELOG.md`.
Merging it tags `vX.Y.Z`; the `Release` workflow then publishes to PyPI with Trusted Publishing
and signed attestations, and makes the GitHub release, and Pilotfish comments "Released in" on every issue and pull
request it lists.

- `/release 0.3.0` on that pull request picks another version; `/release refresh` rebuilds it.
- `/backport 0.2` on a merged pull request copies it to the `release/0.2` branch (made from the
  latest 0.2 tag the first time) and opens a pull request there; merging that prepares a 0.2.x
  release the same way.

[Releases and versions](https://glowfin-dev.github.io/Glowfin/docs/project/releasing/) explains
the versioning policy in full.
