"""Slash commands, grouped by topic in six modules: squadron, player, matches,
tools, admin and info. This module holds what they share (checks,
autocompletes, the error reply) and `load_all`, which loads them.
"""
import importlib
import logging
import time as time_module
import traceback
from typing import List, Optional

import aiosqlite
import discord
from discord import app_commands

from bot.config import OWNER_DISCORD_ID, SQ_BATTLES_DB_PATH, SQUADRONS_DB_PATH
from bot.schedule import get_seasons
from bot.services.game_backend import GameApiUnavailable
from bot.storage.preferences import check_guild_blacklist, check_user_blacklist
from bot.text import DEFAULT_FOOTER_CAT, guild_lang, t

# ---------------------------------------------------------------------------
# Loading the command modules.
# ---------------------------------------------------------------------------

MODULES = ("squadron", "player", "matches", "tools", "admin", "info")


def load_all(bot) -> None:
    """Import every command module and register the commands built in functions.

    Most commands register on `bot.client.bot` with decorators when their
    module is imported; /stack-create, /report and /report-search are built by
    `register_stack_commands` and `register_report_commands`.
    """
    for name in MODULES:
        importlib.import_module(f"{__name__}.{name}")
    from bot.commands.admin import register_report_commands
    from bot.commands.tools import register_stack_commands

    register_stack_commands(bot)
    register_report_commands(bot)


# ---------------------------------------------------------------------------
# Checks, autocomplete callbacks and constants shared by the commands.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Autocomplete callbacks and constants shared by several commands.
# ---------------------------------------------------------------------------

async def squadron_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> List[discord.app_commands.Choice[str]]:
    """Autocomplete for squadron short names. Shared across all squadron-param commands."""
    try:
        async with aiosqlite.connect(SQUADRONS_DB_PATH) as db:
            await db.create_function("ulower", 1, str.lower)
            if not current:
                async with db.execute(
                    """SELECT short_name, long_name FROM squadrons_data
                       WHERE short_name IS NOT NULL
                       ORDER BY position ASC NULLS LAST
                       LIMIT 25"""
                ) as cursor:
                    rows = await cursor.fetchall()
            else:
                search = f"%{current}%"
                async with db.execute(
                    """SELECT short_name, long_name FROM squadrons_data
                       WHERE short_name IS NOT NULL
                         AND (ulower(short_name) LIKE ulower(?)
                              OR ulower(long_name) LIKE ulower(?)
                              OR ulower(tag_name) LIKE ulower(?))
                       ORDER BY
                         CASE WHEN ulower(short_name) = ulower(?) THEN 0
                              WHEN ulower(short_name) LIKE ulower(?) THEN 1
                              ELSE 2
                         END,
                         position ASC NULLS LAST
                       LIMIT 25""",
                    (search, search, search, current, f"{current}%")
                ) as cursor:
                    rows = await cursor.fetchall()

        return [
            discord.app_commands.Choice(
                name=row[0],
                value=row[0]
            )
            for row in rows
        ]
    except Exception:
        return []


# ═══════════════════════════════════════════════════════════════════════════
# SEASON RECAP CARDS (/sq-card, /card)
# ═══════════════════════════════════════════════════════════════════════════

# Cached pre-formatted season choices (refreshed periodically so status transitions
# from in_progress → completed get picked up during long bot uptimes).
_SEASONS_CHOICES_CACHE: list[tuple[str, str]] = []  # (name, display_label)
_SEASONS_CHOICES_CACHE_TS: float = 0.0
_SEASONS_CHOICES_TTL_SECONDS = 60.0


def _build_seasons_choices() -> list[tuple[str, str]]:
    """Return (value, display_label) pairs, most recent first."""
    seasons = get_seasons()
    entries = sorted(seasons.items(), key=lambda kv: kv[1]["start"], reverse=True)
    return [
        (name, f"{name} (in progress)" if rng["status"] == "in_progress" else name)
        for name, rng in entries
    ]


def _refresh_seasons_choices_cache() -> list[tuple[str, str]]:
    global _SEASONS_CHOICES_CACHE, _SEASONS_CHOICES_CACHE_TS
    _SEASONS_CHOICES_CACHE = _build_seasons_choices()
    _SEASONS_CHOICES_CACHE_TS = time_module.time()
    return _SEASONS_CHOICES_CACHE


