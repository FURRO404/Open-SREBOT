"""Informational commands: /website, /credits, /schedule, /news, /help, /donate, /bot-status."""
import logging
import time as time_module
from datetime import datetime, timezone

import discord

from bot.client import bot
from bot.commands import is_blacklisted, permission_fail
from bot.config import DATA_DIR
from bot.schedule import SQB_SLOTS_POSTED
from bot.services.health import get_game_load, get_recent_ttl_stats
from bot.storage.files import load_json
from bot.storage.usage import collect_command_stats
from bot.text import DEFAULT_FOOTER_CAT, command_locale, guild_lang, t


@is_blacklisted()
@bot.tree.command(name="website", description=command_locale("Get a link to the SRE Bot website", "commands.website.description"))
async def website(interaction: discord.Interaction):
    """Send the SRE Bot website URL."""
    await collect_command_stats(interaction)
    await interaction.response.send_message("https://sre.pawjob.us/")


@website.error
async def website_perm_error(interaction, error):
    await permission_fail(interaction, error)


@is_blacklisted()
@bot.tree.command(name="credits", description=command_locale("View the team credited for building this", "commands.credits.description"))
async def credits(interaction: discord.Interaction):
    """Display the SRE Bot development team credits."""
    await collect_command_stats(interaction)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    embed = discord.Embed(
        title=t(lang, "misc.credits_title"),
        description="**Meowww**",
        color=discord.Color.gold()
    )
    embed.add_field(name=t(lang, "misc.credits_section_dev"), value=t(lang, "misc.credits_body_dev"), inline=False)
    embed.add_field(name=t(lang, "misc.credits_section_translators"), value=t(lang, "misc.credits_body_translators"), inline=False)
    embed.add_field(name="\u200b", value=t(lang, "misc.credits_footnote"), inline=False)
    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    await interaction.response.send_message(embed=embed, ephemeral=False)


_SCHEDULE_JSON = DATA_DIR / "SCHEDULE.json"


def _schedule_footer(lang: str) -> str:
    """Build timeslot footer with Discord timestamps for today's posted SQB slots."""
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    lines = []
    for name, posted_start, posted_end in SQB_SLOTS_POSTED:
        start_ts = int(today.replace(hour=posted_start.hour, minute=posted_start.minute).timestamp())
        end_ts   = int(today.replace(hour=posted_end.hour,   minute=posted_end.minute).timestamp())
        label = t(lang, "misc.schedule_timeslot_label", region=name)
        lines.append(f"{label}: **<t:{start_ts}:t> - <t:{end_ts}:t>**")
    return "\n".join(lines)


# ────────────────────────────────────────────────────────────────────────────


@is_blacklisted()
@bot.tree.command(name="schedule", description=command_locale("View the current season BR schedule", "commands.schedule.description"))
async def schedule_cmd(interaction: discord.Interaction):
    """Load SCHEDULE.json and display BR tiers with dates, highlighting the current tier."""
    await collect_command_stats(interaction)
    await interaction.response.defer()
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    if not _SCHEDULE_JSON.exists():
        await interaction.followup.send(
            embed=discord.Embed(
                title=t(lang, "misc.schedule_not_found_title"),
                description=t(lang, "misc.schedule_not_found_desc"),
                color=discord.Color.red()
            ),
            ephemeral=True
        )
        return

    entries = await load_json(_SCHEDULE_JSON, [])

    now = int(time_module.time())
    lines = []

    for entry in entries:
        br       = entry["max_br"]
        start_ts = entry["start"]
        end_ts   = entry["end"]
        br_str   = f"{br:.1f}"
        date_str = f"<t:{start_ts}:d> — <t:{end_ts}:d>"

        is_past    = now >= end_ts
        is_current = start_ts <= now < end_ts

        if is_past:
            lines.append(f"> ~~**{br_str} ({date_str})**~~")
        elif is_current:
            lines.append("")
            lines.append(f"> ▶ **{br_str} ({date_str})**")
            lines.append("")
        else:
            lines.append(f"> **{br_str} ({date_str})**")

    description = "\n".join(lines) + f"\n\n{_schedule_footer(lang)}"

    embed = discord.Embed(
        title=t(lang, "misc.schedule_title"),
        description=description,
        color=discord.Color.gold()
    )
    embed.set_footer(text=DEFAULT_FOOTER_CAT)

    await interaction.followup.send(embed=embed)


