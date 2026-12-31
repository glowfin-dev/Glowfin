---
title: Drift detection
description: Understand what Glowfin's documentation drift checks find, which docs they read, how sure each finding is, and what the checks cost.
sidebar:
  order: 5
---

Documentation goes stale quietly. A function is renamed, a flag is removed, a default changes,
and the README keeps saying what used to be true. Glowfin's drift checks read your documentation
statement by statement and compare each statement with the code at your checkout.

The checks are built for precision. A drift report that raises false alarms gets switched off,
so every finding carries its evidence (the commit that removed a name, the line that sets a
different default) and a confidence level, and the default report and CI gate only use what the
evidence supports. To run the checks, see [Work with drift reports](/docs/guides/drift-reports/);
to run them on every pull request, see
[Check docs on every pull request](/docs/tutorials/drift-in-ci/).

## What it checks

Glowfin first splits the documentation into statements, without any model: each sentence of
prose, each list item, each table row (read with its column headers) and each line of a code
example. Four checks then run in order, and the statements check only takes what the others left
open.

| Check | Finds | Needs |
|---|---|---|
| Names | Functions, classes, commands, `--flags`, environment variables, Make targets, package scripts and files that the docs mention and that the code removed | No LLM, no models, no index |
| Values | Documented defaults that differ from what the code sets, or between two pages when the code sets none | No LLM, no models, no index |
| Links | Links to pages and files a commit moved or deleted, and to headings it renamed or removed | No LLM, no models, no index |
| Statements | Other concrete statements (numbers, names, quoted strings) that the code contradicts | An LLM and an index |

Every finding gets a status: `stale` (the docs name something the code doesn't have),
`contradicted` (the code says otherwise), `supported`, or `not_found` (nothing could settle it).
Stale and contradicted findings are the problems a report lists.

### Names

Glowfin reads the text in code formatting: backtick spans and the lines of shell examples. Prose
is too ambiguous to check without a model. Each mention gets a kind: an identifier, a flag of one
of the project's own programs, a subcommand, an environment variable, a `make` target, an
`npm run` script or a repository path.

A mention is reported only when three things hold:

1. **It is gone.** It isn't a word in any tracked file that isn't documentation. A name kept in a
   Makefile, a CI workflow, a YAML manifest or a struct tag still counts as existing.
2. **It was here.** It was a word in the project's own files at an earlier commit on the
   first-parent history. Glowfin finds the commit that removed it and shows it, with the lines
   where the name was immediately before.
3. **It was the project's.** Immediately before the removal, the project *defined* it (a `def`,
   `func` or `class`, a struct field or JSON tag, a flag definition, an environment read, a Make
   target, a `package.json` script). A name the project only *used*, such as a call into another
   library, is reported at low confidence, because the docs may well be about that library.

