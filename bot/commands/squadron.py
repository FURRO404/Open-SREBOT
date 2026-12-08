"""Squadron commands: /sq-info, /sq-info-graph, /squadron, /leaderboard, /top,
/sq-stats, /analytics and /meta.
"""
import json
import logging
import math
import re
from datetime import datetime, timezone
from typing import List, Optional

import aiosqlite
import discord
import matplotlib
import numpy as np
from discord import Color, Embed, app_commands

from bot.client import bot
from bot.commands import error_embed, is_blacklisted, permission_fail, squadron_autocomplete
from bot.config import SQ_BATTLES_DB_PATH, SQUADRONS_DB_PATH, TRACKS_DIR
from bot.gamedata.data_parser import LangTableReader, normalize_name
from bot.render.graphs import (
    draw_comparison_chart,
    draw_player_chart,
    draw_roster_chart,
    draw_score_chart,
)
from bot.schedule import get_seasons
from bot.services import vehicles as vehicle_cache
from bot.services.game_api import (
    ClanInfoError,
    obtain_clan_info_api,
    obtain_clan_new_points,
    obtain_clans_leaderboard,
)
from bot.services.stats import (
    get_comp_analysis,
    get_current_squadron_placement,
    get_map_stats,
    get_matchup_history,
    get_player_consistency,
    get_time_performance,
)
from bot.services.vehicles import search_players_by_vehicle
from bot.storage.clans import get_guild_squadron
from bot.storage.files import decompress_json, load_json, write_json
from bot.storage.usage import collect_command_stats
from bot.text import DEFAULT_FOOTER_CAT, command_locale, esc, guild_lang, t

# ---------------------------------------------------------------------------
# /sq-info, /sq-info-graph, /squadron (tracking) and /leaderboard.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# /sq-info and /sq-info-graph.
# ---------------------------------------------------------------------------

matplotlib.use("Agg")


@is_blacklisted()
@app_commands.guild_only()
@bot.tree.command(name="sq-info", description=command_locale("Fetch information about a squadron", "commands.sq_info.description"))
@app_commands.describe(squadron=command_locale("The short name of the squadron", "commands.common.squadron_short"))
@discord.app_commands.autocomplete(squadron=squadron_autocomplete)
async def sq_info(interaction: discord.Interaction, squadron: str = ""):
    """Fetch and display squadron info including placement, total points, and member list.

    Resolves the squadron, calls the game API for current point data,
    looks up leaderboard placement, and builds a paginated embed with
    all members and their individual points.

    Args:
        interaction: The Discord interaction.
        squadron: Short name of the squadron (falls back to guild default).
    """
    await collect_command_stats(interaction)
    await interaction.response.defer(ephemeral=False)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    try:
        clan = await get_guild_squadron(interaction.guild_id, squadron, lang)
    except ValueError as e:
        return await interaction.followup.send(embed=error_embed(lang, str(e)), ephemeral=True)

    squadron_name = clan["long_name"]

    # Fetch squadron info and turn into embed
    sq_data = await obtain_clan_new_points(squadron_name)
    if sq_data:
        members: dict[str, dict[str, str | int]] = sq_data[0]
        total_points: int = sq_data[1]

        placement, _ = await get_current_squadron_placement(squadron_name, squadron or "")

        embed = discord.Embed(
            title=t(lang, "sq_info.title", squadron=esc(squadron_name)),
            color=discord.Color.green()
        )
        embed.add_field(name=t(lang, "sq_info.placement_field"), value=f"#{placement}" if placement else "N/A", inline=True)
        embed.add_field(name=t(lang, "sq_info.total_points_field"), value=f"{total_points:,}", inline=True)
        embed.add_field(name=t(lang, "sq_info.total_members_field"), value=str(len(members)), inline=True)

        # Build full member list (all 128 possible members)
        lines: list[str] = []
        for uid, info in members.items():
            raw_nick: str = str(info.get("nick", "Unknown"))
            nick: str = esc(raw_nick)
            points: int = int(info.get("points", 0))
            lines.append(f"**{nick}** — {points:,} pts")

        # Split into chunks so no field exceeds 1024 characters
        chunk = ""
        first = True
        for line in lines:
            if len(chunk) + len(line) + 1 > 1024:
                embed.add_field(
                    name=t(lang, "sq_info.members_field") if first else "\u00A0",
                    value=chunk.rstrip(),
                    inline=False
                )
                first = False
                chunk = ""
            chunk += line + "\n"

        if chunk:
            embed.add_field(
                name=t(lang, "sq_info.members_field") if first else "\u00A0",
                value=chunk.rstrip(),
                inline=False
            )

        embed.set_footer(text=DEFAULT_FOOTER_CAT)
        await interaction.followup.send(embed=embed)
    else:
        await interaction.followup.send(t(lang, "sq_info.fetch_failed"), ephemeral=True)


@sq_info.error
async def sq_info_error(interaction, error):
    await permission_fail(interaction, error)


def _current_season() -> tuple[Optional[str], int, int]:
    """(name, start, end) of the season in progress, or (None, 0, 0)."""
    for name, rng in get_seasons().items():
        if rng["status"] == "in_progress":
            return name, int(rng["start"]), int(rng["end"])
    return None, 0, 0