@schedule_cmd.error
async def schedule_error(interaction, error):
    await permission_fail(interaction, error)


# ── /news config ─────────────────────────────────────────────────────────────
_NEWS_JSON = DATA_DIR / "NEWS.json"


# ─────────────────────────────────────────────────────────────────────────────


@is_blacklisted()
@bot.tree.command(name="news", description=command_locale("View the latest SRE Bot news and announcements", "commands.news.description"))
async def news_cmd(interaction: discord.Interaction):
    """Load NEWS.json and display up to 10 news entries as embeds."""
    await collect_command_stats(interaction)
    await interaction.response.defer()
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    if not _NEWS_JSON.exists():
        await interaction.followup.send(
            embed=discord.Embed(
                title=t(lang, "misc.news_no_news_title"),
                description=t(lang, "misc.news_no_news_desc"),
                color=discord.Color.blurple()
            ),
            ephemeral=True
        )
        return

    all_entries = await load_json(_NEWS_JSON, [])

    # Filter out expired entries
    now_ts = int(time_module.time())
    entries = [e for e in all_entries if now_ts < e.get("expires", float("inf"))]

    if not entries:
        await interaction.followup.send(
            embed=discord.Embed(
                title=t(lang, "misc.news_no_news_title"),
                description=t(lang, "misc.news_no_news_desc"),
                color=discord.Color.blurple()
            ),
            ephemeral=True
        )
        return

    embeds = []
    for i, item in enumerate(entries[:10]):  # Discord max 10 embeds per message
        embed = discord.Embed(
            title=item.get("title", "Announcement"),
            description=item.get("body", ""),
            color=discord.Color.blurple()
        )
        if i == len(entries) - 1 or i == 9:
            embed.set_footer(text=t(lang, "misc.news_footer"))
        embeds.append(embed)

    await interaction.followup.send(embeds=embeds)


@news_cmd.error
async def news_error(interaction, error):
    await permission_fail(interaction, error)


@is_blacklisted()
@bot.tree.command(name="help", description=command_locale("View the guide, ToS, and support links", "commands.help.description"))
async def help(interaction: discord.Interaction):
    """Display the full command guide with documentation and support links."""
    await collect_command_stats(interaction)
    support_server = "https://discord.gg/BCvkK8JhPe"
    documentation_link = "https://sre.pawjob.us/docs"
    tos_link = "https://sre.pawjob.us/terms"
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    command_groups = [
        ("misc.help_group_admin", [
            ("/setup", "commands.setup.description"),
            ("/quick-log", "commands.quick_log.description"),
            ("/autolog-management", "commands.autolog_management.description"),
            ("/set-squadron", "commands.set_squadron.description"),
            ("/diagnose-perms", "commands.diagnose_perms.description"),
            ("/report", "commands.report.description"),
            ("/report-search", "commands.report_search.description"),
        ]),
        ("misc.help_group_squadron", [
            ("/sq-info", "commands.sq_info.description"),
            ("/sq-info-graph", "commands.sq_info_graph.description"),
            ("/sq-stats", "commands.sq_stats.description"),
            ("/squadron", "commands.squadron.description"),
            ("/sq-card", "commands.sq_card.description"),
            ("/comp", "commands.comp.description"),
            ("/vs", "commands.vs.description"),
            ("/recent", "commands.recent.description"),
            ("/session", "commands.session.description"),
        ]),
        ("misc.help_group_rankings", [
            ("/top", "commands.top.description"),
            ("/leaderboard", "commands.leaderboard.description"),
            ("/analytics", "commands.analytics.description"),
            ("/loss-calculator", "commands.loss_calculator.description"),
            ("/gain-calculator", "commands.gain_calculator.description"),
        ]),
        ("misc.help_group_players", [
            ("/player-stats", "commands.player_stats.description"),
            ("/view-player-games", "commands.view_player_games.description"),
            ("/view-match", "commands.view_match.description"),
            ("/compare", "commands.compare.description"),
            ("/card", "commands.card.description"),
            ("/set-player", "commands.set_player.description"),
        ]),
        ("misc.help_group_meta", [
            ("/meta", "commands.meta.description"),
        ]),
        ("misc.help_group_stacks", [
            ("/stack-create", "commands.stack_create.description"),
        ]),
        ("misc.help_group_settings", [
            ("/language", "commands.language.description"),
            ("/schedule", "commands.schedule.description"),
            ("/website", "commands.website.description"),
            ("/credits", "commands.credits.description"),
            ("/news", "commands.news.description"),
            ("/donate", "commands.donate.description"),
            ("/bot-status", "commands.bot_status.description"),
            ("Translate Message", "misc.help_translate_hint"),
        ]),
    ]

    description = (
        t(lang, "misc.help_links", docs=documentation_link, support=support_server)
        + "\n"
        + t(lang, "misc.help_terms", terms=tos_link)
    )
    embed = discord.Embed(
        title=t(lang, "misc.help_title"),
        description=description,
        color=discord.Color.blue(),
    )
    for group_key, rows in command_groups:
        value = "\n".join(f"`{name}` — {t(lang, key)}" for name, key in rows)
        embed.add_field(name=t(lang, group_key), value=value, inline=False)
    embed.set_footer(text=DEFAULT_FOOTER_CAT)

    await interaction.response.send_message(embed=embed, ephemeral=False)


