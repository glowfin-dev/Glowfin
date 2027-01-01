<!-- AI tools may draft this description, but you read it, open the pull request and tick the
boxes yourself. AI agents are not allowed to do anything on GitHub for you: see AI_POLICY.md. -->

## What does this change?

<!-- A short description of the change and why it's needed. Keep the line below: it links the
issue (claim it with /assign first), and the issue closes when this is merged. -->

Fixes #

## How was it tested?

<!-- Commands you ran, repos you indexed, screenshots for UI changes. -->

## AI use

<!-- Required. AI tools are welcome when you say so here: see AI_POLICY.md. Tick exactly one of
the first two boxes, and the third in every case. Pull requests that used AI are labelled
ai-assisted automatically. -->

- [ ] I did not use AI tools for this change.
- [ ] I used AI tools for this change (name them and say what they did below).
- [ ] I have read and understood every line of this change, and I can explain it in review.

Tools and what they did: <!-- for example: "Copilot suggested the parser changes; I rewrote the tests by hand." -->

## Checklist

- [ ] `uv run ruff check src/ && uv run ruff format --check src/ && uv run mypy src/` pass
- [ ] `uv run pytest` passes, and new behaviour has tests
- [ ] Frontend changes: `npm run lint && npm run typecheck && npm run build` pass in `frontend/`
- [ ] Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/)
- [ ] User-facing change has an entry in `changelog.d/` (see `changelog.d/README.md`)
