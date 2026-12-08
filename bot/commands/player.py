"""Player commands: /player-stats, /set-player, /compare, and the season recap
cards /card and /sq-card.
"""
import asyncio
import json
import logging
import re
import time as time_module
from datetime import datetime
from pathlib import Path
from typing import List, Optional

import aiosqlite
import discord
import matplotlib
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from discord import Color, Embed, app_commands
from discord.ui import Select, View

from bot.client import bot
from bot.commands import (
    error_embed,
    is_blacklisted,
    permission_fail,
    player_autocomplete,
    seasons_autocomplete,
    squadron_autocomplete,
)
from bot.config import ICONS_DIR, SQ_BATTLES_DB_PATH, SQUADRONS_DB_PATH
from bot.gamedata.data_parser import apply_vehicle_name_filters
from bot.render.graphs import GRAPH_COLORS
from bot.schedule import SQB_BOUNDARY_POST_MIN, SQB_BOUNDARY_PRE_MIN, SQB_SLOTS_POSTED, get_seasons
from bot.services.recaps import RECAP_LANGS, RecapError, get_player_recap, get_squadron_recap
from bot.storage.clans import get_guild_squadron, resolve_clan_id
from bot.storage.files import decompress_json
from bot.storage.players import get_linked_uid, latest_nick_for_uid, resolve_player_for_link, save_player_link
from bot.storage.usage import collect_command_stats
from bot.text import DEFAULT_FOOTER_CAT, command_locale, esc, guild_lang, t

# ---------------------------------------------------------------------------
# /player-stats and /set-player.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# /player-stats: a player's overview and per-vehicle stats.
# ---------------------------------------------------------------------------

# ═══════════════════════════════════════════════════════════════════════════
# PLAYER STATS WITH VEHICLE BREAKDOWN
# ═══════════════════════════════════════════════════════════════════════════

PLAYER_STATS_VIEW_TIMEOUT = 45 * 60
OVERVIEW_MAX_SQUADRONS = 15
OVERVIEW_ROSTER_GAP = 86400


def _slot_for_endtime(ts: int) -> Optional[str]:
    """EU/NA slot a game ended in, with the same margins the boundary snapshots use."""
    tod = ts % 86400
    for region, start, end in SQB_SLOTS_POSTED:
        lo = (start.hour * 3600 + start.minute * 60) - SQB_BOUNDARY_PRE_MIN * 60
        hi = (end.hour * 3600 + end.minute * 60) + SQB_BOUNDARY_POST_MIN * 60
        if lo <= tod <= hi:
            return region
    return None


def _scan_roster_blobs(rows, uid: str) -> tuple[list[list[int]], int, int]:
    """Return ([[first_seen, last_seen], ...], peak_points, peak_time) of the uid in time-ordered squadrons_points rows.

    An absence longer than OVERVIEW_ROSTER_GAP splits the membership, so a leave and rejoin shows as two stints.
    Only snapshots without the uid count as absence; a stretch with no snapshots at all does not.
    """
    runs: list[list[int]] = []
    missing_since = None
    best = (0, 0)
    for unix_time, blob in rows:
        try:
            data = decompress_json(blob)
        except (OSError, ValueError, TypeError):
            continue
        members = data[0] if isinstance(data, list) and data else data
        entry = members.get(uid) if isinstance(members, dict) else None
        if not isinstance(entry, dict):
            if runs and missing_since is None:
                missing_since = unix_time
            continue
        if runs and (missing_since is None or unix_time - missing_since <= OVERVIEW_ROSTER_GAP):
            runs[-1][1] = unix_time
        else:
            runs.append([unix_time, unix_time])
        missing_since = None
        if (entry.get("points") or 0) > best[0]:
            best = (entry["points"], unix_time)
    return runs, *best


async def build_player_overview_embed(uid: str, vehicle_stats: list, player_info: dict, lang: str) -> discord.Embed:
    """Overview embed shown above the /player-stats vehicle dropdown."""
    uid = str(uid)
    async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as db:
        async with db.execute(
            "SELECT clan_id, squadron_name, MAX(endtime_unix) FROM player_games_hist "
            "WHERE UID = ? GROUP BY session_id ORDER BY MAX(endtime_unix)",
            (uid,),
        ) as cursor:
            games = list(await cursor.fetchall())

    # Consecutive runs of games in one squadron; a rejoin starts a new stint.
    stints: list[dict] = []
    # A stint is one clan_id when the games have it, so a renamed squadron
    # stays one stint and two squadrons that share a tag stay apart.
    for clan_id, squadron, ts in games:
        prev = stints[-1] if stints else None
        same = prev is not None and (
            prev["clan_id"] == clan_id if prev["clan_id"] and clan_id else prev["squadron"] == squadron)
        if same:
            stints[-1]["squadron"] = squadron
            stints[-1]["last"] = ts
            stints[-1]["clan_id"] = stints[-1]["clan_id"] or clan_id
        else:
            stints.append({"squadron": squadron, "clan_id": clan_id, "first": ts, "last": ts})

    peak_points, peak_ts = 0, 0
    history: list[dict] = []
    async with aiosqlite.connect(SQUADRONS_DB_PATH) as sq_db:
        for i, stint in enumerate(stints):
            if not stint["clan_id"]:
                async with sq_db.execute(
                    "SELECT clan_id FROM squadrons_data WHERE short_name = ? LIMIT 1", (stint["squadron"],)
                ) as cursor:
                    row = await cursor.fetchone()
                stint["clan_id"] = row[0] if row else None
            if not stint["clan_id"]:
                history.append(stint)
                continue
            # Games only bound the stint; the roster snapshots between the next-door stints give the real tenure.
            lo = stints[i - 1]["last"] if i else 0
            hi = stints[i + 1]["first"] if i + 1 < len(stints) else int(time_module.time())
            async with sq_db.execute(
                "SELECT unix_time, clan_pts FROM squadrons_points WHERE clan_id = ? AND unix_time BETWEEN ? AND ? "
                "ORDER BY unix_time",
                (stint["clan_id"], lo, hi),
            ) as cursor:
                rows = await cursor.fetchall()
            runs, points, ts = await asyncio.to_thread(_scan_roster_blobs, rows, uid)
            if runs:
                history.extend({**stint, "first": first, "last": last} for first, last in runs)
            else:
                history.append(stint)
            if points > peak_points:
                peak_points, peak_ts = points, ts

    embed = discord.Embed(
        title=t(lang, "player.overview_title"),
        description=t(lang, "player.stats_desc", nick=esc(player_info['nick']), squadron=player_info['squadron'], uid=uid),
        color=discord.Color.blue(),
    )

    battles = sum(v['total_battles'] for v in vehicle_stats)
    wins = sum(v['wins'] for v in vehicle_stats)
    kills = sum(v['total_ground_kills'] + v['total_air_kills'] for v in vehicle_stats)
    deaths = sum(v['total_deaths'] for v in vehicle_stats)
    embed.add_field(name=t(lang, "player.overview_battles"), value=f"{battles:,}", inline=True)
    embed.add_field(name=t(lang, "player.overview_win_rate"), value=f"{(wins / battles * 100) if battles else 0:.1f}%", inline=True)
    embed.add_field(name=t(lang, "player.overview_kd"), value=f"{kills / max(deaths, 1):.2f}", inline=True)

    lines = []
    for stint in reversed(history[-OVERVIEW_MAX_SQUADRONS:]):
        days = max(1, round((stint["last"] - stint["first"]) / 86400))
        lines.append(
            f"**{esc(stint['squadron'])}** · {t(lang, 'player.overview_days', count=days)} · "
            f"<t:{stint['first']}:d> – <t:{stint['last']}:d>"
        )
    embed.add_field(
        name=t(lang, "player.overview_squadron_history"),
        value="\n".join(lines)[:1024] or t(lang, "player.overview_no_data"),
        inline=False,
    )

    if peak_points:
        # A snapshot between one season's eos date and the next week 1 still belongs to the older season.
        started = [(rng["start"], name) for name, rng in get_seasons().items() if rng["start"] <= peak_ts]
        season = max(started)[1] if started else "?"
        points_value = t(lang, "player.overview_points_value", points=f"{peak_points:,}", season=season, date=f"<t:{peak_ts}:d>")
    else:
        points_value = t(lang, "player.overview_no_data")
    embed.add_field(name=t(lang, "player.overview_highest_points"), value=points_value, inline=True)

    slot_counts: dict[str, int] = {}
    for _, _, ts in games:
        region = _slot_for_endtime(ts)
        if region:
            slot_counts[region] = slot_counts.get(region, 0) + 1
    if slot_counts:
        region, count = max(slot_counts.items(), key=lambda kv: kv[1])
        slot_value = t(lang, "player.overview_timeslot_value", region=region, pct=round(count / len(games) * 100))
    else:
        slot_value = t(lang, "player.overview_no_data")
    embed.add_field(name=t(lang, "player.overview_active_timeslot"), value=slot_value, inline=True)

    embed.set_footer(text=f"{t(lang, 'player.overview_data_start')} • {DEFAULT_FOOTER_CAT}")
    return embed


