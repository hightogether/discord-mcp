# discord-mcp

A local, read-only MCP server for your own Discord messages.

> [!WARNING]
> **Discord prohibits automating user accounts and may suspend or terminate your account for it.**
> This program logs in with your user token. Being read-only and making few requests limits
> exposure, but does not make it permitted. Use it at your own risk.

## Status

Early development. Login works; the server starts but has no tools yet.

## Setup

Requires [uv](https://docs.astral.sh/uv/), which installs the right Python version by itself.

```bash
uv sync
uv run dmcp auth set
uv run dmcp doctor
```

| Command | Purpose |
|---|---|
| `dmcp auth set` | Ask for the token with hidden input and store it in the system keychain |
| `dmcp auth clear` | Remove the token from the keychain |
| `dmcp doctor` | Check the config, keychain and login, and print the username |
| `dmcp serve` | Run the MCP server over stdio |

Your token gives full access to your account. Never share it or pass it as an argument.

## Configuration

Optional. `dmcp doctor` prints where the file goes. These are the defaults:

```toml
[exclude]
dm_ids = []
server_ids = []
user_ids = []

[limits]
min_seconds_between_requests = 1.0
max_requests_per_tool_call = 10
```

The file is validated, but exclusions and limits take effect only once the reading tools exist.

## How it connects

- **HTTP only.** The Discord gateway is never opened, so there is no permanent connection.
- **Client identity.** `discord.py-self` presents itself to Discord as Chrome on Windows. This
  project adds nothing to that.
- **Other servers.** By default the library asks `cordapi.dolfi.es`, run by its author, for client
  properties. That lookup is disabled in `client.py`; the library then uses `discord.com` and
  Google's Chrome version service. This overrides a library internal, so its version is pinned:
  run the tests after changing it.
- **Stopping.** After a rejected token, a CAPTCHA or an account verification request, no further
  requests are made until restart.

## Development

```bash
uv run pytest
uv run mypy
uv run ruff check .
uv run ruff format --check .
```

Tests never contact Discord or touch the real keychain.
