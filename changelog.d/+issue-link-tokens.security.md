`glowfin issue`, the web app and the MCP tool `locate_issue` send a GitHub token only to github.com and to
the GitHub Enterprise server you name in `GH_HOST`. Before, a link to another site that looked like a
GitHub issue could get the token in `GITHUB_TOKEN` or `GH_TOKEN` (without the GitHub CLI) or in
`GH_ENTERPRISE_TOKEN` (with it). If you opened such a link, replace the token. For an Enterprise server
without the GitHub CLI, now set `GH_HOST` and `GH_ENTERPRISE_TOKEN`.
