
import os
import asyncio
import sqlite3
import logging

from datetime import datetime, timezone

import aiohttp
import discord

from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv


# ==========================================
# CONFIGURATION
# ==========================================

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
ROBLOX_API_KEY = os.getenv("ROBLOX_API_KEY")
UNIVERSE_ID = os.getenv("ROBLOX_UNIVERSE_ID")

FORUM_CHANNEL_ID = int(
    os.getenv("DISCORD_FORUM_CHANNEL_ID", "0")
)

SYNC_INTERVAL = int(os.getenv("SYNC_INTERVAL", "60"))

MODERATOR_ROLE_IDS = {
    int(role.strip())
    for role in os.getenv("MODERATOR_ROLE_IDS", "").split(",")
    if role.strip().isdigit()
}

ROBLOX_BASE_URL = (
    f"https://apis.roblox.com/cloud/v2/"
    f"universes/{UNIVERSE_ID}/user-restrictions"
)

DATABASE = "moderation.db"


# ==========================================
# LOGGING
# ==========================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)

logger = logging.getLogger("RobloxModerationBot")


# ==========================================
# SQLITE DATABASE
# ==========================================

def get_connection():
    connection = sqlite3.connect(DATABASE)
    connection.row_factory = sqlite3.Row
    return connection


def initialize_database():
    with get_connection() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS bans (
                user_id TEXT PRIMARY KEY,
                thread_id TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                first_detected TEXT,
                last_synced TEXT
            )
        """)

    logger.info("SQLite database initialized.")


def get_ban(user_id):
    with get_connection() as db:
        return db.execute(
            "SELECT * FROM bans WHERE user_id = ?",
            (str(user_id),)
        ).fetchone()


def save_ban(user_id, thread_id=None, active=True):
    now = datetime.now(timezone.utc).isoformat()

    with get_connection() as db:
        db.execute("""
            INSERT INTO bans (
                user_id,
                thread_id,
                active,
                first_detected,
                last_synced
            )
            VALUES (?, ?, ?, ?, ?)

            ON CONFLICT(user_id) DO UPDATE SET
                thread_id = COALESCE(
                    excluded.thread_id,
                    bans.thread_id
                ),
                active = excluded.active,
                last_synced = excluded.last_synced
        """, (
            str(user_id),
            str(thread_id) if thread_id else None,
            int(active),
            now,
            now
        ))


def get_all_bans():
    with get_connection() as db:
        return db.execute(
            "SELECT * FROM bans"
        ).fetchall()


def delete_ban(user_id):
    with get_connection() as db:
        db.execute(
            "DELETE FROM bans WHERE user_id = ?",
            (str(user_id),)
        )


# ==========================================
# BOT INITIALIZATION
# ==========================================

intents = discord.Intents.default()

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)

session = None
sync_lock = asyncio.Lock()


# ==========================================
# MODERATOR PERMISSIONS
# ==========================================

def moderator_only():
    async def predicate(interaction):

        if interaction.guild is None:
            raise app_commands.CheckFailure(
                "This command can only be used in a server."
            )

        if interaction.user.guild_permissions.administrator:
            return True

        if any(
            role.id in MODERATOR_ROLE_IDS
            for role in interaction.user.roles
        ):
            return True

        raise app_commands.CheckFailure(
            "You don't have permission to use this command."
        )

    return app_commands.check(predicate)


# ==========================================
# ROBLOX API REQUESTS
# ==========================================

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

        if body:
            return await response.json()

        return {}


async def get_all_restrictions():

    restrictions = []
    page_token = None

    while True:

        params = {
            "maxPageSize": 100
        }

        if page_token:
            params["pageToken"] = page_token

        result = await roblox_request(
            "GET",
            ROBLOX_BASE_URL,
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
        f"{ROBLOX_BASE_URL}/{user_id}"
    )


async def ban_player(
    user_id,
    duration,
    reason,
    private_reason
):

    payload = {
        "gameJoinRestriction": {
            "active": True,
            "displayReason": reason[:400],
            "privateReason": private_reason[:1000],
            "excludeAltAccounts": False
        }
    }

    if duration:
        payload["gameJoinRestriction"]["duration"] = duration

    return await roblox_request(
        "PATCH",
        f"{ROBLOX_BASE_URL}/{user_id}",
        json=payload
    )


async def unban_player(user_id):

    payload = {
        "gameJoinRestriction": {
            "active": False
        }
    }

    return await roblox_request(
        "PATCH",
        f"{ROBLOX_BASE_URL}/{user_id}",
        json=payload
    )


# ==========================================
# DATE FORMATTING
# ==========================================

def parse_date(value):

    if not value:
        return "Not available"

    try:
        date = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        return discord.utils.format_dt(
            date,
            style="F"
        )

    except (ValueError, TypeError):
        return str(value)


# ==========================================
# DISCORD EMBEDS
# ==========================================

def make_ban_embed(
    user,
    restriction,
    banned_by="Unknown"
):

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

    if str(user_id).isdigit():

        embed.set_thumbnail(
            url=(
                "https://www.roblox.com/headshot-thumbnail/image"
                f"?userId={user_id}&width=150&height=150&format=png"
            )
        )

    embed.add_field(
        name="Player",
        value=(
            f"[{display_name} (@{username})]"
            f"(https://www.roblox.com/users/{user_id}/profile)"
        ),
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
        value=(
            restriction_data.get(
                "displayReason", "No reason provided"
            )[:1024]
        ),
        inline=False
    )

    embed.add_field(
        name="Private Reason",
        value=(
            restriction_data.get(
                "privateReason", "Not available"
            )[:1024]
        ),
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


# ==========================================
# DISCORD FORUM MANAGEMENT
# ==========================================

async def get_forum():

    channel = bot.get_channel(FORUM_CHANNEL_ID)

    if channel is None:
        channel = await bot.fetch_channel(
            FORUM_CHANNEL_ID
        )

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

    username = user.get("name", str(user_id))

    result = await forum.create_thread(
        name=f"Ban - {username} ({user_id})"[:100],
        embed=embed,
        reason="Automatic Roblox ban synchronization"
    )

    thread = result.thread

    # SAVE THREAD TO SQLITE
    save_ban(
        user_id=user_id,
        thread_id=thread.id,
        active=True
    )

    logger.info(
        "Created discussion for Roblox user %s",
        user_id
    )


async def update_ban_thread(user_id, active):

    entry = get_ban(user_id)

    if not entry or not entry["thread_id"]:
        return

    try:

        thread = await bot.fetch_channel(
            int(entry["thread_id"])
        )

        if active:

            await thread.edit(
                archived=False,
                locked=False
            )

            await thread.send(
                "🔴 **Ban Reinstated**\n"
                "This player's Roblox ban is active again."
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
            "Forum thread missing for user %s",
            user_id
        )

    # UPDATE SQLITE
    save_ban(
        user_id=user_id,
        active=active
    )


# ==========================================
# BAN SYNCHRONIZATION
# ==========================================

async def synchronize_bans():

    async with sync_lock:

        logger.info("Starting Roblox ban synchronization.")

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

            # GET EXISTING DATABASE RECORD
            previous = get_ban(user_id)

            try:

                # NEW BAN
                if active and not previous:

                    await create_ban_thread(
                        user_id,
                        restriction
                    )

                # EXISTING BAN CHANGED STATUS
                elif (
                    previous
                    and bool(previous["active"]) != active
                ):

                    await update_ban_thread(
                        user_id,
                        active
                    )

                # EXISTING BAN STILL ACTIVE
                elif active and previous:

                    save_ban(
                        user_id=user_id,
                        active=True
                    )

            except Exception:

                logger.exception(
                    "Failed to synchronize user %s",
                    user_id
                )

        logger.info("Roblox ban synchronization completed.")


# ==========================================
# AUTOMATIC SYNCHRONIZATION
# ==========================================

@tasks.loop(seconds=60)
async def ban_sync_loop():

    try:
        await synchronize_bans()

    except Exception:
        logger.exception("Automatic synchronization failed.")


@ban_sync_loop.before_loop
async def before_sync():

    await bot.wait_until_ready()


# ==========================================
# /BAN COMMAND
# ==========================================

@bot.tree.command(
    name="ban",
    description="Ban a Roblox player."
)
@app_commands.describe(
    user_id="Roblox User ID",
    duration="Ban duration in Roblox API format, or leave empty for permanent",
    reason="Reason shown to the player",
    private_reason="Internal moderation notes"
)
@moderator_only()
async def ban(
    interaction: discord.Interaction,
    user_id: str,
    reason: str,
    private_reason: str,
    duration: str = ""
):

    await interaction.response.defer(
        ephemeral=True
    )

    if not user_id.isdigit() or int(user_id) <= 0:

        await interaction.followup.send(
            "Invalid Roblox User ID.",
            ephemeral=True
        )

        return

    try:

        await ban_player(
            user_id,
            duration,
            reason,
            private_reason
        )

        await synchronize_bans()

        await interaction.followup.send(
            f"Successfully submitted ban for Roblox user `{user_id}`.",
            ephemeral=True
        )

    except Exception as error:

        logger.exception("Ban command failed.")

        await interaction.followup.send(
            f"Failed to ban player: {error}",
            ephemeral=True
        )


# ==========================================
# /UNBAN COMMAND
# ==========================================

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

    await interaction.response.defer(
        ephemeral=True
    )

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
            f"Successfully unbanned Roblox user `{user_id}`.",
            ephemeral=True
        )

    except Exception as error:

        logger.exception("Unban command failed.")

        await interaction.followup.send(
            f"Failed to unban player: {error}",
            ephemeral=True
        )


# ==========================================
# /BANINFO COMMAND
# ==========================================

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

    await interaction.response.defer(
        ephemeral=True
    )

    if not user_id.isdigit() or int(user_id) <= 0:

        await interaction.followup.send(
            "Invalid Roblox User ID.",
            ephemeral=True
        )

        return

    try:

        restriction = await get_user_restriction(
            user_id
        )

        user = await get_player(user_id)

        embed = make_ban_embed(
            user,
            restriction
        )

        await interaction.followup.send(
            embed=embed,
            ephemeral=True
        )

    except Exception as error:

        logger.exception("Baninfo command failed.")

        await interaction.followup.send(
            f"Failed to retrieve information: {error}",
            ephemeral=True
        )


# ==========================================
# /SYNCBANS COMMAND
# ==========================================

@bot.tree.command(
    name="syncbans",
    description="Manually synchronize the Roblox ban list."
)
@moderator_only()
async def syncbans(
    interaction: discord.Interaction
):

    await interaction.response.defer(
        ephemeral=True
    )

    try:

        await synchronize_bans()

        await interaction.followup.send(
            "Roblox ban synchronization completed.",
            ephemeral=True
        )

    except Exception as error:

        logger.exception("Manual synchronization failed.")

        await interaction.followup.send(
            f"Synchronization failed: {error}",
            ephemeral=True
        )


# ==========================================
# ERROR HANDLING
# ==========================================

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


# ==========================================
# BOT STARTUP
# ==========================================

@bot.event
async def on_ready():

    logger.info(
        "Logged in as %s",
        bot.user
    )

    if not getattr(bot, "commands_synced", False):

        await bot.tree.sync()

        bot.commands_synced = True

        logger.info("Slash commands synchronized.")

    if not ban_sync_loop.is_running():

        ban_sync_loop.change_interval(
            seconds=SYNC_INTERVAL
        )

        ban_sync_loop.start()


# ==========================================
# MAIN
# ==========================================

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

    # CREATE SQLITE DATABASE
    initialize_database()

    timeout = aiohttp.ClientTimeout(
        total=30
    )

    async with aiohttp.ClientSession(
        timeout=timeout
    ) as client:

        session = client

        async with bot:

            await bot.start(
                DISCORD_TOKEN
            )


if __name__ == "__main__":

    asyncio.run(main())
