---
title: Drift report formats
description: Look up what each drift report format contains, the fields of the JSON and SARIF reports, the GitHub Action's inputs and outputs, and the exit codes of glowfin drift.
sidebar:
  order: 6
---

`glowfin drift` writes its report as Markdown, JSON, SARIF or GitHub Actions annotations. This
page describes each format, what the GitHub Action does with them, and the command's exit codes.
To produce the reports, see [Work with drift reports](/docs/guides/drift-reports/).

## Formats and where they go

| `--format` | Output | Lists |
|---|---|---|
| `markdown` (default) | A report for people: the problems grouped by confidence, each with its evidence and fix, plus counts | Problems at `--min-confidence` or above |
| `json` | Every finding, for scripts, baselines and the web app | Every finding |
| `sarif` | SARIF 2.1.0, for GitHub code scanning and other SARIF tools | Problems at `--min-confidence` or above |
| `github` | GitHub Actions workflow commands that annotate each problem on its line | The first 50 problems at `--min-confidence` or above |

A *problem* is a finding whose status is `stale` or `contradicted` and that nobody dismissed.

- `--out FILE` writes the report to a file, and can be repeated. Each file's format comes from
  its extension (`.md` or `.markdown`, `.json`, `.sarif`), otherwise from `--format`.
- Without `--out`, the report goes to standard output. With `--out`, nothing goes there, except
  GitHub annotations (`--format github`), which always go to standard output, where the runner
  reads them.
- Progress, messages and token use go to standard error, so a JSON or SARIF report on standard
  output stays valid.
- `--changed-since` and `--baseline` remove findings before any format is written.

