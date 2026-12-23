# Changelog entries

Each pull request with a change users will notice adds one file here: a sentence or two for
users, in Markdown, saying what changed for them. Pilotfish, the project's bot, puts the entries
into `CHANGELOG.md` when it prepares a release, linking each to its issue, and removes the files.

Name the file `<issue>.<type>.md`, for example `123.fixed.md`:

| Type | For | Before 1.0 | From 1.0 |
|---|---|---|---|
| `breaking` | changes that need users to change something | minor | major |
| `added` | new features | patch | minor |
| `changed` | changes in how existing features work | patch | minor |
| `deprecated` | features that will be removed | patch | minor |
| `removed` | features removed | minor | minor |
| `fixed` | bug fixes | patch | patch |
| `security` | fixes for vulnerabilities | patch | patch |

The last columns say which part of the version the next release raises (0.2.1 becomes 0.3.0 for
minor, 0.2.2 for patch).

- No issue? Use `+` and a short name instead of the number: `+typo.fixed.md`.
- Two entries for one issue? Add a number: `123.fixed.md` and `123.fixed.2.md`.
- Write for users, in the past tense or as a statement of what works now: "`glowfin index`
  skips vendored folders." rather than "Fix the walker".

`feat`, `fix` and `perf` pull requests, and any marked breaking with `!`, need an entry; the
pull request check says so if one is missing. A maintainer adds the `skip-changelog` label when
none is needed.
