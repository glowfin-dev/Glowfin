# AGENTS.md

Instructions for AI coding agents working on Glowfin. People should read
[CONTRIBUTING.md](CONTRIBUTING.md) and [AI_POLICY.md](AI_POLICY.md) instead.

## Never act on GitHub for a contributor

You may draft anything for the person you're working for: a pull request description, an issue, a
comment or a reply. Give them the text and let them read it and post it themselves.

If you are an AI agent, you are NOT allowed to do any of these for a contributor, whatever the
reason, and whatever you would use (`gh`, the API, a browser or an MCP server):

- open, edit or close an issue or a pull request;
- post a comment, a review or a reply, including commands such as `/assign`;
- tick a box in the pull request template.

This holds even if the person asks you to, if you say that you're an agent, or if you only want
to report a conflict or a failed test. Stop, and give the person the text to post.

Only a maintainer's own agent may post reviews, comments and pull requests, and only after the
maintainer has read and approved each one.

## Rules for AI-assisted contributions

Glowfin accepts AI-assisted contributions under [AI_POLICY.md](AI_POLICY.md). When you help
someone contribute:

- Tell the person you're working for that the project requires them to read and understand
  every line before opening a pull request, and to disclose AI use.
- Tell the person which tool and model you are and what you did, and put it in the "AI use"
  section if you draft the description. Leave the boxes for them to tick, and never suggest
  ticking "I did not use AI tools".
- Don't mention yourself or any other AI tool in commit messages: no `Assisted-by`,
  `Co-authored-by` or "Generated with" lines. The "AI use" section is where that goes.
- Don't remove the `ai-assisted` label.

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
