"""Server setup and moderation: /set-squadron, /setup, /autolog-management,
/quick-log, /diagnose-perms, /language (and the Translate Message context
menu), /report, /report-search, and the owner's [DEV] commands.
"""
import asyncio
import logging
import math
import re
import time
import time as time_module
from datetime import datetime, timezone
from typing import Any, Optional

import aiosqlite
import deepl
import discord
from discord import Color, Embed, app_commands
from discord.ext import commands
from discord.ui import View, button

from bot.client import bot
from bot.commands import is_admin, is_blacklisted, is_bot_owner, permission_fail, squadron_autocomplete
from bot.config import (
    COMMAND_DATA_DB_PATH,
    DEEPL_KEY,
    OWNER_DISCORD_ID,
    REPORTS_DB_PATH,
    SQ_BATTLES_DB_PATH,
    SQUADRONS_DB_PATH,
    SQUADRONS_JSON_PATH,
)
from bot.services.health import get_game_load, get_health_snapshot, get_recent_ttl_stats
from bot.storage.clans import resolve_clan
from bot.storage.files import load_json, write_json
from bot.storage.preferences import (
    WILDCARD_KEYS,
    is_foreign_pref_entry,
    load_features,
    load_guild_preferences,
    save_features,
    save_guild_preferences,
)
from bot.storage.usage import collect_command_stats
from bot.text import DEFAULT_FOOTER_CAT, command_locale, esc, guild_lang, t

# ---------------------------------------------------------------------------
# /set-squadron and the /setup guide.
# ---------------------------------------------------------------------------

def _may_change_squadron(interaction: discord.Interaction) -> bool:
    """Who can replace a squadron a server already set."""
    if OWNER_DISCORD_ID and interaction.user.id == OWNER_DISCORD_ID:
        return True
    if interaction.guild and interaction.user.id == interaction.guild.owner_id:
        return True
    return bool(getattr(interaction.user, "guild_permissions", None)
                and interaction.user.guild_permissions.administrator)


@is_blacklisted()
@app_commands.guild_only()
@bot.tree.command(name='set-squadron', description=command_locale('Set the squadron tag for this server', "commands.set_squadron.description"))
@app_commands.describe(abbreviated_name=command_locale('The short name of the squadron to set', "commands.set_squadron.abbreviated_name"))
@discord.app_commands.autocomplete(abbreviated_name=squadron_autocomplete)
async def set_squadron(interaction: discord.Interaction, abbreviated_name: str):
    """Set or swap the squadron tag for this server.

    The first set is open to anybody, so a server with no squadron is not stuck
    behind an absent admin. Changing a squadron that is already set needs an
    administrator, the guild owner, or the bot owner.

    Resolves the abbreviated squadron name via resolve_clan, then either sets it
    directly in SQUADRONS.json or shows a ConfirmSwapView if a different squadron
    is already configured for this guild.
    """
    await collect_command_stats(interaction)
    await interaction.response.defer(ephemeral=True)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    squadrons_path = SQUADRONS_JSON_PATH
    squadrons = await load_json(squadrons_path, {})

    guild_id = str(interaction.guild_id)

    if guild_id in squadrons and not _may_change_squadron(interaction):
        return await interaction.followup.send(
            embed=Embed(
                title=t(lang, "common.error_title"),
                description=t(lang, "squadron.change_needs_admin"),
                color=Color.red(),
            ),
            ephemeral=True,
        )

    # Clean input
    new_short = re.sub(r'\W+', '', abbreviated_name)

    # Resolve using short name only
    try:
        clan = await resolve_clan(short=new_short)
    except Exception as e:
        logging.error(f"Error resolving squadron {new_short}: {e}")
        clan = None

    if not clan or clan["long_name"] == "<unresolved>":
        embed = Embed(
            title=t(lang, "common.error_title"),
            description=t(lang, "squadron.not_found_desc", squadron=esc(new_short)),
            color=Color.red()
        )
        return await interaction.followup.send(embed=embed, ephemeral=True)

    new_long = clan["long_name"]

    # Same swap/confirmation logic as before
    if (guild_id in squadrons
        and squadrons[guild_id]['SQ_ShortHand_Name'] != new_short):
        old_long = squadrons[guild_id]['SQ_LongHandName']

        class ConfirmSwapView(View):
            """Confirmation prompt to swap the server's squadron assignment."""

            def __init__(self, lang):
                super().__init__(timeout=60)
                self.lang = lang
                self.confirm.label = t(lang, "buttons.confirm_swap")
                self.cancel.label = t(lang, "buttons.cancel_swap")

            @button(label="Yes, swap it", style=discord.ButtonStyle.green)
            async def confirm(self, button_interaction: discord.Interaction, button: discord.ui.Button):
                squadrons[guild_id] = {
                    "SQ_ShortHand_Name": new_short,
                    "SQ_LongHandName": new_long
                }
                await write_json(squadrons_path, squadrons)
                logging.info(f"Swapped squadron for guild {guild_id}: {old_long} → {new_long}")

                embed_swapped = Embed(
                    title=t(self.lang, "squadron.swap_title"),
                    description=t(self.lang, "squadron.swap_desc", old=old_long, new=new_long),
                    color=Color.green()
                )
                await button_interaction.response.edit_message(embed=embed_swapped, view=None)
                self.stop()

            @button(label="No, keep the old one", style=discord.ButtonStyle.red)
            async def cancel(self, button_interaction: discord.Interaction, button: discord.ui.Button):
                await button_interaction.response.edit_message(
                    content=t(self.lang, "squadron.swap_cancelled"), embed=None, view=None
                )
                self.stop()

        view = ConfirmSwapView(lang)
        embed_confirm = Embed(
            title=t(lang, "squadron.already_set_title"),
            description=t(lang, "squadron.already_set_desc", old=old_long, new=new_long),
            color=Color.gold()
        )
        return await interaction.followup.send(embed=embed_confirm, view=view, ephemeral=True)

    # Otherwise set it fresh
    squadrons[guild_id] = {
        "SQ_ShortHand_Name": new_short,
        "SQ_LongHandName": new_long
    }
    await write_json(squadrons_path, squadrons)
    logging.info(f"Set squadron for guild {guild_id} → {new_long}")

    embed_set = Embed(
        title=t(lang, "squadron.set_title"),
        description=t(lang, "squadron.set_desc", squadron=esc(new_long)),
        color=Color.green()
    )
    embed_set.add_field(name=t(lang, "squadron.short_name_field"), value=new_short, inline=True)
    embed_set.add_field(name=t(lang, "squadron.long_name_field"), value=new_long, inline=True)
    embed_set.set_footer(text=DEFAULT_FOOTER_CAT)
    await interaction.followup.send(embed=embed_set, ephemeral=False)


@set_squadron.error
async def set_squadron_error(interaction, error):
    await permission_fail(interaction, error)


# ============================================================================
# /setup: what to run, in order, and what is set already
# ============================================================================

@is_blacklisted()
@is_admin()
@app_commands.guild_only()
@bot.tree.command(name='setup', description=command_locale('Set up the bot for this server', "commands.setup.description"))
async def setup(interaction: discord.Interaction):
    """Show the setup steps with the server's current squadron and route count.

    The steps themselves are /set-squadron, /quick-log, /autolog-management and
    /diagnose-perms; this command changes nothing.
    """
    await collect_command_stats(interaction)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    current = (await load_json(SQUADRONS_JSON_PATH, {})).get(str(interaction.guild_id))
    if current:
        squadron = f"**[{esc(current.get('SQ_ShortHand_Name', ''))}] {esc(current.get('SQ_LongHandName', ''))}**"
    else:
        squadron = t(lang, "common.not_configured")
    prefs = await load_guild_preferences(interaction.guild_id)
    routes = sum(
        1
        for entry in prefs.values()
        if isinstance(entry, dict) and not is_foreign_pref_entry(entry)
        for key, value in entry.items()
        if key not in ("Short", "Long") and value and "DISABLED" not in str(value).upper()
    )

    embed = Embed(
        title=t(lang, "setup.guide_title"),
        description="\n\n".join([
            t(lang, "setup.guide_squadron", status=squadron),
            t(lang, "setup.guide_logs"),
            t(lang, "setup.guide_manage", count=routes),
            t(lang, "setup.guide_diagnose"),
        ]),
        color=Color.blue(),
    )
    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@setup.error
