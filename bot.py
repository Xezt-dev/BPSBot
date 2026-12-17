import os
import asyncio
import inspect
import sqlite3
import logging
from datetime import datetime, timezone, timedelta

# Compatibility shim for Python versions where this alias was removed.
if not hasattr(asyncio, "iscoroutinefunction"):
    asyncio.iscoroutinefunction = inspect.iscoroutinefunction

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
FORUM_CHANNEL_ID = int(os.getenv("DISCORD_FORUM_CHANNEL_ID", "0"))
SYNC_INTERVAL = int(os.getenv("SYNC_INTERVAL", "60"))
MODERATOR_ROLE_IDS = {
    int(role.strip())
    for role in os.getenv("MODERATOR_ROLE_IDS", "").split(",")
    if role.strip().isdigit()
}

ROBLOX_BASE_URL = (
    f"https://apis.roblox.com/cloud/v2/universes/{UNIVERSE_ID}/user-restrictions"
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
# DATE / DURATION HELPERS
# ==========================================

def utc_now():
    return datetime.now(timezone.utc)


def parse_datetime(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def parse_duration_seconds(value):
    """Accept Roblox durations such as 2764800s and simple values such as 32d."""
    if value is None or value == "":
        return None

    raw = str(value).strip().lower()
    if raw in {"perm", "permanent", "forever"}:
        return None

    units = {
        "s": 1,
        "m": 60,
        "h": 3600,
        "d": 86400,
        "w": 604800,
        "y": 31536000,
    }

    try:
        if raw[-1] in units:
            amount = float(raw[:-1])
            seconds = int(amount * units[raw[-1]])
        else:
            seconds = int(float(raw))
        if seconds <= 0:
            raise ValueError
        return seconds
    except (ValueError, IndexError):
        raise ValueError("Invalid duration. Use 30m, 12h, 7d, 2w, 1y, or permanent.")


def parse_ban_duration(value):
    seconds = parse_duration_seconds(value)
    return "" if seconds is None else f"{seconds}s"


def format_duration(value):
    seconds = parse_duration_seconds(value)
    if seconds is None:
        return "Permanent"

    units = [
        ("year", 31536000),
        ("month", 2592000),
        ("week", 604800),
        ("day", 86400),
        ("hour", 3600),
        ("minute", 60),
        ("second", 1),
    ]
    parts = []
    for name, unit_seconds in units:
        amount, seconds = divmod(seconds, unit_seconds)
        if amount:
            parts.append(f"{amount} {name}{'' if amount == 1 else 's'}")
    return ", ".join(parts) if parts else "Permanent"


def calculate_expiration(restriction_data):
    start = parse_datetime(restriction_data.get("startTime"))
    duration = parse_duration_seconds(restriction_data.get("duration"))
    if start is None or duration is None:
        return None
    return (start + timedelta(seconds=duration)).isoformat()


def discord_time(value):
    parsed = parse_datetime(value)
    return discord.utils.format_dt(parsed, style="F") if parsed else "Not available"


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
                last_synced TEXT,
                expires_at TEXT,
                banned_by TEXT,
                unbanned_at TEXT,
                unban_type TEXT,
                unbanned_by TEXT,
                pending_unban_type TEXT,
                pending_unbanned_by TEXT
            )
        """)

        # Add new columns safely to databases created by older bot versions.
        existing = {
            row["name"] for row in db.execute("PRAGMA table_info(bans)").fetchall()
        }
        migrations = {
            "expires_at": "TEXT",
            "banned_by": "TEXT",
            "unbanned_at": "TEXT",
            "unban_type": "TEXT",
            "unbanned_by": "TEXT",
            "pending_unban_type": "TEXT",
            "pending_unbanned_by": "TEXT",
        }
        for column, data_type in migrations.items():
            if column not in existing:
                db.execute(f"ALTER TABLE bans ADD COLUMN {column} {data_type}")

    logger.info("SQLite database initialized.")


def get_ban(user_id):
    with get_connection() as db:
        return db.execute(
            "SELECT * FROM bans WHERE user_id = ?", (str(user_id),)
        ).fetchone()


def get_active_bans():
    """Return every ban SQLite still considers active."""
    with get_connection() as db:
        return db.execute(
            "SELECT * FROM bans WHERE active = 1"
        ).fetchall()


def save_ban(user_id, thread_id=None, active=True, expires_at=None,
             banned_by=None, unbanned_at=None, unban_type=None, unbanned_by=None,
             clear_pending=False):
    now = utc_now().isoformat()
    with get_connection() as db:
        db.execute("""
            INSERT INTO bans (
                user_id, thread_id, active, first_detected, last_synced,
                expires_at, banned_by, unbanned_at, unban_type, unbanned_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                thread_id = COALESCE(excluded.thread_id, bans.thread_id),
                active = excluded.active,
                last_synced = excluded.last_synced,
                expires_at = COALESCE(excluded.expires_at, bans.expires_at),
                banned_by = COALESCE(excluded.banned_by, bans.banned_by),
                unbanned_at = CASE WHEN excluded.active = 1 THEN NULL
                                   ELSE COALESCE(excluded.unbanned_at, bans.unbanned_at) END,
                unban_type = CASE WHEN excluded.active = 1 THEN NULL
                                  ELSE COALESCE(excluded.unban_type, bans.unban_type) END,
                unbanned_by = CASE WHEN excluded.active = 1 THEN NULL
                                   ELSE COALESCE(excluded.unbanned_by, bans.unbanned_by) END
        """, (
            str(user_id), str(thread_id) if thread_id else None, int(active),
            now, now, expires_at, banned_by, unbanned_at, unban_type, unbanned_by
        ))
        if clear_pending:
            db.execute("""
                UPDATE bans
                SET pending_unban_type = NULL, pending_unbanned_by = NULL
                WHERE user_id = ?
            """, (str(user_id),))


def set_pending_manual_unban(user_id, moderator):
    with get_connection() as db:
        db.execute("""
            UPDATE bans
            SET pending_unban_type = 'Manual', pending_unbanned_by = ?
            WHERE user_id = ? AND active = 1
        """, (moderator, str(user_id)))


def clear_pending_unban(user_id):
    with get_connection() as db:
        db.execute("""
            UPDATE bans
            SET pending_unban_type = NULL, pending_unbanned_by = NULL
            WHERE user_id = ?
        """, (str(user_id),))


# ==========================================
# BOT INITIALIZATION / PERMISSIONS
# ==========================================

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)
session: aiohttp.ClientSession | None = None
sync_lock = asyncio.Lock()
commands_synced = False


def moderator_only():
    async def predicate(interaction: discord.Interaction):
        if interaction.guild is None:
            raise app_commands.CheckFailure("This command can only be used in a server.")
        member = interaction.user
        if not isinstance(member, discord.Member):
            raise app_commands.CheckFailure("This command can only be used in a server.")
        if member.guild_permissions.administrator:
            return True
        if any(role.id in MODERATOR_ROLE_IDS for role in member.roles):
            return True
        raise app_commands.CheckFailure("You don't have permission to use this command.")
    return app_commands.check(predicate)


# ==========================================
# ROBLOX API
# ==========================================

async def roblox_request(method, url, **kwargs):
    if session is None:
        raise RuntimeError("HTTP session has not been initialized.")
    if not ROBLOX_API_KEY:
        raise RuntimeError("ROBLOX_API_KEY is missing from .env")

    headers = dict(kwargs.pop("headers", {}))
    headers["x-api-key"] = ROBLOX_API_KEY
    headers["Content-Type"] = "application/json"

    async with session.request(method, url, headers=headers, **kwargs) as response:
        body = await response.text()
        if response.status not in (200, 201, 204):
            raise RuntimeError(f"Roblox API error {response.status}: {body}")
        if body:
            try:
                return await response.json(content_type=None)
            except Exception:
                return {}
        return {}


async def get_all_restrictions():
    restrictions = []
    page_token = None
    while True:
        params = {"maxPageSize": 100}
        if page_token:
            params["pageToken"] = page_token
        result = await roblox_request("GET", ROBLOX_BASE_URL, params=params)
        restrictions.extend(result.get("userRestrictions", []))
        page_token = result.get("nextPageToken")
        if not page_token:
            break
    return restrictions


def extract_user_id(restriction):
    user_data = restriction.get("user")
    if isinstance(user_data, dict):
        value = user_data.get("userId") or user_data.get("id")
    elif isinstance(user_data, str):
        value = user_data.rstrip("/").split("/")[-1]
    else:
        value = None
    if value is None or not str(value).isdigit():
        return None
    return str(value)


async def get_user_restriction(user_id):
    # The list endpoint returns the restriction records; its path parameter is
    # a restriction resource ID, not necessarily the Roblox user ID.
    for restriction in await get_all_restrictions():
        if extract_user_id(restriction) == str(user_id):
            return restriction
    return None


async def get_player(user_id):
    if session is None:
        raise RuntimeError("HTTP session has not been initialized.")
    async with session.get(f"https://users.roblox.com/v1/users/{user_id}") as response:
        if response.status != 200:
            raise RuntimeError(f"Roblox user lookup failed: {response.status}")
        return await response.json()


async def ban_player(user_id, duration, reason, private_reason):
    payload = {
        "gameJoinRestriction": {
            "active": True,
            "displayReason": reason[:400],
            "privateReason": private_reason[:1000],
            "excludeAltAccounts": False,
        }
    }
    if duration:
        payload["gameJoinRestriction"]["duration"] = duration
    return await roblox_request("PATCH", f"{ROBLOX_BASE_URL}/{user_id}", json=payload)


async def unban_player(user_id):
    return await roblox_request(
        "PATCH",
        f"{ROBLOX_BASE_URL}/{user_id}",
        json={"gameJoinRestriction": {"active": False}},
    )


# ==========================================
# DISCORD EMBEDS
# ==========================================

def make_ban_embed(user, restriction, banned_by="System", unban_info=None):
    user_id = user.get("id", "Unknown")
    username = user.get("name", "Unknown")
    display_name = user.get("displayName", username)
    restriction_data = restriction.get("gameJoinRestriction", {})
    active = bool(restriction_data.get("active", False))

    embed = discord.Embed(
        title=(f"🔨 Player Banned: {username}" if active else f"🟢 Player Unbanned: {username}"),
        color=(discord.Color.red() if active else discord.Color.green()),
        timestamp=utc_now(),
    )

    if str(user_id).isdigit():
        embed.set_thumbnail(
            url=("https://www.roblox.com/headshot-thumbnail/image"
                 f"?userId={user_id}&width=150&height=150&format=png")
        )

    embed.add_field(
        name="Player",
        value=f"[{display_name} (@{username})](https://www.roblox.com/users/{user_id}/profile)",
        inline=False,
    )
    embed.add_field(name="Roblox User ID", value=str(user_id), inline=True)

    start_time = restriction_data.get("startTime") or restriction.get("updateTime")
    embed.add_field(name="Date Banned", value=discord_time(start_time), inline=True)
    embed.add_field(name="Banned By", value=banned_by or "System", inline=True)

    duration = restriction_data.get("duration")
    embed.add_field(
        name="Ban Duration",
        value=(format_duration(duration) if duration else ("Permanent" if active else "Not currently banned")),
        inline=True,
    )
    embed.add_field(
        name="Reason",
        value=(restriction_data.get("displayReason") or "No reason provided")[:1024],
        inline=False,
    )
    embed.add_field(
        name="Private Reason",
        value=(restriction_data.get("privateReason") or "Not available")[:1024],
        inline=False,
    )
    embed.add_field(
        name="Status",
        value=("🔴 Currently Banned" if active else "🟢 Not Banned"),
        inline=True,
    )

    if unban_info:
        embed.add_field(name="Unbanned At", value=discord_time(unban_info.get("unbanned_at")), inline=False)
        embed.add_field(name="Unban Type", value=unban_info.get("unban_type", "Unknown"), inline=True)
        embed.add_field(name="Unbanned By", value=unban_info.get("unbanned_by", "System"), inline=True)

    embed.set_footer(text="Roblox Moderation System")
    return embed


# ==========================================
# DISCORD FORUM MANAGEMENT
# ==========================================

async def get_forum() -> discord.ForumChannel:
    channel = bot.get_channel(FORUM_CHANNEL_ID)
    if channel is None:
        channel = await bot.fetch_channel(FORUM_CHANNEL_ID)
    if not isinstance(channel, discord.ForumChannel):
        raise RuntimeError("Configured channel must be a Discord Forum Channel.")
    return channel


async def create_ban_thread(user_id, restriction, banned_by="System"):
    forum = await get_forum()
    user = await get_player(user_id)
    embed = make_ban_embed(user, restriction, banned_by=banned_by)
    username = user.get("name", str(user_id))

    result = await forum.create_thread(
        name=f"Ban - {username} ({user_id})"[:100],
        content=(f"🔨 Player banned by {banned_by}" if banned_by != "System" else "🔨 Player banned by **System**"),
        embed=embed,
        reason="Automatic Roblox ban synchronization",
        allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
    )
    thread = result.thread
    save_ban(user_id, thread_id=thread.id, active=True, banned_by=banned_by,
             expires_at=calculate_expiration(restriction.get("gameJoinRestriction", {})))
    logger.info("Created discussion for Roblox user %s", user_id)


async def update_ban_thread(user_id, active, restriction=None, unban_info=None):
    entry = get_ban(user_id)
    if not entry or not entry["thread_id"]:
        return

    try:
        channel = await bot.fetch_channel(int(entry["thread_id"]))
        if not isinstance(channel, discord.Thread):
            logger.warning("Channel %s is not a Discord thread.", entry["thread_id"])
            return
        thread: discord.Thread = channel

        if active:
            await thread.edit(archived=False, locked=False)
            await thread.send("🔴 **Ban Reinstated**\nThis player's Roblox ban is active again.")
            if restriction:
                user = await get_player(user_id)
                message = await thread.fetch_message(thread.id)
                await message.edit(embed=make_ban_embed(
                    user, restriction, banned_by=entry["banned_by"] or "System"
                ))
        else:
            await thread.edit(archived=False, locked=False)
            message = await thread.fetch_message(thread.id)

            if restriction:
                user = await get_player(user_id)
                updated_embed = make_ban_embed(
                    user, restriction, banned_by=entry["banned_by"] or "System",
                    unban_info=unban_info
                )
            elif message.embeds:
                # Roblox may DELETE the restriction entirely after an unban.
                # Preserve the original ban details from the Discord embed and
                # change only its status/unban history fields.
                updated_embed = message.embeds[0].copy()
                username = str(user_id)
                for field in updated_embed.fields:
                    if field.name == "Player" and isinstance(field.value, str):
                        import re
                        match = re.search(r"@([^\)]+)", field.value)
                        if match:
                            username = match.group(1)
                        break
                updated_embed.title = f"🟢 Player Unbanned: {username}"
                updated_embed.color = discord.Color.green()
                updated_embed.timestamp = utc_now()

                for index, field in enumerate(updated_embed.fields):
                    if field.name == "Status":
                        updated_embed.set_field_at(
                            index, name="Status", value="🟢 Not Banned", inline=True
                        )
                        break

                info = unban_info or {}
                updated_embed.add_field(
                    name="Unbanned At", value=discord_time(info.get("unbanned_at")), inline=False
                )
                updated_embed.add_field(
                    name="Unban Type", value=info.get("unban_type", "Unknown"), inline=True
                )
                updated_embed.add_field(
                    name="Unbanned By", value=info.get("unbanned_by", "Unknown"), inline=True
                )
            else:
                updated_embed = None

            if updated_embed is not None:
                await message.edit(embed=updated_embed)

            kind = (unban_info or {}).get("unban_type", "Unknown")
            by = (unban_info or {}).get("unbanned_by", "System")
            when = discord_time((unban_info or {}).get("unbanned_at"))
            await thread.send(
                "🟢 **Player Unbanned**\n"
                f"**Unbanned At:** {when}\n"
                f"**Unban Type:** {kind}\n"
                f"**Unbanned By:** {by}"
            )
            await thread.edit(archived=True, locked=False)

    except discord.NotFound:
        logger.warning("Forum thread missing for user %s", user_id)


# ==========================================
# BAN SYNCHRONIZATION
# ==========================================

async def synchronize_bans(banned_by="System"):
    async with sync_lock:
        logger.info("Starting Roblox ban synchronization.")
        restrictions = await get_all_restrictions()

        # Build the set only after get_all_restrictions has completed every
        # page successfully. If the API request fails, this function raises
        # before any missing-record comparison is attempted.
        seen_user_ids = set()

        for restriction in restrictions:
            user_id = extract_user_id(restriction)
            if not user_id:
                logger.warning("Could not extract Roblox user ID from restriction: %r", restriction)
                continue

            seen_user_ids.add(user_id)
            restriction_data = restriction.get("gameJoinRestriction", {})
            active = bool(restriction_data.get("active", False))
            expires_at = calculate_expiration(restriction_data)
            previous = get_ban(user_id)

            try:
                if active:
                    if not previous:
                        await create_ban_thread(user_id, restriction, banned_by=banned_by)
                    elif not bool(previous["active"]):
                        await update_ban_thread(user_id, True, restriction=restriction)
                        save_ban(user_id, active=True, expires_at=expires_at)
                    else:
                        save_ban(user_id, active=True, expires_at=expires_at)
                    continue

                # Only record an unban when SQLite says the ban was previously active.
                if previous and bool(previous["active"]):
                    detected_at = utc_now()
                    pending_type = previous["pending_unban_type"]
                    pending_by = previous["pending_unbanned_by"]
                    saved_expiry = parse_datetime(previous["expires_at"])
                    api_expiry = parse_datetime(expires_at)
                    expiry = api_expiry or saved_expiry

                    if pending_type == "Manual":
                        unban_type = "Manual"
                        unbanned_by = pending_by or "Moderator"
                        unbanned_at = detected_at.isoformat()
                    elif expiry is not None and expiry <= detected_at:
                        unban_type = "Duration Expired"
                        unbanned_by = "System"
                        # The scheduled expiry is more accurate than the next poll time.
                        unbanned_at = expiry.isoformat()
                    else:
                        # An unban detected outside this bot cannot reliably identify the actor.
                        unban_type = "Manual (External)"
                        unbanned_by = "Unknown (outside Discord)"
                        unbanned_at = detected_at.isoformat()

                    unban_info = {
                        "unbanned_at": unbanned_at,
                        "unban_type": unban_type,
                        "unbanned_by": unbanned_by,
                    }
                    await update_ban_thread(
                        user_id, False, restriction=restriction, unban_info=unban_info
                    )
                    save_ban(
                        user_id,
                        active=False,
                        unbanned_at=unban_info["unbanned_at"],
                        unban_type=unban_type,
                        unbanned_by=unbanned_by,
                        clear_pending=True,
                    )

            except Exception:
                logger.exception("Failed to synchronize user %s", user_id)

        # Roblox deletes restriction resources after an unban. Compare all
        # SQLite-active users against the fully retrieved Roblox list so those
        # deleted records are still detected and their existing forum threads
        # can be updated.
        for previous in get_active_bans():
            user_id = str(previous["user_id"])
            if user_id in seen_user_ids:
                continue

            try:
                detected_at = utc_now()
                pending_type = previous["pending_unban_type"]
                pending_by = previous["pending_unbanned_by"]
                saved_expiry = parse_datetime(previous["expires_at"])

                if pending_type == "Manual":
                    unban_type = "Manual"
                    unbanned_by = pending_by or "Moderator"
                    unbanned_at = detected_at.isoformat()
                elif saved_expiry is not None and saved_expiry <= detected_at:
                    unban_type = "Duration Expired"
                    unbanned_by = "System"
                    unbanned_at = saved_expiry.isoformat()
                else:
                    unban_type = "Manual (External)"
                    unbanned_by = "Unknown (outside Discord)"
                    unbanned_at = detected_at.isoformat()

                unban_info = {
                    "unbanned_at": unbanned_at,
                    "unban_type": unban_type,
                    "unbanned_by": unbanned_by,
                }

                logger.info(
                    "Roblox restriction for user %s is missing; treating as unbanned (%s).",
                    user_id, unban_type
                )
                await update_ban_thread(
                    user_id, False, restriction=None, unban_info=unban_info
                )
                save_ban(
                    user_id,
                    active=False,
                    unbanned_at=unbanned_at,
                    unban_type=unban_type,
                    unbanned_by=unbanned_by,
                    clear_pending=True,
                )
            except Exception:
                logger.exception(
                    "Failed to process deleted restriction for user %s", user_id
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
# /BAN
# ==========================================

@bot.tree.command(name="ban", description="Ban a Roblox player.")
@app_commands.describe(
    user_id="Roblox User ID",
    reason="Reason shown to the player",
    private_reason="Internal moderation notes",
    duration="Examples: 30m, 12h, 7d, 32d, 2w, 1y, or permanent",
)
@moderator_only()
async def ban(interaction: discord.Interaction, user_id: str, reason: str,
              private_reason: str, duration: str = "permanent"):
    await interaction.response.defer(ephemeral=True)
    if not user_id.isdigit() or int(user_id) <= 0:
        await interaction.followup.send("Invalid Roblox User ID.", ephemeral=True)
        return

    try:
        api_duration = parse_ban_duration(duration)
        await ban_player(user_id, api_duration, reason, private_reason)
        await synchronize_bans(banned_by=interaction.user.mention)
        await interaction.followup.send(
            f"Successfully submitted ban for Roblox user `{user_id}`.", ephemeral=True
        )
    except Exception as error:
        logger.exception("Ban command failed.")
        await interaction.followup.send(f"Failed to ban player: {error}", ephemeral=True)


# ==========================================
# /UNBAN
# ==========================================

@bot.tree.command(name="unban", description="Unban a Roblox player.")
@app_commands.describe(user_id="Roblox User ID")
@moderator_only()
async def unban(interaction: discord.Interaction, user_id: str):
    await interaction.response.defer(ephemeral=True)
    if not user_id.isdigit() or int(user_id) <= 0:
        await interaction.followup.send("Invalid Roblox User ID.", ephemeral=True)
        return

    try:
        set_pending_manual_unban(user_id, interaction.user.mention)
        try:
            await unban_player(user_id)
        except Exception:
            clear_pending_unban(user_id)
            raise
        await synchronize_bans()
        await interaction.followup.send(
            f"Successfully unbanned Roblox user `{user_id}`.", ephemeral=True
        )
    except Exception as error:
        logger.exception("Unban command failed.")
        await interaction.followup.send(f"Failed to unban player: {error}", ephemeral=True)


# ==========================================
# /BANINFO
# ==========================================

@bot.tree.command(name="baninfo", description="Check a Roblox player's ban information.")
@app_commands.describe(user_id="Roblox User ID")
@moderator_only()
async def baninfo(interaction: discord.Interaction, user_id: str):
    await interaction.response.defer(ephemeral=True)
    if not user_id.isdigit() or int(user_id) <= 0:
        await interaction.followup.send("Invalid Roblox User ID.", ephemeral=True)
        return

    try:
        user = await get_player(user_id)
        restriction = await get_user_restriction(user_id)
        if restriction is None:
            await interaction.followup.send(
                f"No ban or restriction record was found for **{user.get('name', user_id)}** (`{user_id}`).",
                ephemeral=True,
            )
            return

        entry = get_ban(user_id)
        unban_info = None
        if entry and entry["unbanned_at"]:
            unban_info = {
                "unbanned_at": entry["unbanned_at"],
                "unban_type": entry["unban_type"] or "Unknown",
                "unbanned_by": entry["unbanned_by"] or "Unknown",
            }
        embed = make_ban_embed(
            user, restriction,
            banned_by=(entry["banned_by"] if entry and entry["banned_by"] else "System"),
            unban_info=unban_info
        )
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as error:
        logger.exception("Baninfo command failed.")
        await interaction.followup.send(f"Failed to retrieve information: {error}", ephemeral=True)


# ==========================================
# /SYNCBANS
# ==========================================

@bot.tree.command(name="syncbans", description="Manually synchronize the Roblox ban list.")
@moderator_only()
async def syncbans(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        await synchronize_bans()
        await interaction.followup.send("Roblox ban synchronization completed.", ephemeral=True)
    except Exception as error:
        logger.exception("Manual synchronization failed.")
        await interaction.followup.send(f"Synchronization failed: {error}", ephemeral=True)


# ==========================================
# ERROR HANDLING
# ==========================================

@bot.tree.error
async def command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    message = str(error) if isinstance(error, app_commands.CheckFailure) else "An unexpected error occurred."
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


# ==========================================
# STARTUP
# ==========================================

@bot.event
async def on_ready():
    global commands_synced
    logger.info("Logged in as %s", bot.user)
    if not commands_synced:
        await bot.tree.sync()
        commands_synced = True
        logger.info("Slash commands synchronized.")
    if not ban_sync_loop.is_running():
        ban_sync_loop.change_interval(seconds=SYNC_INTERVAL)
        ban_sync_loop.start()


async def main():
    global session
    if not DISCORD_TOKEN:
        raise RuntimeError("DISCORD_TOKEN is missing from .env")
    if not ROBLOX_API_KEY:
        raise RuntimeError("ROBLOX_API_KEY is missing from .env")
    if not UNIVERSE_ID:
        raise RuntimeError("ROBLOX_UNIVERSE_ID is missing from .env")
    if not FORUM_CHANNEL_ID:
        raise RuntimeError("DISCORD_FORUM_CHANNEL_ID is missing from .env")

    initialize_database()
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as client:
        session = client
        async with bot:
            await bot.start(DISCORD_TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