Names that never existed in the repository (placeholders, another tool's flags, another
project's API) have no history, so they are never reported. Neither are mentions in sentences
that talk about the past on purpose ("deprecated", "renamed to", "no longer") or under headings
such as *Migration* or *Deprecated*.

When the removing commit renamed the name, the report suggests the new spelling. Glowfin finds
it by looking at what replaced the old name on the same lines of that commit (for files, git's
own rename record), so the suggestion is what the author did, not a guess from similar names.

Matching follows how names are written. `UPPER_SNAKE` names match exactly. `CamelCase` names
ignore case but only match words with capitals inside them, so they don't match a lowercase
package of the same letters. Everything else ignores case. A flag is stale when its spelling is
gone, even if a variable spelled like it remains, unless the code derives the flag from that
variable (clap or structopt fields, typer parameters, kong tags).

Some names outlive what defined them: a command's function is renamed while its old name stays
in help texts, or the code stops reading an environment variable while a Dockerfile still sets
it. For the project's own commands and its own prefixed environment variables, Glowfin also
reports a name that is still a word but that nothing defines any more. It needs a definite
definition at an earlier commit (a command registration, an environment read of the exact name)
and nothing in today's code that could possibly be one. These findings are `medium` at most,
since the word is still there and a person should look.

The history is how removed names are recognised, so check a full clone. In a shallow clone only
the fetched history is searched; outside a git checkout no names are reported. The report says
so in both cases.

### Values

Glowfin pairs names with documented defaults only where the docs are explicit:

- tables with a *Default* column (a *Value* column is not enough: it often holds an example);
- prose that ties a default to a name in code formatting: "`timeout` defaults to 30",
  "`timeout` (default: `30`)";
- definition lists, where a default belongs to the term being defined, not to other names in
  the line;
- settings in TOML, INI and YAML examples whose comment says they are the default;
- a local address next to one of the project's own commands, with no port option on the line,
  which documents that command's `--port` default.

It compares each one with what the code sets, reading only definitions that can't be an
unrelated assignment: class and struct fields, command-line flags (argparse, click, typer, Go's
`flag` package, pflag, cobra, kingpin, urfave/cli, clap, commander), environment reads with a
fallback, `DEFAULT_X` and `DefaultX` constants, keyword defaults of public functions, `ARG` and
`ENV` in Dockerfiles, `?=` in Makefiles, and keys in a Helm chart's `values.yaml` for docs inside
that chart.

Names match across spellings (`max_retries`, `maxRetries`, `--max-retries`) and values across
units (`30s` is `30`, `1m` is `60`). Definitions are narrowed to the docs' own sub-project (the
nearest folder with a `go.mod`, `package.json`, `pyproject.toml` and so on) and, when the docs'
headings name a class, to that class.

A value is reported as contradicted only when the code agrees with itself on one other value,
the code's value isn't an "unset" placeholder (`None`, `""`, `0`: the real default is then
computed elsewhere), and a one-word name is pinned down by a heading or a dotted path.

When the code doesn't settle a default, Glowfin compares the pages with each other: if one says
`request_timeout` defaults to 30 seconds and another says 60, one of them is wrong. The report shows
both places. It can't say which page is right, so these findings are `medium` confidence. Two pages
are compared only when they plainly mean the same setting. Glowfin says nothing about:

- flags, since two subcommands can share one;
- one-word names (`timeout`, `PORT`) and dotted paths, which many parts of a project have;
- a name the code sets a value for, or an environment variable that fills a settings field;
- a name that the code defines more than once;
- a name that no code file defines, given by pages in sibling folders, such as `docs/router/` and
  `docs/worker/` (environment variables of three words or more are still compared);
- a name with several values on one page, or with more than two values across the pages;
- a value for one case, such as "10 on the free plan";
- pages of one release, such as `docs/v1/`.

### Links

