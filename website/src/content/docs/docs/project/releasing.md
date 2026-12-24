---
title: Releases and versions
description: How Glowfin is versioned, how a release is made from changelog entries, and how fixes reach older versions.
sidebar:
  order: 40
---

Glowfin is released to [PyPI](https://pypi.org/project/glowfin/) as `glowfin`, with a
[GitHub release](https://github.com/glowfin-dev/Glowfin/releases) and a
[changelog](/docs/project/changelog/) entry for every version. Releases are made by
[Pilotfish](/docs/project/pilotfish/), the project's bot, from the changelog entries that pull
requests add.

## Version numbers

Versions follow [Semantic Versioning](https://semver.org/): `MAJOR.MINOR.PATCH`.

| Change | Before 1.0 | From 1.0 |
|---|---|---|
| Something users must change on their side (a removed option, a changed default that alters results, an incompatible index) | minor: 0.2.1 to 0.3.0 | major: 1.4.2 to 2.0.0 |
| A removed feature | minor | minor |
| A new feature, a changed or deprecated behaviour | patch: 0.2.1 to 0.2.2 | minor |
| A bug fix or security fix | patch | patch |

Glowfin is before 1.0, so any minor release may include breaking changes; the changelog lists
them first, under **Breaking changes**, with what to do. A version like `0.3.0rc1` is a release
candidate, published before `0.3.0` for testing; `pip install glowfin` skips it unless you ask
for it with `pip install --pre glowfin`.

The next version comes from the types of the changelog entries waiting for release. Before 1.0, a
breaking or removed entry raises the minor version, and everything else, new features included,
raises the patch version. From 1.0, breaking entries raise the major version, added, changed,
deprecated and removed ones the minor version, and fixed and security entries alone the patch
version. A maintainer can choose another version, for example to make a release candidate.

A release candidate leaves the entries in `changelog.d/`: once it's out, the release pull request
prepares the final version with the same entries (and any added since), so the final release
notes list everything. Comment `/release 0.3.0rc2` on it for another candidate instead. GitHub
marks candidates as pre-releases.

## How a release happens

1. **Every pull request with a user-facing change adds a changelog entry**, one small file in
   `changelog.d/` such as `123.fixed.md` (see [Contributing](/docs/project/contributing/)).
2. **Pilotfish keeps a release pull request open**, titled `chore(release): X.Y.Z`. Each time a
   change lands on `main`, it rebuilds it: the next version, the version in every file that holds
   it, the entries assembled into `CHANGELOG.md` (each linked to its issue) and removed from
   `changelog.d/`. CI runs on it like on any pull request.
3. **A maintainer merges it** when the release is due. Pilotfish tags the merge commit `vX.Y.Z`.
4. **The `Release` workflow** checks that the tag matches the version in `pyproject.toml`, builds
   the web app into the package, publishes it to PyPI with Trusted Publishing (no API token is
   stored anywhere) and signed build attestations, and makes the GitHub release, whose notes start with the changelog section.
5. **Pilotfish comments "Released in vX.Y.Z"** on every issue and pull request the release lists.

Maintainers steer the release pull request with comments on it:

| Command | What it does |
|---|---|
| `/release 0.3.0` | Prepare 0.3.0 instead of the computed version (also `0.3.0rc1`) |
| `/release refresh` | Rebuild it from `changelog.d/`, dropping any commits added by hand |
| `/release` (on any issue) | Rebuild it now |

To change the wording of the notes, edit the entries in `changelog.d/` with a pull request; the
release pull request picks the change up.

## Fixes for older versions

Fixes land on `main` first and ship in the next release. When a fix also matters to users of an
older minor version (security fixes always do), a maintainer comments `/backport 0.2` on the
merged pull request. Pilotfish then:

1. makes the `release/0.2` branch from the latest 0.2 tag, the first time;
2. copies the fix onto it with `git cherry-pick -x` (which records where it came from) and opens a
   pull request to `release/0.2`, or says how to do it by hand if the change doesn't apply
   cleanly;
3. once that is merged, keeps a release pull request for the next 0.2.x open, from the entries
   the backport carried.

Which versions receive security fixes is in the [Security policy](/docs/project/security/).
