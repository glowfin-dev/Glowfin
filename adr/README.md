# Architecture decision records

An architecture decision record (ADR) is a page that says what we decided, why, and what follows
from it. It lets anyone find out later why Glowfin works the way it does. Most changes don't need
one.

## When to write one

Write an ADR when a choice is hard to undo, or when several pull requests depend on it:

- how Glowfin is packaged, installed or released;
- adding or replacing a core part, such as the database, the model runtime or the web framework;
- a change that breaks existing commands, settings, APIs or indexes;
- a change to what leaves the user's machine, or to the threat model in
  [SECURITY.md](../SECURITY.md).

Don't write one for bug fixes, docs, refactoring, dependency updates, or features that don't break
anything. The issue and its pull request are enough for those.

Not sure? Ask on the issue. A maintainer decides whether it needs an ADR.

## How it works

1. **Start with an issue.** A maintainer labels it `needs-decision` and asks for an ADR. Nobody can
   claim the issue while it has that label.
2. **Propose.** Copy [the template](template.md) into a comment on the issue and fill it in. One
   page is enough. Anyone can write it, not only maintainers.
3. **Agree.** We discuss it on the issue, and the author updates the comment. It's accepted the way
   [GOVERNANCE.md](../GOVERNANCE.md#how-decisions-are-made) describes: no maintainer objects within
   3 working days. Code that depends on the decision waits until then.
4. **Record.** The author opens a pull request that adds the ADR to this folder as
   `<issue>-<short-title>.md`, with the issue number in four digits: `0026-light-install.md` for
   issue #26. Title it `docs(adr): <decision>` and write `Part of #<issue>` in the description. A
   maintainer adds the `no-issue` label, because the issue stays open. Merging the pull request
   makes the decision official.
5. **Build.** A maintainer turns the steps into sub-issues and removes `needs-decision`.
   Contributors claim the sub-issues with `/assign`.

If we decide against a proposal, a maintainer says why on the issue and closes it. No file is added.

## Changing a decision

Don't rewrite an accepted ADR, apart from typos and links. Write a new one for the new decision,
and in the same pull request set the old one's status to `superseded by` with a link to the new
one. Old ADRs are never deleted.