# Pre-warm at import so the first autocomplete call doesn't pay the parse cost.
try:
    _refresh_seasons_choices_cache()
except Exception as _e:
    print(f"[WARN] Failed to pre-warm seasons cache: {_e}", flush=True)


async def seasons_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> List[discord.app_commands.Choice[str]]:
    """Autocomplete for season names from constants/seasons. Most recent first.

    Kept deliberately minimal — Discord invalidates the interaction after 3s,
    so every op here must be O(1)-ish on cached data.
    """
    try:
        now = time_module.time()
        if now - _SEASONS_CHOICES_CACHE_TS > _SEASONS_CHOICES_TTL_SECONDS:
            choices = _refresh_seasons_choices_cache()
        else:
            choices = _SEASONS_CHOICES_CACHE
        current_l = (current or "").lower()
        if current_l:
            choices = [c for c in choices if current_l in c[0].lower()]
        return [
            discord.app_commands.Choice(name=label, value=name)
            for name, label in choices[:25]
        ]
    except Exception as e:
        print(f"[AUTOCOMPLETE ERROR] seasons_autocomplete failed: {e}", flush=True)
        return []


# ═══════════════════════════════════════════════════════════════════════════
# PLAYER AUTOCOMPLETE (shared by /player-stats and /compare)
# ═══════════════════════════════════════════════════════════════════════════

async def player_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> List[discord.app_commands.Choice[str]]:
    """Autocomplete for player nicknames from the battle history DB."""
    if not current or len(current) < 2:
        return []
    try:
        async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as db:
            await db.create_function("ulower", 1, str.lower)
            async with db.execute(
                """
                SELECT nick, UID FROM (
                    SELECT nick, UID, MAX(endtime_unix) as last_seen
                    FROM player_games_hist
                    WHERE nick LIKE ? COLLATE NOCASE
                    GROUP BY UID
                    ORDER BY
                        CASE WHEN ulower(nick) = ulower(?) THEN 0
                             WHEN ulower(nick) LIKE ulower(?) THEN 1
                             ELSE 2
                        END,
                        last_seen DESC
                    LIMIT 25
                )
                """,
                (f"{current}%", current, f"{current}%"),
            ) as cursor:
                rows = await cursor.fetchall()
        return [
            discord.app_commands.Choice(name=row[0][:100], value=row[0][:100])
            for row in rows
        ]
    except Exception as e:
        print(f"[AUTOCOMPLETE ERROR] player_autocomplete failed for '{current}': {e}\n{traceback.format_exc()}", flush=True)
        return []


# ---------------------------------------------------------------------------
# App command checks and the shared reply for failed checks.
# ---------------------------------------------------------------------------

# ============================================================================
# EXCEPTION CLASSES
# ============================================================================

class AdminCheckFailure(app_commands.CheckFailure):
    """Raised when a user lacks administrator permissions for a command."""
    pass

class BlacklistCheckFailure(app_commands.CheckFailure):
    """Raised when a blacklisted user or guild attempts to run a command.

    ``reason`` carries the optional BLACKLIST.json reason; ``is_guild`` marks
    whether the block came from the guild (vs the invoking user) so the error
    handler can render a server-specific message.
    """

    def __init__(self, reason: Optional[str] = None, *, is_guild: bool = False):
        super().__init__(reason or "")
        self.reason = reason
        self.is_guild = is_guild

# ============================================================================
# PERMISSION DECORATORS
# ============================================================================

def is_admin():
    """Return an app-command check that verifies administrator or bot-owner
    status.

    The bot owner (SREBOT_OWNER_ID) passes in every guild, not only the ones
    they administer, so they can configure a server that asks for help without
    being given a role there first.

    Raises:
        AdminCheckFailure: If the user is not in a guild or lacks
            administrator permissions.
    """
    async def predicate(interaction: discord.Interaction):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            raise AdminCheckFailure("You must be in a guild to run this command.")

        if OWNER_DISCORD_ID and interaction.user.id == OWNER_DISCORD_ID:
            return True

        if not interaction.user.guild_permissions.administrator:
            raise AdminCheckFailure("You must be an administrator to run this command.")
        return True
    return app_commands.check(predicate)

