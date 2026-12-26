---
title: Pilotfish, the project bot
description: "The bot that looks after the Glowfin repository: claiming issues, the pull request check, releases, daily housekeeping, and every command it answers."
sidebar:
  order: 15
---

Pilotfish is the bot that looks after the Glowfin repository: it keeps track of who works on
which issue, checks every pull request, prepares releases and does the daily housekeeping. Like a
pilot fish swimming alongside a bigger fish, it isn't part of Glowfin itself; the
[GitHub bot](/docs/guides/github-bot/) that answers `/glowfin` commands is a Glowfin feature you
can use on your own repositories.

Pilotfish runs on GitHub Actions from the code on `main` (`.github/pilotfish/`, settings in
`.github/pilotfish.toml`) and never runs code from a pull request.

## Commands

Write a command on a line of its own in an issue or pull request comment. Pilotfish reacts with
👍 when it worked, or 😕 with a reply saying why not.

| Command | Who | What it does |
|---|---|---|
| `/assign` (or `/claim`) | anyone | Take this issue |
| `/unassign` (or `/unclaim`) | anyone | Give this issue back |
| `/assign @user`, `/unassign @user` | maintainers | Assign or unassign someone else (GitHub only assigns people outside the organisation once they have commented on the issue) |
| `/label name`, `/remove-label name` | maintainers | Add or remove labels; separate several with commas |
| `/close`, `/reopen` | the author, maintainers | Close or reopen; `/close not planned` for an issue that won't be done |
| `/duplicate #12` | maintainers | Close as a duplicate of #12 |
| `/retest` | the author, maintainers, reviewers | Run a pull request's failed checks again |
| `/update` | the author, maintainers | Bring a pull request's branch up to date with its base |
| `/test` (or `/ok-to-test`) | maintainers and reviewers | Run CI on a contributor's latest commit ([Tests](#tests)) |
| `/lgtm`, `/lgtm cancel` | maintainers and reviewers, not the author | The code looks right ([Review and merging](#review-and-merging)) |
| `/approve`, `/approve cancel` | maintainers | The change is wanted |
| `/hold`, `/unhold` | the author, maintainers, reviewers | Stop Pilotfish merging, or let it go ahead |
| `/merge` | maintainers | `/lgtm` and `/approve` in one; merges once the checks pass |
| `/backport 0.2` | maintainers | Copy a merged pull request to the 0.2 release branch |
| `/release`, `/release 0.3.0`, `/release refresh` | maintainers | Prepare the release pull request ([Releases and versions](/docs/project/releasing/)) |
| `/glowfin where`, `/glowfin ask`, `/glowfin check` | anyone for `where`, maintainers for the others | Answers from the code, by Glowfin's [GitHub bot](/docs/guides/github-bot/) |
| `/help` | anyone | The commands you may use |

Commands inside code blocks or quotes are ignored, and so are comments from bots.

## Claiming an issue

Comment `/assign` on an issue to work on it. Pilotfish assigns it to you unless:

- someone already holds it;
- you hold two open issues already;
- it's labelled `good first issue` and you hold another `good first issue` already (one at a
  time, so others can start too);
- it's labelled `needs-decision`: the approach isn't agreed yet, so discuss it on the issue first;
- you've taken three issues in the last 24 hours, finished ones included.

When an issue is assigned to a contributor, Glowfin's own bot replies with where the issue lives
in the code and which tests cover it, as a place to start.

A claim stays yours while there's activity. With no update from you for 7 days (a comment, or an
open pull request of yours that links the issue), Pilotfish asks how it's going; with no answer 3
days after that, it unassigns you so others can pick the issue up. You can claim it again if it's
still free.

## The pull request check

Every pull request gets the **Pilotfish / pull request** check. A contributor's also gets one
comment, which says that all is in order and what happens next, or lists what to fix. It is
updated as you push or edit the description. The check looks at:

