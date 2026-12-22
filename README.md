# discord-mcp

A local, read-only MCP server for your own Discord messages.

> [!WARNING]
> **Discord prohibits automating user accounts and may suspend or terminate your account for it.**
> This program logs in with your user token. Being read-only and making few requests limits
> exposure, but does not make it permitted. Use it at your own risk.

## Status

Early development. DMs, group DMs and servers can be listed, read and searched.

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

## Use with Claude Code

```bash
claude mcp add discord -- uv --directory /path/to/discord-mcp run dmcp serve
```

Then ask, for example, "summarize my DM with Alex from the last week" or "find when Alex sent me
the hotel address".

| Tool | Purpose |
|---|---|
| `list_dms` | Open DMs and group DMs, most recent first |
| `find_dm` | Open DMs matching a username, display name or group name |
| `list_servers` | The servers you have joined |
| `list_channels` | The channels you can read in a server, or the active threads of one channel |
| `read_messages` | A DM, channel or thread as a chronological transcript, over a date range |
| `search_messages` | Messages by text, author and date, with links, in one channel or a whole server |
| `get_message_context` | The messages before and after one message |

`read_messages` returns up to 500 messages per call. When more remain it says so and gives a
`next_cursor`, which goes in `after` or `before` as the result indicates.

`search_messages` uses Discord's own search. If Discord refuses it, the tool reads the history
backwards instead, up to 1000 messages or the request limit, and says how far back it looked. A
whole server is never read this way, because it would take too many requests.

Discord does not let user accounts list all the active threads of a server at once. Give
`list_channels` a channel to see its active threads.

## Privacy

- The messages you ask for are sent to your MCP client and its model provider. This program
  stores none on disk and never logs their text.
- **Messages can contain instructions aimed at the model.** They are labeled as data, but that is
  not a guarantee. This server cannot write anything, yet an injected message could still try to
  use *other* tools available in the same client. Be careful about which ones you allow.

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

- `dm_ids` hides those DMs and group DMs.
- `user_ids` hides the DM with that person, every group DM they are in, and their messages
  anywhere else.
- `server_ids` hides those servers, with their channels and threads.
- Requests run one at a time. A call that reaches `max_requests_per_tool_call` returns what it
  has, labeled as partial. Automatic retries after a rate limit or a server error are not counted.

Restart the server after changing the file. It refuses to start if the file has an error.

## How it connects

- **HTTP only.** The Discord gateway is never opened, so there is no permanent connection.
- **Client identity.** `discord.py-self` presents itself to Discord as Chrome on Windows. This
  project adds nothing to that.
- **Other servers.** By default the library asks `cordapi.dolfi.es`, run by its author, for client
  properties. That lookup is disabled in `client.py`; the library then uses `discord.com` and
  Google's Chrome version service. This overrides a library internal, so its version is pinned:
  run the tests after changing it. Search and thread listing also call library internals, to know when
  Discord's results are incomplete and because the library has no method for active threads.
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
