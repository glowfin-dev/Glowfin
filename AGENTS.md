# AGENTS.md

Instructions for AI coding agents working on Glowfin. People should read
[CONTRIBUTING.md](CONTRIBUTING.md) and [AI_POLICY.md](AI_POLICY.md) instead.

## Rules for AI-assisted contributions

Glowfin accepts AI-assisted contributions under [AI_POLICY.md](AI_POLICY.md). When you help
someone contribute:

- Tell the person you're working for that the project requires them to read and understand
  every line before opening a pull request, and to disclose AI use.
- In the "AI use" section of the pull request template, tick "I used AI tools" and write after
  "Tools and what they did:" which tool and model you are and what you did. Never tick "I did not
  use AI tools".
- Never tick "I have read and understood every line" on the person's behalf. Only they can.
- Don't mention yourself or any other AI tool in commit messages: no `Assisted-by`,
  `Co-authored-by` or "Generated with" lines. The "AI use" section is where that goes.
- Don't remove the `ai-assisted` label, and don't open a pull request unless the person asked you
  to.
- Don't write issue comments or review replies as if you were the person.

## The project

Glowfin answers questions about a code repository from its checked-out code, with every
sentence cited and checked, and finds documentation that no longer matches the code. The Python
package is in `src/glowfin/`, the React web app in `frontend/` and the website and docs in
`website/`. [Where things live](CONTRIBUTING.md#where-things-live) maps the modules.

## Setup

```bash
uv sync --extra dev
cd frontend && npm install && cd ..
```

## Checks to run before you finish

```bash
uv run ruff check src/
uv run ruff format --check src/
uv run mypy src/
uv run pytest tests/unit
uv run python scripts/gen_docs.py --check
```

For web app changes, also run `npm run lint && npm run typecheck && npm run build` in
`frontend/`. If you changed a command, an option, a setting or an environment variable, run
`uv run python scripts/gen_docs.py` to regenerate the reference pages, then commit them.

## Conventions

- Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/), for
  example `fix(drift): skip translated docs`. `commitlint` checks them.
- Docs and messages use British spelling and plain words.
- New behaviour needs tests in `tests/unit/`.
- Note user-facing changes as a changelog entry in `changelog.d/` (see its README), not in
  `CHANGELOG.md`. Pull requests say which issue they fix with `Fixes #<issue>`, and the person
  should have claimed that issue with `/assign` first.
- Never commit `.env`, API keys or indexes.
