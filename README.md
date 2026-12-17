
# Roblox Discord Moderation Bot

A Discord bot that synchronizes Roblox Open Cloud user restrictions with a Discord forum channel.

## Features

- Automatic Roblox ban synchronization
- Individual Discord discussion threads for banned players
- Roblox profile links
- Ban dates, duration, and reasons
- Discord ban and unban commands
- Manual synchronization command
- Moderator role permissions
- Persistent local synchronization state

## Installation

1. Install Python 3.10 or newer.
2. Clone this repository.
3. Install dependencies:

   pip install -r requirements.txt

4. Rename `.env.example` to `.env`.
5. Configure your Discord bot token.
6. Configure your Roblox Open Cloud API key.
7. Enter your Roblox Universe ID.
8. Enter your Discord forum channel ID.
9. Run:

   python bot.py

## Discord Setup

Create a Discord Forum Channel for moderation logs.

Enable the following bot permissions:

- View Channels
- Send Messages
- Create Public Threads
- Send Messages in Threads
- Manage Threads
- Embed Links
- Read Message History

## Roblox Setup

Create an Open Cloud API key with:

- universe.user-restriction:read
- universe.user-restriction:write

Restrict the key to your intended experience.

## Commands

/ban
/unban
/baninfo
/syncbans

## Security

Never commit your `.env` file or expose your Roblox API key.