The HTTP API returns the JSON report (see [HTTP API](/docs/reference/http-api/#drift)).

## Markdown

The report has these parts, in order:

1. The title, `# Documentation drift: <repository>`.
2. Counts: contradicted by the code, names something that isn't in the code, supported, couldn't
   be checked, and dismissed (when any are). Dismissed findings and problems below
   `--min-confidence` are left out of the first four.
3. Notes, as `> **Note:**` lines: what went differently (no LLM, an LLM that stopped answering)
   and the limits of the run (a shallow clone, no git history, statements the LLM can still
   check).
4. The problems, most certain first and then in the order of the docs, under one heading per
   level: `## Stale or contradicted (N)` for `high`, `## Probably stale (please check) (N)` for
   `medium` and `## Possibly stale (low confidence) (N)` for `low`. Without problems, the line
   "No stale or contradicted documentation found." instead.
5. How many less certain findings were not shown.
6. The documentation not checked, by role ("Not checked, since they aren't meant to describe the
   current code: 129 translations, 12 docs of older releases.").
7. How to dismiss a finding, when there are problems.

Each problem is a `###` heading with the documentation file and line, then:

| Part | Shown |
|---|---|
| The statement | Always, as a quote |
| **Why** | One sentence: what is gone or different, and the commit that removed it |
| **Fix** | For a stale name, file or link with a known replacement: "use `x` instead"; for a value: "the code's default is `x`" |
| A `diff` block | When the fix is certain: the line before and after |
| **Where it was, before the change** | For names: up to three `file:line: text` lines from immediately before the removal |
| **Other page** | When two pages disagree: the other page's `file:line` and what it says |
| **Code** | The code that settles it, `file:start-end` with its symbol, and the excerpt |
| **ID** | The finding's fingerprint, used to dismiss it |

For example (the fenced parts left out):

```markdown
## Stale or contradicted (1)

### `README.md:12`

> Call `get_forecast` before rendering the page.

- **Why:** `get_forecast` is no longer in the code; it was removed in 3f9c0a1b2 (2026-11-02, “Rename the forecast client”). It is now `fetch_forecast`.
- **Fix:** use `fetch_forecast` instead.
- **ID:** `8a7b6c5d4e3f2a1b`
```

## JSON

A report, with one of its findings:

```json
{
  "repo": "my-repo",
  "counts": {
    "contradicted": 0, "stale": 1, "not_found": 4, "supported": 12,
    "suppressed": 0, "hidden": 2, "high": 1, "medium": 0, "low": 2
  },
  "has_contradictions": true,
  "min_confidence": "medium",
  "skipped_docs": { "translation": 3, "history": 1 },
  "notes": [],
  "statements": 402,
  "findings": [
    {
      "claim": "Call `get_forecast` before rendering the page.",
      "doc_file": "README.md",
      "doc_line": 12,
      "status": "stale",
      "score": 1.0,
      "code_file": null,
      "code_start": null,
      "code_end": null,
      "code_symbol": null,
      "code_excerpt": "",
      "reason": "`get_forecast` is no longer in the code; it was removed in 3f9c0a1b2 (2026-11-02, “Rename the forecast client”). It is now `fetch_forecast`.",
      "kind": "reference",
      "suggestion": "fetch_forecast",
      "subject": "get_forecast",
      "confidence": "high",
      "evidence": {
        "commit": "3f9c0a1b2d4e5f60718293a4b5c6d7e8f9a0b1c2",
        "date": "2026-11-02",
        "subject": "Rename the forecast client",
        "before": [["src/forecast.py", 41, "def get_forecast(city):"]],
        "defined": true,
        "read_from_env": false,
        "published": true,
        "mention": "identifier"
      },
      "doc_role": "current",
      "fix": [
        {
          "line": 12,
          "before": "Call `get_forecast` before rendering the page.",
          "after": "Call `fetch_forecast` before rendering the page."
        }
      ],
      "fingerprint": "8a7b6c5d4e3f2a1b",
      "suppressed": false,
      "repo_dismissal": null
    }
  ]
}
```

### Report fields

| Field | Meaning |
|---|---|
| `repo` | The repository's name. |
| `counts` | Findings by status, and problems by confidence (see below). |
| `has_contradictions` | `true` when the report lists at least one problem. |
| `min_confidence` | The least certain problems the report lists: `high`, `medium` or `low`. |
| `skipped_docs` | Documentation files not checked, by role (`versioned`, `translation`, `design`, `history`, `blog`, `generated`, `template`, `fixture`, `vendored`, `legal`, `excluded`). |
| `notes` | Limits of the run, such as a shallow clone, or statements the LLM can still check. |
| `statements` | How many documentation statements were read. |
| `findings` | Every finding, including supported, unsettled, dismissed and less certain ones. |
| `notice` | Only present when something went differently, such as no LLM being available. |

`counts` has these keys:

| Key | Counts |
|---|---|
| `contradicted`, `stale`, `supported`, `not_found` | Findings with that status, leaving out dismissed findings and problems below `min_confidence` |
| `suppressed` | Dismissed findings |
| `hidden` | Problems below `min_confidence` (listed only with `--min-confidence low`) |
| `high`, `medium`, `low` | Problems at each confidence, hidden ones included, dismissed ones not |

### Finding fields

| Field | Meaning |
|---|---|
| `claim` | The documentation statement. |
| `doc_file`, `doc_line` | Where it is (1-based line). |
| `status` | `stale` (names something the code doesn't have), `contradicted`, `supported` or `not_found` (nothing settled it). |
| `score` | `1.0` when a check decided the statement, `0.0` when it couldn't be settled. |
| `code_file`, `code_start`, `code_end`, `code_symbol`, `code_excerpt` | The code that settles it, when there is one. |
| `reason` | One sentence saying why. |
| `kind` | The check that decided it: `reference` (names and links), `value` or `claim` (the LLM). |
| `suggestion` | What the code has instead, when known: a name, a path, a link target or a value. |
| `subject` | The name, key or link target the check was about. |
| `confidence` | `high`, `medium` or `low`. |
| `evidence` | What backs the finding (see below); `null` for LLM findings. |
| `doc_role` | The role of the documentation file: `current` or `process`. |
| `fix` | A certain fix, as edits to the doc's lines: `[{"line", "before", "after"}]`; `null` when there is none. |
| `fingerprint` | The finding's ID across runs. It doesn't change when lines move, and changes when the statement's text does. |
| `suppressed` | `true` when dismissed: the finding is kept in the report but is not a problem. |
| `repo_dismissal` | The reason, when the repository dismissed it in `[drift.dismissed]`; `null` otherwise. |

`evidence` depends on the check:

| Check | Keys |
|---|---|
| Names | `mention` (`identifier`, `flag`, `subcommand`, `env`, `make`, `script` or `path`), `commit` (the full SHA of the commit that removed it; `null` for uncommitted changes), `date`, `subject` (the commit's), `published` (whether the commit is on the remote, so a link to it works), `before` (`[file, line, text]` where the name was), `defined` (the project defined it, rather than only used it), `read_from_env` |
| Links | `mention` (`link` for a file, `anchor` for a heading), `target`, `anchor`, `moved_to`, `heading` (the old one), `new_heading`, `commit`, `date`, `subject`, `published` |
| Values | `binding` (the kind of definition: `field`, `flag`, `env`, `const`, `param` or `values`), `sites` (how many definitions were found), `documented` (the value the docs give). When two pages disagree: `documented`, and `target`, `target_line`, `target_claim` and `target_value` (the other page, its line, its statement and its value) |

`glowfin check --json` prints one finding in this shape, and a JSON report can be passed back as
`--baseline`.

## SARIF

The SARIF report follows SARIF 2.1.0, with one run whose tool driver is `Glowfin` (with Glowfin's
version). Each listed problem is one result on its documentation line. Rules are included only
when a result uses them:

| Rule id | Name | Used for |
|---|---|---|
| `stale-reference` | `StaleReference` | Docs name something that isn't in the code |
| `broken-link` | `BrokenLink` | Docs link to a page or heading that was moved or removed |
| `contradicted-value` | `ContradictedValue` | Documented value differs from the code |
| `contradicting-pages` | `ContradictingPages` | Two docs pages give different values, and the code settles neither |
| `contradicted-claim` | `ContradictedClaim` | Docs contradict the code (the LLM check) |

Each rule has the default level `warning` and the properties `precision: high` and
`tags: ["documentation"]`. Each result has:

| Field | Value |
|---|---|
| `ruleId` | One of the rule ids above. |
| `level` | `warning` for `high` confidence, `note` otherwise. |
| `message.text` | The finding's reason. |
| `locations` | The documentation file (relative to `%SRCROOT%`) and line. |
| `relatedLocations` | When the finding points at code: the code's file and lines, with the message "The code". |
| `partialFingerprints` | `glowfinFindingHash/v1`: the finding's fingerprint, so code scanning keeps a finding's identity when lines move. |
| `properties` | `confidence` and `kind`. |

## GitHub annotations

`--format github` prints one workflow command per problem, for the first 50 problems:

```text
::warning file=README.md,line=12,title=Stale documentation::`get_forecast` is no longer in the code; it was removed in 3f9c0a1b2 (2026-11-02, “Rename the forecast client”). It is now `fetch_forecast`.
```

- `::warning` for `high` confidence, `::notice` otherwise.
- The title is `Stale documentation` for stale findings and `Documentation drift` for
  contradicted ones.
- The message is the finding's reason (or the statement, without one), followed by
  `(code: file:line)` when the finding points at code.

## GitHub Action inputs and outputs

The Action ([action.yml](https://github.com/glowfin-dev/Glowfin/blob/main/action.yml)) is used
as `glowfin-dev/Glowfin@main`. It runs `glowfin drift` once, writing the Markdown, JSON and SARIF
reports, and then:

- annotates each problem on its line (`annotations`);
- appends the Markdown report to the job summary;
- on pull requests, keeps one comment with the report (`comment`). The comment starts with the
  hidden marker `<!-- glowfin-drift -->`, so later runs find and update it. It is created only
  when the report lists a problem, and a report longer than 60,000 characters is cut, with the
  full one in the job summary;
- on pull requests, posts a review with a suggested change for each certain `high` fix on a line
  the diff shows (`suggestions`), each marked with the finding's ID so it is posted once;
- uploads the SARIF report to code scanning, under the category `glowfin-drift` (`sarif`);
- outside pull requests, commits the certain fixes to the branch `glowfin/docs-drift` and keeps
  one pull request titled *Fix documentation drift* (`fix-pr`);
- outside pull requests and on full runs only, keeps one issue titled *Documentation drift* with
  the report, and closes it with a comment when no problem is left (`issue`);
- fails the job when problems at `fail-on` confidence or above are found (`fail-on-drift`).

### Inputs

| Input | Default | Purpose |
|---|---|---|
| `path` | `.` | Repository directory to check. |
| `llm` | `false` | Also check statements with an LLM. Downloads the local models; the index, the models and the verdicts are cached between runs. |
| `llm-backend` | | `groq`, `anthropic`, `openai`, `openai-compatible` or `ollama`. Empty keeps the default. |
| `llm-model` | | Model name for the backend. Empty keeps the default. |
| `llm-base-url` | | Base URL for an OpenAI-compatible server. |
| `llm-api-key` | | API key for the backend. Pass it from a secret. |
| `changed-since` | `auto` | Report only drift the change caused since this git ref. `auto` compares a pull request with the branch it merges into and checks everything on other events; `previous-release` uses the newest tag before the checked-out commit; empty always checks everything. |
| `baseline` | | A JSON report whose findings are already known. |
| `dismiss-comments` | `true` | Honour `/glowfin dismiss <ID> <reason>` and `/glowfin restore <ID>` comments by maintainers, on the pull request or, outside pull requests, on the tracking issue. |
| `annotations` | `true` | Annotate each problem on its documentation line. |
| `sarif` | `false` | Upload the report to code scanning (needs `security-events: write`). |
| `comment` | `false` | On pull requests, keep one comment with the report (needs `pull-requests: write`). |
| `suggestions` | `false` | On pull requests, post certain fixes as suggested changes (needs `pull-requests: write`). |
| `fix-pr` | `false` | Outside pull requests, keep one pull request with the certain fixes (needs `contents: write` and `pull-requests: write`, and Actions allowed to create pull requests in the repository's settings). |
| `issue` | `false` | Keep one *Documentation drift* issue with the latest report (needs `issues: write`). Runs limited by `changed-since` leave it alone. |
| `fail-on-drift` | `true` | Fail when stale or contradicted documentation is found. |
| `fail-on` | `high` | The least certain findings that fail the step: `high`, `medium` or `low`. |
| `min-confidence` | `medium` | The least certain findings the report and annotations list. |
| `version` | | Glowfin version to install from PyPI. Empty installs the version the action was checked out at. |
| `python-version` | `3.12` | Python version to run Glowfin with. |

The key in `llm-api-key` is passed to Glowfin in the environment variable the chosen backend reads
(for example `GROQ_API_KEY` for `groq`).

### Outputs

| Output | Value |
|---|---|
| `problems` | Problems at `fail-on` confidence or above, dismissed ones left out. This decides whether the job fails. |
| `listed` | Problems the report lists, at `min-confidence` or above, dismissed ones left out. The comment and the tracking issue follow this count. |
| `scoped` | `true` when `changed-since` limited the run (the tracking issue is then left alone). |
| `markdown`, `json`, `sarif` | Paths of the three reports. The JSON report can be used as a later baseline. |

## Exit codes

| Code | When |
|---|---|
| `0` | The report was written. With `--ci`, no problem at `--fail-on` confidence or above is left after `--changed-since`, `--baseline` and dismissals. |
| `1` | With `--ci` (or `ci_mode = true` in `[drift]`): at least one such problem, or git doesn't trust the folder because another user owns it. Also when the run can't start or finish: the path isn't a folder, `--repo` matches no indexed repository, the index must be rebuilt, a local model can't be downloaded, the check stops with an error, the `--changed-since` ref can't be compared (for `previous-release`: no earlier tag), or the baseline can't be read. |
| `2` | An invalid value for `--format`, `--min-confidence`, `--fail-on` or `--fix-confidence`, an unknown option, or a `--repo` that matches several repositories. |

With `--ci`, the message on standard error says how many findings failed the check. `--fix` does
not change the exit code.
