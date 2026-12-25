# notices-mcp

A self-hosted MCP server that lets an MCP client read the notices on a university portal without receiving the portal credentials.

This project is under development and cannot be used yet.

## Development

Requires [uv](https://docs.astral.sh/uv/). It installs the right Python version.

```
uv sync
uv run pytest
uv run ruff check
uv run pyright
```

Tests never contact a real portal.
