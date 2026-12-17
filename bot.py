
import os
import json
import asyncio
import logging
from datetime import datetime, timezone

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()

# ==============================
# CONFIGURATION
# ==============================

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
ROBLOX_API_KEY = os.getenv("ROBLOX_API_KEY")
UNIVERSE_ID = os.getenv("ROBLOX_UNIVERSE_ID")
FORUM_CHANNEL_ID = int(os.getenv("DISCORD_FORUM_CHANNEL_ID", "0"))
SYNC_INTERVAL = int(os.getenv("SYNC_INTERVAL", "60"))

MODERATOR_ROLE_IDS = {
    int(role.strip())
    for role in os.getenv("MODERATOR_ROLE_IDS", "").split(",")
    if role.strip().isdigit()
}

BASE_URL = (
    f"https://apis.roblox.com/cloud/v2/"
    f"universes/{UNIVERSE_ID}/user-restrictions"
)

STATE_FILE = "ban_state.json"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("RobloxModerationBot")


# ==============================
# BOT INITIALIZATION
# ==============================

intents = discord.Intents.default()

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)

session = None
sync_lock = asyncio.Lock()


# ==============================
# LOCAL STATE
# ==============================

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            return json.load(file)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(data):
    with open(STATE_FILE, "w", encoding="utf-8") as file:
        json.dump(data, file, indent=4)


ban_state = load_state()


# ==============================
# PERMISSIONS
# ==============================

def moderator_only():
    async def predicate(interaction: discord.Interaction):
        if interaction.guild is None:
            raise app_commands.CheckFailure(
                "This command can only be used in a server."
            )

        if interaction.user.guild_permissions.administrator:
            return True

        if not MODERATOR_ROLE_IDS:
            raise app_commands.CheckFailure(
                "No moderator roles are configured."
            )

        if any(
            role.id in MODERATOR_ROLE_IDS
            for role in interaction.user.roles
        ):
            return True

        raise app_commands.CheckFailure(
            "You don't have permission to use this command."
        )

    return app_commands.check(predicate)


# ==============================
# ROBLOX API
# ==============================

async def roblox_request(method, url, **kwargs):
    headers = kwargs.pop("headers", {})
    headers["x-api-key"] = ROBLOX_API_KEY
    headers["Content-Type"] = "application/json"

    async with session.request(
        method,
        url,
        headers=headers,
        **kwargs
    ) as response:

        body = await response.text()

        if response.status not in (200, 201):
            raise RuntimeError(
                f"Roblox API error {response.status}: {body}"
            )

        return json.loads(body) if body else {}


async def get_all_restrictions():
    """Retrieve every restriction, including inactive entries."""

    restrictions = []
    page_token = None

    while True:
        params = {"maxPageSize": 100}

        if page_token:
            params["pageToken"] = page_token

        result = await roblox_request(
            "GET",
            BASE_URL,
            params=params
        )

        restrictions.extend(
            result.get("userRestrictions", [])
        )

        page_token = result.get("nextPageToken")

        if not page_token:
            break

    return restrictions


async def get_player(user_id):
    async with session.get(
        f"https://users.roblox.com/v1/users/{user_id}"
    ) as response:
        if response.status != 200:
            raise RuntimeError(
                f"Roblox user lookup failed: {response.status}"
            )
        return await response.json()


async def get_user_restriction(user_id):
    return await roblox_request(
        "GET",
        f"{BASE_URL}/{user_id}"
    )


async def ban_player(user_id, duration, reason, private_reason):
    """Apply a Roblox universe-wide ban."""

    payload = {
        "gameJoinRestriction": {
            "active": True,
            "duration": duration,
            "displayReason": reason[:400],
            "privateReason": private_reason[:1000],
            "excludeAltAccounts": False
        }
    }

    return await roblox_request(
        "PATCH",
        f"{BASE_URL}/{user_id}",
        json=payload
    )


async def unban_player(user_id):
    """Remove a Roblox universe-wide ban."""

    payload = {
        "gameJoinRestriction": {
            "active": False
        }
    }

    return await roblox_request(
        "PATCH",
        f"{BASE_URL}/{user_id}",
        json=payload
    )


# ==============================
# DISCORD EMBEDS
# ==============================

def parse_date(value):
    if not value:
        return "Not available"

    try:
        return discord.utils.format_dt(
            datetime.fromisoformat(
                value.replace("Z", "+00:00")
            ),
            style="F"
        )
    except (ValueError, TypeError):
        return str(value)