Following every link through the repository is not enough. A documentation site's routes, pages
generated at build time and build outputs are never in git, so a naive link check flags hundreds
of links that work. In the 16 repositories of the [benchmark below](#how-well-it-works), 1,296
of 7,420 relative links lead nowhere in the checkout, and 8 are broken. Glowfin reports a link
only when history vouches for it:

- **a file or folder**: the target existed at an earlier commit, a commit deleted or moved it,
  and no ignore file covers it now (it may be generated now). When git recorded the move, the
  report shows the new place;
- **a heading**: the page is there, none of its headings or explicit anchors gives that id, and
  an earlier version of the page had a heading that did. The report names the commit that
  renamed or removed it and, when one heading clearly took its place, suggests the new anchor.

Anchors are computed the way GitHub, Docusaurus, Hugo, VitePress and MkDocs compute them, and
explicit ids count too. Inside a documentation site (a folder with an MkDocs, mdBook, Hugo,
Jekyll, Docusaurus, VitePress, Astro or Sphinx configuration), only links that name a file are
followed: the rest are routes.

Broken file links are `high` confidence. Broken heading links are `medium`, because an anchor can
also come from something Glowfin doesn't read, such as a theme or a shortcode.

### Statements

What the first three checks can't settle goes to an LLM. Only concrete statements are asked
about: ones with a number, a name in code formatting or a quoted string. Each statement is shown
with the code it is about, cut to the lines around what it names:

- the definitions of the names it mentions (in the class it names, and the overload taking the
  types it gives);
- the code holding the exact text it names (a flag as the flag library declares it, a route's
  last segment), or most of the values it lists;
- where the code raises what the statement says is raised, and where the code fills in a
  setting a statement about defaults names;
- the code that search finds most related.

Code that uses a name comes before code that only mentions it in a message. Tests are left out
unless the documentation is about tests, and so is the code in the documentation's own folders
(site plugins, tables for the site, example projects). Several statements share one call.

A model's reading of prose is never hard evidence, so these findings are `medium` confidence.
The rest of the design is about keeping them right: see
[How the LLM check avoids false alarms](#how-the-llm-check-avoids-false-alarms).

## Which documentation is checked

Most false drift alarms come from text that was never meant to match today's code. Glowfin gives
every documentation file (`.md`, `.mdx`, `.rst`, `.adoc`) a role from its path and, for generated
files, from its first lines. It checks only the docs that describe the code as it is now:

| Role | Examples | Checked |
|---|---|---|
| Current | `README.md`, `docs/**` | Yes |
| Process | `CONTRIBUTING.md`, `SECURITY.md`, `RELEASING.md` | Names and links only; a removed name is `medium` at most |
| Agent instructions | `AGENTS.md`, `GEMINI.md`, the Claude Code file (CLAUDE.md), `.github/copilot-instructions.md`, `.github/instructions/**/*.instructions.md`, `.cursor/rules/*.md`, `.cursor/rules/*.mdc`, `.windsurf/rules/*.md`, `.windsurfrules`, `.clinerules` | Yes, and listed first in reports |
| Versioned | `versioned_docs/version-1.4/`, `docs/v1.2/`, `release-3.1.x/` | No |
| Translation | `docs/de/` beside `docs/en/`, `README.zh-CN.md` beside `README.md` | No |
| Design | `keps/`, `proposals/`, `rfcs/`, `adr/`, `ROADMAP.md` | No |
| History | `CHANGELOG.md`, `docs/migration/`, `UPGRADING.md` | No |
| Blog | `blog/`, `_posts/`, `announcements/` | No |
| Generated | a "DO NOT EDIT" marker, or a `README.md.gotmpl` beside it | No |
| Template | `.github/`, `templates/`, `cookiecutter/` | No |
| Fixture | `tests/`, `testdata/`, `fixtures/` | No |
| Vendored | `vendor/`, `third_party/`, `node_modules/` | No |
| Legal | `LICENSE`, `NOTICE`, `AUTHORS` | No |

Files matched by the ignore file (`.glowfinignore` by default) are left out as well. Guides for
contributors (coding guidelines, style guides, a `community/` section) set rules for new code
rather than describe the code there is, so the checks that need no LLM read them but the LLM
never does.

Reports say what was left out and why, so nothing is skipped silently: "Not checked, since they
aren't meant to describe the current code: 129 translations, 12 docs of older releases."

A repository can correct the classification in its own `.glowfin.toml`:

```toml
[drift]
exclude = ["docs/legacy/**"]                       # never check these
include = ["docs/proposals/accepted/**"]           # check these, whatever their path says
roles = { "site/content/en/archive/**" = "versioned" }
```

`exclude` is applied first, then `roles`, then `include`. The role names are the ones in the
table, in lower case (`current`, `process`, `agent`, `versioned`, `translation`, `design`, `history`,
`blog`, `generated`, `template`, `fixture`, `vendored`, `legal`). See
[Configuration](/docs/reference/configuration/#drift) for every `[drift]` key.

## Confidence

Every problem has a confidence level, decided by its evidence:

| Level | Web app | Means | Examples |
|---|---|---|---|
| `high` | Certain | Hard evidence | A name the project defined and a commit removed; a file that was deleted or moved; a default the code sets differently, in one place |
| `medium` | Likely | Strong evidence, but a person should look | A flag the docs don't tie to a program; an environment variable without the project's prefix; a name removed from process docs; a broken heading link; a default read from a function's keyword default or from several files; LLM verdicts |
| `low` | Possible | Weak evidence | A name the project only used (often another library's) |

Reports list `medium` and above by default and count the rest. `--ci` fails only on `high`, so a
gate never blocks a pull request on a judgment call. Both defaults can be changed per repository
with `min_confidence` and `fail_on` in `[drift]`, or per run with `--min-confidence` and
`--fail-on` (see [Choose what is listed and what fails](/docs/guides/drift-reports/#choose-what-is-listed-and-what-fails)).

## How the LLM check avoids false alarms

The statements check is set up for precision rather than coverage: a contradiction has to
survive several independent questions before it is reported.

**Choosing what to ask.** A large project's docs hold thousands of checkable-looking sentences,
and a run asks about a few dozen. Glowfin ranks statements without spending tokens: statements
that name this repository's functions, classes or modules (not another project's, such as a web
server's options or a framework's methods), or that sit under a heading or list item that does,
come first; then statements that state a value or a behaviour (a default, a limit, what something
returns or raises). Narration ("Here is an example:"), advice ("Use `x` instead") and history
("New in 2.0") count against a statement. The picks are spread over the documentation files, so
one long guide doesn't take the whole run.

**Asking the right question.** The question is "is this statement *incorrect*?", with the
verdict first and "unverifiable" allowed. Asking whether docs and code are consistent makes models
flag nearly everything. An "incorrect" verdict must cite the lines that show it, in the code
rather than its tests (a test checks its own example, not the one in the docs).

**A second look.** A narrower call reads the statement within its whole paragraph, since a later
sentence may limit it. It has to say what the statement claims, quote the code that settles it,
say what that code does and whether it runs in the case the statement is about. It also sees the
code that calls the cited lines (a caller may fall back to a default the cited function doesn't
set) and where a value those lines compute is used next. The finding is dropped when:

- the quote isn't in the code shown, or is only a comment or docstring (documentation too, and
  as likely to be out of date);
- the code is from another case than the one the statement is about;
- the contradiction rests only on what the code shown lacks (a router mounted without a prefix
  may set its own);
- the two sides say the same thing.

**The last look.** A final call asks the opposite question, "is this statement right?", with all
the code found for the statement, and is asked to consider defaults, callers, values set
elsewhere and loose wording. It is asked twice, with the code in both orders, and the finding
stands only if both answers say the statement is wrong and quote the code that rules it out.
Models lean towards agreeing with the question they are asked, and a small model's answer can
turn on which code it reads first.

**Stable verdicts.** Where the model takes a temperature, verdicts are asked for at temperature 0,
so the same evidence gets the same verdict. A reply that isn't valid JSON is read verdict by
verdict, and statements a reply leaves out are asked once more.

**Remembering verdicts.** Each verdict is kept with the code lines it was judged on. A later run
reuses it at no cost while the statement, its paragraph and those lines are unchanged, and spends
its LLM budget on statements no run has settled yet. Repeated runs therefore cover every
checkable statement, and each report carries every verdict known so far. An edit to a statement
or to the code it was judged on, or another model, makes it a new question.

## What it costs

Names, values and links cost nothing: no LLM, no models and no index. They take under 25 seconds
even on repositories with 30,000 documentation statements.

Only the statements check uses the LLM. On Glowfin's own documentation (402 statements) with
Gemini 3.5 Flash-Lite:

| Run | LLM tokens |
|---|---|
| Without the LLM (`--no-llm`) | 0 |
| First full run | about 40,000 |
| After editing a few files | 3,800 to 16,700 |
| Unchanged, once every statement has been checked | 0 |

`max_llm_statements` in `[drift]` (default 60) caps how many statements one run asks the LLM
about that no earlier run settled. Verdicts kept from earlier runs, and verdicts cached for the
same evidence, don't count. On a large project each run checks the next 60 until all are
checked, and the report says how many are left; after that, a run only asks about what changed.
`glowfin usage` shows the tokens spent per day and model.

If the LLM stops partway (a free-tier rate limit, for example), the findings so far are kept, the
verdicts so far are cached, and the next run finishes the rest. Without an LLM key, the checks
that need none still run and the report says why the rest didn't.

## How well it works

Four benchmarks measure the checks. The first three are in
[`tests/eval/`](https://github.com/glowfin-dev/Glowfin/tree/main/tests/eval); the last is run by
hand.

**Real repositories, no changes.** The checks that need no LLM run on 16 well-known projects in
Go, Python, Rust, Java, Ruby, JavaScript and C: kueue, cluster-api, argo-cd, prometheus, cobra,
fastapi, pydantic, flask, requests, uv, ripgrep, mdBook, vite, jekyll, gson and curl. Together
they have 2,517 documentation files and 159,730 statements. Every finding was checked by hand:

| Confidence | Findings | Real drift | Precision |
|---|---|---|---|
| High (fails CI) | 13 | 13 | 1.00 |
| Medium (listed) | 9 | 9 | 1.00 |
| Low (counted, hidden) | 25 | 7 | 0.28 |

So the default report on these 16 projects lists 22 problems, all of them real: functions,
files, flags and settings the docs still name after the code removed them, some for years, and
links to sections and folders that were renamed, removed or split. No repository takes more than
26 seconds.

**Planted changes.** In a copy of each of the same projects, six names the docs mention
(functions, types, flags, environment variables, files) are renamed in the code and committed,
and a few documented defaults are changed. All 96 renames are reported at medium confidence or
above, on the right lines, with the right new name suggested; 8 of the 9 changed defaults are
reported; and the changes add no other findings. A third kind renames only the definition of a
command or variable while its word stays in help texts, tests, scripts and Dockerfiles: 6 of 43
are reported. The rest are left alone on purpose, since something in the code could still define
them.

**Planted errors with an LLM.** Nine errors are planted in copies of Glowfin's own docs (changed
defaults, renamed environment variables, functions and commands, a deleted script, a changed
port), and a clean copy checks for false alarms. With Gemini 3.5 Flash-Lite the checks together
find all nine with no false alarms. With the weaker Gemini 3.1 Flash-Lite they find all nine
with one false alarm (two before the last look was added), at about 74,000 tokens for the first
run and none for an unchanged rerun.

**The LLM check on large projects.** On Flask, Gson, ripgrep and Prometheus, with Gemini 3.5
Flash-Lite and the default 60 statements per run, the code settles 91 of the 237 statements
asked about (41 of 160 when statements were picked by "has a number"). Two are reported as
contradicted, and both are real: ripgrep's FAQ lists four `--colors` types while the code has
had a fifth since 2025, and Prometheus' recording rules page says `promtool check rules` prints
the parsed rules, while it prints how many it found. Each project takes about 45,000 tokens and
100 seconds.

On twelve more projects, with the weaker Gemini 3.1 Flash-Lite, an earlier version of this check
reported 11 contradictions among 660 statements, and all 11 were wrong when checked by hand. Each
led to one of the rules in
[How the LLM check avoids false alarms](#how-the-llm-check-avoids-false-alarms). Run again on the
five projects that had them, it reported 2 contradictions among 299 statements, both wrong too.
With the changes they then led to, one is found to be correct and the other is dropped, while the
ripgrep and Prometheus errors are still reported.