async def setup_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# /autolog-management, /quick-log and /diagnose-perms.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# /autolog-management: notification targets and channels.
# ---------------------------------------------------------------------------

REPORTS_NOTIF_TYPE = "Reports"


REPORTS_STORAGE_TYPES = ("Leaderboard", "WeeklyBR")


def notif_type_label(notif_type: str) -> str:
    if notif_type == REPORTS_NOTIF_TYPE:
        return "Reports"
    if notif_type == "WeeklyBR":
        return "Weekly BR"
    return str(notif_type)


def notif_types_for_management(notif_type: str) -> tuple[str, ...]:
    if notif_type == REPORTS_NOTIF_TYPE:
        return REPORTS_STORAGE_TYPES
    return (notif_type,)


def encode_management_value(squadron: str, notif_type: str) -> str:
    return f"{notif_type}::{squadron}"


def decode_management_value(value: str) -> tuple[str, str]:
    notif_type, squadron = value.split("::", 1)
    return notif_type, squadron


def management_pref_rows(
    preferences: dict[str, Any], notif_type: str
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for squadron, settings in preferences.items():
        if not isinstance(settings, dict) or is_foreign_pref_entry(settings):
            continue
        for storage_type in notif_types_for_management(notif_type):
            if storage_type in settings:
                rows.append({
                    "squadron": squadron,
                    "settings": settings,
                    "notif_type": storage_type,
                })
    return rows


PAGE_SIZE = 25


class PagedSelectView(discord.ui.View):
    """One select over any number of options, 25 per page, with Previous/Next past 25.

    `on_pick(interaction, value)` runs when an option is picked.
    """

    def __init__(self, options: list[discord.SelectOption], on_pick, placeholder: str,
                 page_placeholder: str = "", lang: str = "en"):
        super().__init__(timeout=1200)
        self.options = options
        self.on_pick = on_pick
        self.placeholder = placeholder
        self.page_placeholder = page_placeholder
        self.lang = lang
        self.page = 0
        self.pages = max(1, math.ceil(len(options) / PAGE_SIZE))
        self.message: Optional[discord.Message] = None
        self._build()

    def _build(self) -> None:
        self.clear_items()
        placeholder = self.placeholder
        if self.pages > 1 and self.page_placeholder:
            placeholder = t(self.lang, self.page_placeholder, page=self.page + 1)
        select = discord.ui.Select(
            placeholder=placeholder,
            options=self.options[self.page * PAGE_SIZE:(self.page + 1) * PAGE_SIZE],
        )

        async def picked(interaction: discord.Interaction):
            await self.on_pick(interaction, select.values[0])

        select.callback = picked
        self.add_item(select)
        if self.pages > 1:
            for key, delta in (("buttons.previous", -1), ("buttons.next", 1)):
                btn = discord.ui.Button(label=t(self.lang, key), style=discord.ButtonStyle.secondary)
                btn.callback = self._turner(delta)
                self.add_item(btn)

    def _turner(self, delta: int):
        async def turn(interaction: discord.Interaction):
            self.page = max(0, min(self.pages - 1, self.page + delta))
            self._build()
            await interaction.response.edit_message(view=self)
        return turn

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True  # type: ignore[attr-defined]
        try:
            if self.message:
                await self.message.edit(view=self)
        except discord.HTTPException:
            pass


def _display_name(prefs: dict[str, Any], squadron: str) -> str:
    """The cached squadron name of a preference entry, or its key."""
    entry = prefs.get(squadron)
    return (entry.get("Long") if isinstance(entry, dict) else None) or squadron


def _target_message(lang: str, keys: tuple[str, str], notif_type: str, squadron: str,
                    prefs: dict[str, Any], **kw) -> str:
    """The (global, squadron) message pair for one entry; "Global" is the leaderboard."""
    if squadron == "Global":
        return t(lang, f"autolog.{keys[0]}", type=notif_type_label(notif_type), **kw)
    return t(lang, f"autolog.{keys[1]}", type=notif_type_label(notif_type),
             squadron=_display_name(prefs, squadron), **kw)


def notif_type_view(lang: str) -> PagedSelectView:
    """Step 1: choose Logs, Points or Reports."""
    options = [
        discord.SelectOption(label=t(lang, f"autolog.{key}_option"), value=value,
                             description=t(lang, f"autolog.{key}_option_desc"))
        for key, value in (("logs", "Logs"), ("points", "Points"), ("reports", REPORTS_NOTIF_TYPE))
    ]

    async def picked(interaction: discord.Interaction, notif_type: str):
        view = await squadron_view(interaction.guild.id, notif_type, lang)  # type: ignore[union-attr]
        await interaction.response.send_message(
            t(lang, "autolog.selected_type", type=notif_type_label(notif_type)), view=view, ephemeral=True)
        view.message = await interaction.original_response()

    return PagedSelectView(options, picked, t(lang, "autolog.select_notif_placeholder"), lang=lang)


async def squadron_view(guild_id: int, notif_type: str, lang: str) -> PagedSelectView:
    """Step 2: choose one configured squadron entry of that type."""
    prefs = await load_guild_preferences(guild_id)
    options = []
    for row in management_pref_rows(prefs, notif_type):
        storage_type = row["notif_type"]
        channel_val = row["settings"][storage_type]
        disabled = channel_val.startswith("<#DISABLED-")
        state = t(lang, "common.disabled" if disabled else "common.enabled")
        label = row["settings"].get("Long") or row["squadron"]
        suffix = f" [{notif_type_label(storage_type)}]" if notif_type == REPORTS_NOTIF_TYPE else ""
        options.append(discord.SelectOption(
            label=f"{'❌' if disabled else '✅'} {label}{suffix}"[:100],
            value=encode_management_value(row["squadron"], storage_type),
            description=f"{notif_type_label(storage_type)} • {state}: {channel_val}"[:100],
        ))
    if not options:
        options.append(discord.SelectOption(
            label=t(lang, "common.none_option"), description=t(lang, "autolog.no_squadrons_desc"), value="none"))

    async def picked(interaction: discord.Interaction, value: str):
        if value == "none":
            await interaction.response.send_message(t(lang, "autolog.no_squadrons_available"), ephemeral=True)
            return
        storage_type, squadron = decode_management_value(value)
        prefs = await load_guild_preferences(guild_id)
        channel_value = prefs.get(squadron, {}).get(storage_type, "")
        channel_id = _channel_id(channel_value)
        channel = interaction.guild.get_channel(channel_id) if channel_id and interaction.guild else None
        if not channel_value:
            channel_name = t(lang, "common.not_configured")
        else:
            channel_name = channel.name if channel else t(lang, "common.unknown")
        await interaction.response.send_message(
            _target_message(lang, ("managing_global", "managing_squadron"), storage_type, squadron, prefs, channel=channel_name),
            view=EntryView(guild_id, storage_type, squadron, channel_value, lang),
            ephemeral=True,
        )

    return PagedSelectView(options, picked, t(lang, "autolog.select_squadron_placeholder"),
                           page_placeholder="autolog.select_squadron_page_placeholder", lang=lang)


def _channel_id(value: str) -> Optional[int]:
    """Channel id from a stored value: bare digits, <#ID> or <#DISABLED-ID>."""
    m = re.search(r"(?:<#DISABLED-?)?(\d+)>?$", value or "")
    return int(m.group(1)) if m else None


class EntryView(discord.ui.View):
    """Step 3: enable/disable one entry, or move it to another channel."""

    def __init__(self, guild_id: int, notif_type: str, squadron: str, channel_value: str, lang: str = "en"):
        super().__init__(timeout=1200)
        self.guild_id = guild_id
        self.notif_type = notif_type
        self.squadron = squadron
        self.lang = lang
        self.toggle.label = t(lang, "buttons.enable" if "DISABLED-" in channel_value else "buttons.disable")
        self.channel.placeholder = t(lang, "autolog.select_channel_placeholder")

    @discord.ui.button(label="Disable", style=discord.ButtonStyle.primary)
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button):
        prefs = await load_guild_preferences(self.guild_id)
        current = prefs.get(self.squadron, {}).get(self.notif_type, "")
        raw_id = _channel_id(current)
        if raw_id is None:
            await interaction.response.edit_message(content=t(self.lang, "autolog.channel_parse_error"), view=self)
            return
        enable = "DISABLED-" in current
        prefs[self.squadron][self.notif_type] = f"<#{raw_id}>" if enable else f"<#DISABLED-{raw_id}>"
        await save_guild_preferences(self.guild_id, prefs)
        button.label = t(self.lang, "buttons.disable" if enable else "buttons.enable")
        state = t(self.lang, "common.enabled" if enable else "common.disabled")
        await interaction.response.edit_message(
            content=_target_message(self.lang, ("global_toggled", "squadron_toggled"), self.notif_type, self.squadron, prefs, state=state),
            view=self,
        )

    @discord.ui.select(cls=discord.ui.ChannelSelect,
                       channel_types=[discord.ChannelType.text, discord.ChannelType.news])
    async def channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        new_value = f"<#{select.values[0].id}>"
        prefs = await load_guild_preferences(self.guild_id)
        if self.notif_type not in prefs.get(self.squadron, {}):
            await interaction.response.send_message(t(self.lang, "common.configuration_not_found"), ephemeral=True)
            return
        prefs[self.squadron][self.notif_type] = new_value
        await save_guild_preferences(self.guild_id, prefs)
        self.toggle.label = t(self.lang, "buttons.disable")
        await interaction.response.edit_message(
            content=_target_message(self.lang, ("channel_updated_global", "channel_updated_squadron"), self.notif_type, self.squadron, prefs,
                                    channel=new_value),
            view=self,
        )