def make_ban_embed(user, restriction, banned_by="Unknown"):
    user_id = user.get("id", "Unknown")
    username = user.get("name", "Unknown")
    display_name = user.get("displayName", username)

    restriction_data = restriction.get(
        "gameJoinRestriction", {}
    )

    embed = discord.Embed(
        title=f"🔨 Player Banned: {username}",
        color=discord.Color.red(),
        timestamp=datetime.now(timezone.utc)
    )

    embed.set_thumbnail(
        url=f"https://www.roblox.com/headshot-thumbnail/image"
            f"?userId={user_id}&width=150&height=150&format=png"
    )

    embed.add_field(
        name="Player",
        value=f"[{display_name} (@{username})]"
              f"(https://www.roblox.com/users/{user_id}/profile)",
        inline=False
    )

    embed.add_field(
        name="Roblox User ID",
        value=str(user_id),
        inline=True
    )

    embed.add_field(
        name="Date Banned",
        value=parse_date(
            restriction.get("createTime")
            or restriction.get("updateTime")
        ),
        inline=True
    )

    embed.add_field(
        name="Banned By",
        value=banned_by,
        inline=True
    )

    embed.add_field(
        name="Ban Duration",
        value=restriction_data.get(
            "duration", "Permanent / Not specified"
        ),
        inline=True
    )

    embed.add_field(
        name="Reason",
        value=restriction_data.get(
            "displayReason", "No reason provided"
        )[:1024],
        inline=False
    )

    embed.add_field(
        name="Private Reason",
        value=restriction_data.get(
            "privateReason", "Not available"
        )[:1024],
        inline=False
    )

    embed.add_field(
        name="Status",
        value="🔴 Currently Banned",
        inline=True
    )

    embed.set_footer(
        text="Roblox Moderation System"
    )

    return embed


# ==============================
# DISCORD FORUM MANAGEMENT
# ==============================

async def get_forum():
    channel = bot.get_channel(FORUM_CHANNEL_ID)

    if channel is None:
        channel = await bot.fetch_channel(FORUM_CHANNEL_ID)

    if not isinstance(channel, discord.ForumChannel):
        raise RuntimeError(
            "Configured channel must be a Discord Forum Channel."
        )

    return channel


async def create_ban_thread(user_id, restriction):
    forum = await get_forum()

    user = await get_player(user_id)

    embed = make_ban_embed(
        user,
        restriction
    )

    thread_name = (
        f"Ban - {user.get('name', user_id)} ({user_id})"
    )

    result = await forum.create_thread(
        name=thread_name[:100],
        embed=embed,
        reason="Automatic Roblox ban synchronization"
    )

    thread = result.thread

    ban_state[str(user_id)] = {
        "thread_id": thread.id,
        "active": True
    }

    save_state(ban_state)

    logger.info("Created ban thread for %s", user_id)


async def update_ban_thread(user_id, active):
    entry = ban_state.get(str(user_id))

    if not entry:
        return

    try:
        thread = await bot.fetch_channel(
            entry["thread_id"]
        )

        if active:
            await thread.send(
                "🔴 This player's ban is currently active again."
            )

            await thread.edit(
                archived=False,
                locked=False
            )

        else:
            await thread.send(
                "🟢 **Player Unbanned**\n"
                "This player's Roblox ban has been removed."
            )

            await thread.edit(
                archived=True,
                locked=False
            )

    except discord.NotFound:
        logger.warning(
            "Forum thread missing for user %s", user_id
        )

    entry["active"] = active
    save_state(ban_state)


# ==============================
# BAN LIST SYNCHRONIZATION
# ==============================

async def synchronize_bans():
    async with sync_lock:

        logger.info("Starting Roblox ban synchronization")

        restrictions = await get_all_restrictions()

        for restriction in restrictions:

            user_data = restriction.get("user", {})
            user_id = user_data.get("userId")

            if not user_id:
                continue

            user_id = str(user_id)

            restriction_data = restriction.get(
                "gameJoinRestriction", {}
            )

            active = restriction_data.get(
                "active", False
            )

            previous = ban_state.get(user_id)

            try:
                if active and not previous:
                    await create_ban_thread(
                        user_id,
                        restriction
                    )

                elif previous and previous.get("active") != active:
                    await update_ban_thread(
                        user_id,
                        active
                    )

            except Exception:
                logger.exception(
                    "Failed to synchronize user %s",
                    user_id
                )

        logger.info("Ban synchronization completed")


# ==============================
# AUTOMATIC SYNC
# ==============================

@tasks.loop(seconds=60)
async def ban_sync_loop():
    try:
        await synchronize_bans()
    except Exception:
        logger.exception("Ban sync failed")


@ban_sync_loop.before_loop
async def before_sync():
    await bot.wait_until_ready()


# ==============================
# DISCORD COMMANDS
# ==============================