async def _season_record(uids: list[str], start: int, end: int) -> dict[str, dict[str, int]]:
    """Games and wins per member inside the season window, in one query."""
    stats: dict[str, dict[str, int]] = {}
    async with aiosqlite.connect(SQ_BATTLES_DB_PATH, timeout=30.0) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""
            SELECT UID,
                   COUNT(*) AS games,
                   SUM(CASE WHEN UPPER(victor_bool) = 'WIN' THEN 1 ELSE 0 END) AS wins
            FROM player_games_hist
            WHERE UID IN ({",".join("?" * len(uids))})
              AND endtime_unix BETWEEN ? AND ?
            GROUP BY UID
            """,
            [*uids, start, end],
        ) as cursor:
            async for row in cursor:
                stats[row["UID"]] = {"games": int(row["games"] or 0), "wins": int(row["wins"] or 0)}
    return stats


def _roster_blocks(records: list[dict]) -> dict:
    """Sort members into core, active and weak blocks.

    The cut-offs follow the squadron's own WR spread: CORE is the top 30% by
    WR that also played at least the median number of games (the median of
    members who played at all, so a mostly idle roster does not drop it to
    zero); ACTIVE is the next slice up to the top 45%, with a relaxed floor of
    70% of the median; WEAK is everyone else. Each block lists the most-played
    first.
    """
    active_games = [r["games"] for r in records if r["games"] >= 1]
    median_games = float(np.median(active_games)) if active_games else 0.0
    n_total = len(records)
    core_cut = max(1, int(n_total * 0.30)) if n_total > 0 else 0
    active_cut = max(core_cut, int(n_total * 0.45)) if n_total > 0 else 0
    active_floor = max(1.0, median_games * 0.7)

    # WR first; at equal WR the heavier player ranks higher.
    ranked = sorted(records, key=lambda r: (-r["wr"], -r["games"]))
    block_of: dict[str, str] = {}
    for i, r in enumerate(ranked):
        if i < core_cut and r["games"] >= median_games and r["games"] >= 1:
            block_of[r["uid"]] = "core"
        elif i < active_cut and r["games"] >= active_floor and r["games"] >= 1:
            block_of[r["uid"]] = "active"
        else:
            block_of[r["uid"]] = "weak"
    blocks: dict[str, list[dict]] = {"core": [], "active": [], "weak": []}
    for r in records:
        blocks[block_of.get(r["uid"], "weak")].append(r)
    for block in blocks.values():
        block.sort(key=lambda r: (-r["games"], -r["wr"]))
    return {
        **blocks,
        "median": median_games,
        # The lowest WR in each rank slice, drawn as threshold lines.
        "core_wr": ranked[core_cut - 1]["wr"] if 0 < core_cut <= len(ranked) else 0.0,
        "active_wr": ranked[active_cut - 1]["wr"] if 0 < active_cut <= len(ranked) else 0.0,
    }


@is_blacklisted()
@app_commands.guild_only()
@bot.tree.command(
    name="sq-info-graph",
    description=command_locale(
        "Show a roster composition graph by activity and WR (current season)",
        "commands.sq_info_graph.description",
    ),
)
@app_commands.describe(squadron=command_locale("The short name of the squadron", "commands.common.squadron_short"))
@discord.app_commands.autocomplete(squadron=squadron_autocomplete)
async def sq_info_graph(interaction: discord.Interaction, squadron: str = ""):
    """A bar per member showing their WR this season, grouped into core,
    active and weak blocks (see _roster_blocks)."""
    await collect_command_stats(interaction)
    await interaction.response.defer(ephemeral=False)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'
    send = interaction.followup.send

    try:
        clan = await get_guild_squadron(interaction.guild_id, squadron, lang)
    except ValueError as e:
        return await send(embed=error_embed(lang, str(e)), ephemeral=True)
    squadron_name = clan["long_name"]

    season, season_start, season_end = _current_season()
    if season is None:
        return await send(embed=error_embed(lang, t(lang, "sq_info_graph.no_active_season")), ephemeral=True)

    sq_data = await obtain_clan_new_points(squadron_name)
    if not sq_data:
        return await send(t(lang, "sq_info.fetch_failed"), ephemeral=True)
    members: dict[str, dict[str, str | int]] = sq_data[0]
    if not members:
        return await send(embed=error_embed(lang, t(lang, "sq_info_graph.no_members", squadron=esc(squadron_name)),
                                             discord.Color.orange()), ephemeral=True)

    uids = list(members.keys())
    try:
        stats = await _season_record(uids, season_start, season_end)
    except Exception as e:
        logging.error(f"sq_info_graph DB query failed: {e}")
        return await send(t(lang, "common.database_error", error=str(e)[:1500]), ephemeral=True)

    records = []
    for uid in uids:
        games, wins = stats.get(uid, {"games": 0, "wins": 0}).values()
        records.append({"uid": uid, "nick": str(members[uid].get("nick", "Unknown")), "games": games, "wins": wins,
                        "wr": (wins / games * 100.0) if games > 0 else 0.0})
    blocks = _roster_blocks(records)
    labels = {
        "core_threshold": t(lang, "sq_info_graph.core_threshold_line", wr=f"{blocks['core_wr']:.1f}"),
        "weak_threshold": t(lang, "sq_info_graph.weak_threshold_line", wr=f"{blocks['active_wr']:.1f}"),
        "y_label": t(lang, "sq_info_graph.y_label"),
        "title": t(lang, "sq_info_graph.title", squadron=squadron_name, season=season),
        "header": lambda block, count, avg: t(lang, f"sq_info_graph.{block}_header", count=count, avg=avg),
    }
    temp_path = draw_roster_chart(squadron_name, blocks, labels)

    embed = discord.Embed(
        title=t(lang, "sq_info_graph.embed_title", squadron=esc(squadron_name)),
        description=t(lang, "sq_info_graph.embed_desc", season=season, core=len(blocks["core"]),
                      active=len(blocks["active"]), weak=len(blocks["weak"]), median=int(round(blocks["median"]))),
        color=discord.Color.green(),
    )
    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    embed.set_image(url=f"attachment://{temp_path.name}")
    try:
        await send(embed=embed, file=discord.File(temp_path))
    finally:
        temp_path.unlink(missing_ok=True)


@sq_info_graph.error
async def sq_info_graph_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# /squadron: track a squadron against the last check.
# ---------------------------------------------------------------------------

@is_blacklisted()
@app_commands.guild_only()
@bot.tree.command(name="squadron", description=command_locale("Track a squadron and compare stats against the last check", "commands.squadron.description"))
@app_commands.describe(
    squadron=command_locale("Short name of the squadron to track", "commands.squadron.squadron")
)
@discord.app_commands.autocomplete(squadron=squadron_autocomplete)
async def track_squadron(
    interaction: discord.Interaction,
    squadron: str = ""
):
    """Track a squadron's stats and show deltas since the last check.

    Fetches current squadron stats (rating, kills, wins, K/D, etc.), loads
    the previous snapshot from disk, computes and displays diffs for each stat,
    then saves the current snapshot for the next comparison.

    Args:
        interaction: The Discord interaction.
        squadron: Short name of the squadron (falls back to guild default).
    """
    await collect_command_stats(interaction)
    await interaction.response.defer()
    logging.info("Running /squadron")
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    try:
        clan = await get_guild_squadron(interaction.guild_id, squadron, lang)
    except ValueError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return

    squadron_long = clan["long_name"]
    squadron_short = clan.get("short_name") or squadron

    # Now fetch full clan info from your API/db using the long name
    clan_data = await obtain_clan_info_api(squadron_long, "clanName")
    if not clan_data:
        await interaction.followup.send(t(lang, "track.fetch_failed"), ephemeral=True)
        return

    # Extract stats. The API returns the tag bracket-wrapped ("[0NYX]"), so strip
    # the brackets; fall back to the resolved short name when the tag is absent.
    raw_tag = clan_data.get("tag")
    clan_tag = raw_tag[1:-1] if raw_tag else squadron_short

    points       = int(clan_data.get("points", 0))
    ground_kills = int(clan_data.get("ground_kills", 0))
    air_kills    = int(clan_data.get("air_kills", 0))
    deaths       = int(clan_data.get("deaths", 0))

    battles = int(clan_data.get("battles", 0))
    wins    = int(clan_data.get("wins", 0))
    member_count = int(clan_data.get("member_count", 0))

    total_kills = ground_kills + air_kills
    kd_ratio = total_kills / deaths if deaths > 0 else total_kills

    losses = battles - wins
    win_rate = (wins / battles) * 100 if battles > 0 else 0

    # --- Placement ---
    placement, _ = await get_current_squadron_placement(squadron_long, squadron_short)

    # --- Snapshot tracking ---
    guild_id = str(interaction.guild_id if interaction.guild_id else interaction.user.id)
    sq_key = clan_tag.upper()
    tracks_dir = TRACKS_DIR / guild_id
    tracks_dir.mkdir(parents=True, exist_ok=True)
    snapshot_path = tracks_dir / f"{sq_key}.json"

    current_snapshot = {
        "placement": placement,
        "points": points,
        "members": member_count,
        "battles": battles,
        "wins": wins,
        "losses": losses,
        "total_kills": total_kills,
        "ground_kills": ground_kills,
        "air_kills": air_kills,
        "deaths": deaths,
        "kd_ratio": kd_ratio,
        "win_rate": win_rate,
    }

    # Load previous snapshot if it exists
    prev = await load_json(snapshot_path, None)

    # Save current snapshot for next time
    await write_json(snapshot_path, current_snapshot)

    # Helper to format a value with its diff
    def _diff(label, cur, old_val, fmt="d", suffix=""):
        """Return display string.  fmt='d' for int, 'f2' for 2-decimal float."""
        if fmt == "f2":
            display = f"{cur:.2f}{suffix}"
        else:
            display = f"{cur:,}{suffix}"

        if old_val is None:
            return display
        delta = cur - old_val
        if delta == 0:
            return display
        if fmt == "f2":
            sign = "+" if delta > 0 else ""
            return f"{display} ({sign}{delta:.2f})"
        else:
            sign = "+" if delta > 0 else ""
            return f"{display} ({sign}{delta:,})"

    p = prev or {}

    # Format placement diff (lower rank = better, so invert sign display)
    if placement is not None:
        placement_str = f"#{placement}"
        old_placement = p.get("placement")
        if old_placement is not None:
            delta = placement - old_placement
            if delta != 0:
                # negative delta = moved up = good, show as positive
                sign = "+" if delta < 0 else ""
                placement_str += f" ({sign}{-delta:,})"
    else:
        placement_str = "N/A"

    # Build embed
    embed = discord.Embed(title=f"**{clan_tag}**", color=discord.Color.green())
    embed.add_field(name=t(lang, "common.placement_field"),    value=placement_str,                                            inline=True)
    embed.add_field(name=t(lang, "common.points_field"),       value=_diff("Points",       points,       p.get("points")),       inline=True)
    embed.add_field(name=t(lang, "common.members_field"),      value=_diff("Members",      member_count, p.get("members")),      inline=True)
    embed.add_field(name=t(lang, "common.win_rate_field"),     value=_diff("Win Rate",     win_rate,     p.get("win_rate"),     fmt="f2", suffix="%"), inline=True)

    embed.add_field(name=t(lang, "common.battles_field"),      value=_diff("Battles",      battles,      p.get("battles")),      inline=True)
    embed.add_field(name=t(lang, "common.wins_field"),         value=_diff("Wins",         wins,         p.get("wins")),         inline=True)
    embed.add_field(name=t(lang, "common.losses_field"),       value=_diff("Losses",       losses,       p.get("losses")),       inline=True)

    embed.add_field(name=t(lang, "common.total_kills_field"),  value=_diff("Total Kills",  total_kills,  p.get("total_kills")),  inline=True)
    embed.add_field(name=t(lang, "common.ground_kills_field"), value=_diff("Ground Kills", ground_kills, p.get("ground_kills")), inline=True)
    embed.add_field(name=t(lang, "common.air_kills_field"),    value=_diff("Air Kills",    air_kills,    p.get("air_kills")),    inline=True)

    embed.add_field(name=t(lang, "common.deaths_field"),       value=_diff("Deaths",       deaths,       p.get("deaths")),       inline=True)
    embed.add_field(name=t(lang, "common.kd_field"),           value=_diff("KD Ratio",     kd_ratio,     p.get("kd_ratio"),     fmt="f2"), inline=True)

    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    await interaction.followup.send(embed=embed, ephemeral=False)


@track_squadron.error
async def track_perm_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# /leaderboard and /top.
# ---------------------------------------------------------------------------

@is_blacklisted()
@bot.tree.command(name="leaderboard", description=command_locale("Get the SRE Bot global leaderboard", "commands.leaderboard.description"))
async def leaderboard(interaction: discord.Interaction):
    """Send the SRE Bot global leaderboard URL."""
    await collect_command_stats(interaction)
    await interaction.response.send_message(
        "https://sre.pawjob.us/leaderboard/players"
    )


@leaderboard.error
async def leaderboard_perm_error(interaction, error):
    await permission_fail(interaction, error)


@is_blacklisted()
@bot.tree.command(name='top', description=command_locale('Get the top 20 squadrons with detailed stats', "commands.top.description"))
async def top(interaction: discord.Interaction):
    """Display the top 20 squadrons with rating, kills, K/D, win rate, and playtime."""
    await collect_command_stats(interaction)
    await interaction.response.defer()
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    squadron_data = await obtain_clans_leaderboard(start=0, count=20)
    if not squadron_data:
        await interaction.followup.send(t(lang, "top.fetch_failed"), ephemeral=True)
        return

    embed = discord.Embed(title=t(lang, "top.title"), color=discord.Color.purple())

    for idx, squadron in enumerate(squadron_data, start=1):
        ground_kills = squadron.get("g_kills", 0)
        air_kills = squadron.get("a_kills", 0)
        total_kills = ground_kills + air_kills
        deaths = squadron.get("deaths", 1)  # Avoid division by zero
        kd_ratio = round(total_kills / deaths, 2) if deaths else "N/A"

        # Calculate win rate (ensure battles is not zero to avoid division errors)
        wins = squadron.get("wins", 0)
        battles = squadron.get("battles", 0)
        win_rate = round((wins / battles) * 100, 2) if battles else "N/A"

        playtime_minutes = squadron.get("playtime", 0)
        days = playtime_minutes // 1440
        hours = (playtime_minutes % 1440) // 60
        minutes = playtime_minutes % 60
        formatted_playtime = f"{days}d {hours}h {minutes}m"

        short_name = squadron['short_name']
        win_rate_display = "N/A" if win_rate == "N/A" else str(win_rate) + "%"

        embed.add_field(
            name=f"**{idx} - {short_name}**",
            value=(
                f"{t(lang, 'top.rating_label', value=squadron.get('clanrating', 'N/A'))}\n"
                f"{t(lang, 'top.air_kills_label', value=air_kills)}\n"
                f"{t(lang, 'top.ground_kills_label', value=ground_kills)}\n"
                f"{t(lang, 'top.deaths_label', value=deaths)}\n"
                f"{t(lang, 'top.kd_label', value=kd_ratio)}\n"
                f"{t(lang, 'top.win_rate_label', value=win_rate_display)}\n"
                f"{t(lang, 'top.playtime_label', value=formatted_playtime)}\n"
                "\u200b"  # Adds spacing
            ),
            inline=True  # Each squadron appears on a new line
        )

    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    await interaction.followup.send(embed=embed, ephemeral=False)


@top.error
async def top_perm_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# /sq-stats: per-player squadron stats with graphs.
# ---------------------------------------------------------------------------

class PlayerSelect(discord.ui.Select):
    """Paginated dropdown for selecting players from a squadron's point history.

    Each page shows up to 25 players (Discord select limit). Selections are
    tracked in the parent PlayerRefineView so they persist across page changes.
    """

    def __init__(self, squadron_name: str, timestamps: list, player_histories: dict,
                 dates_numeric: list, filtered_ticks: list, filtered_labels: list, page: int = 0, parent_view=None, lang: str = "en"):
        self.squadron_name = squadron_name
        self.timestamps = timestamps
        self.all_player_histories = player_histories
        self.dates_numeric = dates_numeric
        self.filtered_ticks = filtered_ticks
        self.filtered_labels = filtered_labels
        self.page = page
        self.parent_view = parent_view
        self.lang = lang

        # Pagination: 25 players per page (Discord limit)
        players_per_page = 25
        all_players = list(player_histories.items())
        start_idx = page * players_per_page
        end_idx = start_idx + players_per_page
        page_players = all_players[start_idx:end_idx]

        # Create options with player name and UID
        options = []
        for uid, player_data in page_players:
            clean_nick = re.sub(r'[^a-zA-Z0-9\u0400-\u04FF\u4E00-\u9FFF\s_-]', '', player_data["nick"])
            # Truncate name if too long (Discord limit is 100 chars for label, 100 for description)
            label = clean_nick[:80] if len(clean_nick) > 80 else clean_nick
            description = f"UID: {uid}"
            # Mark as default if already selected
            is_default = parent_view and uid in parent_view.selected_uids if parent_view else False
            options.append(discord.SelectOption(label=label, description=description, value=uid, default=is_default))

        super().__init__(
            placeholder=t(lang, "sq_stats.select_players_placeholder", page=page + 1),
            min_values=0,
            max_values=len(options),
            options=options
        )

    async def callback(self, interaction: discord.Interaction):
        # Update parent view's selected UIDs
        if self.parent_view:
            # Remove previous selections from this page
            players_per_page = 25
            all_players = list(self.all_player_histories.keys())
            start_idx = self.page * players_per_page
            end_idx = start_idx + players_per_page
            page_player_uids = all_players[start_idx:end_idx]

            # Remove old selections from this page
            self.parent_view.selected_uids = {uid for uid in self.parent_view.selected_uids
                                             if uid not in page_player_uids}

            # Add new selections
            self.parent_view.selected_uids.update(self.values)

        # Acknowledge interaction silently (message stays for further interaction)
        await interaction.response.defer()


class PlayerRefineView(discord.ui.View):
    """Interactive view for refining player selections and generating filtered charts.

    Contains a PlayerSelect dropdown, pagination buttons, and a "Generate Chart"
    button. Selected player UIDs persist across page changes so users can pick
    players from multiple pages before charting.
    """

    def __init__(self, squadron_name: str, timestamps: list, player_histories: dict,
                 dates_numeric: list, filtered_ticks: list, filtered_labels: list, page: int = 0, selected_uids: Optional[set] = None, lang: str = "en"):
        super().__init__(timeout=7200)  # 2 hours
        self.message: Optional[discord.Message] = None
        self.squadron_name = squadron_name
        self.timestamps = timestamps
        self.player_histories = player_histories
        self.dates_numeric = dates_numeric
        self.filtered_ticks = filtered_ticks
        self.filtered_labels = filtered_labels
        self.page = page
        self.selected_uids = selected_uids if selected_uids is not None else set()
        self.lang = lang

        # Add player select dropdown
        self.select = PlayerSelect(squadron_name, timestamps, player_histories, dates_numeric, filtered_ticks, filtered_labels, page, parent_view=self, lang=lang)
        self.add_item(self.select)

        # Add pagination buttons if needed
        players_per_page = 25
        total_pages = (len(player_histories) + players_per_page - 1) // players_per_page

        if total_pages > 1:
            # Previous button
            prev_button = discord.ui.Button(
                label=t(lang, "buttons.prev_arrow"),
                style=discord.ButtonStyle.secondary,
                disabled=(page == 0)
            )
            prev_button.callback = self.previous_page
            self.add_item(prev_button)

            # Next button
            next_button = discord.ui.Button(
                label=t(lang, "buttons.next_arrow"),
                style=discord.ButtonStyle.secondary,
                disabled=(page >= total_pages - 1)
            )
            next_button.callback = self.next_page
            self.add_item(next_button)

        # Add "Generate Chart" button
        generate_button = discord.ui.Button(
            label=t(lang, "buttons.generate_chart"),
            style=discord.ButtonStyle.success,
            row=2
        )
        generate_button.callback = self.generate_chart
        self.add_item(generate_button)

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True  # type: ignore[attr-defined]
        try:
            if self.message:
                await self.message.edit(view=self)
        except discord.HTTPException:
            pass

    async def generate_chart(self, interaction: discord.Interaction):
        """Generate a player points chart filtered to the currently selected UIDs."""
        await interaction.response.defer(ephemeral=False)
        lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

        if not self.selected_uids:
            await interaction.followup.send(t(lang, "common.no_players_selected"), ephemeral=True)
            return

        # Filter player_histories to only selected UIDs
        filtered_histories = {uid: self.player_histories[uid] for uid in self.selected_uids
                             if uid in self.player_histories}

        # Generate chart with filtered players
        view_helper = SquadronStatsView(self.squadron_name, self.timestamps, self.player_histories,
                                       self.dates_numeric, self.filtered_ticks, self.filtered_labels, lang=lang)
        embed, temp_path = await view_helper.generate_player_chart(filtered_histories, lang=lang)

        # Create new refine view for further refinement (preserve selections)
        refine_view = PlayerRefineView(self.squadron_name, self.timestamps, self.player_histories,
                                      self.dates_numeric, self.filtered_ticks, self.filtered_labels, 0, self.selected_uids, lang=lang)

        refine_view.message = await interaction.followup.send(embed=embed, file=discord.File(temp_path), view=refine_view, wait=True)

        # Clean up temporary file
        try:
            temp_path.unlink()
        except OSError:
            pass

    async def previous_page(self, interaction: discord.Interaction):
        new_page = self.page - 1
        await self.update_page(interaction, new_page)

    async def next_page(self, interaction: discord.Interaction):
        new_page = self.page + 1
        await self.update_page(interaction, new_page)

    async def update_page(self, interaction: discord.Interaction, new_page: int):
        # Create new view with updated page, preserving selected UIDs
        new_view = PlayerRefineView(self.squadron_name, self.timestamps, self.player_histories,
                                    self.dates_numeric, self.filtered_ticks, self.filtered_labels, new_page, self.selected_uids, lang=self.lang)

        # Update the message with new view
        await interaction.response.edit_message(view=new_view)


class SquadronStatsView(discord.ui.View):
    """View attached to /sq-stats with buttons for player breakdown and leaderboard comparison.

    Holds all the squadron's historical data needed to generate individual player
    charts and nearby-squadron comparison charts on demand.
    """

    def __init__(self, squadron_name: str, timestamps: list, player_histories: dict, dates_numeric: list, filtered_ticks: list, filtered_labels: list, lang: str = "en"):
        super().__init__(timeout=21600)
        self.message: Optional[discord.Message] = None
        self.squadron_name = squadron_name
        self.timestamps = timestamps
        self.player_histories = player_histories
        self.dates_numeric = dates_numeric
        self.filtered_ticks = filtered_ticks
        self.filtered_labels = filtered_labels
        self.lang = lang
        self.view_player_stats.label = t(lang, "buttons.view_player_stats")
        self.compare_nearby_squadrons.label = t(lang, "buttons.compare_nearby")

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True  # type: ignore[attr-defined]
        try:
            if self.message:
                await self.message.edit(view=self)
        except discord.HTTPException:
            pass

    async def generate_player_chart(self, filtered_player_histories: Optional[dict] = None, lang: str = "en"):
        """Generate player stats chart. If filtered_player_histories is provided, use that, otherwise use all players."""
        player_data = filtered_player_histories if filtered_player_histories else self.player_histories

        temp_path = draw_player_chart(
            self.squadron_name, player_data, self.dates_numeric,
            self.filtered_ticks, self.filtered_labels, refined=filtered_player_histories is not None,
        )

        # Return the embed and temp_path
        embed = discord.Embed(
            title=t(lang, "sq_stats.player_title", squadron=esc(self.squadron_name)),
            description=t(lang, "sq_stats.player_desc"),
            color=discord.Color.green()
        )
        embed.set_footer(text=DEFAULT_FOOTER_CAT)
        embed.set_image(url=f"attachment://{temp_path.name}")

        return embed, temp_path

    async def generate_squadron_comparison_chart(self, lang: str = "en"):
        """Generate comparison chart showing this squadron vs 10 above and 10 below in leaderboard."""
        # Get position of current squadron from squadrons_data
        async with aiosqlite.connect(SQUADRONS_DB_PATH) as db:
            async with db.execute("""
                SELECT position FROM squadrons_data
                WHERE LOWER(long_name) = ?
                LIMIT 1
            """, (self.squadron_name.lower(),)) as cursor:
                row = await cursor.fetchone()
                if not row:
                    return None, None, t(lang, "sq_stats.squadron_not_found_error")
                current_position = row[0]

            # Get squadrons 5 above and 5 below
            min_pos = max(0, current_position - 5)
            max_pos = current_position + 5

            async with db.execute("""
                SELECT long_name, short_name, position
                FROM squadrons_data
                WHERE position >= ? AND position <= ? AND position IS NOT NULL
                ORDER BY position ASC
            """, (min_pos, max_pos)) as cursor:
                nearby_squadrons = await cursor.fetchall()

        if not nearby_squadrons:
            return None, None, t(lang, "sq_stats.no_nearby_error")

        # Fetch historical data for each squadron
        squadron_histories = {}
        async with aiosqlite.connect(SQUADRONS_DB_PATH) as db:
            for long_name, short_name, position in nearby_squadrons:
                async with db.execute("""
                    SELECT unix_time, total_score
                    FROM squadrons_points
                    WHERE long_name = ?
                    ORDER BY unix_time ASC
                """, (long_name,)) as cursor:
                    rows = await cursor.fetchall()
                    if rows:
                        # Limit to same timeframe as current squadron
                        if len(self.timestamps) > 0:
                            min_time = min(self.timestamps)
                            max_time = max(self.timestamps)
                            filtered_rows = [(t, s) for t, s in rows if min_time <= t <= max_time]
                            if filtered_rows:
                                squadron_histories[long_name] = {
                                    "short_name": short_name,
                                    "position": position,
                                    "timestamps": [r[0] for r in filtered_rows],
                                    "scores": [r[1] for r in filtered_rows]
                                }

        if not squadron_histories:
            return None, None, t(lang, "sq_stats.no_historical_error")

        temp_path = draw_comparison_chart(self.squadron_name, squadron_histories)

        # Determine actual range of positions shown (convert to 1-indexed for display)
        if squadron_histories:
            positions = [data["position"] for data in squadron_histories.values()]
            min_shown_pos = min(positions) + 1  # Convert to 1-indexed
            max_shown_pos = max(positions) + 1  # Convert to 1-indexed
            position_range = f"#{min_shown_pos} to #{max_shown_pos}"
        else:
            position_range = "N/A"

        # Create embed
        embed = discord.Embed(
            title=t(lang, "sq_stats.comparison_title", squadron=esc(self.squadron_name)),
            description=t(lang, "sq_stats.comparison_desc", range=position_range),
            color=discord.Color.purple()
        )
        embed.add_field(name=t(lang, "sq_stats.current_position_field"), value=f"#{current_position+1}", inline=True)
        embed.add_field(name=t(lang, "sq_stats.squadrons_shown_field"), value=str(len(squadron_histories)), inline=True)
        embed.set_footer(text=DEFAULT_FOOTER_CAT)
        embed.set_image(url=f"attachment://{temp_path.name}")

        return embed, temp_path, None

    @discord.ui.button(label="📊 View Player Stats", style=discord.ButtonStyle.primary)
    async def view_player_stats(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Generate and send the individual player points chart with a refine view."""
        await interaction.response.defer(ephemeral=False)
        lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

        # Generate chart for all players
        embed, temp_path = await self.generate_player_chart(lang=lang)

        # Create view with refine button
        refine_view = PlayerRefineView(self.squadron_name, self.timestamps, self.player_histories,
                                       self.dates_numeric, self.filtered_ticks, self.filtered_labels, lang=lang)

        refine_view.message = await interaction.followup.send(embed=embed, file=discord.File(temp_path), view=refine_view, wait=True)

        # Clean up temporary file
        try:
            temp_path.unlink()
        except OSError:
            pass

    @discord.ui.button(label="📈 Compare Nearby Squadrons", style=discord.ButtonStyle.secondary)
    async def compare_nearby_squadrons(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Generate and send a leaderboard comparison chart with 5 squadrons above and below."""
        await interaction.response.defer(ephemeral=False)
        lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

        # Generate comparison chart
        embed, temp_path, error = await self.generate_squadron_comparison_chart(lang=lang)

        if error or not embed or not temp_path:
            error_embed = discord.Embed(
                title=t(lang, "common.error_title"),
                description=error or t(lang, "sq_stats.comparison_chart_failed"),
                color=discord.Color.red()
            )
            error_embed.set_footer(text=DEFAULT_FOOTER_CAT)
            await interaction.followup.send(embed=error_embed, ephemeral=True)
            return

        await interaction.followup.send(embed=embed, file=discord.File(temp_path))

        # Clean up temporary file
        try:
            temp_path.unlink()
        except OSError:
            pass


@is_blacklisted()
@app_commands.guild_only()
@bot.tree.command(
    name="sq-stats",
    description=command_locale("Display a squadron's points over time", "commands.sq_stats.description"),
    guild=None
)
@discord.app_commands.autocomplete(squadron=squadron_autocomplete)
async def sq_stats(interaction: discord.Interaction, squadron: str = "", data_points: int = 150):
    """Display a squadron's total score trend over time as a line chart.

    Reads historical point snapshots from squadrons_points in SQLite, plots
    the total score with timeslot-aware x-axis labels (NA/EU), and attaches
    a SquadronStatsView with buttons for player breakdown and leaderboard
    comparison.

    Args:
        interaction: The Discord interaction.
        squadron: Short name of the squadron (falls back to guild default).
        data_points: Number of recent data points to plot (clamped to 2-500).
    """
    await collect_command_stats(interaction)
    await interaction.response.defer(ephemeral=False)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    # Clamp data_points to minimum of 2, so its not just a single dot lol
    if data_points < 1:
        data_points = 2
    if data_points > 500:
        data_points = 500

    try:
        clan = await get_guild_squadron(interaction.guild_id, squadron, lang)
    except ValueError as e:
        return await interaction.followup.send(embed=error_embed(lang, str(e)), ephemeral=True)

    squadron_name = clan["long_name"]

    # Read historical data from squadrons_points table
    timestamps = []
    total_scores = []
    clan_pts_data = []

    async with aiosqlite.connect(SQUADRONS_DB_PATH, timeout=30.0) as db:
        async with db.execute("""
            SELECT unix_time, total_score, clan_pts
            FROM squadrons_points
            WHERE long_name = ?
            ORDER BY unix_time ASC
        """, (squadron_name,)) as cursor:
            rows = await cursor.fetchall()
            for row in rows:
                timestamps.append(row[0])
                total_scores.append(row[1])
                clan_pts_data.append(row[2])

    if not timestamps or not total_scores:
        embed = discord.Embed(
            title=t(lang, "sq_stats.no_data_title"),
            description=t(lang, "sq_stats.no_data_desc", squadron=esc(squadron_name)),
            color=discord.Color.orange()
        )
        embed.set_footer(text=DEFAULT_FOOTER_CAT)
        await interaction.followup.send(embed=embed, ephemeral=True)
        return

    # Limit to last N data points
    if len(timestamps) > data_points:
        timestamps = timestamps[-data_points:]
        total_scores = total_scores[-data_points:]
        clan_pts_data = clan_pts_data[-data_points:]

    # Parse player data from clan_pts JSON
    # Format: [members_dict, total_score] where members_dict = {uid: {"nick": str, "points": int}}
    player_histories = {}  # {uid: {"nick": str, "points": [list of points over time]}}

    for clan_pts_json in clan_pts_data:
        try:
            members_dict, _ = decompress_json(clan_pts_json)
            for uid, player_data in members_dict.items():
                if uid not in player_histories:
                    player_histories[uid] = {
                        "nick": player_data["nick"],
                        "points": []
                    }
                player_histories[uid]["points"].append(player_data["points"])
        except (json.JSONDecodeError, KeyError, ValueError, TypeError, OSError):
            # If parsing fails, skip this data point
            continue

    temp_path, dates_numeric, filtered_ticks, filtered_labels = draw_score_chart(
        squadron_name, timestamps, total_scores)

    # Send the chart
    embed = discord.Embed(
        title=t(lang, "sq_stats.title", squadron=esc(squadron_name)),
        description=t(lang, "sq_stats.desc", count=len(timestamps)),
        color=discord.Color.blue()
    )
    embed.add_field(name=t(lang, "sq_stats.previous_score_field"), value=f"{total_scores[0]:,}", inline=True)
    embed.add_field(name=t(lang, "sq_stats.current_score_field"), value=f"{total_scores[-1]:,}", inline=True)
    change = total_scores[-1] - total_scores[0]
    embed.add_field(name=t(lang, "sq_stats.change_field"), value=f"{change:+,}", inline=True)
    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    embed.set_image(url=f"attachment://{temp_path.name}")

    # Create view with button for player stats
    view = SquadronStatsView(squadron_name, timestamps, player_histories, dates_numeric, filtered_ticks, filtered_labels, lang=lang)

    view.message = await interaction.followup.send(embed=embed, file=discord.File(temp_path), view=view, wait=True)

    # Clean up temporary file
    try:
        temp_path.unlink()
    except OSError:
        pass


@sq_stats.error
async def sq_stats_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# /analytics: map, consistency and other squadron views.
# ---------------------------------------------------------------------------

# ============================================================================
# ============================================================================
# /analytics — Advanced SQB analytics
# ============================================================================

CONSISTENCY_PAGE_SIZE = 10
MAP_PAGE_SIZE = 15


def _build_map_embed(data: list[dict], sq_short: str, page: int, lang: str = 'en') -> Embed:
    """Build one page of the map win-rates embed with visual bar charts.

    Args:
        data: List of map stat dicts with 'map_name', 'wins', 'losses', 'win_rate'.
        sq_short: Squadron short name for the embed title.
        page: Zero-indexed page number.
        lang: Locale code for translations.

    Returns:
        Embed displaying map win rates for the requested page.
    """
    total_pages = math.ceil(len(data) / MAP_PAGE_SIZE)
    start = page * MAP_PAGE_SIZE
    page_data = data[start:start + MAP_PAGE_SIZE]
    lines = []
    for r in page_data:
        filled = max(1, round(r["win_rate"] / 10))
        bar = "\u2588" * filled + "\u2591" * (10 - filled)
        lines.append(f"**{esc(r['map_name'])}** — {r['wins']}W / {r['losses']}L ({r['win_rate']}%)\n> {bar}")
    embed = Embed(title=t(lang, "analytics.map_title", squadron=esc(sq_short)), description="\n".join(lines), color=Color.green())
    embed.set_footer(text=t(lang, "analytics.footer_maps", page=page + 1, total=total_pages,
                            count=len(data)) + f" • {DEFAULT_FOOTER_CAT}")
    return embed


class MapStatsPaginatorView(discord.ui.View):
    """Paginated view for browsing map win-rate statistics with Prev/Next buttons."""

    def __init__(self, data: list[dict], sq_short: str, page: int = 0, lang: str = 'en'):
        super().__init__(timeout=300)
        self.data = data
        self.sq_short = sq_short
        self.page = page
        self.lang = lang
        self.total_pages = math.ceil(len(data) / MAP_PAGE_SIZE)
        self._update_buttons()
        self.prev_btn.label = t(lang, "buttons.prev")
        self.next_btn.label = t(lang, "buttons.next")

    def _update_buttons(self):
        self.prev_btn.disabled = self.page <= 0
        self.next_btn.disabled = self.page >= self.total_pages - 1

    @discord.ui.button(label="Prev", style=discord.ButtonStyle.grey)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = max(0, self.page - 1)
        self._update_buttons()
        await interaction.response.edit_message(embed=_build_map_embed(self.data, self.sq_short, self.page, self.lang), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.grey)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = min(self.total_pages - 1, self.page + 1)
        self._update_buttons()
        await interaction.response.edit_message(embed=_build_map_embed(self.data, self.sq_short, self.page, self.lang), view=self)


def _build_consistency_embed(data: list[dict], sq_short: str, page: int, lang: str = 'en') -> Embed:
    """Build one page of the consistency embed."""
    total_pages = math.ceil(len(data) / CONSISTENCY_PAGE_SIZE)
    start = page * CONSISTENCY_PAGE_SIZE
    end = start + CONSISTENCY_PAGE_SIZE
    page_data = data[start:end]

    # Scale bars relative to the full dataset range
    all_scores = [r["consistency_score"] for r in data]
    lo, hi = min(all_scores), max(all_scores)
    spread = hi - lo if hi > lo else 1

    lines = []
    for i, r in enumerate(page_data, start + 1):
        nick = esc(r["nick"])
        normalized = 1 - (r["consistency_score"] - lo) / spread
        filled = max(1, round(normalized * 10))
        bar = "\u2588" * filled + "\u2591" * (10 - filled)
        lines.append(
            f"**{i}.** {nick} — {r['avg_kills']} avg kills / {r['avg_deaths']} avg deaths "
            f"({r['games']} matches)\n> {bar}"
        )

    embed = Embed(
        title=t(lang, "analytics.consistency_title", squadron=esc(sq_short)),
        description=t(lang, "analytics.consistency_desc") + "\n\n" + "\n".join(lines),
        color=Color.green(),
    )
    embed.set_footer(text=t(lang, "analytics.footer_players", page=page + 1, total=total_pages,
                            count=len(data)) + f" • {DEFAULT_FOOTER_CAT}")
    return embed


class ConsistencyPaginatorView(discord.ui.View):
    """Paginated view for browsing player consistency rankings with Prev/Next buttons."""

    def __init__(self, data: list[dict], sq_short: str, page: int = 0, lang: str = 'en'):
        super().__init__(timeout=300)
        self.data = data
        self.sq_short = sq_short
        self.page = page
        self.lang = lang
        self.total_pages = math.ceil(len(data) / CONSISTENCY_PAGE_SIZE)
        self._update_buttons()
        self.prev_btn.label = t(lang, "buttons.prev")
        self.next_btn.label = t(lang, "buttons.next")

    def _update_buttons(self):
        self.prev_btn.disabled = self.page <= 0
        self.next_btn.disabled = self.page >= self.total_pages - 1

    @discord.ui.button(label="Prev", style=discord.ButtonStyle.grey)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = max(0, self.page - 1)
        self._update_buttons()
        await interaction.response.edit_message(
            embed=_build_consistency_embed(self.data, self.sq_short, self.page, self.lang),
            view=self,
        )

    @discord.ui.button(label="Next", style=discord.ButtonStyle.grey)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = min(self.total_pages - 1, self.page + 1)
        self._update_buttons()
        await interaction.response.edit_message(
            embed=_build_consistency_embed(self.data, self.sq_short, self.page, self.lang),
            view=self,
        )


@is_blacklisted()
@app_commands.guild_only()
@bot.tree.command(name="analytics", description=command_locale("View advanced SQB analytics for a squadron", "commands.analytics.description"))
@app_commands.describe(
    squadron=command_locale("Squadron short name", "commands.common.squadron_short"),
    view=command_locale("Which analytics view to show", "commands.analytics.view")
)
@app_commands.choices(view=[
    app_commands.Choice(name=command_locale("Map Win Rates", "commands.analytics.choice_maps"), value="maps"),
    app_commands.Choice(name=command_locale("Team Compositions", "commands.analytics.choice_comps"), value="comps"),
    app_commands.Choice(name=command_locale("Player Consistency", "commands.analytics.choice_consistency"), value="consistency"),
    app_commands.Choice(name=command_locale("Time of Day", "commands.analytics.choice_time"), value="time"),
    app_commands.Choice(name=command_locale("Matchup History", "commands.analytics.choice_matchups"), value="matchups"),
])
@discord.app_commands.autocomplete(squadron=squadron_autocomplete)
async def analytics_cmd(interaction: discord.Interaction, view: str = "maps", squadron: str = ""):
    """Display advanced SQB analytics for a squadron.

    Supports four views: map win rates (paginated), team compositions (top 10),
    player consistency (paginated, sorted by K/D), and time-of-day performance
    with EU/NA timeslot dividers and Discord-localized timestamps.
    """
    await collect_command_stats(interaction)
    await interaction.response.defer(ephemeral=False)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    try:
        clan = await get_guild_squadron(interaction.guild_id, squadron, lang)
    except ValueError as e:
        return await interaction.followup.send(
            embed=Embed(title=t(lang, "common.error_title"), description=str(e), color=Color.red())
        )
    sq_short = clan["short_name"]

    if view == "maps":
        data = await get_map_stats(sq_short)
        if not data:
            return await interaction.followup.send(
                embed=Embed(title=t(lang, "analytics.no_data_title"), description=t(lang, "analytics.no_matches_desc"), color=Color.blue())
            )
        embed = _build_map_embed(data, sq_short, 0, lang)
        paginator = MapStatsPaginatorView(data, sq_short, lang=lang)
        return await interaction.followup.send(embed=embed, view=paginator)

    elif view == "comps":
        data = await get_comp_analysis(sq_short)
        if not data:
            return await interaction.followup.send(
                embed=Embed(title=t(lang, "analytics.no_data_title"), description=t(lang, "analytics.no_comp_desc"), color=Color.blue())
            )
        lines = []
        for r in data[:10]:
            filled = max(1, round(r["win_rate"] / 10))
            bar = "\u2588" * filled + "\u2591" * (10 - filled)
            lines.append(f"`{r['comp_signature']}` — {r['wins']}W / {r['losses']}L ({r['win_rate']}%) [{r['total']} games]\n> {bar}")
        embed = Embed(title=t(lang, "analytics.comp_title", squadron=esc(sq_short)), description="\n".join(lines), color=Color.green())

    elif view == "consistency":
        data = await get_player_consistency(sq_short)
        if not data:
            return await interaction.followup.send(
                embed=Embed(title=t(lang, "analytics.no_data_title"), description=t(lang, "analytics.no_consistency_desc"), color=Color.blue())
            )
        embed = _build_consistency_embed(data, sq_short, 0, lang)
        paginator = ConsistencyPaginatorView(data, sq_short, lang=lang)
        return await interaction.followup.send(embed=embed, view=paginator)

    elif view == "time":
        data = await get_time_performance(sq_short)
        if not data:
            return await interaction.followup.send(
                embed=Embed(title=t(lang, "analytics.no_data_title"), description=t(lang, "analytics.no_time_desc"), color=Color.blue())
            )
        # Use a reference date (epoch day 0) to build Discord timestamps for each hour
        # Discord <t:UNIX:t> renders in the viewer's local timezone
        ref = datetime(2025, 1, 1, tzinfo=timezone.utc)

        # SQB timeslot regions (from tasks.py: EU 13:55-22:10, NA 00:55-07:10 UTC)
        eu_hours = set(range(14, 23))   # 14:00-22:00 UTC
        na_hours = set(range(1, 8))     # 01:00-07:00 UTC

        lines = []
        prev_region = None
        for hour in range(24):
            if hour not in data:
                continue
            stats = data[hour]

            # Insert region dividers
            if hour in eu_hours:
                region = "eu"
            elif hour in na_hours:
                region = "na"
            else:
                region = "off"

            if region != prev_region:
                if region == "eu":
                    lines.append(t(lang, "analytics.eu_timeslot"))
                elif region == "na":
                    lines.append(t(lang, "analytics.na_timeslot"))
                elif prev_region is not None:
                    lines.append(t(lang, "analytics.off_peak"))
                prev_region = region

            ts = int(ref.replace(hour=hour).timestamp())
            filled = max(1, round(stats["win_rate"] / 10))
            bar = "\u2588" * filled + "\u2591" * (10 - filled)
            lines.append(f"<t:{ts}:t> {stats['wins']}W / {stats['losses']}L ({stats['win_rate']}%)\n> {bar}")
        embed = Embed(title=t(lang, "analytics.time_title", squadron=esc(sq_short)), description="\n".join(lines), color=Color.green())

    elif view == "matchups":
        data = await get_matchup_history(sq_short)
        if not data["won_against"] and not data["lost_against"]:
            return await interaction.followup.send(
                embed=Embed(title=t(lang, "analytics.no_data_title"), description=t(lang, "analytics.no_matchups_desc"), color=Color.blue())
            )

        def _fmt(entries: list[dict]) -> str:
            if not entries:
                return "—"
            return "\n".join(
                f"**{esc(e['opponent'])}** — {e['wins']}W / {e['losses']}L ({e['total']} games)"
                for e in entries
            )

        embed = Embed(
            title=t(lang, "analytics.matchups_title", squadron=esc(sq_short)),
            color=Color.green(),
        )
        embed.add_field(name=t(lang, "analytics.matchups_won_field"), value=_fmt(data["won_against"]), inline=True)
        embed.add_field(name=t(lang, "analytics.matchups_lost_field"), value=_fmt(data["lost_against"]), inline=True)
        embed.set_footer(text=t(lang, "analytics.footer_opponents",
                                count=data["total_opponents"]) + f" • {DEFAULT_FOOTER_CAT}")
        return await interaction.followup.send(embed=embed)

    else:
        return await interaction.followup.send(t(lang, "analytics.unknown_view"), ephemeral=True)

    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    await interaction.followup.send(embed=embed)


# ---------------------------------------------------------------------------
# /meta: show which squadron players have a vehicle.
# ---------------------------------------------------------------------------

async def meta_vehicle_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> List[discord.app_commands.Choice[str]]:
    """Autocomplete for vehicle names in /meta command. Shows all game vehicles (minus naval)."""
    cache = vehicle_cache.game_data_cache
    if not cache:
        return []

    # game_data_cache entries: [cdk, human, icon, misc_params] (only vehicles with icons)
    # Filter out naval vehicles
    vehicles = [
        {"vehicle_name": entry[0], "vehicle_human": entry[1]}
        for entry in cache
        if not entry[3].get("ship", False) and not entry[3].get("boat", False)
    ]

    if not current:
        # Return first 25 vehicles alphabetically by human name
        sorted_vehicles = sorted(vehicles, key=lambda v: (v.get("vehicle_human") or v.get("vehicle_name", "")).lower())
        return [
            discord.app_commands.Choice(
                name=v.get("vehicle_human") or v.get("vehicle_name", "Unknown")[:100],
                value=v.get("vehicle_name", "")
            )
            for v in sorted_vehicles[:25]
        ]

    # Filter vehicles matching the current input
    current_lower = current.lower()
    search_terms = [t for t in current_lower.split() if t]

    matches = []
    for v in vehicles:
        internal = v.get("vehicle_name", "")
        human = v.get("vehicle_human", "") or internal
        combined = f"{internal} {human}".lower()

        # Score the match
        score = 0

        # Check if all search terms appear
        if all(term in combined for term in search_terms):
            score = 10

        # Bonus for exact substring match
        if current_lower in combined:
            score += 15

        # Bonus for starting with search term
        if human.lower().startswith(current_lower) or internal.lower().startswith(current_lower):
            score += 20

        if score > 0:
            matches.append((score, human, internal))

    # Sort by score (descending), then alphabetically
    matches.sort(key=lambda x: (-x[0], x[1].lower()))

    return [
        discord.app_commands.Choice(name=human[:100], value=internal)
        for score, human, internal in matches[:25]
    ]


class MetaResultsView(discord.ui.View):
    """Paginated view for vehicle search results across multiple embeds."""

    def __init__(self, pages: list, title: str, total_players: int, lang: str = "en"):
        super().__init__(timeout=300)
        self.message: Optional[discord.Message] = None
        self.pages = pages
        self.title = title
        self.total_players = total_players
        self.current_page = 0
        self.lang = lang
        self.prev_page.label = t(lang, "buttons.prev_arrow")
        self.next_page.label = t(lang, "buttons.next_arrow")

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True  # type: ignore[attr-defined]
        try:
            if self.message:
                await self.message.edit(view=self)
        except discord.HTTPException:
            pass

    def build_embed(self) -> discord.Embed:
        """Build the embed for the current page of search results.

        Returns:
            discord.Embed: Embed containing player-vehicle matches for the current page.
        """
        embed = discord.Embed(
            title=self.title,
            description=t(self.lang, "meta.matches_found", count=self.total_players) + "\n\n"
                       + "\n".join(self.pages[self.current_page]),
            color=discord.Color.green()
        )
        embed.set_footer(text=t(self.lang, "common.footer_page", page=self.current_page + 1, total=len(self.pages))
            + f" • {DEFAULT_FOOTER_CAT}")
        return embed

    @discord.ui.button(label="◀ Previous", style=discord.ButtonStyle.secondary)
    async def prev_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.current_page > 0:
            self.current_page -= 1
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.current_page < len(self.pages) - 1:
            self.current_page += 1
        await interaction.response.edit_message(embed=self.build_embed(), view=self)


@is_blacklisted()
@app_commands.guild_only()
@bot.tree.command(name='meta', description=command_locale('Show which squadron players have a vehicle', "commands.meta.description"))
@discord.app_commands.describe(vehicle=command_locale("Vehicle name to search for", "commands.meta.vehicle"))
@discord.app_commands.autocomplete(vehicle=meta_vehicle_autocomplete)
async def meta(interaction: discord.Interaction, vehicle: str):
    """Show which players in the server's squadron have a given vehicle.

    The roster is the squadron's live member list; vehicle data comes from
    Players_Global in Meta.db, refreshed by the background meta data task.
    Results are paginated and show points, KDR and games per player.
    """
    await collect_command_stats(interaction)

    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    try:
        clan = await get_guild_squadron(interaction.guild_id, lang=lang)
    except ValueError as e:
        return await interaction.response.send_message(str(e), ephemeral=True)

    squadron_name = clan["long_name"]

    await interaction.response.defer(ephemeral=True)

    vehicle_search = vehicle.strip()

    # Translate internal name to human-readable for display
    # If translation succeeds, input is a known internal name (from autocomplete)
    translator = LangTableReader("English")
    vehicle_display = translator.get_translate(vehicle_search)
    is_exact = vehicle_display is not None
    if vehicle_display:
        vehicle_display = normalize_name(vehicle_display)
    else:
        vehicle_display = vehicle_search

    # The live member list is the roster and gives each player's current points.
    # Retry once: obtain_clan_new_points returns ({}, 0) when it asks for a
    # retry, and a second call then succeeds.
    points_map: dict[str, int] = {}
    for _ in range(2):
        try:
            sq_members, _total = await obtain_clan_new_points(squadron_name)
        except (ClanInfoError, OSError, ValueError) as e:
            logging.warning("meta: obtain_clan_new_points failed for %s: %s", squadron_name, e)
            break
        if sq_members:
            points_map = {str(uid): int(info.get("points", 0)) for uid, info in sq_members.items()}
            break
    if not points_map:
        logging.warning("meta: empty points_map for squadron '%s'", squadron_name)

    # Fall back to the stored squadron name when the live roster is unavailable.
    results = await search_players_by_vehicle(
        vehicle_search,
        uids=list(points_map),
        clan_name=squadron_name,
        exact_only=is_exact,
    )

    if not results:
        await interaction.followup.send(t(lang, "meta.no_results", vehicle=vehicle_display), ephemeral=True)
        return

    # Group results by player, aggregate by human-readable name to combine variants
    # (e.g., germ_leopard_2a4m and germ_leopard_2a4m_can both display as "Leopard 2A4M")
    translator = LangTableReader("English")
    player_vehicles = {}
    for result in results:
        user_id = result['userID']
        if user_id not in player_vehicles:
            clan_tag = result['clanTag'] or ''
            if len(clan_tag) > 2:
                clan_tag = clan_tag[1:-1]
            player_vehicles[user_id] = {
                'nick': result['nick'],
                'clanTag': clan_tag,
                'vehicles': {}  # Dict keyed by human name to aggregate modes AND variants
            }

        intname = result['intname']
        # Translate to human-readable name for aggregation key
        readable_name = translator.get_translate(intname)
        if readable_name:
            readable_name = normalize_name(readable_name)
        else:
            readable_name = intname

        if readable_name not in player_vehicles[user_id]['vehicles']:
            player_vehicles[user_id]['vehicles'][readable_name] = {
                'readable_name': readable_name,
                'flyouts': 0,
                'deaths': 0,
                'ground_kills': 0,
                'air_kills': 0,
                'games': 0
            }
        # Aggregate stats across modes AND vehicle variants with same display name
        player_vehicles[user_id]['vehicles'][readable_name]['flyouts'] += result['flyouts']
        player_vehicles[user_id]['vehicles'][readable_name]['deaths'] += result['deaths']
        player_vehicles[user_id]['vehicles'][readable_name]['ground_kills'] += result['ground_kills']
        player_vehicles[user_id]['vehicles'][readable_name]['air_kills'] += result['air_kills']
        player_vehicles[user_id]['vehicles'][readable_name]['games'] += result.get('was_in_session', 0)

    # Build player entries as text lines
    points_lbl = t(lang, "meta.points_label")
    kdr_lbl = t(lang, "meta.kdr_label")
    games_lbl = t(lang, "meta.games_label")
    no_points = t(lang, "meta.no_points")

    all_lines = []
    for user_id, data in player_vehicles.items():
        player_name = esc(str(data['nick']))
        pts = points_map.get(str(user_id))
        pts_str = f"{pts:,}" if pts is not None else no_points

        for veh in data['vehicles'].values():
            readable_name = veh['readable_name']
            kills = veh['ground_kills'] + veh['air_kills']
            deaths = veh['deaths']
            if deaths > 0:
                kdr_str = f"{kills / deaths:.2f}"
            elif kills > 0:
                kdr_str = "∞"
            else:
                kdr_str = "0.00"
            all_lines.append(
                f"**{player_name}** — {readable_name}\n"
                f"└─ {points_lbl}: {pts_str} | {kdr_lbl}: {kdr_str} | "
                f"{games_lbl}: {veh['games']}"
            )

    # Paginate: group lines into pages that fit within embed limits
    pages = []
    current_page_lines = []
    # title + description + footer overhead ~200 chars, keep page content under 5000
    current_size = 0
    for line in all_lines:
        line_size = len(line) + 1  # +1 for newline
        if current_page_lines and current_size + line_size > 4000:
            pages.append(current_page_lines)
            current_page_lines = []
            current_size = 0
        current_page_lines.append(line)
        current_size += line_size
    if current_page_lines:
        pages.append(current_page_lines)

    total_players = len(player_vehicles)

    search_title = t(lang, "meta.search_title", vehicle=vehicle_display)

    if len(pages) == 1:
        # Single page, no pagination needed
        embed = discord.Embed(
            title=search_title,
            description=t(lang, "meta.matches_found", count=total_players) + "\n\n" + "\n".join(pages[0]),
            color=discord.Color.green()
        )
        embed.set_footer(text=DEFAULT_FOOTER_CAT)
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        # Multiple pages, use pagination view
        view = MetaResultsView(pages, search_title, total_players, lang)
        embed = view.build_embed()
        view.message = await interaction.followup.send(embed=embed, view=view, ephemeral=True, wait=True)


@meta.error
async def meta_error(interaction, error):
    await permission_fail(interaction, error)