@is_blacklisted()
@bot.tree.command(name="donate", description=command_locale("Support the development of SRE Bot", "commands.donate.description"))
async def donate_cmd(interaction: discord.Interaction):
    """Show the Ko-fi donation link."""
    await collect_command_stats(interaction)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'
    embed = discord.Embed(
        title=t(lang, "misc.donate_title"),
        description=t(lang, "misc.donate_desc"),
        color=discord.Color.from_rgb(255, 94, 91),
    )
    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    await interaction.response.send_message(embed=embed, ephemeral=False)


@is_blacklisted()
@bot.tree.command(
    name="bot-status",
    description=command_locale(
        "View bot status: last game received and average TTL",
        "commands.bot_status.description",
    ),
)
async def bot_status_public(interaction: discord.Interaction):
    """Public-facing status: last received game timestamp + avg TTL across the last 30 games."""
    await collect_command_stats(interaction)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    await interaction.response.defer(ephemeral=False)

    last_received_ts: int | None = None
    avg_delay: int | None = None
    try:
        stats = await get_recent_ttl_stats(limit=30)
        avg_delay = stats["avg_delay"]
        last_received_ts = stats["last_received_ts"]
    except Exception:
        logging.exception("Failed to compute /bot-status TTL stats")

    embed = discord.Embed(
        title=t(lang, "misc.status_title"),
        color=discord.Color.green(),
    )

    if last_received_ts:
        last_value = f"<t:{last_received_ts}:R> (<t:{last_received_ts}:T>)"
    else:
        last_value = t(lang, "misc.status_no_data")
    embed.add_field(name=t(lang, "misc.status_last_received"), value=last_value, inline=False)

    if avg_delay is not None:
        a_min, a_sec = divmod(avg_delay, 60)
        ttl_value = f"{a_min}m {a_sec:02d}s"
        embed.add_field(name=t(lang, "misc.status_avg_ttl"), value=ttl_value, inline=False)
        if avg_delay > 20 * 60:
            embed.add_field(name="​", value=t(lang, "misc.status_gaijin_slow"), inline=False)
            embed.color = discord.Color.orange()
    else:
        embed.add_field(name=t(lang, "misc.status_avg_ttl"), value=t(lang, "misc.status_no_data"), inline=False)

    # How busy the bot is right now, and whether it is posting in step with it.
    # Squadron battles run in fixed time slots, so an idle reading is normal
    # outside them and should not read as a fault.
    try:
        load = get_game_load()
        if load["games_1h"] or load["games_10m"]:
            parts = [t(lang, "misc.status_game_load_value",
                       per_hour=load["per_hour"], games_1h=load["games_1h"])]
            if load["keeping_up"]:
                parts.append(t(lang, "misc.status_keeping_up"))
            else:
                parts.append(t(lang, "misc.status_behind", pending=load["pending_games"]))
                embed.color = discord.Color.orange()
            load_value = "\n".join(parts)
        else:
            load_value = t(lang, "misc.status_game_load_idle")
        embed.add_field(name=t(lang, "misc.status_game_load"), value=load_value, inline=False)
    except Exception:
        logging.exception("Failed to compute /bot-status game load")

    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    await interaction.followup.send(embed=embed, ephemeral=False)