@bot.tree.command(
    name="ban",
    description="Ban a Roblox player."
)
@app_commands.describe(
    user_id="Roblox User ID",
    duration="Ban duration, e.g. 3600s or 7d",
    reason="Reason shown to the player",
    private_reason="Internal moderation notes"
)
@moderator_only()
async def ban(
    interaction: discord.Interaction,
    user_id: str,
    duration: str,
    reason: str,
    private_reason: str
):

    await interaction.response.defer(ephemeral=True)

    if not user_id.isdigit() or int(user_id) <= 0:
        await interaction.followup.send(
            "Invalid Roblox User ID.",
            ephemeral=True
        )
        return

    try:
        result = await ban_player(
            user_id,
            duration,
            reason,
            private_reason
        )

        # Synchronize and create the corresponding discussion.
        restriction = result
        restriction.setdefault("user", {
            "userId": user_id
        })

        await synchronize_bans()

        await interaction.followup.send(
            f"Successfully submitted ban for Roblox User "
            f"`{user_id}`.",
            ephemeral=True
        )

    except Exception as error:
        logger.exception("Ban command failed")

        await interaction.followup.send(
            f"Failed to ban player: {error}",
            ephemeral=True
        )


@bot.tree.command(
    name="unban",
    description="Unban a Roblox player."
)
@app_commands.describe(
    user_id="Roblox User ID"
)
@moderator_only()
async def unban(
    interaction: discord.Interaction,
    user_id: str
):

    await interaction.response.defer(ephemeral=True)

    if not user_id.isdigit() or int(user_id) <= 0:
        await interaction.followup.send(
            "Invalid Roblox User ID.",
            ephemeral=True
        )
        return

    try:
        await unban_player(user_id)

        await synchronize_bans()

        await interaction.followup.send(
            f"Successfully unbanned Roblox User `{user_id}`.",
            ephemeral=True
        )

    except Exception as error:
        logger.exception("Unban command failed")

        await interaction.followup.send(
            f"Failed to unban player: {error}",
            ephemeral=True
        )


@bot.tree.command(
    name="baninfo",
    description="Check a Roblox player's ban information."
)
@app_commands.describe(
    user_id="Roblox User ID"
)
@moderator_only()
async def baninfo(
    interaction: discord.Interaction,
    user_id: str
):

    await interaction.response.defer(ephemeral=True)

    if not user_id.isdigit() or int(user_id) <= 0:
        await interaction.followup.send(
            "Invalid Roblox User ID.",
            ephemeral=True
        )
        return

    try:
        restriction = await get_user_restriction(user_id)
        user = await get_player(user_id)

        embed = make_ban_embed(user, restriction)

        await interaction.followup.send(
            embed=embed,
            ephemeral=True
        )

    except Exception as error:
        await interaction.followup.send(
            f"Failed to retrieve player information: {error}",
            ephemeral=True
        )


@bot.tree.command(
    name="syncbans",
    description="Manually synchronize the Roblox ban list."
)
@moderator_only()
async def syncbans(interaction: discord.Interaction):

    await interaction.response.defer(ephemeral=True)

    try:
        await synchronize_bans()

        await interaction.followup.send(
            "Roblox ban synchronization completed.",
            ephemeral=True
        )

    except Exception as error:
        await interaction.followup.send(
            f"Synchronization failed: {error}",
            ephemeral=True
        )


# ==============================
# ERROR HANDLING
# ==============================

@bot.tree.error
async def command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError
):

    message = "An unexpected error occurred."

    if isinstance(error, app_commands.CheckFailure):
        message = str(error)

    if interaction.response.is_done():
        await interaction.followup.send(
            message,
            ephemeral=True
        )
    else:
        await interaction.response.send_message(
            message,
            ephemeral=True
        )


# ==============================
# STARTUP
# ==============================

@bot.event
async def on_ready():
    logger.info("Logged in as %s", bot.user)

    if not getattr(bot, "commands_synced", False):
        await bot.tree.sync()
        bot.commands_synced = True
        logger.info("Discord slash commands synchronized.")

    if not ban_sync_loop.is_running():
        ban_sync_loop.change_interval(
            seconds=SYNC_INTERVAL
        )
        ban_sync_loop.start()


async def main():
    global session

    if not all([
        DISCORD_TOKEN,
        ROBLOX_API_KEY,
        UNIVERSE_ID,
        FORUM_CHANNEL_ID
    ]):
        raise RuntimeError(
            "Missing required environment configuration."
        )

    timeout = aiohttp.ClientTimeout(total=30)

    async with aiohttp.ClientSession(
        timeout=timeout
    ) as client:
        session = client

        async with bot:
            await bot.start(DISCORD_TOKEN)


if __name__ == "__main__":
    asyncio.run(main())