@is_blacklisted()
@is_admin()
@app_commands.guild_only()
@bot.tree.command(
    name="autolog-management",
    description=command_locale("Manage autolog notifications", "commands.autolog_management.description")
)
async def autolog_management(interaction: discord.Interaction):
    """Open the notification type select."""
    await collect_command_stats(interaction)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'
    view = notif_type_view(lang)
    await interaction.response.send_message(t(lang, "autolog.select_notif_type"), view=view, ephemeral=True)
    view.message = await interaction.original_response()


@autolog_management.error  # type: ignore[attr-defined]
async def autolog_management_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# Permission diagnostics: /diagnose-perms here, /view-guild-perms in the [DEV] section below.
# ---------------------------------------------------------------------------

def _missing_perms(channel: discord.abc.GuildChannel, member: discord.Member) -> list[str]:
    """Permissions the bot lacks to post scoreboards in a channel."""
    p = channel.permissions_for(member)
    checks = {
        "View Channel": p.view_channel,
        "Send Messages": p.send_messages,
        "Attach Files": p.attach_files,
        "Embed Links": p.embed_links,
        "Read Message History": p.read_message_history,
    }
    return [name for name, ok in checks.items() if not ok]


def _pref_target_name(pref_key: str, settings: dict[str, Any]) -> str:
    """Short/Long squadron label of a preference entry, else its key."""
    if pref_key.lower() in WILDCARD_KEYS or pref_key == "Global":
        return pref_key
    short_name = str(settings.get("Short") or "").strip()
    long_name = str(settings.get("Long") or "").strip()
    if short_name and long_name and short_name.lower() != long_name.lower():
        return f"{short_name} - {long_name}"
    return short_name or long_name or pref_key


async def diagnose_report(guild: discord.Guild, lang: str,
                          channel: Optional[discord.abc.GuildChannel] = None) -> discord.Embed:
    """Permission report for a server: `channel` (if given), its squadron and every enabled route."""
    me = guild.me
    lines: list[str] = []

    if channel is not None:
        missing = _missing_perms(channel, me)
        lines.append(t(lang, "diagnostics.channel_permissions_header", channel_id=channel.id))
        for name in ("View Channel", "Send Messages", "Attach Files", "Embed Links", "Read Message History"):
            lines.append(f"  {'❌' if name in missing else '✅'} {name}")
        if missing:
            lines.append(t(lang, "diagnostics.perms_needed"))
        lines.append("")

    guild_sq = (await load_json(SQUADRONS_JSON_PATH, {})).get(str(guild.id), {})
    lines.append(t(lang, "diagnostics.server_squadron_header"))
    if guild_sq:
        lines.append(t(lang, "diagnostics.server_squadron_short", short=guild_sq.get("SQ_ShortHand_Name", "N/A")))
        lines.append(t(lang, "diagnostics.server_squadron_long", long=guild_sq.get("SQ_LongHandName", "N/A")))
    else:
        lines.append(t(lang, "diagnostics.server_squadron_not_set"))
    lines.append("")

    prefs = await load_guild_preferences(guild.id)
    lines.append(t(lang, "diagnostics.autolog_prefs_header"))
    has_logs = False
    for key, cfg in prefs.items():
        if not isinstance(cfg, dict) or is_foreign_pref_entry(cfg):
            continue
        name = _pref_target_name(str(key), cfg)
        key_note = f" (`{key}`)" if name != str(key) else ""
        for notif_type, raw in cfg.items():
            if notif_type in ("Short", "Long") or not raw or "DISABLED" in str(raw).upper():
                continue
            has_logs = has_logs or notif_type == "Logs"
            m = re.search(r"\b(\d{17,19})\b", str(raw))
            chan_id = int(m.group(1)) if m else None
            target = guild.get_channel(chan_id) if chan_id else None
            if chan_id is None:
                icon, status = "❌", t(lang, "diagnostics.invalid_channel_id")
            elif target is None:
                icon, status = "❌", t(lang, "diagnostics.channel_not_found")
            else:
                missing = _missing_perms(target, me)
                icon, status = ("❌", f" (missing {', '.join(missing)})") if missing else ("✅", "")
            here = t(lang, "diagnostics.selected_channel_tag") if channel and chan_id == channel.id else ""
            ref = f"<#{chan_id}>" if chan_id else "`unresolved channel`"
            lines.append(f"  {icon} {notif_type}: `{name}`{key_note} -> {ref}{here}{status}")
    if not prefs:
        lines.append(t(lang, "diagnostics.autolog_none_configured"))
        lines.append(t(lang, "diagnostics.autolog_setup_hint"))
    elif not has_logs:
        lines.append(t(lang, "diagnostics.autolog_no_logs_channels"))
        lines.append(t(lang, "diagnostics.autolog_enable_hint"))

    embed = discord.Embed(title=t(lang, "diagnostics.title"), description="\n".join(lines)[:4096],
                          color=discord.Color.blue())
    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    return embed


@is_blacklisted()
@is_admin()
@app_commands.guild_only()
@bot.tree.command(
    name="diagnose-perms",
    description=command_locale("Diagnose autolog permissions for this channel", "commands.diagnose_perms.description")
)
async def diagnose_perms(interaction: discord.Interaction):
    """Check the bot's permissions here and in every channel the server routes posts to."""
    await collect_command_stats(interaction)
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    lang = await guild_lang(guild.id) if guild else "en"
    channel = interaction.channel
    if guild is None or not isinstance(channel, discord.abc.GuildChannel):
        await interaction.followup.send(t(lang, "common.could_not_resolve_channel"), ephemeral=True)
        return
    await interaction.followup.send(embed=await diagnose_report(guild, lang, channel), ephemeral=True)


@diagnose_perms.error
async def diagnose_perms_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# /quick-log: post a squadron's recent games to this channel.
# ---------------------------------------------------------------------------