- **Title:** a [Conventional Commit](https://www.conventionalcommits.org/) such as
  `fix(drift): skip vendored folders`, since it becomes the commit message on `main`.
- **Linked issue:** contributors say which issue they fix with `Fixes #12`. The issue must not be
  assigned to someone else. A maintainer can add the `no-issue` label for a small fix with no
  issue.
- **Changelog entry:** `feat`, `fix` and `perf` pull requests, and breaking ones, add an entry in
  `changelog.d/`. A maintainer can add the `skip-changelog` label when none is needed.
- **AI use:** the section of the pull request template is filled in, as the
  [AI policy](https://github.com/glowfin-dev/Glowfin/blob/main/AI_POLICY.md) asks. Pull requests
  that used AI tools are labelled `ai-assisted`.
- **An explanation:** someone who opens several pull requests in a day explains the big
  AI-assisted ones (`size/L` and up, from the second one in 24 hours on) in a comment, in their
  own words and without AI: what was wrong, how the change fixes it and what they checked. The
  pull request is labelled `needs-info` until they do, and their comment runs the check again.
  Once a maintainer or reviewer has reviewed it, it's no longer asked for.

It labels the pull request by area (`area/drift`, `area/website`, ...) and size, counted in
changed lines outside lock files and generated pages: `size/XS` under 10, `size/S` under 50,
`size/M` under 200, `size/L` under 500 and `size/XL` above. On a first pull request to Glowfin,
the comment also welcomes its author and links the guides.

## Whose turn it is

A contributor's pull request carries one of two labels:

- **`waiting-for-author`** after a review by a maintainer or reviewer, and while the tests or the
  pull request check fail or the branch has conflicts.
- **`needs-review`** when a maintainer or reviewer is next: it's new, or its author has pushed
  since the last review. Pilotfish then asks whoever reviewed it to look again.

An answer in a comment takes `waiting-for-author` off. GitHub doesn't tell Pilotfish when someone
reviews a pull request from a fork, so the label can take up to an hour to follow a review.

## How many pull requests at once

One person can open **2 pull requests in any 4 hours, and 3 in any 24 hours**, so that people
have time to understand what they send, each one gets a proper review, and there's room for
everyone. Drafts count, and so do pull requests that are
merged or closed by now.

Pilotfish closes a pull request over the limit, labels it `rate-limited` and says when there's
room again. Comment `/reopen` after that, and it opens it again. You can push to the branch in the
meantime, but don't force-push or delete it: GitHub can't reopen a pull request after that.

Maintainers have no limit, and can comment `/reopen` to let someone's pull request in early. The
numbers are under `[pace]` in `.github/pilotfish.toml`.

## Tests

CI doesn't start by itself on pull requests from people outside the organisation: GitHub holds
the runs (the repository's Actions setting "Require approval for all external contributors")
until a maintainer or reviewer has looked at the changes and comments **`/test`**, which approves
them. The runs are ordinary pull request runs: the contributor's code gets a read-only token and no
secrets. Each new push is held again, so new code is always looked at before it runs. Pull
requests from maintainers, and from Dependabot and Pilotfish, run CI straight away.

GitHub sometimes doesn't show a run it holds, and then Pilotfish can't start it. `/test` says so
for the workflows under `[review] workflows`. If a second `/test` doesn't help, close and reopen
the pull request, which makes new runs and keeps every `/lgtm`, and comment `/test` once more.

A `/test`, `/lgtm` or `/merge` doesn't count for commits that were pushed after the comment was
written, and a reviewer can't use `/test` on their own pull request.

When tests fail, Pilotfish tells the author which ones, with a link to each log. `/retest` reruns
checks that failed on code that already ran; it needs no new `/test`.

After an update from `main` alone ("Update branch" or `/update`), the tests start by themselves if
they ran before.

## Review and merging

Two different yeses, as in Kubernetes:

- **`/lgtm`** ("looks good to me") is about the code: someone read this exact change and found it
  right. Maintainers and the people listed under `[review] reviewers` give it, never the pull
  request's author. A contributor's pull request needs it from two people; one is enough for a
  maintainer's own, and for those by Dependabot and Pilotfish. New commits clear it, since they
  haven't been reviewed. An update from `main` alone keeps it: Pilotfish checks with git that
  nothing else came in, so a merge with conflicts solved by hand counts as new code. After the
  first `/lgtm` it asks the others under `[review] ask` for the next, and after new commits those
  whose `/lgtm` was cleared.
- **`/approve`** is about the project: a maintainer says the change is wanted. It stays when new
  commits arrive.
- **Another base branch** clears both, since the same commits then bring in something else.

Pilotfish squash-merges the pull request, at the commit that was reviewed, as soon as it has
its `/lgtm`s and one `/approve`, nobody has put it on `/hold`, no maintainer's GitHub review still
requests changes, and every check on its latest commit has passed (including the ones under
`[review] required_checks`, so it can't merge before CI has started). If the checks are still
running, it merges when they finish. The commit message keeps the contributor's words and
co-authors, without the lines AI tools add about themselves (see the
[AI policy](https://github.com/glowfin-dev/Glowfin/blob/main/AI_POLICY.md)).

If you requested changes in a GitHub review, your own `/lgtm` (or `/merge`) later dismisses that
review, so it doesn't block the merge. Someone else's request stays until they take it back.

A maintainer reviewing someone else's pull request can comment **`/merge`**: that's their `/lgtm`
and `/approve` at once; a contributor's still needs the second `/lgtm`. CI that hasn't run blocks the merge, so for a contributor's pull request the
usual comment is `/test` and `/merge` on two lines: CI runs, and Pilotfish merges when it passes. A maintainer's own pull request still needs a `/lgtm` from someone else.

The **Pilotfish / review** status shows what's missing ("Waiting for /lgtm (1 of 2) and /approve"). With
that status required by the branch rules, the merge button stays locked until the review is
done, too. Labels (`lgtm`, `approved`, `hold`) mirror the state for filtering; Pilotfish keeps
the real record in its own review comment, so adding a label by hand changes nothing.

## After the merge

Someone's first merged pull request gets a thank-you with where to go next, unless a maintainer has
commented there already. The text is `first_merge_text` in `.github/pilotfish.toml`.

## Every hour

Pilotfish looks at the open pull requests for what GitHub doesn't tell it about:

- it tells the author when the branch gets conflicts with `main`, and says when they're fixed;
- it brings the labels above up to date;
- it merges a pull request that only waited for a maintainer to approve in a GitHub review.

## Every day

- **Quiet pull requests:** the author gets one reminder after a week of `waiting-for-author`.
  Pilotfish never closes a pull request for being quiet.
- **Quiet claims** get the reminder, and later the unassignment, described above.
- **Issues labelled `needs-info`** are closed after 14 days without an answer from their author;
  the label comes off as soon as the author comments, and an answer after the issue closed
  reopens it.
- **The maintainer dashboard**, an issue Pilotfish keeps up to date, lists the issues and pull
  requests waiting on a maintainer for 2 days or more, the claimed issues and their state, the
  next release and open backports.
