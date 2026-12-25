A repository's own `.glowfin.toml` or `.env` can no longer send your API key and code to a server
you didn't choose. Glowfin stops with an explanation when these files set `base_url` or
`OLLAMA_BASE_URL`, until you allow the address with
`glowfin config set allowed_endpoints <url>`. Addresses on your own computer still work without
it. If your project shares a server this way, each person allows it once; in CI, set
`GLOWFIN_LLM_BASE_URL` or the action's `llm-base-url` input.
