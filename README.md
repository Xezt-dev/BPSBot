# BPS Roblox Moderation Discord Bot

A Python Discord bot that connects to a Roblox experience through Roblox Open Cloud. It lets authorized Discord moderators manage Roblox game-join restrictions and keeps a Discord Forum channel synchronized with the restriction records.

## Features

- `/ban` — ban a Roblox user by User ID with a reason, private moderator notes, and an optional duration.
- `/unban` — remove a Roblox game-join restriction.
- `/baninfo` — view a user's Roblox restriction and the bot's saved moderation history.
- `/syncbans` — manually synchronize the Roblox restriction list with Discord.
- Automatic synchronization on a configurable interval (60 seconds by default).
- One Forum discussion per tracked Roblox user; the bot updates the existing discussion rather than intentionally creating a new one for every status change.
- SQLite storage in `moderation.db` for Forum thread IDs and moderation history.
- Human-readable ban durations.
- Unban history in the Forum embed, including timestamp, unban type, and actor when known.
- Database migrations add new tracking columns to an older `moderation.db` automatically.

## Requirements

- Python 3.11 or newer is recommended.
- A Discord application with a bot user, invited to your server.
- A Discord **Forum Channel** for moderation records.
- A Roblox Open Cloud API key with permission to read and write user restrictions for the target experience.
- The Roblox **Universe ID** (not a Place ID).

Install dependencies from the project directory:

```powershell
python -m pip install -U discord.py aiohttp python-dotenv
```

If you use a virtual environment:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -U discord.py aiohttp python-dotenv
```

## Configuration

Create a file named `.env` in the same directory as `bot.py`:

```env
DISCORD_TOKEN=YOUR_DISCORD_BOT_TOKEN
ROBLOX_API_KEY=YOUR_ROBLOX_OPEN_CLOUD_API_KEY
ROBLOX_UNIVERSE_ID=YOUR_ROBLOX_UNIVERSE_ID
DISCORD_FORUM_CHANNEL_ID=YOUR_DISCORD_FORUM_CHANNEL_ID
MODERATOR_ROLE_IDS=123456789012345678,234567890123456789
SYNC_INTERVAL=60
```

### Environment variables

| Variable | Description |
|---|---|
| `DISCORD_TOKEN` | Bot token from the Discord Developer Portal. Do not use the Application ID or Public Key. |
| `ROBLOX_API_KEY` | Roblox Open Cloud API key. |
| `ROBLOX_UNIVERSE_ID` | Universe ID of the Roblox experience being moderated. |
| `DISCORD_FORUM_CHANNEL_ID` | ID of the Discord Forum Channel where ban discussions are created. |
| `MODERATOR_ROLE_IDS` | Comma-separated Discord role IDs allowed to use moderator commands. Optional if server administrators are the only moderators. |
| `SYNC_INTERVAL` | Automatic synchronization interval in seconds. Defaults to `60`. |

Keep `.env` private. Never commit it to GitHub or paste its contents into support chats.

## API key permissions

Create or configure a Roblox Open Cloud API key for the correct experience/universe. It needs the user-restriction permissions required by the bot:

- Read user restrictions.
- Write/update user restrictions.

Use the least access necessary and restrict the key to the intended universe where possible.

## Discord setup

Invite the bot with these OAuth2 scopes:

- `bot`
- `applications.commands`

The bot needs access to the selected Forum Channel. Grant the permissions required to view the channel, create and send Forum posts, send messages in threads, read message history, embed links, and manage/archive threads. Exact permissions may depend on your server configuration.

Moderator access is granted to:
- Server members with the Discord Administrator permission.
- Members who have at least one role ID listed in `MODERATOR_ROLE_IDS`.

## Running the bot

From the directory containing `bot.py` and `.env`:

```powershell
python bot.py
```

Stop it with `Ctrl+C` in the terminal. The bot must remain running for automatic synchronization to continue.

## Slash commands

### `/ban`

Bans a Roblox user.

| Parameter | Description |
|---|---|
| `user_id` | Roblox User ID |
| `reason` | Reason shown to the player |
| `private_reason` | Internal moderation notes |
| `duration` | Duration such as `30m`, `12h`, `7d`, `32d`, `2w`, `1y`, or `permanent` |

Examples of supported duration formats:

- `30m` — 30 minutes
- `12h` — 12 hours
- `7d` — 7 days
- `32d` — 32 days
- `2w` — 2 weeks
- `1y` — 1 year
- `permanent` — no expiration

The bot converts shorthand durations into the seconds format expected by the Roblox Open Cloud API.

### `/unban`

Removes a Roblox user's game-join restriction using their Roblox User ID. When this command is used, the bot records the Discord moderator as the unban actor and marks the event as a manual unban.

### `/baninfo`

Looks up the Roblox user and restriction record. If the bot has a saved database entry, it also displays the locally tracked unban history.

### `/syncbans`

Immediately runs a synchronization pass instead of waiting for the next automatic cycle.

## Forum discussion and unban tracking

The bot stores a Roblox user's Forum thread ID in `moderation.db` so it can update the existing discussion.

When a previously active restriction becomes inactive, the bot records the unban event and updates the Forum post/embed with:
- Unbanned status.
- Unban timestamp.
- Unban type.
- Unbanned-by information, when known.

Unban classification:

- **Manual** — the `/unban` command in this bot was used. The Discord moderator is recorded.
- **Duration Expired** — the saved restriction expiration time has passed. The scheduled expiration time is used as the unban timestamp.
- **Manual (External)** — the bot detected that the restriction became inactive, but it was not initiated through this bot and did not match the saved expiration time. The actual actor cannot reliably be identified from the restriction listing alone.

The automatic sync interval means externally changed restrictions are detected on the next successful sync, not necessarily at the exact moment they change. A duration-expired event uses the calculated scheduled expiry time when that information is available.

## Data and backups

The bot creates `moderation.db` automatically. It contains the Roblox User IDs, Forum thread IDs, active state, expiration information, and tracked ban/unban history.

Back up `moderation.db` periodically, especially before replacing bot files or moving the project. Do not delete it when updating the bot, or its saved thread mappings and moderation history will be lost.

Recommended `.gitignore`:

```gitignore
.venv/
.env
__pycache__/
*.py[cod]
moderation.db
moderation.db-wal
moderation.db-shm
```

## Troubleshooting

### `DISCORD_TOKEN` or another setting is missing

Confirm `.env` is in the same folder as `bot.py`, and that the variable names match the example exactly. Do not add spaces around the variable names.

### Roblox API returns 401 or 403

Check that the API key is valid, has the required user-restriction permissions, and is scoped to the correct universe.

### Roblox API returns 400 for a duration

Use the supported shorthand values (`30m`, `12h`, `7d`, `32d`, `2w`, `1y`, or `permanent`). The bot should convert these to seconds before sending the API request.

### Slash commands do not appear

Make sure the bot was invited with the `applications.commands` scope and has successfully logged in. Restart the bot and check its terminal for command synchronization errors.

### Forum discussions are not created or updated

Verify that `DISCORD_FORUM_CHANNEL_ID` is the ID of an actual Forum Channel and that the bot has the required channel/thread permissions.

### The bot is offline

The bot only runs while the Python process is running. For continuous operation, run it on a computer or server that stays online.

## Security notes

- Never share your Discord bot token or Roblox API key.
- Do not commit `.env` or `moderation.db` to a public repository.
- If a token or API key is exposed, revoke and regenerate it.
- Only give moderator role IDs to trusted staff.
