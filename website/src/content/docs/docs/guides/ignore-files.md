---
title: Ignore files and folders
description: Keep vendored, generated and irrelevant files out of the index with .glowfinignore.
sidebar:
  order: 3
---

Glowfin decides which files to index before it reads any of them. Some files are always skipped.
A `.glowfinignore` file at the repository root skips more, and can bring back a folder that is
skipped by default.

## What is skipped without any setup

**Files git ignores.** In a git checkout, Glowfin takes its list of files from git: tracked files
plus untracked files that git doesn't ignore. So `.gitignore` files (nested ones too) and
`.git/info/exclude` apply, also when you index a subfolder of the checkout. If git refuses to read
the checkout, for example because another user owns it, Glowfin still applies these rules, and
leaves out tracked files that match them. Outside a git checkout, Glowfin walks the folder instead
and git's rules don't apply.

**Built-in patterns**, applied even when there is no `.glowfinignore`:

| Kind | Patterns |
|---|---|
| Version control and editors | `.git/`, `.idea/`, `.vscode/` |
| Dependencies, vendored code, virtual environments | `node_modules/`, `bower_components/`, `Pods/`, `vendor/`, `third_party/`, `.venv/`, `venv/`, `env/`, `ENV/`, `site-packages/`, `.tox/`, `.nox/` |
| Build output | `dist/`, `build/`, `target/`, `out/`, `.next/`, `.nuxt/`, `.svelte-kit/`, `DerivedData/`, `.gradle/`, `.dart_tool/`, `.bloop/`, `.metals/`, `.bsp/`, `.stack-work/`, `dist-newstyle/`, `zig-cache/`, `.zig-cache/`, `zig-out/`, `blib/`, `_build/`, `_opam/`, `*.egg-info/` |
| Caches | `__pycache__/`, `.mypy_cache/`, `.ruff_cache/`, `.pytest_cache/`, `.parcel-cache/`, `.turbo/`, `.terraform/` |
| Generated code | `*.generated.*`, `*.gen.go`, `*.pb.go`, `*.pb.cc`, `*.pb.h`, `*_pb2.py`, `*_pb2_grpc.py` |
| Minified and bundled files | `*.min.js`, `*.min.css`, `*.map` |
| Lock files | `*.lock`, `package-lock.json`, `npm-shrinkwrap.json`, `pnpm-lock.yaml`, `go.sum` |

The folder patterns match at any depth, so a source folder named `build/`, `out/` or `env/` is
skipped too. [Bring it back](#bring-back-a-skipped-folder) if it holds code you ask about.

**Files Glowfin doesn't index:**

- Files in formats it doesn't read, and code in languages left out of `[index] languages`. See
  [Supported languages](/docs/reference/languages/).
- Docs and configuration files, when `[index] include_docs = false`.
- Code files over 1 MB, docs and configuration files over 256 KB, JSON files over 32 KB and
  notebooks over 5 MB: at that size they are generated or data.
- Binary files.
- Minified or generated files: any file with a line over 2,000 characters (notebooks excepted).
- Symbolic links.

## Add a `.glowfinignore`

Create `.glowfinignore` at the root of the repository. It uses the same syntax as `.gitignore`:

```text
# Generated API clients
api/generated/
# Recorded fixtures and snapshots
testdata/
*.snap
# A service we don't work on
services/legacy-billing/
```

- A pattern without a slash, like `*.snap` or `testdata/`, matches at any depth.
- A pattern with a slash at the start or in the middle, like `api/generated/`, is relative to
  the repository root.
- A trailing slash matches folders only.
- `**` matches any number of folders, and `#` starts a comment.
- `!` brings back something an earlier pattern (or a built-in one) excluded.

Commit the file with the repository so everyone who indexes it gets the same index. Glowfin's own
[`.glowfinignore`](https://github.com/glowfin-dev/Glowfin/blob/main/.glowfinignore) is an
example.

Ignored documentation is also left out of [drift checks](/docs/concepts/drift/). To keep a
document indexed but exclude parts of it from drift checks, use the `glowfin-ignore` comments
described in [Drift reports](/docs/guides/drift-reports/).

## Bring back a skipped folder

Your patterns come after the built-in ones, so a `!` pattern can undo a default. For a Go project
whose `env/` package holds real code:

```text
!env/
```

The same works for a single file that a built-in pattern matches, such as a generated file you
do want indexed:

```text
!src/api/client.generated.ts
```

## Use another file name

To keep the patterns somewhere else, set `ignore_file` in
[`[index]`](/docs/reference/configuration/#index):

```toml
[index]
ignore_file = ".config/glowfinignore"
```

The path is relative to the repository root.

## Repositories with a `.repolensignore`

Glowfin was called RepoLens before version 0.2. A repository that still has only a
`.repolensignore` keeps working: Glowfin reads it when there is no `.glowfinignore` (and
`ignore_file` is left at its default). Rename it when convenient:

```sh
git mv .repolensignore .glowfinignore
```

## Apply the changes

Run `glowfin index` after editing `.glowfinignore`:

```sh
glowfin index
```

No full rebuild is needed. Files that are now ignored are removed from the index, and files that
are no longer ignored are added.

## Check what was indexed

- `glowfin status` shows how many files are indexed and in which languages.
- In the web app, the command bar (Ctrl K, or ⌘K on a Mac) finds indexed files as you type part
  of their path. A file it can't find isn't in the index.
- With `glowfin serve` running, `GET /api/repos/{id}/files?q=<words>` lists the indexed files
  whose path contains every word (20 by default, `limit` up to 100). `glowfin status` shows the
  repository's id:

  ```sh
  curl "http://localhost:8000/api/repos/$REPO_ID/files?q=generated&limit=100"
  ```

- Files skipped for their size, for being binary or for very long lines are logged at debug
  level. Files matched by an ignore pattern are skipped without a log line.

  ```sh
  glowfin --verbose index 2>&1 | grep Skipping
  ```
