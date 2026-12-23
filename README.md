# discord-mcp

A local, read-only MCP server for your own Discord messages.

> [!WARNING]
> **Discord prohibits automating user accounts and may suspend or terminate your account for it.**
> This program logs in with your user token. Being read-only and making few requests limits
> exposure, but does not make it permitted. Use it at your own risk.

It lets an MCP client such as Claude Code or Claude Desktop find, read and search your DMs and
servers, so you can ask things like "summarize my DM with Alex from the last week". It cannot send,
edit, delete or react to messages, or mark them as read.

## Setup

Requires [uv](https://docs.astral.sh/uv/), which installs the right Python version by itself.
Developed and tested on macOS only; see [Other systems](#other-systems).

```bash
git clone https://github.com/hightogether/discord-mcp.git
cd discord-mcp
uv sync
uv run dmcp auth set
uv run dmcp doctor
```

| Command | Purpose |
|---|---|
| `dmcp auth set` | Ask for the token with hidden input and store it in the system keychain |
| `dmcp auth clear` | Remove the token from the keychain |
| `dmcp doctor` | Check the config, keychain, stop and login, and print the username |
| `dmcp resume` | Allow requests again after a stop, once you have checked your account |
| `dmcp serve` | Run the MCP server over stdio |

Your token gives full access to your account. Never share it or pass it as an argument. This project
does not extract it from Discord or from a browser.

## Connect a client

Complete the setup first, until `dmcp doctor` prints your username. Replace `/path/to/discord-mcp`
with the full path of this folder.

### Claude Code

```bash
claude mcp add --scope user discord -- uv --directory /path/to/discord-mcp run dmcp serve
```

`--scope user` makes it available in every project. Leave it out to use it only in the current one.
Start a new session, where `/mcp` shows whether it is connected. To remove it, run
`claude mcp remove discord`.

### Claude Desktop

1. In the Claude menu of the menu bar, open **Settings…**, then **Developer**, then **Edit Config**.
2. Add `discord` to `mcpServers`, keeping any other server already there. For `command`, use the
   full path that `which uv` prints, because desktop apps may not find `uv` by name.

   ```json
   {
     "mcpServers": {
       "discord": {
         "command": "/opt/homebrew/bin/uv",
         "args": ["--directory", "/path/to/discord-mcp", "run", "dmcp", "serve"]
       }
     }
   }
   ```

3. Quit Claude Desktop completely and open it again.

## Tools

| Tool | Purpose |
|---|---|
| `list_dms` | Open DMs and group DMs, most recent first |
| `find_dm` | Open DMs matching a username, display name or group name |
| `list_servers` | The servers you have joined |
| `list_channels` | The channels you can read in a server, or the threads of one channel or forum |
| `read_messages` | A DM, channel or thread as a chronological transcript, over a date range |
| `search_messages` | Messages by text, author, date and other filters, with links, in one channel, a whole server or every DM |
| `recent_mentions` | Messages that mentioned you in the past week, in all servers or in one |
| `get_message_context` | The messages before and after one message |

`read_messages` returns up to 500 messages per call. When more remain it says so and gives a
`next_cursor`, which goes in `after` or `before` as the result indicates.

A result with messages has at most 40,000 characters. A longer one is cut between messages, labeled
as partial, and continues with its `next_cursor` without gaps or repeats. `get_message_context`
always keeps the message you ask about and leaves out the furthest ones. A single message above the
maximum is still shown. The reason is that Claude Code
[moves results to a file](https://code.claude.com/docs/en/mcp) on your disk above 25,000 tokens or
50,000 characters. These tools also declare their size to Claude Code, so that texts in languages
that take more tokens stay out of that file too.

Transcripts also show replies, edits, reactions, poll options and votes, attachment names, and the
title, address, author, description, fields and footer of embeds. Long embeds end in `shortened`
when something was cut; `get_message_context` shows in full those of the message you ask about.
Nothing extra is requested or downloaded for this. Discord leaves reactions out of search results; `get_message_context` shows
them.

Messages made with Discord's new components, which some bots use instead of embeds, may appear as
`[no readable content]`. `discord.py-self` 2.1.0 drops their text, so it cannot be shown.

`search_messages` needs a query or at least one filter, and every one given must match:

| Filter | Finds messages |
|---|---|
| `author_id` | Written by this user ID, or by `me` |
| `has` | With a `link`, `image`, `video`, `sound`, `file`, `embed` or `sticker` |
| `mentions` | That mention this user ID, or `me` |
| `pinned` | That are pinned (`true`) or not (`false`) |
| `attachment_extension` | With an attached file of this type, such as `pdf` |
| `after`, `before` | In this date range |

It uses Discord's own search. If Discord refuses it, the tool reads the history backwards instead,
up to 1000 messages or the request limit, and says how far back it looked. The same filters apply,
but what counts for `has` is decided by this program and could differ slightly from Discord. A
whole server is never read this way, because it would take too many requests.

Choose where to search with exactly one of `channel_id`, `server_id` and `all_dms`. With
`all_dms`, every DM and group DM is searched at once, and each result names its DM. Results from
DMs that the config hides, or that cannot be identified, are left out, but they can still count
towards the limit and the total that Discord reports. Discord leaves out messages from people you
have blocked. If it refuses this search, the tool says so and does not read each DM instead.

`recent_mentions` covers the past week only, because that is all Discord returns. Mentions of your
roles and of @everyone are included unless you leave them out with `include_roles` and
`include_everyone`. Naming the servers and channels takes a few extra requests; if they run out,
the result says which part is missing.

Discord does not let user accounts list all the active threads of a server at once. Give
`list_channels` a channel or forum to see its active threads, and set `include_archived` to see the
archived ones too, which are marked. Up to 100 of each are shown, the latest activity first, and the
result says when there may be more. Discord may leave out private threads you have not joined.

## Privacy

- The messages you ask for are sent to your MCP client and its model provider. This program
  stores none on disk and never logs their text. The only thing it saves is the
  [shared state](#shared-pace-and-stop), which has no messages, names, IDs or token.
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

To see only certain DMs and servers, add an `[allow]` section. It is not there by default:

```toml
[allow]
dm_ids = ["123456789012345678"]
server_ids = []
```

- In `[exclude]`, `dm_ids` hides those DMs and group DMs.
- `user_ids` hides the DM with that person, every group DM they are in, and their messages
  anywhere else.
- `server_ids` hides those servers, with their channels and threads.
- `[allow]` hides every DM and server that is not in its lists, from all tools. An empty or missing
  list allows none, so the example above shows one DM and no servers. `[exclude]` always wins: an
  excluded person's DM stays hidden even if it is listed here. Mentions whose DM or server cannot
  be identified are not shown.
- `list_dms` and `list_servers` give the IDs. Run them before adding `[allow]`.
- Requests run one at a time, among all the sessions that are open. A call that reaches `max_requests_per_tool_call` returns what it
  has, labeled as partial. Automatic retries after a rate limit or a server error are not counted.

Restart the server after changing the file. It refuses to start if the file has an error.

## How it connects

- **HTTP only.** The Discord gateway is never opened, so there is no permanent connection.
- **Client identity.** `discord.py-self` presents itself to Discord as Chrome on Windows. This
  project adds nothing to that.
- **Other servers.** By default the library asks `cordapi.dolfi.es`, run by its author, for client
  properties. That lookup is disabled in `client.py`; the library then uses `discord.com` and
  Google's Chrome version service. This overrides a library internal, so its version is pinned:
  run the tests after changing it. Search, mentions and thread listing also call library
  internals, to know when Discord's results are incomplete and because the library has no method
  for active threads.
- **Search across every DM.** This uses `POST /users/@me/messages/search/tabs`, the only request
  that is not a GET. It changes nothing. It is known from
  [unofficial documentation](https://docs.discord.food/resources/message#search-user-messages-by-tab).
  The library's `search_user` was not used, because
  the address it calls is not documented.

### Shared pace and stop

Every `dmcp` process of the same user, `doctor` included, takes turns: only one request runs at a
time among all of them, with the pause of `min_seconds_between_requests` after it. If a process
dies, the system releases its turn.

After a rejected token, a CAPTCHA or an account verification request, all requests stop, in the
sessions already open and in new ones. **Restarting does not change that.** To continue:

1. Open the official Discord app and solve anything it asks for.
2. Run `uv run dmcp resume` in a terminal and confirm. If the token was rejected, storing the current
   one with `dmcp auth set` is enough. That does not remove a stop for any other reason.

While the stop lasts, `dmcp doctor` reports it and does not contact Discord.

This is kept in a `state` folder that only your user can open: `~/Library/Application
Support/discord-mcp/state` on macOS. It has the time of the last request, and the reason and date of
the stop. If it cannot be read or written, no requests are made and the error says why.

### Other systems

Windows and Linux are untested. The turn uses the file locks of each system (`flock`, or
`msvcrt.locking` on Windows). On Windows the program cannot restrict the state folder by itself, so
it is only as private as your user's `AppData\Local`.

## Troubleshooting

Start with `uv run dmcp doctor`, which checks the config, the keychain and the login.

| Problem | What to do |
|---|---|
| `No token is stored` | Run `uv run dmcp auth set` in a terminal. |
| `Discord rejected the token` | The token is wrong or no longer valid. Check your account in the official app, store the current token with `dmcp auth set`, and start a new session. |
| `Discord asked for a CAPTCHA` or `to verify the account` | Stop using this program and check your account in the official app. Then run `dmcp resume`. Do not keep retrying. |
| `All requests are stopped` | See [Shared pace and stop](#shared-pace-and-stop). Restarting does not help. |
| `The shared state ... cannot be` read or written | Check the permissions of the folder it names and the free disk space. |
| `The shared state ... is damaged` | Check your account in the official app, then run `dmcp resume`, which creates it again. |
| `The stored token has changed` | That session still has the old token. Start a new one. |
| `Discord is limiting requests` | Wait before trying again. If it repeats, raise `min_seconds_between_requests`. |
| `The system keychain could not be read` | Unlock the keychain, and allow access if the system asks for it. |
| `Unknown setting` or `Cannot read ...config.toml` | Fix the config file. The server does not start until it is valid. |
| The client does not show the server | Run the exact command from its configuration in a terminal. It should wait silently; stop it with Ctrl+C. Check that the paths are complete. |
| Claude Desktop fails to connect | Look at `~/Library/Logs/Claude/mcp-server-discord.log`. |
| A DM is missing | Only open DMs are listed. Reopen it in Discord, and check `[exclude]` and `[allow]`. |
| A server is missing | Check `[exclude]` and `[allow]` in the config. |
| A channel is missing | Only channels you can read are listed. Threads appear when you give their channel. Channels of a type this program does not support are left out, and the result says how many. |
| A result is partial | The result says why. Continue with its `next_cursor`, narrow the dates, or raise `max_requests_per_tool_call`. |

Changes to the token or the config need a server restart: start a new Claude Code session, or quit
and reopen Claude Desktop.

## Development

```bash
uv run pytest
uv run mypy
uv run ruff check .
uv run ruff format --check .
```

Tests never contact Discord or touch the real keychain or shared state.
