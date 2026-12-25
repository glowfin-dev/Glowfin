The MCP tool `read_code` no longer reads files that `.gitignore` or `.glowfinignore` hides, such
as a local `.env` with real keys. Coding agents got them, and so did the agent's model provider.
