A repository's own files can no longer decide who may use `glowfin serve`. `allowed_hosts` and
`allowed_origins` are read from your own `~/.glowfin/config.toml` only, and `GLOWFIN_API_TOKEN`
no longer from a `.env` file in the current folder: export it, or put it in
`~/.glowfin/credentials.env`. Docker Compose setups don't change.
