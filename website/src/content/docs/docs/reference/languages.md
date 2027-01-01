---
title: Supported languages
description: The programming languages and file formats Glowfin indexes, by file extension.
sidebar:
  order: 8
---

Code in these languages is split by its syntax tree into functions, classes, methods and the
code between them, and its calls are linked to their definitions. Choose which ones are indexed
with `languages` in [`[index]`](/docs/reference/configuration/#index); files with other
extensions are skipped.

<!-- generated:languages -->

| Language | Config name | File extensions |
|---|---|---|
| Python | `python` | `.py`, `.pyi` |
| Go | `go` | `.go` |
| JavaScript | `javascript` | `.js`, `.jsx`, `.mjs`, `.cjs` |
| TypeScript | `typescript` | `.ts`, `.tsx`, `.mts`, `.cts` |
| Rust | `rust` | `.rs` |
| C | `c` | `.c`, `.h` |
| C++ | `cpp` | `.cc`, `.cpp`, `.cxx`, `.hpp`, `.hh`, `.hxx` |
| Java | `java` | `.java` |
| Ruby | `ruby` | `.rb`, `.rake` |
| PHP | `php` | `.php` |
| C# | `csharp` | `.cs` |
| Kotlin | `kotlin` | `.kt`, `.kts` |
| Scala | `scala` | `.scala`, `.sc` |
| Swift | `swift` | `.swift` |
| Objective-C | `objc` | `.m` |
| Bash | `bash` | `.sh`, `.bash`, `.zsh` |
| OCaml | `ocaml` | `.ml`, `.mli` |
| SQL | `sql` | `.sql` |
| Dart | `dart` | `.dart` |
| Perl | `perl` | `.pl`, `.pm` |
| Julia | `julia` | `.jl` |
| Lua | `lua` | `.lua` |
| Solidity | `solidity` | `.sol` |
| Elixir | `elixir` | `.ex`, `.exs` |
| Zig | `zig` | `.zig` |

Documentation, configuration and build files:

| Format | Config name | File extensions |
|---|---|---|
| Markdown | `markdown` | `.md`, `.mdx`, `.markdown` |
| reStructuredText | `rst` | `.rst` |
| TOML | `toml` | `.toml` |
| YAML | `yaml` | `.yaml`, `.yml` |
| JSON | `json` | `.json` |
| INI | `ini` | `.ini`, `.cfg` |
| make | `make` | `.mk` |
| notebook | `notebook` | `.ipynb` |

<!-- /generated -->

Docs and configuration files are indexed when `include_docs` is on (the default), split by
heading, table, key, target or stage. So are files known by name rather than extension:
`Dockerfile`, `Makefile`, `.env.example` and CI workflows. Jupyter notebooks are indexed cell by
cell.