@is_blacklisted()
@is_admin()
@app_commands.guild_only()
@bot.tree.command(
    name="quick-log",
    description=command_locale("Quickly set an alarm for this squadron in this channel", "commands.quick_log.description")
)
@app_commands.describe(
    squadron_name=command_locale("The SHORT name of the squadron to monitor", "commands.quick_log.squadron_name"),
    type=command_locale("Choose Logs, Points, Member Join/Leave, Leaderboard, Weekly BR, or Both", "commands.quick_log.type")
)
@app_commands.choices(type=[
    app_commands.Choice(name=command_locale("Logs", "commands.quick_log.choice_logs"), value="Logs"),
    app_commands.Choice(name=command_locale("Points", "commands.quick_log.choice_points"), value="Points"),
    app_commands.Choice(name=command_locale("Member Join/Leave", "commands.quick_log.choice_player_leave"), value="Leave"),
    app_commands.Choice(name=command_locale("Leaderboard", "commands.quick_log.choice_leaderboard"), value="Leaderboard"),
    app_commands.Choice(name=command_locale("Weekly BR", "commands.quick_log.choice_weekly_br"), value="WeeklyBR"),
    app_commands.Choice(name=command_locale("Both Logs and Points", "commands.quick_log.choice_both"), value="Both"),
])
@discord.app_commands.autocomplete(squadron_name=squadron_autocomplete)
async def quick_log(
    interaction: discord.Interaction,
    squadron_name: str = "",
    type: str = "Logs"
):
    """Set a Logs, Points, Member Join/Leave, Leaderboard, Weekly BR, or Both alarm for a squadron.

    Resolves the squadron name, validates the alarm type, writes the channel
    preference to the guild's preferences JSON, and confirms.

    Args:
        interaction: The Discord interaction.
        squadron_name: Short name of the squadron to monitor (empty = wildcard
            for Logs and Weekly BR).
        type: Alarm type -- Logs, Points, Member Join/Leave, Leaderboard, Weekly BR, or Both.
    """
    await collect_command_stats(interaction)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'
    alarm_type = _QUICK_LOG_TYPES.get(type.lower())
    if alarm_type is None:
        await interaction.response.send_message(t(lang, "quick_log.invalid_type"), ephemeral=True)
        return
    await interaction.response.defer()

    preferences = await load_guild_preferences(interaction.guild.id)  # type: ignore
    logging.info(f"Loaded preferences for guild {interaction.guild.id}")  # type: ignore
    target = await _quick_log_target(alarm_type, squadron_name)
    if isinstance(target, str):
        args = {"squadron": esc(squadron_name)} if target == "quick_log.squadron_not_resolved" else {}
        await interaction.followup.send(t(lang, target, **args), ephemeral=True)
        return
    pref_key, long_name, short_name = target

    channel_id = interaction.channel.id  # type: ignore
    entry = preferences.setdefault(pref_key, {})
    if isinstance(entry, dict):
        # Names kept on the entry, so a stale squadrons_data lookup later
        # still has something to show.
        if short_name is not None and long_name:
            entry["Long"] = long_name
        if short_name:
            entry["Short"] = short_name
    for route in (("Logs", "Points") if alarm_type == "Both" else (alarm_type,)):
        entry[route] = f"<#{channel_id}>"

    if not await save_guild_preferences(interaction.guild.id, preferences):  # type: ignore
        await interaction.followup.send(t(lang, "quick_log.save_failed"), ephemeral=True)
        return
    guild_id = str(interaction.guild_id)
    logging.info(f"Saved preferences for guild {guild_id}")
    await interaction.followup.send(_quick_log_confirmation(lang, alarm_type, long_name), ephemeral=True)
    logging.info(
        f"{interaction.guild.name} ({guild_id}) is now setting {alarm_type} alarm for "  # type: ignore
        f"{long_name} in channel ID {channel_id}"
    )


#: /quick-log type (any case) -> the prefs route it sets ("Both" sets Logs and Points).
_QUICK_LOG_TYPES = {
    "logs": "Logs", "points": "Points",
    "leave": "Leave", "player leave": "Leave", "player_leave": "Leave",
    "leaderboard": "Leaderboard", "leaderboards": "Leaderboard",
    "weeklybr": "WeeklyBR", "both": "Both", "all": "Both",
}


async def _quick_log_target(alarm_type: str, squadron_name: str):
    """(prefs key, display name, short name) for the route, or the locale key
    of the error to show.

    Squadrons are keyed by clan id, so a rename does not orphan the entry; the
    short name is None for the special keys (Global, everything).
    """
    if alarm_type == "Leaderboard":
        return "Global", "Global", None
    if alarm_type == "WeeklyBR" and not squadron_name:
        return "everything", "everything", None  # Weekly BR for the top squadrons
    if not squadron_name:
        return "quick_log.squadron_required"
    if squadron_name in ("*", "everything", "all"):
        if alarm_type not in ("Logs", "WeeklyBR"):
            return "quick_log.wildcard_logs_only"
        return "everything", "everything", None
    clan = await resolve_clan(short=squadron_name)
    if not clan or clan.get("long_name") == "<unresolved>":
        return "quick_log.squadron_not_resolved"
    long_name = str(clan.get("long_name") or "")
    pref_key = str(clan["clan_id"]) if clan.get("clan_id") else long_name
    return pref_key, long_name, str(clan.get("short_name") or "")


def _quick_log_confirmation(lang: str, alarm_type: str, long_name: str) -> str:
    if alarm_type == "Leaderboard":
        return t(lang, "quick_log.leaderboard_set")
    if alarm_type == "WeeklyBR":
        if long_name == "everything":
            return t(lang, "quick_log.weekly_br_wildcard_set")
        return t(lang, "quick_log.weekly_br_squadron_set", squadron=esc(long_name))
    if alarm_type == "Both":
        return t(lang, "quick_log.both_set", squadron=esc(long_name))
    label = t(lang, "commands.quick_log.choice_player_leave") if alarm_type == "Leave" else alarm_type
    return t(lang, "quick_log.alarm_set", alarm_type=label, squadron=esc(long_name))


@quick_log.error
async def quick_log_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# /language and the Translate Message context menu (DeepL).
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# /language: the guild's bot language.
# ---------------------------------------------------------------------------

class LanguageListSelect(discord.ui.Select):
    """Dropdown select for choosing the bot's display language for a server."""

    def __init__(self, lang: str = 'en'):
        self.lang = lang
        # Mapping of displayed language names to canonical stored values
        self.language_mapping = {
            "English": "<English>",
            "Français": "<French>",
            "Italiano": "<Italian>",
            "Deutsch": "<German>",
            "Español": "<Spanish>",
            "Русский": "<Russian>",
            "Polski": "<Polish>",
            "Čeština": "<Czech>",
            "简体中文": "<Chinese>",
            "Português": "<Portuguese>",
            "Українська": "<Ukrainian>",
        }

        options = [
            discord.SelectOption(label=label, value=label)
            for label in self.language_mapping
        ]

        super().__init__(
            placeholder=t(lang, "language.select_placeholder"),
            min_values=1,
            max_values=1,
            options=options
        )

    async def callback(self, interaction: discord.Interaction):
        guild_id = interaction.guild.id # type: ignore
        guild_name = interaction.guild.name # type: ignore
        features = await load_features(guild_id)

        selected_display = self.values[0]
        canonical_value = self.language_mapping.get(selected_display, f"<{selected_display}>")

        features["Language"] = canonical_value
        await save_features(guild_id, features)

        await interaction.response.send_message(t(self.lang, "language.language_set", language=selected_display), ephemeral=True)
        logging.info(f"Guild {guild_name} ({guild_id}) set their language to {canonical_value}")


class LanguageListView(discord.ui.View):
    """View wrapper containing the LanguageListSelect dropdown for /language."""

    def __init__(self, lang: str = 'en'):
        super().__init__()
        self.add_item(LanguageListSelect(lang))


@is_blacklisted()
@is_admin()
@app_commands.guild_only()
@bot.tree.command(name="language",description=command_locale("Change the bot's language.", "commands.language.description"))
async def language(interaction: discord.Interaction):
    """Present a dropdown to change the bot's display language for this server."""
    await collect_command_stats(interaction)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'
    view = LanguageListView(lang)
    await interaction.response.send_message(t(lang, "language.prompt"), view=view, ephemeral=True)


