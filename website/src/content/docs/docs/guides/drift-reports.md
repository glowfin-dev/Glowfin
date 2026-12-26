---
title: Work with drift reports
description: Run Glowfin's documentation drift checks, choose what the report lists, report only new drift, fix what's certain and keep deliberate differences out of reports.
sidebar:
  order: 8
---

This guide covers the everyday tasks around `glowfin drift`: running a check, choosing what the
report lists and what fails, saving reports, reporting only new drift, fixing what's certain and
suppressing findings. [Drift detection](/docs/concepts/drift/) explains what the checks look for,
and the [CLI reference](/docs/reference/cli/#glowfin-drift) lists every option.

## Run a check

```sh
glowfin drift .                     # index the repository if needed, then check its docs
glowfin drift . --no-llm            # names, values and links only: no LLM, no models, no index
glowfin drift --repo my-repo        # check a repository you indexed earlier, by name
```

- Start with `--no-llm`. It takes seconds and costs nothing.
- A full run also asks an LLM about the statements the other checks can't settle. It indexes
  the repository first if needed, and downloads the local models if they are missing.
- Without an LLM key, the checks that need none still run, and the report says why the rest
  didn't. If the LLM stops partway (a free-tier rate limit, for example), the findings so far are
  kept, the verdicts so far are cached, and running again finishes the rest.
- Check a full clone. In a shallow clone only the fetched history is searched for removed names,
  and the report says so.
- The report goes to standard output; progress, messages and token use go to standard error.

In the [web app](/docs/guides/web-app/), open **Doc drift** (or press `g` then `d`) and choose
**Check the docs**. The findings of the checks that need no LLM appear within seconds, while the
LLM works through the remaining statements. Findings are grouped into *Needs attention*, *Not
settled* and *Supported*, and can be filtered by check and by documentation file. Each one shows
its confidence, the commit that removed the name (with a link once it is pushed), the lines where
the name was before, and the fix.

## Choose what is listed and what fails

```sh
glowfin drift . --min-confidence low        # list every finding, the least certain too
glowfin drift . --ci                        # exit 1 on high-confidence stale or contradicted docs
glowfin drift . --ci --fail-on medium       # also fail on likely drift
```

Reports list `medium` and `high` findings by default and count the `low` ones. `--ci` fails only
on `high` findings unless `--fail-on` says otherwise. To change the defaults for a repository,
set them in `[drift]` in the `.glowfin.toml` of the folder you run Glowfin from:

```toml
[drift]
min_confidence = "low"   # the least certain findings a report lists
fail_on = "medium"       # the least certain findings that fail --ci
ci_mode = true           # every run behaves as with --ci
```

[Confidence](/docs/concepts/drift/#confidence) explains the levels, and
[Configuration](/docs/reference/configuration/#drift) lists every `[drift]` key.

## Check the files AI coding agents read

Agents such as Claude Code, Codex, Gemini CLI, Copilot, Cursor, Windsurf and Cline read
instruction files and follow them closely. When one names a command, path or function the code no
longer has, every agent working on the project is misled. `glowfin drift` checks these files:

- `AGENTS.md` and `GEMINI.md`, and the Claude Code file (CLAUDE.md), in any folder
- `.github/copilot-instructions.md`
- `.github/instructions/**/*.instructions.md` (Copilot's instructions for particular files; its
  subfolders are read as topics, so `testing/` or `design/` there is still checked)
- `.cursor/rules/*.md` and `.cursor/rules/*.mdc`
- `.windsurf/rules/*.md`
- `.windsurfrules` and `.clinerules` (a file, or a folder of rule files)

They get the role `agent`, so they are read like current documentation: removed names, commands,
flags, environment variables, files and changed defaults are found, with the same confidence. The
Markdown report lists them first, under **Agent instructions**, and GitHub annotations are titled
*Stale agent instructions*.

Cursor and Windsurf rules start with front matter whose `globs` say which files they apply to, and
Copilot's `.instructions.md` files do the same with `applyTo` (a comma-separated string or a YAML
list). A glob that matches no file in the repository is reported as stale at `medium` confidence.
When another glob of the rule does match, one that names no folder (`**/*.c`) isn't reported: a
list of file types may hold some that the project doesn't use. Globs are checked in Cursor's `.mdc`
rules and Copilot's `.instructions.md` files, and in Windsurf rules only with `trigger: glob`. The
finding isn't `high`, so `--ci` doesn't fail on it unless you pass `--fail-on medium`: a glob can
name files that no commit holds, such as an ignored build folder. For a rule in a subfolder
(`packages/web/.cursor/rules/`, `packages/web/.windsurf/rules/` or
`packages/web/.github/instructions/`), a glob may match relative to that folder or to the
repository root.

A file that carries a "DO NOT EDIT" marker, because a tool writes it from another source, isn't
checked. To leave an agent file out, or to dismiss one finding, use `exclude` or
`[drift.dismissed]` as described under [Suppress findings](#suppress-findings).

## Save reports in other formats

```sh
glowfin drift . --format json --out drift.json
glowfin drift . --no-llm --out drift.md --out drift.json --out drift.sarif
```

`--out` can be repeated. Each file takes its format from its extension (`.md`, `.json`,
`.sarif`), otherwise from `--format`. A JSON report can be read by scripts and used as a
baseline; SARIF goes to GitHub code scanning; `--format github` prints annotations for GitHub
Actions. [Drift report formats](/docs/reference/reports/) describes each one.

## Report only new drift

### Drift a change caused

```sh
glowfin drift . --changed-since origin/main
```

`--changed-since <ref>` keeps the findings the change is responsible for: in documentation it
edited, pointing at code it edited, naming something it removed, or linking to a file or page it
touched. The change is everything since the common ancestor of the ref and `HEAD`, uncommitted
and new files included. All the documentation is still checked (cached verdicts cost nothing),
so a pull request is held to the drift it introduces rather than to everything already stale.

### Drift that is already known

```sh
glowfin drift . --no-llm --format json --out drift-baseline.json    # once
glowfin drift . --no-llm --baseline drift-baseline.json             # from then on
```

`--baseline` hides every finding already in an earlier JSON report. Findings are matched by ID,
which doesn't change when lines move, so the known ones stay hidden while new drift is reported.
This is a way to adopt drift checks on a repository that has known problems.

### Drift a release brings

```sh
git fetch --tags
glowfin drift . --changed-since previous-release
```

`previous-release` stands for the newest tag before `HEAD`: on a release commit, the release
before it; between releases, the last one. The report then holds the drift the release brings,
which is the list to go through before publishing it. Without an earlier tag the command stops
with an error. To run this on every release in GitHub Actions, see
[Check each release](/docs/tutorials/drift-in-ci/#step-7-check-each-release).

## Fix what's certain

```sh
glowfin drift . --no-llm --fix                           # then review the edits with git diff
glowfin drift . --no-llm --fix --fix-confidence medium   # also fix likely findings
```

Some drift has exactly one right fix, and `--fix` writes it:

- **a renamed name**: the new name comes from the commit that renamed it, and must still be in
  the code now. The old name is replaced only where the docs write it as code (inside backticks,
  or on a line of an example block), so prose that happens to share the word is left alone;
- **a moved file**: git's rename record gives the new path, which must exist. A link to a moved
  file, or to a heading that was renamed, is rewritten to the new place or anchor;
- **a changed default**: the documented value is replaced with the code's when it appears once in
  the statement (in a table, once in the *Default* cell) and both have the same form (two
  numbers, two booleans, two durations, two words). A `30s` is never rewritten to a bare `60`.

`--fix` applies the fixes of `high` findings that the report keeps, after `--changed-since` and
`--baseline`; `--fix-confidence medium` adds the likely ones. Each fix is checked against the file
before it is written, so a line edited since the check ran is left alone. Reports show every fix
as a diff, and the web app shows it under the finding as a **Suggested edit**, with the changed
words marked and a button to copy the fixed line.

## Fact-check one statement

```sh
glowfin check "The default timeout is 30 seconds."
```

`glowfin check` runs the same checks on any statement: a sentence from a pull request, an answer
from a chatbot, a line you're about to write. Run it inside an indexed repository's folder, or
name the repository with `--repo`. It prints whether the code supports the statement,
contradicts it, names something that doesn't exist, or doesn't settle it, with the code it was
judged on, and exits with 1 when the statement is stale or contradicted. `--json` prints the
verdict as a [drift finding](/docs/reference/reports/#finding-fields).

The same check is available over HTTP (`POST /api/repos/{id}/check`, see the
[HTTP API](/docs/reference/http-api/)), to coding agents through the
[MCP tools](/docs/reference/mcp-tools/), and on GitHub as `/glowfin check` through the
[GitHub bot](/docs/guides/github-bot/).

## Suppress findings

Some statements are meant to differ from the code: a historical note, an example of what not to
do. A dismissed finding stays in the JSON report (with `"suppressed": true`) and is counted as
dismissed in the Markdown report, but it is never listed as a problem and never fails `--ci`.
These are the ways to dismiss one, from the most lasting to the most local.

**In the documentation.** Mark the text itself:

- `<!-- glowfin-ignore -->` at the end of a line skips that line; on a line of its own it skips
  the next line;
- `<!-- glowfin-ignore-start -->` and `<!-- glowfin-ignore-end -->` skip everything between
  them (on the same line, just that line);
- `<!-- glowfin-ignore-file -->` anywhere in a file skips the whole file.

In reStructuredText, write the same markers as comments: `.. glowfin-ignore`,
`.. glowfin-ignore-start`, and so on, each on a line of its own. A marker counts only as a
comment: written in inline code or a code block, as on this page, it is just text.

**By path, in `.glowfin.toml`.** `[drift] exclude` leaves whole files or folders out, and `roles`
reclassifies them (see
[Which documentation is checked](/docs/concepts/drift/#which-documentation-is-checked)).

**By ID, in `.glowfin.toml`.** Every finding has an ID: its fingerprint, shown at the end of each
finding in the Markdown report and as `fingerprint` in JSON. It stays the same when lines move,
and changes when the statement's text does, so a dismissal never outlives the wording it was
about. List the IDs you have looked at, with the reason, where reviewers see them:

```toml
[drift.dismissed]
"9718b996513b22d3" = "The old flag is quoted on purpose: it is the migration example."
```

**For one run.** `--dismiss <ID>` (repeat it for several) dismisses findings on top of the ones in
`.glowfin.toml`.

**With a baseline.** `--baseline` hides everything in an earlier report (see
[Drift that is already known](#drift-that-is-already-known)).

**In the web app.** **Dismiss** moves a finding to the *Dismissed* tab, and it stays dismissed in
later runs because findings are matched by ID, not by line. **Restore** brings it back. A finding
dismissed in `.glowfin.toml` is restored by editing that file. Scripts can do the same with
`POST /api/repos/{id}/drift/suppress` (see the [HTTP API](/docs/reference/http-api/#drift)).

**In comments on GitHub**, where the GitHub Action runs (see
[Answer findings in comments](#answer-findings-in-comments)).

## Use drift checks across an organisation

The GitHub Action can do more than check pull requests. The
[tutorial](/docs/tutorials/drift-in-ci/) sets up the pull-request check; the inputs used below are
described in [Drift report formats](/docs/reference/reports/#github-action-inputs-and-outputs).

### Suggest fixes on pull requests

With `suggestions: "true"` (and `pull-requests: write`), each certain fix on a line the pull
request touches is posted as a suggested change, which the author applies with one click. A
suggestion is posted once, not again on every push. Fixes on other lines are in the report the
comment carries.

### Sweep the default branch on a schedule

Run the action on a schedule to keep every repository's docs current without anyone running it:

```yaml
name: Documentation drift sweep

on:
  schedule:
    - cron: "0 6 * * 1" # every Monday
  workflow_dispatch:

permissions:
  contents: write # push the branch with the fixes
  pull-requests: write # open the pull request
  issues: write # keep the tracking issue

jobs:
  drift:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0
      - uses: glowfin-dev/Glowfin@main
        with:
          fix-pr: "true"
          issue: "true"
          fail-on-drift: "false"
```

- `fix-pr: "true"` applies the certain fixes and keeps one pull request with them, from the
  branch `glowfin/docs-drift`, with each fix and its reason in the description. A later run
  updates the same pull request. GitHub only lets workflows open pull requests when **Allow
  GitHub Actions to create and approve pull requests** is on in the repository's (or the
  organisation's) Actions settings.
- `issue: "true"` keeps one issue titled *Documentation drift* with the latest report: opened
  when the report lists a problem, updated on every run, and closed when none is left. Only full
  runs touch it: a run limited by `changed-since` sees part of the picture, so it leaves the
  issue alone.

### Answer findings in comments

Maintainers answer findings in comments. Each finding in the report ends with its ID; a comment
line such as

```text
/glowfin dismiss 9718b996513b22d3 The old flag is quoted on purpose: it is the migration example.
```

dismisses it from the next run on. Several IDs in one line work too, `ignore` works as `dismiss`,
and `/glowfin restore 9718b996513b22d3` takes a dismissal back.

- On a pull request the comments go on the pull request; on scheduled runs, on the tracking
  issue.
- Only comments by the repository's owners, members and collaborators (and others with write
  access) count, so nobody else can silence a finding.
- Commands must start a line: commands inside quotes or code blocks are ignored.
- A dismissal made in a comment lasts as long as that pull request or issue. To keep it, copy it
  into `[drift.dismissed]` in `.glowfin.toml`.
- `dismiss-comments: "false"` turns this off.

These commands belong to the drift Action. The `/glowfin where`, `ask` and `check` commands come
from a separate workflow: see [Answer /glowfin commands on GitHub](/docs/guides/github-bot/).

### Roll it out

To roll the checks out across an organisation, put the workflow in each repository's
`.github/workflows/` (or in the organisation's `.github` repository as a workflow template), and
set `[drift]` options per repository in its own `.glowfin.toml`.
