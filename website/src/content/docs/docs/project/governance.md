---
title: Governance
description: Who decides what, how decisions are made, and how contributors become reviewers and maintainers.
sidebar:
  order: 12
editUrl: https://github.com/glowfin-dev/Glowfin/edit/main/GOVERNANCE.md
---

<!-- Copied from GOVERNANCE.md by scripts/gen_docs.py; edit that file instead. -->

Glowfin is an open source project run in the open by its maintainers. This page says who decides
what, how decisions are made, and how contributors take on more of the project.

## Roles

- **Users** run Glowfin. Bug reports, questions and ideas from users shape the project.
- **Contributors** open issues, answer questions, review, write code or improve the docs. Anyone
  can be one; [CONTRIBUTING.md](/docs/project/contributing/) explains how.
- **Reviewers** are contributors trusted to review code. They start the tests with `/test` and
  give `/lgtm` on pull requests (see [Review and merging](/docs/project/contributing/#review-and-merging))
  without needing write access, and are listed under `[review] reviewers` in
  `.github/pilotfish.toml`.
- **Maintainers** have write access. They triage issues, approve and merge pull requests, cut
  releases, handle security reports and Code of Conduct reports, and set the project's direction.

## Maintainers

| Maintainer | Since |
|---|---|
| [Sumanth D](https://github.com/sumanthd032), who started Glowfin | 2026 |
| [Shreesha001](https://github.com/Shreesha001) | 2026 |

Both are code owners of the repository, so every pull request asks both for a review.

## How decisions are made

- **Everyday changes** are decided in pull requests: `/lgtm` from two people other than the
  author (one for a maintainer's own pull request) and `/approve` from one maintainer.
- **Larger changes** (new features, changes to the CLI, configuration or HTTP API, new
  dependencies, anything breaking) start as an issue. While the approach is open the issue is
  labelled `needs-decision`, and nobody can claim it.
- **Choices that are hard to undo** (packaging, core dependencies, breaking changes) also get an
  architecture decision record: a page with the reasons, kept in `adr/`.
  [adr/README.md](https://github.com/glowfin-dev/Glowfin/blob/main/adr/README.md) says when one is needed and how it works.
- **Lazy consensus:** a proposal with no objection from a maintainer within 3 working days goes
  ahead. An objection must say why and, where possible, what would resolve it.
- **When maintainers disagree** they discuss it on the issue. If they still can't agree, the
  maintainers vote and the majority decides; on a tie, nothing changes.
- **Security reports** are handled privately by the maintainers, as [SECURITY.md](/docs/project/security/)
  describes.
- **Code of Conduct reports** are handled by the maintainers, as
  [CODE_OF_CONDUCT.md](https://github.com/glowfin-dev/Glowfin/blob/main/CODE_OF_CONDUCT.md) describes. A maintainer involved in a report steps
  aside from deciding it.

Other decisions and their reasons are written down in the issue or pull request they belong to, so
anyone can follow them later.

## Becoming a reviewer

A contributor who has had at least five pull requests merged, and has shown good judgement in
reviews and discussions, can be nominated by any maintainer, or can ask a maintainer to nominate
them. The nomination is a pull request adding them to `[review] reviewers`; it is merged after
3 working days if no maintainer objects.

## Becoming a maintainer

A reviewer who has been active for at least three months, and whose reviews and contributions
show they understand the codebase and the project's direction, can be nominated by a maintainer.
All current maintainers must agree. New maintainers get write access, membership of the
glowfin-dev organisation and a line in the table above.

## Stepping down

Maintainers and reviewers can step down at any time; a pull request moving them out of the lists
is enough. Someone inactive for six months is asked whether they want to stay; without an answer
within a month they step down, and they are welcome back through the same steps later.

## Changing this document

Changes to this document are made by pull request and need the approval of every maintainer.
