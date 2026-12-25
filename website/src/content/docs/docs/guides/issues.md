---
title: Find the code an issue is about
description: Turn a GitHub issue or a bug report into the places to read, in order, and the tests to run.
sidebar:
  order: 5
---

`glowfin issue` reads an issue and tells you where it lives in the code: where to start, the
places to read in order, the tests that call them, and anything the issue names that your
checkout doesn't have. It uses no LLM, so it costs no tokens.

## Locate an issue

Index the repository the issue is about, then run the command from its folder:

```sh
glowfin issue https://github.com/org/repo/issues/123
```

Other ways to give it the issue:

```sh
glowfin issue https://github.com/org/repo/pull/456                   # a pull request
glowfin issue "KeyError in parse_args when --config is empty"        # its text
glowfin issue - < bug-report.txt                                     # text from a file
glowfin issue https://github.com/org/repo/issues/123 --repo my-fork  # another indexed repository
```

When you give text, the first line is the title. Only GitHub issue and pull request links are
fetched, from github.com or a GitHub Enterprise host. For other trackers, paste the issue's text
or pipe it in with `-`. A shorthand such as `org/repo#123` is read as text, not as a link.

## Read the result

After the issue's title, the command prints up to four parts:

- **Start with**: the single best place to begin, with its file and line.
- **Reading path**: up to six places (`--steps` takes 1 to 12), each a function, method or class,
  in call order: callers before what they call. Under each, why it was chosen, for example "in
  the stack trace (app.py:88)", "the issue names `parse_args`", "linked in the issue
  (router.go:42)", "matches the issue's text" or "in config.py, which the issue names".
- **Tests**: up to six tests that call the places, the ones covering most places first, each with
  what it calls. Then up to four test files named after the places' files, such as
  `test_app.py`, `app_test.go`, `app.spec.ts` or `AppTest.java`.
- **Named in the issue but not in this checkout**: files and stack trace lines the issue mentions
  that this checkout doesn't have. That can mean the issue was written against another
  version: [index that version](/docs/guides/older-versions/) or check out the right branch.

If nothing in the repository matches, Glowfin says so. Try the issue's key terms with
`glowfin ask`, and check that you are in the right repository.

In terminals that support links, every location opens the file at that line in your editor.

## What it looks at

Glowfin reads the issue's title, its text and, for a fetched issue, its first 10 comments. It
looks for:

- **Stack traces** in Python, Java and Kotlin, Go, Rust, JavaScript and TypeScript, and Ruby.
  Each frame is matched to a file in this checkout and the definition at that line, or the
  function of that name when the line has moved since. The innermost frame in this repository
  counts most. Frames from installed packages and the standard library are skipped.
- **Names written as code**, such as `Flask.make_response` or `parse_args()`, that name a
  definition here, and the calls in the issue's code blocks.
- **Files it mentions**, and links to lines of this repository's code.
- **Its words**: a search with the title and opening text, with error messages looked up as exact
  text.
- **Your project's terms**: "KCP" counts as the code name it stands for. See
  [Teach Glowfin your project's terms](/docs/guides/glossary/).

Each candidate place adds up its signals, and the best ones become the reading path.

## Reading issues from GitHub

Glowfin fetches a link in one of two ways:

1. With the [GitHub CLI](https://cli.github.com) (`gh`) when it is installed. It uses your
   sign-in, so private repositories and GitHub Enterprise work. Run `gh auth login` once if you
   haven't.
2. Otherwise with GitHub's API, using the `GITHUB_TOKEN` or `GH_TOKEN` environment variable when
   one is set.

For a GitHub Enterprise server, sign in once with `gh auth login --hostname git.example.com`.
Without the GitHub CLI, set `GH_HOST` to the server and `GH_ENTERPRISE_TOKEN` to a token for it.
Glowfin sends a token from an environment variable only to github.com and to the server in
`GH_HOST`, never to another site a link names.

Without either, public issues still work within GitHub's limit for anonymous requests. If that
limit is used up, or the repository is private, Glowfin says which: set a token or paste the
issue's text instead.

The issue goes to GitHub's API and nowhere else. Nothing is sent to an LLM.

## Save it or use it in scripts

```sh
glowfin issue https://github.com/org/repo/issues/123 --out where.md
glowfin issue https://github.com/org/repo/issues/123 --json
```

The Markdown file links the issue, names where to start, lists the reading path with the reasons
and the tests. When the checkout has an `origin` remote on a web host, each location links to its
lines at the indexed commit, so the file can be pasted into the issue as it is.

The JSON has `repo`, `commit`, `issue`, `start`, `places` (each with `why` and a `score`),
`tests`, `test_files` and `missing`. The fields are described with the
[HTTP API](/docs/reference/http-api/#tours-and-diagrams), which returns the same.

## The same from other places

- On GitHub, comment `/glowfin where` on an issue and the
  [GitHub bot](/docs/guides/github-bot/) replies with the same reading path.
- Coding agents get it as the [`locate_issue`](/docs/reference/mcp-tools/#locate_issue) tool.
- Other programs can call `POST /api/repos/{id}/issue` on a running `glowfin serve`.

## How often it points at the right code

On 88 closed issues of 15 projects, the place it says to start is in a file that the fix changed
for 68% of the issues. Searching with the issue's title alone gets 53%. Treat the reading path
as a starting point: read the places, then ask follow-up questions about them with
`glowfin ask`. The benchmark is in
[`tests/eval/issue_eval.py`](https://github.com/glowfin-dev/Glowfin/blob/main/tests/eval/issue_eval.py).