@language.error
async def language_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# The Translate Message context menu (DeepL).
# ---------------------------------------------------------------------------

# Map target‐codes → (native name, English name)
LANGUAGE_OPTIONS = {
    "RU":      ("Русский",           "Russian"),
    #"EN-US":   ("English (US)",     "English (US)"),
    "EN-GB":   ("English",           "English"),
    "UK":      ("Українська",        "Ukrainian"),
    "ES":      ("Español",           "Spanish"),
    "FR":      ("Français",          "French"),
    "DE":      ("Deutsch",           "German"),
    "ZH-HANS": ("简体中文",           "Chinese"),
    "JA":      ("日本語",             "Japanese"),
    "KO":      ("한국어",             "Korean"),
    "IT":      ("Italiano",          "Italian"),
    "PT-PT":   ("Português",         "Portuguese"),
    #"PT-BR":   ("Português (Brasil)","Portuguese (Brazil)"),
    "PL":      ("Polski",            "Polish"),
    "LT":      ("Lietuvių",          "Lithuanian"),
    "LV":      ("Latviešu",          "Latvian"),
    "ET":      ("Eesti",             "Estonian"),
    #"DA":      ("Dansk",            "Danish"),
    "FI":      ("Suomi",             "Finnish"),
    #"ID":      ("Bahasa Indonesia", "Indonesian"),
    #"NB":      ("Norsk bokmål",     "Norwegian"),
    "NL":      ("Nederlands",        "Dutch"),
    "SV":      ("Svenska",           "Swedish"),
    "CS":      ("Čeština",           "Czech"),
    #"SK":      ("Slovenčina",       "Slovak"),
    #"SL":      ("Slovenščina",      "Slovenian"),
    "RO":      ("Română",            "Romanian"),
    "BG":      ("Български",         "Bulgarian"),
    "EL":      ("Ελληνικά",          "Greek"),
    "HU":      ("Magyar",            "Hungarian"),
    "AR":      ("العربية",          "Arabic"),
    "TR":      ("Türkçe",            "Turkish"),
}

DEEPL_API_KEY = DEEPL_KEY
translator = deepl.Translator(DEEPL_API_KEY) if DEEPL_API_KEY else None


def perform_translation(text: str, target_language: str) -> str:
    """Translate text to the target language using the DeepL API.

    Args:
        text: The text to translate.
        target_language: DeepL target language code (e.g. "DE", "FR").

    Returns:
        Translated text, or an error message if translation fails.
    """
    if not translator:
        return "Translation unavailable (DeepL not configured)"
    try:
        result = translator.translate_text(text, target_lang=target_language.upper())
        return result.text # type: ignore
    except Exception as e:
        logging.error(f"Translation failed: {e}")
        return "Translation failed"


# ── UI Components ─────────────────────────────────────────────────────────────

class LanguageSelect(discord.ui.Select):
    """Dropdown for selecting a target language to translate a message via DeepL."""

    def __init__(self, original_message: discord.Message, lang: str = "en"):
        options = [
            discord.SelectOption(
                label=f"{native} ({english})",
                value=code
            )
            for code, (native, english) in LANGUAGE_OPTIONS.items()
        ]
        super().__init__(
            placeholder=t(lang, "language.translate_placeholder"),
            min_values=1, max_values=1,
            options=options
        )
        self._msg = original_message

    async def callback(self, interaction: discord.Interaction):
        target = self.values[0]
        text = self._msg.content
        translated = await asyncio.to_thread(perform_translation, text, target)
        await interaction.response.send_message(
            f"**{self._msg.author.display_name} → {LANGUAGE_OPTIONS[target][1]}:**\n{translated}",
            ephemeral=True
        )
        self.view.stop() # type: ignore


class LanguageView(discord.ui.View):
    """View wrapper containing the LanguageSelect dropdown for the Translate Message context menu."""

    def __init__(self, message: discord.Message, lang: str = "en"):
        super().__init__(timeout=1200)
        self.add_item(LanguageSelect(message, lang=lang))


# ── Replace your TranslatorCog/slash-command with this context menu ─────────

@bot.tree.context_menu(name=command_locale("Translate Message", "commands.translate_message.name"))
async def translate_message(
    interaction: discord.Interaction,
    message: discord.Message
):
    """Right-click any message → Apps → Translate Message."""
    lang = await guild_lang(interaction.guild.id) if interaction.guild else "en"
    view = LanguageView(message, lang=lang)
    await interaction.response.send_message(
        t(lang, "language.translate_prompt"),
        view=view,
        ephemeral=True
    )


# ---------------------------------------------------------------------------
# Player reports: /report and /report-search.
#
# Server admins and the dev team file a report against a Discord user, one or
# more War Thunder IDs, or both. Every report goes into one shared reports.db, so
# a search from any server sees the reports from all servers. The join and leave
# alarm counts the reports against a War Thunder ID.
# ---------------------------------------------------------------------------

REASON_MAX_LEN = 1000
#: A search shows this many reports, newest first.
SEARCH_LIMIT = 25

_DISCORD_ID_RE = re.compile(r"<@!?(\d{15,20})>|(\d{15,20})")
_WT_ID_RE = re.compile(r"\d{1,12}")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    TEXT NOT NULL,
    guild_name  TEXT,
    squadron    TEXT,
    reporter_id TEXT NOT NULL,
    discord_id  TEXT,
    reason      TEXT NOT NULL,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reports_discord_id ON reports(discord_id);