async def is_bot_owner(interaction: discord.Interaction) -> bool:
    """Check if the user is the bot owner (SREBOT_OWNER_ID)."""
    return bool(OWNER_DISCORD_ID) and interaction.user.id == OWNER_DISCORD_ID

def is_blacklisted():
    """Return an app-command check that rejects blacklisted users or guilds.

    Both blacklisted users and blacklisted guilds come from BLACKLIST.json
    (see ``bot.storage.blacklist``); entries there may include an internal
    comment/name and an optional reason.

    Raises:
        BlacklistCheckFailure: If the guild or user is blacklisted,
            optionally carrying the reason string.
    """
    async def predicate(interaction: discord.Interaction):
        guild = interaction.guild
        if guild is not None:
            g_blocked, g_reason = check_guild_blacklist(guild.id)
            if g_blocked:
                raise BlacklistCheckFailure(g_reason, is_guild=True)

        blocked, reason = check_user_blacklist(interaction.user.id)
        if blocked:
            raise BlacklistCheckFailure(reason)
        return True
    return app_commands.check(predicate)

def error_embed(lang: str, description: str, color=None) -> discord.Embed:
    """The red "Error" embed (orange or another colour when given), with the footer."""
    embed = discord.Embed(title=t(lang, "common.error_title"), description=description,
                          color=color or discord.Color.red())
    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    return embed


# ============================================================================
# PERMISSION ERROR HANDLER
# ============================================================================

async def permission_fail(interaction: discord.Interaction, error):
    """Handle permission-related errors with appropriate embeds."""
    # discord.py dispatches a command error to BOTH the command's local
    # `@cmd.error` handler and the global `@tree.error` handler (see
    # app_commands/tree.py). Since both route here, guard against sending the
    # error embed twice for the same interaction — the second send would land
    # as a separate (and, after a public defer, differently-scoped) message.
    if interaction.extras.get("_permission_fail_handled"):
        return
    interaction.extras["_permission_fail_handled"] = True

    lang = await guild_lang(interaction.guild_id) if interaction.guild_id else "en"
    if isinstance(error, BlacklistCheckFailure):
        reason = getattr(error, "reason", None)
        is_guild = getattr(error, "is_guild", False)
        logging.warning(
            "Blacklisted command attempt blocked: user_id=%s guild_id=%s command=%s is_guild=%s reason=%r",
            getattr(interaction.user, "id", None),
            interaction.guild_id,
            interaction.command.qualified_name if interaction.command else None,
            is_guild,
            reason,
        )
        if is_guild:
            if reason:
                desc = t(lang, "common.server_blacklisted_reason", reason=reason)
            else:
                desc = t(lang, "common.access_denied_desc")
        else:
            desc = t(lang, "permission.blacklisted_desc")
            if reason:
                desc += "\n" + t(lang, "permission.reason_line", reason=reason)
        embed = discord.Embed(
            title=t(lang, "permission.blacklisted_title"),
            description=desc,
            color=discord.Color.red()
        )
    elif isinstance(error, AdminCheckFailure):
        embed = discord.Embed(
            title=t(lang, "permission.access_denied_title"),
            description=f"{error.args[0]}",
            color=discord.Color.orange()
        )
    elif isinstance(getattr(error, "original", error), GameApiUnavailable):
        embed = error_embed(lang, t(lang, "common.game_api_unavailable"), discord.Color.orange())
    elif isinstance(error, app_commands.CheckFailure):
        embed = discord.Embed(
            title=t(lang, "permission.access_denied_title"),
            description=t(lang, "permission.no_permission_desc"),
            color=discord.Color.orange()
        )
    else:
        # fallback for unexpected errors
        embed = discord.Embed(
            title=t(lang, "permission.unexpected_error_title"),
            description=str(error),
            color=discord.Color.dark_red()
        )

    try:
        await interaction.response.send_message(embed=embed, ephemeral=True)
    except discord.InteractionResponded:
        await interaction.followup.send(embed=embed, ephemeral=True)