class PlayerSelectViewForStats(View):
    """View for selecting a player when multiple matches are found"""
    def __init__(self, results, author: discord.abc.User, lang: str = "en"):
        super().__init__(timeout=PLAYER_STATS_VIEW_TIMEOUT)
        self.author = author
        self.results = results
        self.lang = lang

        options = [
            discord.SelectOption(
                label=row["nick"][:100],
                description=f"UID: {row['UID']}"[:100],
                value=str(row["UID"])[:100]
            )
            for row in results[:25]  # Discord limit of 25 options
        ]

        self.select = Select(
            placeholder=t(lang, "player.select_player_placeholder"),
            options=options,
            min_values=1,
            max_values=1
        )
        self.select.callback = self.select_callback
        self.add_item(self.select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.author.id

    async def select_callback(self, interaction: discord.Interaction):
        """Fetch aggregated vehicle stats for the selected player and show VehicleStatsView."""
        uid = self.select.values[0]

        # Defer to show thinking state
        await interaction.response.defer()

        # Fetch vehicle stats for selected player
        try:
            async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as db:
                db.row_factory = aiosqlite.Row

                # Get player info
                async with db.execute(
                    "SELECT nick, squadron_name FROM player_games_hist WHERE UID = ? ORDER BY endtime_unix DESC LIMIT 1",
                    (uid,)
                ) as cursor:
                    player_row = await cursor.fetchone()

                if not player_row:
                    await interaction.followup.send(t(self.lang, "player.no_stats_found", uid=uid), ephemeral=True)
                    return

                # Get aggregated vehicle stats
                async with db.execute(
                    """
                    SELECT
                        vehicle_internal,
                        vehicle,
                        SUM(ground_kills) as total_ground_kills,
                        SUM(air_kills) as total_air_kills,
                        SUM(assists) as total_assists,
                        SUM(captures) as total_captures,
                        SUM(deaths) as total_deaths,
                        SUM(CASE WHEN UPPER(victor_bool) = 'WIN' THEN 1 ELSE 0 END) as wins,
                        SUM(CASE WHEN UPPER(victor_bool) = 'LOSS' THEN 1 ELSE 0 END) as losses,
                        COUNT(*) as total_battles
                    FROM player_games_hist
                    WHERE UID = ?
                    GROUP BY vehicle_internal
                    ORDER BY total_battles DESC
                    """,
                    (uid,)
                ) as cursor:
                    vehicle_rows = await cursor.fetchall()
        except Exception as e:
            error_str = str(e)[:1800] if len(str(e)) > 1800 else str(e)
            await interaction.followup.send(t(self.lang, "common.database_error", error=error_str), ephemeral=True)
            return

        if not vehicle_rows:
            await interaction.followup.send(t(self.lang, "player.no_vehicle_stats"), ephemeral=True)
            return

        # Convert rows to dicts with calculated win rate
        vehicle_stats = []
        for row in vehicle_rows:
            wins = row['wins'] or 0
            losses = row['losses'] or 0
            total_battles = row['total_battles'] or 0

            win_rate = '0.0'
            if total_battles > 0 and wins >= 0:
                win_rate = f"{(wins / total_battles * 100):.1f}"

            vehicle_name = apply_vehicle_name_filters(row['vehicle']) if row['vehicle'] else ""

            vehicle_stats.append({
                'vehicle_internal': row['vehicle_internal'],
                'vehicle': vehicle_name or row['vehicle_internal'],
                'total_ground_kills': row['total_ground_kills'] or 0,
                'total_air_kills': row['total_air_kills'] or 0,
                'total_assists': row['total_assists'] or 0,
                'total_captures': row['total_captures'] or 0,
                'total_deaths': row['total_deaths'] or 0,
                'wins': wins,
                'losses': losses,
                'total_battles': total_battles,
                'win_rate': win_rate
            })

        player_info = {
            'nick': player_row['nick'],
            'squadron': player_row['squadron_name'],
            'uid': uid
        }

        # Update message with vehicle dropdown
        overview = await build_player_overview_embed(uid, vehicle_stats, player_info, self.lang)
        await interaction.edit_original_response(
            content=None,
            embed=overview,
            view=VehicleStatsView(vehicle_stats, player_info, self.author, overview, lang=self.lang)
        )


class VehicleStatsView(View):
    """View for selecting a vehicle to see detailed stats with pagination"""
    def __init__(self, vehicle_stats: list, player_info: dict, author: discord.abc.User, overview: discord.Embed, page: int = 0, lang: str = "en"):
        super().__init__(timeout=PLAYER_STATS_VIEW_TIMEOUT)
        self.author = author
        self.overview = overview
        self.vehicle_stats = vehicle_stats
        self.player_info = player_info
        self.page = page
        self.lang = lang
        self.total_pages = (len(vehicle_stats) + 24) // 25  # Ceiling division

        # Get current page of vehicles
        start_idx = page * 25
        end_idx = min(start_idx + 25, len(vehicle_stats))
        current_vehicles = vehicle_stats[start_idx:end_idx]

        # Create dropdown options from vehicle stats
        options = []
        for idx, vehicle in enumerate(current_vehicles):
            actual_idx = start_idx + idx

            # Calculate K/D ratio
            total_kills = vehicle['total_ground_kills'] + vehicle['total_air_kills']
            deaths = vehicle['total_deaths'] if vehicle['total_deaths'] > 0 else 1
            kd = round(total_kills / deaths, 2)

            # Create label with vehicle name and basic stats
            label = vehicle['vehicle'][:100] if vehicle['vehicle'] else f"Vehicle {actual_idx+1}"
            description = f"Battles: {vehicle['total_battles']} | K/D: {kd} | WR: {vehicle['win_rate']}%"

            options.append(discord.SelectOption(
                label=label[:100],
                description=description[:100],
                value=str(actual_idx)  # Use actual index in full list
            ))

        self.select = Select(
            placeholder=t(lang, "player.vehicle_select_placeholder", page=page + 1, total=self.total_pages),
            options=options,
            min_values=1,
            max_values=1
        )
        self.select.callback = self.select_callback
        self.add_item(self.select)

        # Add pagination buttons if needed
        if self.total_pages > 1:
            prev_button = discord.ui.Button(
                label=t(lang, "buttons.prev_arrow"),
                style=discord.ButtonStyle.secondary,
                disabled=(page == 0)
            )
            next_button = discord.ui.Button(
                label=t(lang, "buttons.next_arrow"),
                style=discord.ButtonStyle.secondary,
                disabled=(page >= self.total_pages - 1)
            )

            async def prev_callback(interaction: discord.Interaction):
                await interaction.response.edit_message(
                    content=None,
                    view=VehicleStatsView(self.vehicle_stats, self.player_info, self.author, self.overview, self.page - 1, lang=self.lang)
                )

            async def next_callback(interaction: discord.Interaction):
                await interaction.response.edit_message(
                    content=None,
                    view=VehicleStatsView(self.vehicle_stats, self.player_info, self.author, self.overview, self.page + 1, lang=self.lang)
                )

            prev_button.callback = prev_callback
            next_button.callback = next_callback

            self.add_item(prev_button)
            self.add_item(next_button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.author.id

    async def select_callback(self, interaction: discord.Interaction):
        """Build a detailed stats embed for the selected vehicle and refresh the same message."""
        # Get selected vehicle stats
        vehicle_idx = int(self.select.values[0])
        vehicle = self.vehicle_stats[vehicle_idx]

        # Calculate additional stats
        total_kills = vehicle['total_ground_kills'] + vehicle['total_air_kills']
        deaths = vehicle['total_deaths'] if vehicle['total_deaths'] > 0 else 1
        kd_ratio = round(total_kills / deaths, 2)
        win_rate = vehicle['win_rate']

        # Find vehicle icon
        vehicle_internal = vehicle['vehicle_internal']
        icon_filename = f"{vehicle_internal}.png"
        icon_path = ICONS_DIR / "VEHICLES" / icon_filename

        # Use not_found.png if vehicle icon doesn't exist
        if not icon_path.exists():
            icon_path = ICONS_DIR / "not_found.png"
            icon_filename = "not_found.png"

        # Create embed with vehicle stats
        embed = discord.Embed(
            title=f"{vehicle['vehicle']}",
            color=discord.Color.blue()
        )

        # Set vehicle icon as thumbnail
        embed.set_thumbnail(url=f"attachment://{icon_filename}")

        # Combat stats
        gk = f"{vehicle['total_ground_kills']:,}"
        ak = f"{vehicle['total_air_kills']:,}"
        tk = f"{total_kills:,}"
        ast = f"{vehicle['total_assists']:,}"
        dth = f"{vehicle['total_deaths']:,}"
        cap = f"{vehicle['total_captures']:,}"
        embed.add_field(
            name="\u200b",
            value=(
                f"{t(self.lang, 'player.combat_stats_header')}\n"
                f"{t(self.lang, 'player.ground_kills_label', value=gk)}\n"
                f"{t(self.lang, 'player.air_kills_label', value=ak)}\n"
                f"{t(self.lang, 'player.total_kills_label', value=tk)}\n"
                f"{t(self.lang, 'player.assists_label', value=ast)}\n"
                f"{t(self.lang, 'player.deaths_label', value=dth)}\n"
                f"{t(self.lang, 'player.kd_label', value=kd_ratio)}\n"
                f"{t(self.lang, 'player.captures_label', value=cap)}\n"
            ),
            inline=False
        )

        # Battle record
        tb = f"{vehicle['total_battles']:,}"
        wn = f"{vehicle['wins']:,}"
        ls = f"{vehicle['losses']:,}"
        embed.add_field(
            name="\u200b",
            value=(
                f"{t(self.lang, 'player.battle_record_header')}\n"
                f"{t(self.lang, 'player.total_battles_label', value=tb)}\n"
                f"{t(self.lang, 'player.wins_label', value=wn)}\n"
                f"{t(self.lang, 'player.losses_label', value=ls)}\n"
                f"{t(self.lang, 'player.win_rate_label', value=win_rate)}"
            ),
            inline=False
        )

        embed.set_footer(text=f"{self.player_info['nick']} ({self.player_info['uid']})")

        # Create file object for the icon
        file = discord.File(fp=icon_path, filename=icon_filename)

        await interaction.response.edit_message(
            content=None,
            embeds=[self.overview, embed],
            attachments=[file],
            view=self,
        )


@is_blacklisted()
@bot.tree.command(
    name="player-stats",
    description=command_locale("View detailed vehicle statistics for a player", "commands.player_stats.description")
)
@app_commands.describe(
    username=command_locale("The WT username for stats request", "commands.player_stats.username"),
    uid=command_locale("The WT UID for stats request", "commands.player_stats.uid")
)
@discord.app_commands.autocomplete(username=player_autocomplete)
async def player_stats(interaction: discord.Interaction, username: str = "", uid: str = ""):
    """View per-vehicle battle statistics for a player.

    Resolves the player by UID or username search. If multiple username
    matches are found, shows a PlayerSelectViewForStats dropdown. Otherwise
    fetches aggregated vehicle stats and presents a VehicleStatsView with
    paginated vehicle dropdown.

    Args:
        interaction: The Discord interaction.
        username: War Thunder username to search for.
        uid: War Thunder UID for direct lookup.
    """
    await collect_command_stats(interaction)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    player_row = None
    vehicle_rows: list = []

    _VEHICLE_STATS_SQL = """
        SELECT
            vehicle_internal,
            vehicle,
            SUM(ground_kills) as total_ground_kills,
            SUM(air_kills) as total_air_kills,
            SUM(assists) as total_assists,
            SUM(captures) as total_captures,
            SUM(deaths) as total_deaths,
            SUM(CASE WHEN UPPER(victor_bool) = 'WIN' THEN 1 ELSE 0 END) as wins,
            SUM(CASE WHEN UPPER(victor_bool) = 'LOSS' THEN 1 ELSE 0 END) as losses,
            COUNT(*) as total_battles
        FROM player_games_hist
        WHERE UID = ?
        GROUP BY vehicle_internal
        ORDER BY total_battles DESC
    """

    # Handle UID lookup
    if uid:
        await interaction.response.defer(thinking=True)
        target_uid = uid
    elif username:
        await interaction.response.defer(thinking=True)

        # Search, then fetch all vehicle data in a single connection.
        try:
            async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as db:
                db.row_factory = aiosqlite.Row

                # Exact match uses idx_pgh_nick; fall back to substring LIKE only if needed.
                async with db.execute(
                    """
                    SELECT UID, MIN(nick) AS nick
                    FROM player_games_hist
                    WHERE nick = ? COLLATE NOCASE
                    GROUP BY UID
                    ORDER BY nick
                    LIMIT 25
                    """,
                    (username,),
                ) as cursor:
                    results = list(await cursor.fetchall())

                if not results:
                    async with db.execute(
                        """
                        SELECT UID, MIN(nick) AS nick
                        FROM player_games_hist
                        WHERE nick LIKE ? COLLATE NOCASE
                        GROUP BY UID
                        ORDER BY nick
                        LIMIT 25
                        """,
                        (f"%{username}%",),
                    ) as cursor:
                        results = list(await cursor.fetchall())

                if not results:
                    await interaction.followup.send(
                        t(lang, "player.no_players_found", username=esc(username)),
                        ephemeral=True
                    )
                    return
                elif len(results) > 1:
                    await interaction.followup.send(
                        t(lang, "player.multiple_matches"),
                        view=PlayerSelectViewForStats(results, interaction.user, lang=lang)
                    )
                    return

                target_uid = results[0]["UID"]

                # Fetch vehicle stats in the same connection to avoid a second open/close.
                async with db.execute(
                    "SELECT nick, squadron_name FROM player_games_hist WHERE UID = ? ORDER BY endtime_unix DESC LIMIT 1",
                    (target_uid,)
                ) as cursor:
                    player_row = await cursor.fetchone()

                if not player_row:
                    await interaction.followup.send(t(lang, "player.no_stats_found", uid=target_uid), ephemeral=True)
                    return

                async with db.execute(_VEHICLE_STATS_SQL, (target_uid,)) as cursor:
                    vehicle_rows = list(await cursor.fetchall())
        except Exception as e:
            error_str = str(e)[:1800] if len(str(e)) > 1800 else str(e)
            await interaction.followup.send(t(lang, "common.database_error", error=error_str), ephemeral=True)
            return
    else:
        # No explicit input — fall back to the caller's linked account, if any.
        linked_uid = get_linked_uid(interaction.user.id)
        if not linked_uid:
            await interaction.response.send_message(
                t(lang, "player.must_provide_or_link"),
                ephemeral=True
            )
            return
        await interaction.response.defer(thinking=True)
        uid = linked_uid
        target_uid = linked_uid

    # UID path: fetch vehicle stats (username path already has them from above).
    if uid:
        try:
            async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as db:
                db.row_factory = aiosqlite.Row

                async with db.execute(
                    "SELECT nick, squadron_name FROM player_games_hist WHERE UID = ? ORDER BY endtime_unix DESC LIMIT 1",
                    (target_uid,)
                ) as cursor:
                    player_row = await cursor.fetchone()

                if not player_row:
                    await interaction.followup.send(t(lang, "player.no_stats_found", uid=target_uid), ephemeral=True)
                    return

                async with db.execute(_VEHICLE_STATS_SQL, (target_uid,)) as cursor:
                    vehicle_rows = list(await cursor.fetchall())
        except Exception as e:
            error_str = str(e)[:1800] if len(str(e)) > 1800 else str(e)
            await interaction.followup.send(t(lang, "common.database_error", error=error_str), ephemeral=True)
            return

    if not vehicle_rows:
        await interaction.followup.send(t(lang, "player.no_vehicle_stats"), ephemeral=True)
        return

    # Convert rows to dicts with calculated win rate
    vehicle_stats = []
    for row in vehicle_rows:
        wins = row['wins'] or 0
        losses = row['losses'] or 0
        total_battles = row['total_battles'] or 0

        win_rate = '0.0'
        if total_battles > 0 and wins >= 0:
            win_rate = f"{(wins / total_battles * 100):.1f}"

        vehicle_name = apply_vehicle_name_filters(row['vehicle']) if row['vehicle'] else ""

        vehicle_stats.append({
            'vehicle_internal': row['vehicle_internal'],
            'vehicle': vehicle_name or row['vehicle_internal'],
            'total_ground_kills': row['total_ground_kills'] or 0,
            'total_air_kills': row['total_air_kills'] or 0,
            'total_assists': row['total_assists'] or 0,
            'total_captures': row['total_captures'] or 0,
            'total_deaths': row['total_deaths'] or 0,
            'wins': wins,
            'losses': losses,
            'total_battles': total_battles,
            'win_rate': win_rate
        })

    assert player_row is not None
    player_info = {
        'nick': player_row['nick'],
        'squadron': player_row['squadron_name'],
        'uid': target_uid
    }

    overview = await build_player_overview_embed(target_uid, vehicle_stats, player_info, lang)
    await interaction.followup.send(
        embed=overview,
        view=VehicleStatsView(vehicle_stats, player_info, interaction.user, overview, lang=lang)
    )


@player_stats.error
async def player_stats_perm_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# /set-player: link a Discord user to a game account.
# ---------------------------------------------------------------------------

class SetPlayerSelectView(View):
    """Select which matched player to link to the invoking Discord user."""

    def __init__(self, results, author: discord.abc.User, lang: str = "en"):
        super().__init__(timeout=30)
        self.author = author
        self.lang = lang
        options = [
            discord.SelectOption(
                label=row["nick"][:100],
                description=f"UID: {row['UID']}"[:100],
                value=str(row["UID"])[:100],
            )
            for row in results[:25]
        ]
        self.select = Select(
            placeholder=t(lang, "player.select_player_placeholder"),
            options=options,
            min_values=1,
            max_values=1,
        )
        self.select.callback = self.select_callback
        self.add_item(self.select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.author.id

    async def select_callback(self, interaction: discord.Interaction):
        uid = self.select.values[0]
        nick = await latest_nick_for_uid(uid)
        save_player_link(interaction.user.id, uid)
        await interaction.response.edit_message(
            content=t(self.lang, "player.link_success", nick=esc(nick), uid=uid),
            view=None,
        )


@is_blacklisted()
@bot.tree.command(
    name="set-player",
    description=command_locale("Link your Discord account to a War Thunder player", "commands.set_player.description"),
)
@app_commands.describe(
    username=command_locale("The WT username to link", "commands.set_player.username"),
    uid=command_locale("The WT UID to link", "commands.set_player.uid"),
)
@discord.app_commands.autocomplete(username=player_autocomplete)
async def set_player(interaction: discord.Interaction, username: str = "", uid: str = ""):
    """Link the invoking Discord user to a WT account in the shared PLAYERS.json.

    Once linked, commands like /player-stats default to this account when run
    without an explicit username/uid.
    """
    await collect_command_stats(interaction)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    if uid:
        await interaction.response.defer(thinking=True, ephemeral=True)
        nick = await latest_nick_for_uid(uid)
        save_player_link(interaction.user.id, uid)
        await interaction.followup.send(
            t(lang, "player.link_success", nick=esc(nick), uid=uid), ephemeral=True
        )
        return

    if username:
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            results = await resolve_player_for_link(username)
        except Exception as e:
            error_str = str(e)[:1800]
            await interaction.followup.send(t(lang, "common.database_error", error=error_str), ephemeral=True)
            return
        if not results:
            await interaction.followup.send(
                t(lang, "player.no_players_found", username=esc(username)), ephemeral=True
            )
            return
        if len(results) > 1:
            await interaction.followup.send(
                t(lang, "player.link_select"),
                view=SetPlayerSelectView(results, interaction.user, lang=lang),
                ephemeral=True,
            )
            return
        target_uid = str(results[0]["UID"])
        save_player_link(interaction.user.id, target_uid)
        await interaction.followup.send(
            t(lang, "player.link_success", nick=esc(results[0]["nick"]), uid=target_uid),
            ephemeral=True,
        )
        return

    await interaction.response.send_message(t(lang, "player.must_provide_input"), ephemeral=True)


@set_player.error
async def set_player_perm_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# /compare: aggregate SQB stats for several players side by side.
# ---------------------------------------------------------------------------

matplotlib.use("Agg")


# ═══════════════════════════════════════════════════════════════════════════
# PLAYER COMPARISON
# ═══════════════════════════════════════════════════════════════════════════

_COMPARE_STATS_ORDER = [
    ("total_battles", "compare.battles_label"),
    ("wins", "compare.wins_label"),
    ("losses", "compare.losses_label"),
    ("win_rate", "compare.win_rate_label"),
    ("ground_kills", "compare.ground_kills_label"),
    ("air_kills", "compare.air_kills_label"),
    ("total_kills", "compare.total_kills_label"),
    ("assists", "compare.assists_label"),
    ("deaths", "compare.deaths_label"),
    ("kd", "compare.kd_label"),
    ("captures", "compare.captures_label"),
]


# Stats where lower is better
_LOWER_IS_BETTER = {"deaths", "losses"}


async def _resolve_player_uids_batch(db, usernames: List[str], lang: str = "en"):
    """Resolve multiple usernames in one pass. Returns (uid_list, error_msg) or (None, error_msg)."""
    uids: List[str] = []

    async def _resolve_one(where: str, pattern: str) -> list:
        async with db.execute(
            f"""
            SELECT UID, nick FROM (
                SELECT UID, nick, ROW_NUMBER() OVER (PARTITION BY UID ORDER BY endtime_unix DESC) as rn
                FROM player_games_hist
                WHERE {where}
            ) WHERE rn = 1
            ORDER BY nick LIMIT 25
            """,
            (pattern,),
        ) as cursor:
            return list(await cursor.fetchall())

    for name in usernames:
        # Fast path: prefix match uses the nick COLLATE NOCASE index (~ms).
        # Only fall back to a full substring scan (ulower for Unicode
        # case-folding) when the prefix finds nothing.
        results = await _resolve_one("nick LIKE ? COLLATE NOCASE", f"{name}%")
        if not results:
            await db.create_function("ulower", 1, str.lower)
            results = await _resolve_one("ulower(nick) LIKE ulower(?)", f"%{name}%")
        if not results:
            return None, t(lang, "compare.no_players_found", name=esc(name))
        if len(results) > 1:
            matches = ", ".join(esc(r["nick"]) for r in results[:10])
            return None, t(lang, "compare.multiple_matches", name=esc(name), matches=matches)
        uids.append(results[0]["UID"])
    return uids, None


async def _fetch_players_aggregate_batch(db, uids: List[str]) -> List[Optional[dict]]:
    """Fetch aggregate stats for multiple UIDs in two batched queries."""
    placeholders = ",".join("?" for _ in uids)

    # Batch 1: latest nick + squadron for each UID
    info_map: dict = {}
    async with db.execute(
        f"""
        SELECT UID, nick, squadron_name FROM (
            SELECT UID, nick, squadron_name,
                   ROW_NUMBER() OVER (PARTITION BY UID ORDER BY endtime_unix DESC) as rn
            FROM player_games_hist
            WHERE UID IN ({placeholders})
        ) WHERE rn = 1
        """,
        uids,
    ) as cursor:
        async for row in cursor:
            info_map[row["UID"]] = row

    # Batch 2: aggregate stats for all UIDs at once
    stats_map: dict = {}
    async with db.execute(
        f"""
        SELECT
            UID,
            SUM(ground_kills) as ground_kills,
            SUM(air_kills) as air_kills,
            SUM(assists) as assists,
            SUM(captures) as captures,
            SUM(deaths) as deaths,
            SUM(CASE WHEN UPPER(victor_bool) = 'WIN' THEN 1 ELSE 0 END) as wins,
            SUM(CASE WHEN UPPER(victor_bool) = 'LOSS' THEN 1 ELSE 0 END) as losses,
            COUNT(*) as total_battles
        FROM player_games_hist
        WHERE UID IN ({placeholders})
        GROUP BY UID
        """,
        uids,
    ) as cursor:
        async for row in cursor:
            stats_map[row["UID"]] = row

    # Assemble results in UID order
    results: List[Optional[dict]] = []
    for uid in uids:
        info = info_map.get(uid)
        row = stats_map.get(uid)
        if not info or not row or not row["total_battles"]:
            results.append(None)
            continue

        total_kills = (row["ground_kills"] or 0) + (row["air_kills"] or 0)
        deaths = row["deaths"] or 0
        total_battles = row["total_battles"] or 0
        wins = row["wins"] or 0
        losses = row["losses"] or 0

        results.append({
            "nick": info["nick"],
            "squadron": info["squadron_name"] or "None",
            "uid": uid,
            "ground_kills": row["ground_kills"] or 0,
            "air_kills": row["air_kills"] or 0,
            "total_kills": total_kills,
            "assists": row["assists"] or 0,
            "captures": row["captures"] or 0,
            "deaths": deaths,
            "kd": round(total_kills / deaths, 2) if deaths > 0 else float(total_kills),
            "wins": wins,
            "losses": losses,
            "total_battles": total_battles,
            "win_rate": f"{(wins / total_battles * 100):.1f}" if total_battles > 0 else "0.0",
        })
    return results


def _build_compare_embed(players: List[dict], lang: str = "en") -> Embed:
    """Build a side-by-side comparison embed for multiple players."""

    # Pre-compute best value per stat
    best: dict = {}
    all_tied: dict = {}
    for key, _ in _COMPARE_STATS_ORDER:
        nums = [float(p[key]) for p in players]
        if key in _LOWER_IS_BETTER:
            best[key] = min(nums)
        else:
            best[key] = max(nums)
        all_tied[key] = len(set(nums)) == 1

    # Count how many stats each player "wins" to find the overall best
    win_counts = []
    for p in players:
        count = 0
        for key, _ in _COMPARE_STATS_ORDER:
            if not all_tied[key] and float(p[key]) == best[key]:
                count += 1
        win_counts.append(count)
    max_wins = max(win_counts)

    title = "  vs  ".join(esc(p["nick"]) for p in players)
    embed = Embed(title=title, color=Color.blue())

    for i, p in enumerate(players):
        star = " \u2b50" if win_counts[i] == max_wins and max_wins > 0 else ""
        lines = []
        for key, label_key in _COMPARE_STATS_ORDER:
            val = p[key]
            formatted = f"{val:,}" if isinstance(val, int) else str(val)
            suffix = "%" if key == "win_rate" else ""
            is_best = not all_tied[key] and float(p[key]) == best[key]
            label = t(lang, label_key)
            line = f"{label}: {formatted}{suffix}"
            if is_best:
                line = f"**{line}**"
            lines.append(line)
        embed.add_field(
            name=f"{esc(p['nick'])} [{esc(p['squadron'])}]{star}",
            value="\n".join(lines),
            inline=True,
        )

    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    return embed


async def _generate_compare_graph(players: List[dict], lang: str = "en") -> tuple[Optional[Path], List[str]]:
    """Generate a points-over-time graph for the given players over the last 90 days.

    Reads per-player points from the squadrons_points table (same source as /sq-stats).
    Returns (path, missing_nicks) where missing_nicks lists players with no graph data.
    """
    cutoff = int(time_module.time()) - (90 * 86400)
    uid_set = {p["uid"] for p in players}
    uid_to_nick = {p["uid"]: p["nick"] for p in players}

    # player_points: {uid: [(unix_time, points), ...]}
    player_points: dict = {p["uid"]: [] for p in players}

    # --- Phase 1: fast indexed lookup via known squadron names ---
    squadrons_needed: set[str] = set()

    async with aiosqlite.connect(SQUADRONS_DB_PATH, timeout=30.0) as db:
        await db.execute("PRAGMA busy_timeout=30000;")

        # Current membership: squadron_members → squadrons_data
        uid_ph = ",".join("?" for _ in uid_set)
        async with db.execute(
            f"""
            SELECT DISTINCT sd.long_name
            FROM squadron_members sm
            JOIN squadrons_data sd ON sm.clan_id = sd.clan_id
            WHERE sm.uid IN ({uid_ph})
            """,
            list(uid_set),
        ) as cursor:
            async for row in cursor:
                squadrons_needed.add(row[0])

        # Also include the squadron from battle history (already in player dict)
        for p in players:
            if p["squadron"] and p["squadron"] != "None":
                squadrons_needed.add(p["squadron"])

        # Fast per-squadron queries (uses idx_squadrons_points_longname_time)
        for sq_name in squadrons_needed:
            async with db.execute(
                """
                SELECT unix_time, clan_pts
                FROM squadrons_points
                WHERE long_name = ? AND unix_time > ?
                ORDER BY unix_time ASC
                """,
                (sq_name, cutoff),
            ) as cursor:
                async for row in cursor:
                    try:
                        members_dict, _ = decompress_json(row[1])
                        for uid_str, pdata in members_dict.items():
                            if uid_str in uid_set:
                                player_points[uid_str].append(
                                    (row[0], pdata["points"])
                                )
                    except (json.JSONDecodeError, KeyError, ValueError, TypeError, OSError):
                        continue

        # --- Phase 2: lookup historical squadrons from battle records ---
        missing_uids = {p["uid"] for p in players if not player_points[p["uid"]]}
        if missing_uids:
            # Find squadrons these players played for via sq_battles.db
            extra_squads: set[str] = set()
            uid_ph2 = ",".join("?" for _ in missing_uids)
            async with aiosqlite.connect(SQ_BATTLES_DB_PATH, timeout=30.0) as sqdb:
                async with sqdb.execute(
                    f"SELECT DISTINCT squadron_name FROM player_games_hist WHERE UID IN ({uid_ph2})",
                    list(missing_uids),
                ) as cursor:
                    async for row in cursor:
                        if row[0] and row[0] not in squadrons_needed:
                            extra_squads.add(row[0])

            # Query those squadrons using the same indexed path as Phase 1
            for sq_name in extra_squads:
                async with db.execute(
                    """
                    SELECT unix_time, clan_pts
                    FROM squadrons_points
                    WHERE long_name = ? AND unix_time > ?
                    ORDER BY unix_time ASC
                    """,
                    (sq_name, cutoff),
                ) as cursor:
                    async for row in cursor:
                        try:
                            members_dict, _ = decompress_json(row[1])
                            for uid_str, pdata in members_dict.items():
                                if uid_str in missing_uids:
                                    player_points[uid_str].append(
                                        (row[0], pdata["points"])
                                    )
                        except (json.JSONDecodeError, KeyError, ValueError, TypeError, OSError):
                            continue

    # Sort each player's points by timestamp (data may come from multiple squadrons)
    for uid in player_points:
        player_points[uid].sort(key=lambda x: x[0])

    # Identify players with no data
    missing_nicks = [uid_to_nick[p["uid"]] for p in players if not player_points[p["uid"]]]

    # Check if we got any data at all
    if not any(pts for pts in player_points.values()):
        return None, missing_nicks

    # Plot
    fig, ax = plt.subplots(figsize=(12, 6), facecolor=GRAPH_COLORS['bg'])
    ax.set_facecolor(GRAPH_COLORS['plot_bg'])

    colors = ['#12ed2f', '#ed4012', '#127eed', '#edd012', '#ed12c7', '#12edd0', '#ed8a12']
    for idx, p in enumerate(players):
        pts = player_points[p["uid"]]
        if pts:
            times = [mdates.date2num(datetime.fromtimestamp(t)) for t, _ in pts]
            values = [v for _, v in pts]
            color = colors[idx % len(colors)]
            ax.plot(times, values, linewidth=2, color=color, label=uid_to_nick[p["uid"]])

    ax.set_xlabel('Date', fontsize=12, color=GRAPH_COLORS['text'])
    ax.set_ylabel('Points', fontsize=12, color=GRAPH_COLORS['text'])
    ax.set_title(t(lang, "compare.graph_title"), fontsize=14, fontweight='bold',
                 color=GRAPH_COLORS['text'])
    ax.grid(True, alpha=0.2, color=GRAPH_COLORS['grid'])
    ax.tick_params(colors=GRAPH_COLORS['text'])
    for spine in ax.spines.values():
        spine.set_color(GRAPH_COLORS['text'])
    ax.legend(facecolor=GRAPH_COLORS['plot_bg'],
              edgecolor=GRAPH_COLORS['grid'],
              labelcolor=GRAPH_COLORS['text'])
    ax.xaxis.set_major_formatter(mdates.DateFormatter('%m/%d'))
    fig.autofmt_xdate()
    plt.tight_layout()

    temp_path = Path(f"/tmp/compare_{'_'.join(p['uid'] for p in players[:3])}_{int(time_module.time())}.png")
    plt.savefig(temp_path, dpi=150, bbox_inches='tight', facecolor=GRAPH_COLORS['bg'])
    plt.close(fig)
    return temp_path, missing_nicks


class CompareGraphView(View):
    """View with a graph button and per-player website link buttons."""

    def __init__(self, players: List[dict], lang: str = "en"):
        super().__init__(timeout=120)
        self.players = players
        self.lang = lang
        for i, p in enumerate(players):
            self.add_item(discord.ui.Button(
                label=p["nick"][:80],
                style=discord.ButtonStyle.link,
                url=f"https://sre.pawjob.us/players/{p['uid']}",
                row=0 if i < 4 else 1,
            ))
        self.show_graph.label = t(lang, "buttons.show_graph")

    @discord.ui.button(label="Show Graph", style=discord.ButtonStyle.blurple, row=2)
    async def show_graph(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Fetch 90-day points graph for compared players and attach it to the message."""
        await interaction.response.defer()
        temp_path, missing_nicks = await _generate_compare_graph(self.players, lang=self.lang)
        if not temp_path:
            await interaction.followup.send(t(self.lang, "compare.no_graph_data"), ephemeral=True)
            return
        button.disabled = True
        await interaction.edit_original_response(view=self)
        if missing_nicks:
            names = ", ".join(f"**{n}**" for n in missing_nicks)
            await interaction.followup.send(
                content=t(self.lang, "compare.no_squadron_points_data", names=names),
                file=discord.File(temp_path),
            )
        else:
            await interaction.followup.send(file=discord.File(temp_path))
        try:
            temp_path.unlink()
        except OSError:
            pass


@is_blacklisted()
@bot.tree.command(name="compare", description=command_locale("Compare aggregate SQB stats between players", "commands.compare.description"))
@app_commands.describe(
    player1=command_locale("First player username", "commands.compare.player1"),
    player2=command_locale("Second player username", "commands.compare.player2"),
    player3=command_locale("Additional player username (optional)", "commands.compare.player_optional"),
    player4=command_locale("Additional player username (optional)", "commands.compare.player_optional"),
    player5=command_locale("Additional player username (optional)", "commands.compare.player_optional"),
    player6=command_locale("Additional player username (optional)", "commands.compare.player_optional"),
    player7=command_locale("Additional player username (optional)", "commands.compare.player_optional"),
)
@discord.app_commands.autocomplete(
    player1=player_autocomplete, player2=player_autocomplete,
    player3=player_autocomplete, player4=player_autocomplete,
    player5=player_autocomplete, player6=player_autocomplete,
    player7=player_autocomplete,
)
async def compare(
    interaction: discord.Interaction,
    player1: str, player2: str,
    player3: str = "", player4: str = "",
    player5: str = "", player6: str = "",
    player7: str = "",
):
    """Compare aggregate squadron battle stats between 2-7 players.

    Resolves each username to a UID, fetches aggregated battle stats (kills, deaths,
    win rate, etc.) from sq_battles.db, builds a side-by-side comparison embed, and
    attaches a CompareGraphView with a graph button and per-player website links.
    """
    await collect_command_stats(interaction)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'
    await interaction.response.defer(thinking=True)

    usernames = [p for p in [player1, player2, player3, player4, player5, player6, player7] if p]

    try:
        async with aiosqlite.connect(SQ_BATTLES_DB_PATH, timeout=30.0) as db:
            await db.execute("PRAGMA busy_timeout=30000;")
            await db.create_function("ulower", 1, str.lower)
            db.row_factory = aiosqlite.Row

            uids, err = await _resolve_player_uids_batch(db, usernames, lang=lang)
            if err or uids is None:
                await interaction.followup.send(err or t(lang, "compare.could_not_resolve"), ephemeral=True)
                return

            player_stats = await _fetch_players_aggregate_batch(db, uids)

    except Exception as e:
        error_str = str(e)[:1800]
        await interaction.followup.send(t(lang, "common.database_error", error=error_str), ephemeral=True)
        return

    # Check for any failed lookups
    players = []
    for i, p in enumerate(player_stats):
        if not p:
            await interaction.followup.send(
                t(lang, "compare.could_not_fetch", name=esc(usernames[i])), ephemeral=True)
            return
        players.append(p)

    view = CompareGraphView(players, lang=lang)
    await interaction.followup.send(embed=_build_compare_embed(players, lang=lang), view=view)


@compare.error
async def compare_perm_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# Season recap cards: /sq-card and /card.
# ---------------------------------------------------------------------------

def _recap_lang(guild_lang_code: str) -> str:
    """Map a guild lang to a lang the recap renderer supports (falls back to 'en')."""
    return guild_lang_code if guild_lang_code in RECAP_LANGS else 'en'


RECAP_THEME_CHOICES = [
    app_commands.Choice(name=command_locale("Dark", "commands.common.choice_dark"), value="dark"),
    app_commands.Choice(name=command_locale("Light", "commands.common.choice_light"), value="light"),
]


@is_blacklisted()
@app_commands.guild_only()
@bot.tree.command(name="sq-card", description=command_locale("Generate a season recap card for a squadron", "commands.sq_card.description"))
@app_commands.describe(
    season=command_locale("The season to generate the card for", "commands.common.season"),
    squadron=command_locale("The short name of the squadron", "commands.sq_card.squadron"),
    theme=command_locale("Card color theme", "commands.common.theme"),
)
@app_commands.choices(theme=RECAP_THEME_CHOICES)
@discord.app_commands.autocomplete(
    season=seasons_autocomplete,
    squadron=squadron_autocomplete,
)
async def sq_card(
    interaction: discord.Interaction,
    season: str,
    squadron: str = "",
    theme: app_commands.Choice[str] | None = None,
):
    """Generate and send a season recap card PNG for a squadron.

    Args:
        interaction: The Discord interaction.
        season: Season identifier (e.g. "2026-II").
        squadron: Short name of the squadron (falls back to guild default).
        theme: "dark" (default) or "light".
    """
    await collect_command_stats(interaction)
    await interaction.response.defer(ephemeral=False)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'
    theme_value = theme.value if theme else 'dark'

    # Validate season up-front so bad input fails fast without rendering.
    seasons = get_seasons()
    if season not in seasons:
        return await interaction.followup.send(embed=error_embed(lang, t(lang, "recap_card.unknown_season", season=season)), ephemeral=True)

    try:
        clan = await get_guild_squadron(interaction.guild_id, squadron, lang)
    except ValueError as e:
        return await interaction.followup.send(embed=error_embed(lang, str(e)), ephemeral=True)

    squadron_name = clan["long_name"]
    short_name = clan.get("short_name") or squadron_name

    clan_id = await resolve_clan_id(squadron_name)
    if clan_id is None:
        return await interaction.followup.send(embed=error_embed(lang, t(lang, "recap_card.no_clan_id", squadron=esc(squadron_name))), ephemeral=True)

    try:
        path = await get_squadron_recap(clan_id, season, theme_value, _recap_lang(lang))
    except RecapError:
        return await interaction.followup.send(embed=error_embed(lang, t(lang, "recap_card.render_failed")), ephemeral=True)

    safe_name = re.sub(r'[^A-Za-z0-9_-]+', '_', short_name) or str(clan_id)
    filename = f"{safe_name}-{season}.png"
    await interaction.followup.send(file=discord.File(path, filename=filename))


@sq_card.error
async def sq_card_error(interaction, error):
    await permission_fail(interaction, error)


# ═══════════════════════════════════════════════════════════════════════════
# PLAYER SEASON RECAP CARD (/card)
# ═══════════════════════════════════════════════════════════════════════════

async def _send_player_card(
    interaction: discord.Interaction,
    uid: int,
    nick: str,
    season: str,
    theme: str,
    lang: str,
    *,
    followup: bool,
):
    """Render and send a player card; shared by /card and the disambiguation view."""
    try:
        path = await get_player_recap(uid, season, theme, _recap_lang(lang))
    except RecapError:
        embed = error_embed(lang, t(lang, "recap_card.render_failed"))
        if followup:
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.edit_original_response(embed=embed, view=None)
        return

    safe_name = re.sub(r'[^A-Za-z0-9_-]+', '_', nick) or str(uid)
    filename = f"{safe_name}-{season}.png"
    file = discord.File(path, filename=filename)
    if followup:
        await interaction.followup.send(file=file)
    else:
        await interaction.edit_original_response(
            content=None, attachments=[file], view=None
        )


class CardPlayerSelectView(View):
    """Disambiguation dropdown when a nick resolves to multiple UIDs."""

    def __init__(self, results, author: discord.abc.User, season: str, theme: str, lang: str = "en"):
        super().__init__(timeout=60)
        self.author = author
        self.results = results
        self.season = season
        self.theme = theme
        self.lang = lang

        options = [
            discord.SelectOption(
                label=row["nick"][:100],
                description=f"UID: {row['UID']}"[:100],
                value=str(row["UID"])[:100],
            )
            for row in results[:25]
        ]
        self.select = Select(
            placeholder=t(lang, "player.select_player_placeholder"),
            options=options,
            min_values=1,
            max_values=1,
        )
        self.select.callback = self.select_callback
        self.add_item(self.select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.author.id

    async def select_callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        uid = int(self.select.values[0])
        nick = next(
            (r["nick"] for r in self.results if str(r["UID"]) == self.select.values[0]),
            str(uid),
        )
        await _send_player_card(
            interaction, uid, nick, self.season, self.theme, self.lang, followup=False
        )


@is_blacklisted()
@app_commands.guild_only()
@bot.tree.command(name="card", description=command_locale("Generate a season recap card for a player", "commands.card.description"))
@app_commands.describe(
    season=command_locale("The season to generate the card for", "commands.common.season"),
    player=command_locale("The player's username", "commands.common.player_username"),
    theme=command_locale("Card color theme", "commands.common.theme"),
)
@app_commands.choices(theme=RECAP_THEME_CHOICES)
@discord.app_commands.autocomplete(
    season=seasons_autocomplete,
    player=player_autocomplete,
)
async def card(
    interaction: discord.Interaction,
    season: str,
    player: str = "",
    theme: app_commands.Choice[str] | None = None,
):
    """Generate and send a season recap card PNG for a player.

    If multiple players share the nick, shows a disambiguation dropdown.

    Args:
        interaction: The Discord interaction.
        season: Season identifier (e.g. "2026-II").
        player: Player's War Thunder username.
        theme: "dark" (default) or "light".
    """
    await collect_command_stats(interaction)
    await interaction.response.defer(ephemeral=False)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'
    theme_value = theme.value if theme else 'dark'

    seasons = get_seasons()
    if season not in seasons:
        return await interaction.followup.send(embed=error_embed(lang, t(lang, "recap_card.unknown_season", season=season)), ephemeral=True)

    # No player given — fall back to the caller's linked account, if any.
    if not player:
        linked_uid = get_linked_uid(interaction.user.id)
        if not linked_uid:
            return await interaction.followup.send(
                t(lang, "player.must_provide_or_link"), ephemeral=True
            )
        nick = await latest_nick_for_uid(linked_uid)
        return await _send_player_card(
            interaction, int(linked_uid), nick, season, theme_value, lang, followup=True,
        )

    try:
        _t_lookup = time_module.monotonic()
        async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as db:
            db.row_factory = aiosqlite.Row

            async def _lookup(where: str, pattern: str) -> list:
                async with db.execute(
                    f"""
                    SELECT UID, MIN(nick) AS nick
                    FROM player_games_hist
                    WHERE {where}
                    GROUP BY UID
                    ORDER BY nick
                    LIMIT 25
                    """,
                    (pattern,),
                ) as cursor:
                    return list(await cursor.fetchall())

            # Fast path: a prefix match uses the `nick COLLATE NOCASE` index
            # (~ms), covering the common case of typing the start of a name.
            # This avoids a full scan of the multi-million-row games table.
            results = await _lookup("nick LIKE ? COLLATE NOCASE", f"{player}%")
            lookup_path = "prefix"

            # Fallback: only if the prefix found nothing do we pay for a full
            # substring scan. ulower() gives full Unicode case-folding (e.g.
            # Cyrillic) that the ASCII-only NOCASE collation can't.
            if not results:
                await db.create_function("ulower", 1, str.lower)
                results = await _lookup("ulower(nick) LIKE ulower(?)", f"%{player}%")
                lookup_path = "substring"
        logging.info(
            "(CARD) nick lookup query=%r path=%s matches=%d ms=%d",
            player, lookup_path, len(results), (time_module.monotonic() - _t_lookup) * 1000,
        )
    except Exception as e:
        error_str = str(e)[:1800]
        return await interaction.followup.send(
            t(lang, "common.database_error", error=error_str), ephemeral=True
        )

    if not results:
        return await interaction.followup.send(
            t(lang, "player.no_players_found", username=esc(player)), ephemeral=True
        )

    if len(results) > 1:
        return await interaction.followup.send(
            t(lang, "player.multiple_matches"),
            view=CardPlayerSelectView(
                results, interaction.user, season, theme_value, lang=lang
            ),
        )

    await _send_player_card(
        interaction, int(results[0]["UID"]), results[0]["nick"],
        season, theme_value, lang, followup=True,
    )


@card.error
async def card_error(interaction, error):
    await permission_fail(interaction, error)