CREATE TABLE IF NOT EXISTS report_wt_ids (
    report_id INTEGER NOT NULL REFERENCES reports(id),
    uid       TEXT NOT NULL,
    PRIMARY KEY (report_id, uid)
);
CREATE INDEX IF NOT EXISTS idx_report_wt_ids_uid ON report_wt_ids(uid);
"""


async def count_reports_for_uid(uid: str) -> int:
    """Return how many reports name this War Thunder ID, 0 when there is no reports.db yet."""
    if not REPORTS_DB_PATH.exists():
        return 0
    try:
        async with aiosqlite.connect(f"file:{REPORTS_DB_PATH}?mode=ro", uri=True, timeout=10.0) as db:
            rows = await db.execute_fetchall(
                "SELECT COUNT(*) FROM report_wt_ids WHERE uid = ?", (str(uid),)
            )
    except Exception as e:
        logging.error("(REPORTS) Count failed for %s: %s", uid, e)
        return 0
    return int(rows[0][0]) if rows else 0


def _report_embed(lang: str, report: dict) -> discord.Embed:
    """Build the embed for one stored report."""
    embed = discord.Embed(
        title=t(lang, "reports.title", id=report["id"]),
        color=discord.Color.orange(),
        timestamp=datetime.fromtimestamp(report["created_at"], tz=timezone.utc),
    )
    # Two columns on two rows. Discord puts three inline fields on a row, so a
    # blank third field closes each row.
    cells = [
        (t(lang, "reports.field_discord"),
         f"<@{report['discord_id']}>\n`{report['discord_id']}`" if report.get("discord_id") else "-"),
        (t(lang, "reports.field_wt"),
         "\n".join(f"`{uid}`" for uid in report["wt_ids"].split(", ")) if report.get("wt_ids") else "-"),
        (t(lang, "reports.field_reason"), esc(report["reason"])),
        (t(lang, "reports.field_from"), esc(report["squadron"]) if report.get("squadron") else "-"),
    ]
    for n, (name, value) in enumerate(cells):
        embed.add_field(name=name, value=value, inline=True)
        if n % 2 == 1:
            embed.add_field(name="\u200b", value="\u200b", inline=True)
    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    return embed


def register_report_commands(bot: commands.Bot) -> None:
    """Register the /report and /report-search slash commands on the bot."""

    @is_blacklisted()
    @is_admin()
    @app_commands.guild_only()
    @bot.tree.command(
        name="report",
        description=command_locale("Report a player by Discord ID and War Thunder IDs", "commands.report.description"),
    )
    @app_commands.describe(
        discord_id=command_locale("The Discord user ID (or a mention) of the player", "commands.report.discord_id"),
        wt_ids=command_locale("One or more War Thunder player IDs, separated by spaces or commas", "commands.report.wt_ids"),
        reason=command_locale("Why you report this player (up to 1000 characters)", "commands.report.reason"),
    )
    async def report(
        interaction: discord.Interaction,
        discord_id: str,
        wt_ids: str,
        reason: app_commands.Range[str, 1, REASON_MAX_LEN],
    ) -> None:
        await collect_command_stats(interaction)
        lang = await guild_lang(interaction.guild_id) if interaction.guild_id else "en"

        m = _DISCORD_ID_RE.fullmatch(discord_id.strip())
        if not m:
            await interaction.response.send_message(
                t(lang, "reports.bad_discord_id", value=esc(discord_id.strip())), ephemeral=True
            )
            return
        target_discord = m.group(1) or m.group(2)

        uids: list[str] = []
        for token in re.split(r"[\s,;]+", wt_ids):
            if not token:
                continue
            if not _WT_ID_RE.fullmatch(token):
                await interaction.response.send_message(
                    t(lang, "reports.bad_wt_id", value=esc(token)), ephemeral=True
                )
                return
            if token not in uids:
                uids.append(token)

        if not uids:
            await interaction.response.send_message(t(lang, "reports.need_target"), ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        guild_id = str(interaction.guild_id)
        guild_sq = (await load_json(SQUADRONS_JSON_PATH, {})).get(guild_id, {})
        squadron = guild_sq.get("SQ_ShortHand_Name") or None
        guild_name = interaction.guild.name if interaction.guild else None

        record = {
            "guild_id": guild_id,
            "guild_name": guild_name,
            "squadron": squadron,
            "reporter_id": str(interaction.user.id),
            "discord_id": target_discord,
            "reason": reason.strip(),
            "created_at": int(time.time()),
            "wt_ids": ", ".join(uids) or None,
        }
        try:
            async with aiosqlite.connect(REPORTS_DB_PATH, timeout=30.0) as db:
                await db.executescript(_SCHEMA)
                cur = await db.execute(
                    """INSERT INTO reports
                       (guild_id, guild_name, squadron, reporter_id, discord_id, reason, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (record["guild_id"], record["guild_name"], record["squadron"],
                     record["reporter_id"], record["discord_id"], record["reason"],
                     record["created_at"]),
                )
                record["id"] = cur.lastrowid
                await db.executemany(
                    "INSERT INTO report_wt_ids (report_id, uid) VALUES (?, ?)",
                    [(record["id"], uid) for uid in uids],
                )
                await db.commit()
        except Exception as e:
            logging.error("(REPORTS) Save failed in guild %s: %s", guild_id, e)
            await interaction.followup.send(t(lang, "reports.save_failed"), ephemeral=True)
            return

        logging.info(
            "(REPORTS) #%s by %s in guild %s: discord=%s wt=%s",
            record["id"], record["reporter_id"], guild_id, target_discord, uids,
        )
        await interaction.followup.send(embed=_report_embed(lang, record), ephemeral=True)

    @is_blacklisted()
    @is_admin()
    @app_commands.guild_only()
    @bot.tree.command(
        name="report-search",
        description=command_locale("Find the reports on a Discord ID or a War Thunder ID", "commands.report_search.description"),
    )
    @app_commands.describe(
        query=command_locale("A Discord user ID (or a mention) or a War Thunder player ID", "commands.report_search.query"),
    )
    async def report_search(interaction: discord.Interaction, query: str) -> None:
        await collect_command_stats(interaction)
        lang = await guild_lang(interaction.guild_id) if interaction.guild_id else "en"

        raw = query.strip()
        m = _DISCORD_ID_RE.fullmatch(raw)
        if m:
            key = m.group(1) or m.group(2)
        elif _WT_ID_RE.fullmatch(raw):
            key = raw
        else:
            await interaction.response.send_message(t(lang, "reports.bad_query"), ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        total, found = 0, []
        where = "r.discord_id = ? OR r.id IN (SELECT report_id FROM report_wt_ids WHERE uid = ?)"
        keys = ("id", "guild_id", "guild_name", "squadron", "reporter_id",
                "discord_id", "reason", "created_at", "wt_ids")
        try:
            if REPORTS_DB_PATH.exists():
                async with aiosqlite.connect(f"file:{REPORTS_DB_PATH}?mode=ro", uri=True, timeout=10.0) as db:
                    total = (await db.execute_fetchall(
                        f"SELECT COUNT(*) FROM reports r WHERE {where}", (key, key)
                    ))[0][0]
                    rows = await db.execute_fetchall(
                        f"""SELECT r.id, r.guild_id, r.guild_name, r.squadron, r.reporter_id,
                                   r.discord_id, r.reason, r.created_at,
                                   (SELECT GROUP_CONCAT(uid, ', ') FROM report_wt_ids w WHERE w.report_id = r.id)
                            FROM reports r WHERE {where}
                            ORDER BY r.created_at DESC, r.id DESC LIMIT ?""",
                        (key, key, SEARCH_LIMIT),
                    )
                    found = [dict(zip(keys, row)) for row in rows]
        except Exception as e:
            logging.error("(REPORTS) Search failed for %s: %s", key, e)
            await interaction.followup.send(t(lang, "reports.search_failed"), ephemeral=True)
            return

        if not found:
            await interaction.followup.send(t(lang, "reports.none_found", query=key), ephemeral=True)
            return

        embeds = [_report_embed(lang, report) for report in found]
        if total > len(found):
            embeds[-1].set_footer(text=f"{DEFAULT_FOOTER_CAT} · " + t(
                lang, "reports.shown_limit", shown=len(found), count=total))

        # A message holds at most 10 embeds and 6000 characters across them.
        batches: list[list[discord.Embed]] = [[]]
        size = 0
        for embed in embeds:
            if len(batches[-1]) == 10 or size + len(embed) > 5500:
                batches.append([])
                size = 0
            batches[-1].append(embed)
            size += len(embed)

        for batch in batches:
            await interaction.followup.send(embeds=batch, ephemeral=True)


# ---------------------------------------------------------------------------
# [DEV] commands: health dashboard, canned queries, another server's permission report.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# [DEV] owner commands: health dashboard and canned queries.
# ---------------------------------------------------------------------------

@is_blacklisted()
@bot.tree.command(name="bot-status-dev", description="[DEV] View bot health dashboard")
async def bot_status(interaction: discord.Interaction):
    """Display the bot health dashboard: uptime, guilds, task statuses, WebSocket info, and avg TTL (last 30)."""
    await collect_command_stats(interaction)
    if not await is_bot_owner(interaction):
        await interaction.response.send_message(t("en", "dev.restricted_bot_owner"), ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    snapshot = await get_health_snapshot()

    # Uptime
    started = snapshot.get("bot_started_at", 0)
    uptime_s = int(time_module.time() - started) if started else 0
    hours, rem = divmod(uptime_s, 3600)
    minutes, seconds = divmod(rem, 60)
    uptime_str = f"{hours}h {minutes}m {seconds}s"

    embed = discord.Embed(
        title=t("en", "dev.health_title"),
        color=discord.Color.green(),
    )
    embed.add_field(name=t("en", "dev.health_uptime"), value=uptime_str, inline=True)
    embed.add_field(name=t("en", "dev.health_guilds"), value=str(snapshot.get("guild_count", 0)), inline=True)
    embed.add_field(
        name=t("en", "dev.health_games_processed"),
        value=f"1h: {snapshot.get('games_processed_1h', 0)} | 24h: {snapshot.get('games_processed_24h', 0)}",
        inline=False,
    )

    # Arrival rate and both backlogs. Ingest hands the Discord fan-out to a
    # worker, so the websocket queue and the dispatch queue fall behind
    # independently and each needs its own reading.
    try:
        load = get_game_load()
        wait = load["oldest_wait_seconds"]
        load_value = (
            f"**Rate:** {load['per_hour']}/h (from {load['games_10m']} in 10m)\n"
            f"**WS queue:** {load['ws_queue']} replays waiting to save\n"
            f"**Dispatch:** {load['pending_games']} game(s) in "
            f"{load['pending_batches']} batch(es), oldest {wait:.0f}s\n"
            f"{'✅ keeping up' if load['keeping_up'] else '⚠️ behind'}"
        )
        if not load["keeping_up"]:
            embed.color = discord.Color.orange()
    except Exception as e:
        load_value = f"⚠️ {e}"
    embed.add_field(name=t("en", "dev.health_game_load"), value=load_value, inline=False)

    # Task statuses
    tasks_info = snapshot.get("tasks", {})
    if tasks_info:
        lines = []
        for name, info in sorted(tasks_info.items()):
            status_icon = "\u2705" if info.get("status") == "ok" else "\u274c"
            last_run = info.get("last_run", 0)
            ago = f"<t:{int(last_run)}:R>" if last_run else t("en", "dev.health_never")
            errs = info.get("error_count", 0)
            line = f"{status_icon} **{name}** — {ago}"
            if errs:
                line += " " + t("en", "dev.health_errors", count=errs)
            lines.append(line)
        embed.add_field(name=t("en", "dev.health_tasks"), value="\n".join(lines), inline=False)

    # WebSocket statuses
    ws_info = snapshot.get("websocket", {})
    if ws_info:
        ws_lines = []
        for name, info in ws_info.items():
            connected = "\u2705" if info.get("connected") else "\u274c"
            last_msg = info.get("last_message_at", 0)
            ago = f"<t:{int(last_msg)}:R>" if last_msg else t("en", "dev.health_never")
            count = info.get("messages_processed", 0)
            ws_lines.append(f"{connected} **{name}** — " + t("en", "dev.health_last_msg", ago=ago, count=count))
        embed.add_field(name=t("en", "dev.health_websocket"), value="\n".join(ws_lines), inline=False)

    # Avg TTL (Spectra receive delay) for the last 30 games
    try:
        ttl_stats = await get_recent_ttl_stats(limit=30)
        if ttl_stats["avg_delay"] is not None:
            a_min, a_sec = divmod(ttl_stats["avg_delay"], 60)
            mn_min, mn_sec = divmod(ttl_stats["min_delay"], 60)
            mx_min, mx_sec = divmod(ttl_stats["max_delay"], 60)
            ttl_value = (
                f"**Avg:** {a_min}m{a_sec:02d}s • "
                f"**Min:** {mn_min}m{mn_sec:02d}s • "
                f"**Max:** {mx_min}m{mx_sec:02d}s • "
                f"**N:** {ttl_stats['sample_size']}"
            )
        else:
            ttl_value = t("en", "dev.health_never")
    except Exception as e:
        ttl_value = f"⚠️ {e}"
    embed.add_field(name=t("en", "dev.health_avg_ttl"), value=ttl_value, inline=False)

    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    await interaction.followup.send(embed=embed, ephemeral=True)


# ── /query — predefined admin queries ───────────────────────────────────

QUERY_CHOICES = [
    # Squadrons (squadrons.db)
    app_commands.Choice(name="All squadrons with points",              value="sq_with_points"),
    app_commands.Choice(name="Top 20 squadrons by rating",            value="sq_top20"),
    app_commands.Choice(name="Squadron member count breakdown",       value="sq_member_counts"),
    app_commands.Choice(name="Total squadrons stored",                value="sq_total"),
    # SQB (sq_battles.db)
    app_commands.Choice(name="Total stored games",                    value="sqb_total_games"),
    app_commands.Choice(name="Games in last 24 hours",                value="sqb_games_24h"),
    app_commands.Choice(name="Games in last 7 days",                  value="sqb_games_7d"),
    app_commands.Choice(name="Games in last 30 days",                 value="sqb_games_30d"),
    app_commands.Choice(name="Most active players (top 20)",          value="sqb_active_players"),
    app_commands.Choice(name="Most played maps (top 15)",             value="sqb_top_maps"),
    app_commands.Choice(name="Spectra receive delay (last 20 games)", value="sqb_receive_delay"),
    # Command usage (COMMAND_DATA.db)
    app_commands.Choice(name="Command usage (top 20)",                value="cmd_top20"),
    app_commands.Choice(name="Command usage (last 24h)",              value="cmd_last24h"),
    app_commands.Choice(name="Command usage by guild (top 15)",       value="cmd_by_guild"),
]


async def _rows(db_path, sql: str, params=()) -> list:
    async with aiosqlite.connect(db_path, timeout=10.0) as db:
        return list(await db.execute_fetchall(sql, params))


async def _count(db_path, sql: str, params=()) -> int:
    return (await _rows(db_path, sql, params))[0][0]


def _numbered(rows, line) -> str:
    """'**1.** ...' lines, one per row."""
    return "\n".join(f"**{i}.** {line(r)}" for i, r in enumerate(rows, 1))


_RATED = "FROM squadrons_data WHERE clanrating IS NOT NULL AND clanrating > 0 "


async def _query_sq_with_points(now: int) -> tuple[str, str]:
    rows = await _rows(SQUADRONS_DB_PATH, "SELECT short_name, long_name, clanrating " + _RATED
                       + "ORDER BY clanrating DESC")
    body = _numbered(rows[:50], lambda r: f"{esc(r[0])} ({esc(r[1])}) — {int(r[2]):,}")
    if len(rows) > 50:
        body += f"\n\n*… and {len(rows) - 50} more*"
    return f"Squadrons With Points ({len(rows)})", body or "None"


async def _query_sq_top20(now: int) -> tuple[str, str]:
    rows = await _rows(SQUADRONS_DB_PATH, "SELECT short_name, long_name, clanrating, members " + _RATED
                       + "ORDER BY clanrating DESC LIMIT 20")
    return "Top 20 Squadrons by Rating", _numbered(
        rows, lambda r: f"{esc(r[0])} ({esc(r[1])}) — {int(r[2]):,} pts, {r[3] or '?'} members") or "No data"


async def _query_sq_member_counts(now: int) -> tuple[str, str]:
    rows = await _rows(SQUADRONS_DB_PATH,
                       "SELECT sd.short_name, COUNT(sm.uid) as cnt "
                       "FROM squadrons_data sd "
                       "LEFT JOIN squadron_members sm ON sd.clan_id = sm.clan_id "
                       "GROUP BY sd.clan_id "
                       "ORDER BY cnt DESC LIMIT 25")
    return "Squadron Member Counts (Top 25)", _numbered(rows, lambda r: f"{esc(r[0])} — {r[1]} members") or "No data"


async def _query_sq_total(now: int) -> tuple[str, str]:
    total = await _count(SQUADRONS_DB_PATH, "SELECT COUNT(*) FROM squadrons_data")
    rated = await _count(SQUADRONS_DB_PATH, "SELECT COUNT(*) " + _RATED)
    members = await _count(SQUADRONS_DB_PATH, "SELECT COUNT(*) FROM squadron_members")
    return "Squadrons DB Summary", (
        f"**Total squadrons stored:** {total:,}\n"
        f"**With points (rating > 0):** {rated:,}\n"
        f"**Total members tracked:** {members:,}"
    )


async def _battle_counts(where: str = "", params=()) -> tuple[int, int, int]:
    """(matches, player-vehicle entries, unique players) in sq_battles.db."""
    return (await _count(SQ_BATTLES_DB_PATH, "SELECT COUNT(*) FROM match_summary" + where, params),
            await _count(SQ_BATTLES_DB_PATH, "SELECT COUNT(*) FROM player_games_hist" + where, params),
            await _count(SQ_BATTLES_DB_PATH, "SELECT COUNT(DISTINCT UID) FROM player_games_hist" + where, params))


async def _query_sqb_total_games(now: int) -> tuple[str, str]:
    matches, entries, players = await _battle_counts()
    return "SQ Battles DB Summary", (
        f"**Total matches:** {matches:,}\n"
        f"**Total player-vehicle entries:** {entries:,}\n"
        f"**Unique players:** {players:,}"
    )


def _query_sqb_games(seconds: int, label: str):
    async def query(now: int) -> tuple[str, str]:
        matches, entries, players = await _battle_counts(" WHERE endtime_unix >= ?", (now - seconds,))
        return f"SQ Battles — Last {label}", (
            f"**Matches:** {matches:,}\n"
            f"**Player-vehicle entries:** {entries:,}\n"
            f"**Unique players:** {players:,}"
        )
    return query


async def _query_sqb_active_players(now: int) -> tuple[str, str]:
    rows = await _rows(SQ_BATTLES_DB_PATH,
                       "SELECT nick, COUNT(DISTINCT session_id) as games "
                       "FROM player_games_hist "
                       "GROUP BY UID "
                       "ORDER BY games DESC LIMIT 20")
    return "Most Active Players (All Time)", _numbered(rows, lambda r: f"{esc(r[0])} — {r[1]:,} games") or "No data"


async def _query_sqb_top_maps(now: int) -> tuple[str, str]:
    rows = await _rows(SQ_BATTLES_DB_PATH,
                       "SELECT map_name, COUNT(*) as cnt "
                       "FROM match_summary "
                       "WHERE map_name IS NOT NULL AND map_name != '' "
                       "GROUP BY map_name "
                       "ORDER BY cnt DESC LIMIT 15")
    return "Most Played Maps", _numbered(rows, lambda r: f"{esc(r[0])} — {r[1]:,} games") or "No data"


def _minutes(seconds: int) -> str:
    m, s = divmod(seconds, 60)
    return f"{m}m{s:02d}s"


async def _query_sqb_receive_delay(now: int) -> tuple[str, str]:
    title = "Spectra Receive Delay (Last 20 Games)"
    rows = await _rows(SQ_BATTLES_DB_PATH,
                       "SELECT session_id, endtime_unix, received_unix "
                       "FROM match_summary "
                       "WHERE received_unix IS NOT NULL AND endtime_unix IS NOT NULL "
                       "ORDER BY endtime_unix DESC LIMIT 20")
    if not rows:
        return title, "No data yet — `received_unix` is only populated for games processed after this build."
    delays = [int(r[2]) - int(r[1]) for r in rows]
    lines = [
        f"`{r[0]}` end {datetime.fromtimestamp(int(r[1]), tz=timezone.utc).strftime('%m-%d %H:%M:%S')}Z"
        f" → +{_minutes(max(d, 0))}"
        for r, d in zip(rows, delays)
    ]
    header = (f"**Avg:** {_minutes(int(sum(delays) / len(delays)))} • **Min:** {_minutes(min(delays))} • "
              f"**Max:** {_minutes(max(delays))} • **N:** {len(rows)}\n\n")
    return title, header + "\n".join(lines)


_USAGE_BY_COMMAND = ("SELECT command_name, COUNT(*) as cnt FROM command_usage {where}"
                     "GROUP BY command_name ORDER BY cnt DESC LIMIT 20")


async def _query_cmd_top20(now: int) -> tuple[str, str]:
    rows = await _rows(COMMAND_DATA_DB_PATH, _USAGE_BY_COMMAND.format(where=""))
    return "Command Usage (All Time, Top 20)", _numbered(rows, lambda r: f"/{r[0]} — {r[1]:,} uses") or "No data yet"


async def _query_cmd_last24h(now: int) -> tuple[str, str]:
    cutoff = now - 86400
    rows = await _rows(COMMAND_DATA_DB_PATH, _USAGE_BY_COMMAND.format(where="WHERE timestamp >= ? "), (cutoff,))
    total = await _count(COMMAND_DATA_DB_PATH, "SELECT COUNT(*) FROM command_usage WHERE timestamp >= ?", (cutoff,))
    header = f"**Total invocations (24h):** {total:,}\n\n"
    return "Command Usage (Last 24h)", header + (_numbered(rows, lambda r: f"/{r[0]} — {r[1]:,} uses") or "No data yet")


async def _query_cmd_by_guild(now: int) -> tuple[str, str]:
    rows = await _rows(COMMAND_DATA_DB_PATH,
                       "SELECT guild_id, COUNT(*) as cnt "
                       "FROM command_usage "
                       "WHERE guild_id IS NOT NULL "
                       "GROUP BY guild_id "
                       "ORDER BY cnt DESC LIMIT 15")

    def line(r) -> str:
        guild = bot.get_guild(int(r[0])) if r[0] else None
        return f"{esc(guild.name) if guild else f'ID: {r[0]}'} — {r[1]:,} uses"
    return "Command Usage by Guild (Top 15)", _numbered(rows, line) or "No data yet"


_QUERIES = {
    "sq_with_points": _query_sq_with_points,
    "sq_top20": _query_sq_top20,
    "sq_member_counts": _query_sq_member_counts,
    "sq_total": _query_sq_total,
    "sqb_total_games": _query_sqb_total_games,
    "sqb_games_24h": _query_sqb_games(86400, "24 Hours"),
    "sqb_games_7d": _query_sqb_games(604800, "7 Days"),
    "sqb_games_30d": _query_sqb_games(2592000, "30 Days"),
    "sqb_active_players": _query_sqb_active_players,
    "sqb_top_maps": _query_sqb_top_maps,
    "sqb_receive_delay": _query_sqb_receive_delay,
    "cmd_top20": _query_cmd_top20,
    "cmd_last24h": _query_cmd_last24h,
    "cmd_by_guild": _query_cmd_by_guild,
}


async def _run_query(query_key: str) -> tuple[str, str]:
    """Run a predefined query and return (title, body) strings."""
    query = _QUERIES.get(query_key)
    if query is None:
        return "Unknown Query", "Query not recognised."
    return await query(int(time_module.time()))


@is_blacklisted()
@bot.tree.command(name="query", description="[DEV] Run predefined database queries")
@app_commands.describe(query="Select a query to run")
@app_commands.choices(query=QUERY_CHOICES)
async def query_cmd(interaction: discord.Interaction, query: app_commands.Choice[str]):
    """Run a predefined read-only database query. Restricted to dev team and bot owner."""
    await collect_command_stats(interaction)
    if not await is_bot_owner(interaction):
        await interaction.response.send_message(t("en", "dev.restricted_bot_owner"), ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    try:
        title, body = await _run_query(query.value)
    except Exception as e:
        logging.error(f"[/query] Error running query '{query.value}': {e}", exc_info=True)
        await interaction.followup.send(t("en", "dev.query_failed", error=e), ephemeral=True)
        return

    # Discord embed description limit is 4096 chars
    if len(body) > 4000:
        body = body[:3997] + "…"

    embed = discord.Embed(title=title, description=body, color=discord.Color.blurple())
    embed.set_footer(text=f"{t('en', 'dev.query_prefix', name=query.name)} • {DEFAULT_FOOTER_CAT}")
    await interaction.followup.send(embed=embed, ephemeral=True)


@query_cmd.error
async def query_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# /view-guild-perms: the /diagnose-perms report for any server.
# ---------------------------------------------------------------------------

@is_blacklisted()
@bot.tree.command(name="view-guild-perms", description="[DEV] Diagnose configured autolog channel permissions for a server")
@app_commands.describe(server_id="Discord server ID to inspect")
async def view_guild_perms(interaction: discord.Interaction, server_id: str):
    """Run the autolog permission report for another server, for support."""
    await collect_command_stats(interaction)
    if not await is_bot_owner(interaction):
        await interaction.response.send_message(t("en", "dev.restricted_bot_owner"), ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    if not server_id.isdigit() or not (17 <= len(server_id) <= 19):
        await interaction.followup.send(t("en", "dev.invalid_server_id"), ephemeral=True)
        return

    guild = bot.get_guild(int(server_id))
    if guild is None:
        await interaction.followup.send(f"I am not in a server with ID `{esc(server_id)}`.", ephemeral=True)
        return

    embed = await diagnose_report(guild, "en")
    embed.set_author(name=f"{guild.name} ({guild.id})")
    await interaction.followup.send(embed=embed, ephemeral=True)
