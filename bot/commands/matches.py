"""Match commands: /view-player-games, /view-match, /comp, /session, /recent
and /vs.
"""
import asyncio
import gzip
import json
import logging
import re
import time as time_module
from typing import List, Optional

import aiofiles
import aiosqlite
import discord
from discord import Color, Embed, app_commands
from discord.ui import Select, View

from bot.autolog.post import build_scoreboard_view
from bot.autolog.store import load_scoreboard_data, write_scoreboard_data_sync
from bot.autolog.teams import translate_vehicles
from bot.client import bot
from bot.commands import is_blacklisted, permission_fail, player_autocomplete, squadron_autocomplete
from bot.config import COMPS_DIR, SQ_BATTLES_DB_PATH, SQUADRONS_DB_PATH
from bot.gamedata.data_parser import LangTableReader, count_unit_types, get_unit_type_abbrev, normalize_name
from bot.render.scoreboard import create_scoreboard
from bot.services import stats
from bot.services.health import get_recent_ttl_stats
from bot.services.stats import get_standings
from bot.services.stream import fetch_replay_by_id, transform_to_local_format
from bot.storage.clans import get_guild_squadron, resolve_clan, resolve_clans
from bot.storage.files import REPLAY_GZIP_LEVEL, decompress_json, replay_session_dir
from bot.storage.players import get_linked_uid, latest_nick_for_uid
from bot.storage.usage import collect_command_stats
from bot.tasks.posts import ordinal
from bot.text import DEFAULT_FOOTER_CAT, command_locale, esc, format_game_line, guild_lang, pad_display_width, t

# ---------------------------------------------------------------------------
# /view-player-games and /view-match.
# ---------------------------------------------------------------------------

# ═══════════════════════════════════════════════════════════════════════════
# /view-player-games — Last 20 games for a player
# ═══════════════════════════════════════════════════════════════════════════

class FindPlayerView(discord.ui.View):
    """Paginated embed view for displaying a player's recent game history.

    Each page contains embed fields for a subset of sessions, with
    previous/next buttons for navigation.
    """

    def __init__(self, pages: list[list[tuple[str, str]]], summary_desc: str, player_nick: str, lang: str = "en"):
        super().__init__(timeout=120)
        self.message: Optional[discord.Message] = None
        self.pages = pages
        self.summary_desc = summary_desc
        self.player_nick = player_nick
        self.lang = lang
        self.page = 0
        self._update_buttons()
        self.prev_btn.label = t(lang, "buttons.prev_arrow_only")
        self.next_btn.label = t(lang, "buttons.next_arrow_only")

    def _update_buttons(self) -> None:
        """Enable or disable prev/next buttons based on the current page index."""
        self.prev_btn.disabled = self.page == 0
        self.next_btn.disabled = self.page >= len(self.pages) - 1

    def build_embed(self) -> discord.Embed:
        """Build the embed for the current page of game history fields.

        Returns:
            Discord Embed with session fields for the current page.
        """
        embed = discord.Embed(
            title=self.player_nick,
            description=self.summary_desc,
            color=discord.Color.blurple(),
        )
        for name, value in self.pages[self.page]:
            embed.add_field(name=name, value=value, inline=False)
        footer = (
            t(self.lang, "common.footer_page", page=self.page + 1, total=len(self.pages))
            + f" • {DEFAULT_FOOTER_CAT}"
        ) if len(self.pages) > 1 else DEFAULT_FOOTER_CAT
        embed.set_footer(text=footer)
        return embed

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True  # type: ignore[attr-defined]
        try:
            if self.message:
                await self.message.edit(view=self)
        except discord.HTTPException:
            pass

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page -= 1
        self._update_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page += 1
        self._update_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)


@is_blacklisted()
@bot.tree.command(
    name="view-player-games",
    description=command_locale("View the last 20 games for a player", "commands.view_player_games.description")
)
@app_commands.describe(player=command_locale("The player's username", "commands.common.player_username"))
@discord.app_commands.autocomplete(player=player_autocomplete)
async def view_player_games(interaction: discord.Interaction, player: str = ""):
    """Display a player's recent squadron battle sessions with win/loss, comps, and opponents.

    Resolves the player nickname to a UID, queries sessions from the last 8 hours
    in sq_battles.db, enriches each session with opponent squadron and match summary
    data, and presents the results in a paginated FindPlayerView.

    Args:
        interaction: The Discord interaction.
        player: The player's username (supports autocomplete).
    """
    await collect_command_stats(interaction)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'
    await interaction.response.defer(ephemeral=False)

    def db_error(e: Exception):
        return interaction.followup.send(t(lang, "common.database_error", error=str(e)[:1800]), ephemeral=True)

    if not player:
        # Fall back to the caller's linked account, if any.
        linked_uid = get_linked_uid(interaction.user.id)
        if not linked_uid:
            return await interaction.followup.send(t(lang, "player.must_provide_or_link"), ephemeral=True)
        target_uid = linked_uid
        player_nick = esc(await latest_nick_for_uid(linked_uid))
    else:
        try:
            uid_row = await _latest_uid_for_nick(player)
        except Exception as e:
            return await db_error(e)
        if not uid_row:
            return await interaction.followup.send(embed=_red_embed(
                t(lang, "player.not_found_title"), t(lang, "player.not_found_desc", player=esc(player))))
        target_uid = uid_row["UID"]
        player_nick = esc(uid_row["nick"])

    try:
        sq_tag, sessions = await _recent_sessions(target_uid)
    except Exception as e:
        return await db_error(e)
    if not sessions:
        return await interaction.followup.send(embed=_red_embed(
            t(lang, "player_games.no_recent_title"), t(lang, "player_games.no_recent_desc", player=player_nick)))

    summaries = await _match_summaries([s["session_id"] for s in sessions])
    sq_short = esc(sq_tag[1:-1] if len(sq_tag) > 2 else sq_tag) if sq_tag else ""
    games = [_player_game(s, summaries.get(s["session_id"]), sq_short or "?") for s in sessions]
    summary_desc = _player_games_summary(lang, sq_short or "N/A", games)
    pages = _pack_pages([group for group, _, _ in games], 5500 - len(summary_desc))

    view = FindPlayerView(pages, summary_desc, player_nick, lang=lang)
    view.message = await interaction.followup.send(embed=view.build_embed(), view=view, wait=True)


def _red_embed(title: str, description: str) -> discord.Embed:
    return discord.Embed(title=title, description=description, color=discord.Color.red()).set_footer(
        text=DEFAULT_FOOTER_CAT)


async def _latest_uid_for_nick(nick: str):
    """The row (UID, nick) of the player last seen with this nick, any case."""
    async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.create_function("ulower", 1, str.lower)
        async with db.execute(
            """
            SELECT UID, nick, MAX(endtime_unix) AS last_seen
            FROM player_games_hist
            WHERE ulower(nick) = ulower(?)
            GROUP BY UID
            ORDER BY last_seen DESC
            LIMIT 1
            """,
            (nick,),
        ) as cursor:
            return await cursor.fetchone()


async def _recent_sessions(uid) -> tuple[str, list]:
    """(the player's latest squadron tag, their sessions of the last 8 hours, newest first)."""
    async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT squadron_tagged FROM player_games_hist WHERE UID = ? ORDER BY endtime_unix DESC LIMIT 1",
            (uid,),
        ) as cursor:
            sq_row = await cursor.fetchone()
        cutoff = int(time_module.time()) - 8 * 3600
        async with db.execute(
            """
            SELECT
                session_id,
                MAX(endtime_unix) AS endtime_unix,
                MAX(victor_bool)  AS victor_bool,
                GROUP_CONCAT(vehicle_internal, '||') AS vehicles
            FROM player_games_hist
            WHERE UID = ? AND endtime_unix >= ?
            GROUP BY session_id
            ORDER BY MAX(endtime_unix) DESC
            """,
            (uid, cutoff),
        ) as cursor:
            sessions = list(await cursor.fetchall())
    return (sq_row["squadron_tagged"] if sq_row else ""), sessions


async def _match_summaries(session_ids: list) -> dict:
    """session_id -> match_summary row (opponent, map, both teams)."""
    placeholders = ",".join("?" * len(session_ids))
    try:
        async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                f"SELECT session_id, map_name, winning_sq, losing_sq, winning_team_json, losing_team_json "
                f"FROM match_summary WHERE session_id IN ({placeholders})",
                session_ids,
            ) as cursor:
                rows = await cursor.fetchall()
    except Exception as e:
        logging.warning("[VIEW-PLAYER-GAMES] match_summary read failed: %s", e)
        rows = []
    return {r["session_id"]: r for r in rows}


_TYPE_ORDER = {"F": 0, "B": 1, "H": 2, "L": 3, "T": 4, "AA": 5, "?": 6}


def _comp_notation(veh_internals: list[str]) -> str:
    """A compact comp such as '2F / 1T / 1AA', or '—'."""
    nd = count_unit_types(veh_internals)
    return " / ".join(f"{nd[code]}{code}" for code in _TYPE_ORDER if nd.get(code, 0) > 0) or "—"


def _team_block(players: list[dict]) -> str:
    """A code block of 'nick | vehicle' rows, sorted by vehicle type."""
    ordered = sorted(players, key=lambda p: _TYPE_ORDER.get(get_unit_type_abbrev(p.get("vehicle")), 6))
    width = max((len(p.get("nick", "?")) for p in ordered), default=1)
    lines = [
        f"{p.get('nick', '?'):<{width}} | {p.get('vehicle_new') or normalize_name(p.get('vehicle') or '') or '?'}"
        for p in ordered
    ]
    return "```\n" + "\n".join(lines) + "\n```"


def _team_players(team_json) -> list:
    try:
        return (decompress_json(team_json) if team_json else {}).get("players", [])
    except (json.JSONDecodeError, TypeError):
        return []


def _player_game(session, summary, my_sq: str) -> tuple[list[tuple[str, str]], str, bool]:
    """(the game's embed fields, the player's team comp, whether they won)."""
    is_win = (session["victor_bool"] or "").upper() == "WIN"
    if summary:
        opponent = esc((summary["losing_sq"] if is_win else summary["winning_sq"]) or "?")
        map_name = esc(re.sub(r'\[.*?\]', '', summary["map_name"] or "").strip() or "Unknown")
        my_players = _team_players(summary["winning_team_json"] if is_win else summary["losing_team_json"])
        opp_players = _team_players(summary["losing_team_json"] if is_win else summary["winning_team_json"])
    else:
        opponent, map_name, my_players, opp_players = "?", "Unknown", [], []

    my_veh = [p.get("vehicle") for p in my_players if p.get("vehicle")] or \
             [v for v in (session["vehicles"] or "").split("||") if v]
    comp = _comp_notation(my_veh)
    ts = f"<t:{session['endtime_unix']}:R>" if session["endtime_unix"] else ""
    header = f"{'👑' if is_win else '💔'} {my_sq} vs {opponent} · {map_name} · {ts}"
    if my_players or opp_players:
        # The second field is named after the opponent, right above their block.
        group = [(header, _team_block(my_players) if my_players else f"`{comp}`"),
                 (opponent, _team_block(opp_players) if opp_players else "`no data`")]
    else:
        group = [(header, f"`{comp}`")]
    return group, comp, is_win


def _player_games_summary(lang: str, sq_display: str, games: list) -> str:
    """Squadron, W/L record and the comps played, most played first."""
    wins = sum(1 for _, _, won in games if won)
    losses = len(games) - wins
    wr = f"{wins / len(games) * 100:.1f}" if games else "0.0"
    comp_counter: dict[str, int] = {}
    for _, comp, _ in games:
        comp_counter[comp] = comp_counter.get(comp, 0) + 1
    comps_text = ""
    if comp_counter:
        ranked = sorted(comp_counter.items(), key=lambda x: -x[1])
        comps_text = t(lang, "player_games.comps_played_header") + "\n" + "\n".join(
            f"**×{c}** `{k}`" for k, c in ranked)
    return (t(lang, "player_games.squadron_label", squadron=sq_display) + "\n"
            + t(lang, "player_games.record_label", wins=wins, losses=losses, wr=wr)
            + comps_text)


def _pack_pages(groups: list[list[tuple[str, str]]], field_budget: int) -> list[list[tuple[str, str]]]:
    """Field groups packed into pages of at most 5 games and `field_budget` characters."""
    pages: list[list[tuple[str, str]]] = []
    page: list[tuple[str, str]] = []
    games = chars = 0
    for group in groups:
        group_chars = sum(len(n) + len(v) for n, v in group)
        if page and (games >= 5 or chars + group_chars > field_budget):
            pages.append(page)
            page, games, chars = [], 0, 0
        page.extend(group)
        games += 1
        chars += group_chars
    if page:
        pages.append(page)
    return pages


@view_player_games.error  # type: ignore[attr-defined]
async def view_player_games_perm_error(interaction, error):
    await permission_fail(interaction, error)


# ═══════════════════════════════════════════════════════════════════════════
# VIEW MATCH
# ═══════════════════════════════════════════════════════════════════════════

class ViewMatchSelectView(discord.ui.View):
    """Dropdown of a player's recent games; selecting one generates the scoreboard."""

    def __init__(self, games: list[dict], author: discord.abc.User, lang: str = "en"):
        super().__init__(timeout=120)
        self.message: Optional[discord.Message] = None
        self.author = author
        self.lang = lang

        options = []
        for g in games[:25]:  # Discord select max 25
            icon = "\U0001f451" if (g["victor_bool"] or "").upper() == "WIN" else "\U0001f494"
            opponent = g.get("opponent") or "?"
            map_name = re.sub(r'\[.*?\]', '', g.get("map_name") or "").strip() or "Unknown"
            label = f"{icon} vs {opponent} \u00b7 {map_name}"[:100]
            options.append(discord.SelectOption(
                label=label,
                value=g["session_id"],
                description=f"ID: {g['session_id']}"[:100],
            ))

        select = Select(placeholder=t(lang, "match.select_match_placeholder"), options=options)
        select.callback = self._on_select
        self.add_item(select)

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True  # type: ignore[attr-defined]
        try:
            if self.message:
                await self.message.edit(view=self)
        except discord.HTTPException:
            pass

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.author.id

    async def _on_select(self, interaction: discord.Interaction):
        """Handle game selection from the dropdown and generate its scoreboard."""
        values = (interaction.data or {}).get("values") or []  # type: ignore[union-attr]
        if not values:
            return await interaction.response.send_message(t(self.lang, "common.no_selection_received"), ephemeral=True)
        session_id: str = values[0]
        await interaction.response.defer(thinking=True)
        await _send_view_match_scoreboard(interaction, session_id, lang=self.lang)


async def _send_view_match_scoreboard(interaction: discord.Interaction, session_id: str, lang: str = "en"):
    """Fetch a replay by ID (disk first, then API), build a scoreboard, and send it."""

    session_id = session_id.lower()

    # 1. Try loading from disk. The scoreboard needs no movement tracks, so read
    #    the track-free copy rather than decompressing the full replay.
    replay_data = await load_scoreboard_data(session_id)

    # 2. If not on disk, fetch from API (needs decimal ID, not hex)
    if not replay_data:
        try:
            decimal_id = str(int(session_id, 16))
        except ValueError:
            decimal_id = session_id  # Already decimal or invalid — let API handle it
        raw = await fetch_replay_by_id(decimal_id)
        if not raw:
            return await interaction.followup.send(
                embed=discord.Embed(
                    title=t(lang, "match.not_found_title"),
                    description=t(lang, "match.not_found_desc", match_id=esc(session_id)),
                    color=discord.Color.red(),
                ).set_footer(text=DEFAULT_FOOTER_CAT),
                ephemeral=True,
            )

        # fetch_replay_by_id returns one replay dict, the same shape the websocket
        # ingest produces. The two wrappers below are older API shapes, kept
        # because a stored payload can still arrive in one.
        if "completed" in raw:
            wrapped = raw
        elif "data" in raw and isinstance(raw["data"], dict):
            wrapped = {"completed": [raw["data"]]}
        else:
            wrapped = {"completed": [raw]}

        replay_data = transform_to_local_format(wrapped)
        if not replay_data:
            return await interaction.followup.send(
                embed=discord.Embed(
                    title=t(lang, "match.invalid_data_title"),
                    description=t(lang, "match.invalid_data_desc"),
                    color=discord.Color.red(),
                ).set_footer(text=DEFAULT_FOOTER_CAT),
                ephemeral=True,
            )

        # Save to disk for buttons (Chat Log, Battle Log read from disk)
        replay_dir = replay_session_dir(session_id)
        replay_dir.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(replay_data, ensure_ascii=False).encode("utf-8")
        compressed = await asyncio.to_thread(gzip.compress, raw, REPLAY_GZIP_LEVEL)
        async with aiofiles.open(replay_dir / "replay_data.json.gz", "wb") as f:
            await f.write(compressed)
        # Keep the track-free copy in step, so the buttons and any later
        # scoreboard read do not have to rebuild it from the full replay.
        await asyncio.to_thread(write_scoreboard_data_sync, session_id, replay_data)

    # 3. Translate vehicles
    translate_vehicles(replay_data.get("teams", []), LangTableReader("English"), internal_fallback=True)

    # 4. Resolve clan long names
    squads = [t.get("squadron") for t in replay_data.get("teams", []) if t.get("squadron")]
    squads_tagged = [t.get("squadron_tagged") for t in replay_data.get("teams", []) if t.get("squadron_tagged")]
    resolved = await resolve_clans(shorts=squads, tags=squads_tagged)
    for team, clan_info in zip(replay_data.get("teams", []), resolved):
        if team and clan_info.get("long_name"):
            team["squadron_long"] = clan_info["long_name"]

    # 5. Build scoreboard
    winner = replay_data.get("winning_team_squadron", "")
    is_draw = replay_data.get("draw", False)
    teams = replay_data.get("teams", [])
    timestamp = replay_data.get("timestamp", 0)
    map_name = replay_data.get("map", "")

    match_details: dict = {"utc_timestamp": str(timestamp), "session_id": session_id}
    try:
        async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as _conn:
            async with _conn.execute(
                "SELECT received_unix FROM match_summary WHERE session_id = ?",
                (session_id,),
            ) as _cur:
                _row = await _cur.fetchone()
        if _row and _row[0] is not None:
            match_details["received_unix"] = int(_row[0])
    except (aiosqlite.Error, TypeError, ValueError) as e:
        logging.warning(f"[REPLAY] received time lookup for {session_id} failed: {e}")

    output_dir = replay_session_dir(session_id)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / "game_result-not_involved-English.png"

    if not output_path.exists():
        await create_scoreboard(
            match_details,
            winner,
            teams[0] if len(teams) > 0 else {},
            teams[1] if len(teams) > 1 else {},
            map_name,
            str(output_path),
            bar_color="not_involved",
            is_draw=is_draw,
            level_path=str(replay_data.get("level_path") or ""),
        )

    if not output_path.exists():
        return await interaction.followup.send(
            embed=discord.Embed(
                title=t(lang, "match.scoreboard_error_title"),
                description=t(lang, "match.scoreboard_error_desc"),
                color=discord.Color.red(),
            ).set_footer(text=DEFAULT_FOOTER_CAT),
            ephemeral=True,
        )

    # 6. Send with buttons
    view = build_scoreboard_view(interaction.guild_id or 0, session_id, lang=lang)
    with open(output_path, "rb") as f:
        await interaction.followup.send(
            file=discord.File(f, filename="game_result.png"),
            view=view,
        )


@is_blacklisted()
@bot.tree.command(
    name="view-match",
    description=command_locale("View a match scoreboard by ID or player", "commands.view_match.description")
)
@app_commands.describe(
    match_id=command_locale("The session hex ID of the match to view", "commands.view_match.match_id"),
    player_name=command_locale("A player's username to browse recent matches", "commands.view_match.player_name"),
)
@discord.app_commands.autocomplete(player_name=player_autocomplete)
async def view_match(
    interaction: discord.Interaction,
    match_id: Optional[str] = None,
    player_name: Optional[str] = None,
):
    """View a match scoreboard by direct session ID or by browsing a player's recent games.

    If match_id is provided, defers and renders the scoreboard directly via
    _send_view_match_scoreboard. If player_name is provided, resolves the player's
    UID, fetches their last 100 sessions with opponent/map info, and presents a
    ViewMatchSelectView dropdown for the user to pick a match.
    """
    await collect_command_stats(interaction)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'
    if not match_id and not player_name:
        return await interaction.response.send_message(
            embed=discord.Embed(
                title=t(lang, "match.missing_input_title"),
                description=t(lang, "match.missing_input_desc"),
                color=discord.Color.red(),
            ).set_footer(text=DEFAULT_FOOTER_CAT),
            ephemeral=True,
        )

    # Direct ID lookup
    if match_id:
        await interaction.response.defer(thinking=True)
        # Normalise: strip leading "0" prefix if provided, strip whitespace
        match_id = match_id.strip().lstrip("0") or match_id.strip()
        await _send_view_match_scoreboard(interaction, match_id, lang=lang)
        return

    # Player lookup → show dropdown of last 100 games
    await interaction.response.defer(thinking=True, ephemeral=True)

    try:
        async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            await db.create_function("ulower", 1, str.lower)

            # Resolve nick → UID
            async with db.execute(
                """
                SELECT UID, nick, MAX(endtime_unix) AS last_seen
                FROM player_games_hist
                WHERE ulower(nick) = ulower(?)
                GROUP BY UID
                ORDER BY last_seen DESC
                LIMIT 1
                """,
                (player_name,),
            ) as cursor:
                uid_row = await cursor.fetchone()

            if not uid_row:
                return await interaction.followup.send(
                    embed=discord.Embed(
                        title=t(lang, "player.not_found_title"),
                        description=t(lang, "player.not_found_desc", player=esc(player_name or '')),
                        color=discord.Color.red(),
                    ).set_footer(text=DEFAULT_FOOTER_CAT),
                    ephemeral=True,
                )

            target_uid = uid_row["UID"]
            player_nick = uid_row["nick"]

            # Fetch last 100 sessions with opponent info
            async with db.execute(
                """
                SELECT
                    p.session_id,
                    MAX(p.endtime_unix) AS endtime_unix,
                    MAX(p.victor_bool)  AS victor_bool,
                    ms.map_name,
                    CASE
                        WHEN UPPER(MAX(p.victor_bool)) = 'WIN' THEN ms.losing_sq
                        ELSE ms.winning_sq
                    END AS opponent
                FROM player_games_hist p
                LEFT JOIN match_summary ms ON ms.session_id = p.session_id
                WHERE p.UID = ?
                GROUP BY p.session_id
                ORDER BY MAX(p.endtime_unix) DESC
                LIMIT 100
                """,
                (target_uid,),
            ) as cursor:
                sessions = [dict(row) for row in await cursor.fetchall()]

    except Exception as e:
        return await interaction.followup.send(
            t(lang, "common.database_error", error=str(e)[:1800]),
            ephemeral=True,
        )

    if not sessions:
        return await interaction.followup.send(
            embed=discord.Embed(
                title=t(lang, "match.no_games_title"),
                description=t(lang, "match.no_games_desc", player=esc(player_nick)),
                color=discord.Color.red(),
            ).set_footer(text=DEFAULT_FOOTER_CAT),
            ephemeral=True,
        )

    view = ViewMatchSelectView(sessions, interaction.user, lang=lang)
    view.message = await interaction.followup.send(
        embed=discord.Embed(
            title=t(lang, "match.recent_matches_title", player=esc(player_nick)),
            description=t(lang, "match.recent_matches_desc", count=len(sessions)),
            color=discord.Color.blurple(),
        ).set_footer(text=DEFAULT_FOOTER_CAT),
        view=view,
        ephemeral=True,
        wait=True,
    )


@view_match.error
async def view_match_perm_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# /comp: the last known line-ups of an enemy squadron.
# ---------------------------------------------------------------------------

#: /comp colours by vehicle type: air red, SPAA teal, other ground green.
#: The rows take it as the colour of their "|" divider; the comp line takes
#: it as the colour of each entry.
_COMP_TYPE_COLOUR = {"F": 1, "B": 1, "H": 1, "L": 2, "T": 2, "AA": 6}


@is_blacklisted()
@app_commands.guild_only()
@bot.tree.command(name='comp', description=command_locale('Find the last known comps for a given team', "commands.comp.description"))
@app_commands.describe(squadron_short=command_locale('The shortname of the enemy team', "commands.comp.squadron_short"))
@discord.app_commands.autocomplete(squadron_short=squadron_autocomplete)
async def comp(interaction: discord.Interaction, squadron_short: str):
    """Show the last known team compositions for a squadron.

    Loads comp data from the COMPS JSON directory, filters to comps seen in the
    last hour, sorts by recency, and displays each comp with player-vehicle
    lists and unit-type notation (e.g. 2F / 1T / 1AA).

    Args:
        interaction: The Discord interaction.
        squadron_short: Short name of the enemy team.
    """
    guild = interaction.guild
    if guild is None:
        return
    lang = await guild_lang(guild.id)
    await interaction.response.defer()
    squadron_short = squadron_short.upper()

    def red(title: str, description: str) -> discord.Embed:
        return discord.Embed(title=title, description=description, color=discord.Color.red())

    avg_ttl_seconds, comp_footer = await _comp_ttl_footer()
    squadron_key = re.sub(r'^[^A-Za-z0-9]+|[^A-Za-z0-9]+$', '', squadron_short).upper() or squadron_short.upper()
    squad_file = COMPS_DIR / f"{squadron_key}.json"
    if not squad_file.exists():
        return await interaction.followup.send(embed=red(
            t(lang, "comp.not_found_title"), t(lang, "comp.not_found_desc", squadron=esc(squadron_short))))
    try:
        async with aiofiles.open(squad_file, "r", encoding="utf-8") as f:
            comps_data = json.loads(await f.read())
        logging.info(f"(COMP-CMD) Loaded {len(comps_data)} comps for {squadron_short}")
    except Exception as e:
        logging.error(f"(COMP-CMD) Failed to load comp file for {squadron_short}: {e}")
        return await interaction.followup.send(embed=red(
            t(lang, "comp.error_loading_title"), t(lang, "comp.error_loading_desc", error=e)))

    # Comps seen in the last hour. When the server-wide TTL is high (>50m),
    # recent games may not be in yet: look back 90 minutes instead, and the
    # age line marks anything past an hour.
    ttl_extended = avg_ttl_seconds is not None and avg_ttl_seconds > 3000
    threshold_seconds = _COMP_EXTENDED_WINDOW if ttl_extended else _COMP_WINDOW
    now_ts = int(time_module.time())

    embed = discord.Embed(
        title=t(lang, "comp.title", squadron=esc(squadron_short)),
        description=_comp_description(lang, squadron_short, threshold_seconds),
        color=discord.Color.blurple()
    )
    embed.set_footer(text=comp_footer)
    member_points = await _comp_member_points(comps_data, squadron_short)

    added_any = False
    for comp_key, comp_entry in sorted(comps_data.items(),
                                       key=lambda kv: kv[1].get("upd") or kv[1].get("reg", 0), reverse=True):
        logging.info(f"(COMP-CMD) Processing {comp_key} for {squadron_short}")
        last_seen_ts = comp_entry.get("upd", 0) or comp_entry.get("reg", 0)
        age = now_ts - last_seen_ts
        if age > threshold_seconds:
            continue
        players = sorted(comp_entry.get("Players", []),
                         key=lambda p: _TYPE_ORDER.get(get_unit_type_abbrev(p.get("vehicle_internal")), 6))
        age_icon = ' 🚨' if age > _COMP_WINDOW else ' ⚠️' if age > 1200 else ''
        top_line = await _comp_top_player_line(players, member_points, squadron_short, lang)
        embed.add_field(
            name="\u200b",
            value=(
                t(lang, "comp.last_seen_label", timestamp=f"<t:{last_seen_ts}:R>", warning=age_icon) + "\n"
                + top_line
                + _comp_line(players, comp_key, lang) + "\n"
                + _comp_block(players, comp_key, lang)
            ),
            inline=False
        )
        added_any = True

    if not added_any:
        no_embed = red(t(lang, "comp.no_recent_title"),
                       t(lang, "comp.no_recent_desc", minutes=threshold_seconds // 60))
        no_embed.set_footer(text=comp_footer)
        return await interaction.followup.send(embed=no_embed)

    await collect_command_stats(interaction)
    await interaction.followup.send(embed=embed)


#: How far back /comp looks: an hour, or 90 minutes while results arrive late.
_COMP_WINDOW = 3600
_COMP_EXTENDED_WINDOW = 5400


async def _comp_ttl_footer() -> tuple[Optional[int], str]:
    """(the average delay of the last 20 games, the footer that shows it).

    The delay (received_unix - endtime_unix) is server-wide: when Gaijin is
    slow it explains why no recent comps show up.
    """
    try:
        ttl_stats = await get_recent_ttl_stats(limit=20)
    except Exception:
        logging.exception("(COMP-CMD) Failed to compute TTL stats")
        return None, DEFAULT_FOOTER_CAT
    avg = ttl_stats["avg_delay"]
    if avg is None:
        return None, DEFAULT_FOOTER_CAT
    a_min, a_sec = divmod(avg, 60)
    icon = " 🚨" if avg > 3600 else " ⚠️" if avg > 600 else ""
    ttl_footer = f"Avg TTL (last {ttl_stats['sample_size']}): {a_min}m {a_sec:02d}s{icon}"
    return avg, f"{DEFAULT_FOOTER_CAT}\n{ttl_footer}" if DEFAULT_FOOTER_CAT else ttl_footer


def _comp_description(lang: str, squadron_short: str, threshold_seconds: int) -> str:
    description = t(lang, "comp.desc", minutes=threshold_seconds // 60)
    try:
        standings = get_standings([squadron_short]).get(squadron_short, {})
        description += "\n" + t(lang, "comp.stats_wl", wins=standings.get("wins", 0),
                                 losses=standings.get("losses", 0))
    except Exception as e:
        logging.warning(f"(COMP-CMD) W/L lookup failed for {squadron_short}: {e}")
    return description


async def _comp_member_points(comps_data: dict, squadron_short: str) -> dict[str, tuple[int, int]]:
    """uid -> (points, clan_id) for every comp player, so a comp can name its
    top player and their place. A player who changed squadron keeps the newest row."""
    member_points: dict[str, tuple[int, int]] = {}
    uids = sorted({str(p["UID"]) for c in comps_data.values()
                   for p in c.get("Players", []) if p.get("UID") is not None})
    if not uids:
        return member_points
    try:
        async with aiosqlite.connect(SQUADRONS_DB_PATH) as sq_db:
            async with sq_db.execute(
                f"SELECT uid, points, clan_id FROM squadron_members "
                f"WHERE uid IN ({','.join('?' * len(uids))}) ORDER BY updated_at",
                uids,
            ) as cursor:
                async for uid, points, clan_id in cursor:
                    member_points[str(uid)] = (int(points or 0), clan_id)
    except Exception as e:
        logging.warning(f"(COMP-CMD) Member points lookup failed for {squadron_short}: {e}")
    return member_points


async def _comp_top_player_line(players: list, member_points: dict, squadron_short: str, lang: str) -> str:
    """The comp's top player by points, with their place in their own squadron."""
    top = max(players, key=lambda p: member_points.get(str(p.get("UID")), (0, None))[0], default=None)
    top_points, top_clan = member_points.get(str(top.get("UID")), (0, None)) if top else (0, None)
    if not top_points:
        return ""
    try:
        async with aiosqlite.connect(SQUADRONS_DB_PATH) as sq_db:
            async with sq_db.execute(
                "SELECT COUNT(*) + 1 FROM squadron_members WHERE clan_id = ? AND points > ?",
                (top_clan, top_points),
            ) as cursor:
                place = ordinal((await cursor.fetchone())[0], lang)
    except Exception as e:
        logging.warning(f"(COMP-CMD) Place lookup failed for {squadron_short}: {e}")
        place = "?"
    return t(lang, "comp.stats_top", nick=esc(top["nick"]), points=top_points, place=place) + "\n"


def _comp_block(players: list, comp_key, lang: str) -> str:
    """The players as an ANSI block: bold rows, the "|" in the vehicle type's colour."""
    if not players:
        return t(lang, "comp.no_players_recorded")
    width = max(len(p["nick"]) for p in players)
    lines = []
    for p in players:
        try:
            vehicle = normalize_name(p.get("vehicle")) or "DISCONNECTED"
            colour = _COMP_TYPE_COLOUR.get(get_unit_type_abbrev(p.get("vehicle_internal")), 7)
            # The block opens bold once; each row changes only the divider
            # colour and returns to bold, with no end reset.
            lines.append(f"{p['nick']:<{width}} \u001b[3{colour}m|\u001b[0;1m {vehicle}")
        except Exception as e:
            logging.error(f"(COMP-CMD) Error processing player {p.get('nick', 'UNKNOWN')} in {comp_key}: {e}, player data: {p}")
            lines.append(f"{p.get('nick', 'UNKNOWN'):<{width}}: ERROR")
    # "0;1", not a lone "1": Discord paints the text after a lone bold code in
    # the colour of the next code, so the first nick came out the colour of its divider.
    return "```ansi\n\u001b[0;1m" + "\n".join(lines) + "\n```"


def _comp_line(players: list, comp_key, lang: str) -> str:
    """The comp (e.g. 2F / 1T / 1AA) alone in a plain block, so it copies
    with one click (ANSI codes would be copied along)."""
    if not players:
        return t(lang, "comp.comp_label", notation="None")
    vehicles = []
    try:
        for p in players:
            if p.get("vehicle_internal") is None:
                logging.warning(f"(COMP-CMD) Player {p.get('nick', 'UNKNOWN')} missing vehicle_internal in {comp_key}, player data: {p}")
            vehicles.append(p.get("vehicle_internal"))
        counts = count_unit_types(vehicles)
    except Exception as e:
        logging.error(f"(COMP-CMD) Error building comp notation for {comp_key}: {e}, vehicles: {vehicles}")
        counts = {}
    notation = " / ".join(f"{counts.get(code, 0)}{code}" for code in _TYPE_ORDER if counts.get(code, 0) > 0)
    if not counts:
        return t(lang, "comp.comp_label", notation=notation or "None")
    return f"```\n{notation or 'None'}\n```"


@comp.error
async def comp_perm_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# /session, /recent and /vs.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# /session: the stats of one squadron battle session.
# ---------------------------------------------------------------------------

# ============================================================================
# /session — One SQB timeslot for a squadron
# ============================================================================

#: Display width of the vehicle column in the per-player table. Players sit two
#: to a row, so a table line has to stay near 25 characters or Discord wraps it.
_SESSION_VEHICLE_COL = 15


#: Players per embed. Each embed is one row of two players: Discord puts three
#: inline fields on a row, too narrow for the table, and a break field between
#: rows leaves a tall gap. The overview takes an embed of its own at the bottom.
_SESSION_PLAYERS_PER_EMBED = 2


#: Overlay marks that draw a line or a slash through the letter before them.
#: A name built from them is unreadable in an embed, and stripping them leaves
#: the letters alone. Ordinary accents sit outside this range and survive.
_OVERLAY_MARKS_RE = re.compile(r"[̴-̸]")


#: Platform tags the scoreboard renderer already drops (bot/render/scoreboard.py).
_PLATFORM_SUFFIXES = ("@live", "@psn")


#: Discord caps a message at 10 embeds and at 6000 characters summed over all
#: of them. The budget below leaves room for the overview embed, which is built
#: last. In practice the characters run out well before the embeds do.
_SESSION_EMBED_CAP = 10
_SESSION_CHAR_BUDGET = 5600


#: Discord caps one field value at 1024 characters.
_SESSION_FIELD_VALUE_CAP = 1024


#: Display width of the comp column in the overview table, and how many comps
#: it lists before it stops. A session rarely fields more than a handful.
_SESSION_COMP_COL = 20
_SESSION_COMP_CAP = 12


def _session_color(kd: float) -> Color:
    """Squadron K/D picks the embed colour. Green starts above 1.5, not at it."""
    if kd < 1.0:
        return Color.red()
    if kd < 1.1:
        return Color.orange()
    if kd <= 1.5:
        return Color.yellow()
    return Color.green()


def _session_kd_colour(kd: float) -> int:
    """The ANSI colour digit of a K/D, on the bands of _session_color: red,
    yellow or green. ANSI has no orange, so the orange band reads yellow.
    Put it after 3 for a text colour, after 4 for a background."""
    return 1 if kd < 1.0 else 3 if kd <= 1.5 else 2


def _session_cell(text: str, width: int, colour: int) -> str:
    """Right-align one table cell and colour its text.

    Only the colour changes, so the bold of the row carries on. The field cap
    counts escape codes, and a full reset in each cell cost the comp table
    half its rows."""
    return f"\u001b[3{colour}m" + " " * (width - len(text)) + text


def _session_points(value: int) -> str:
    return f"+{value}" if value > 0 else str(value)


def _session_title(report: dict, squadron_short: str) -> str:
    title = esc(squadron_short)
    if report["match_count"]:
        title += f" - {report['wr']:.1f}%"
    return title


def _session_footer(report: dict, lang: str, page: int, page_count: int) -> str:
    """The session label, the page when there is more than one, then the
    bot's footer mark."""
    slot = report["slot"]
    name = slot.label
    if slot.ongoing:
        name = f"{name} ({t(lang, 'session.ongoing')})"
    parts = [t(lang, "session.footer", session=name)]
    if page_count > 1:
        parts.append(f"{page + 1}/{page_count}")
    parts.append(DEFAULT_FOOTER_CAT)
    return " · ".join(parts)


def _session_nick(nick: str) -> str:
    """A nick fit to print in an embed field name.

    Drops the platform tag the scoreboard drops, drops the overlay marks that
    strike a name through, then escapes markdown and mentions. A name made of
    nothing but overlay marks would come back empty, so the raw nick stands in.
    """
    clean = str(nick or "").strip()
    for suffix in _PLATFORM_SUFFIXES:
        clean = clean.replace(suffix, "")
    clean = _OVERLAY_MARKS_RE.sub("", clean).strip()
    return esc(clean or nick or "?")


def _session_player_field(player: dict, lang: str) -> tuple[str, str]:
    """One player as an embed field.

    The field name carries the nick and the point change. The value carries the
    player's own totals and a fixed-width table of the vehicles they took. The
    table drops KPS so it fits half the embed width; the totals line keeps it.
    """
    name = f"{_session_nick(player['nick'])} · {_session_points(player['points'])}"
    summary = t(lang, "session.player_line",
                matches=player["matches"],
                kd=f"{player['kd']:.2f}",
                kps=f"{player['kps']:.2f}")

    lines = [
        # "0;1", not a lone "1": Discord gives a lone bold code the colour of
        # some other code in the block.
        "\u001b[0;1m"
        + pad_display_width(t(lang, "session.vehicle_header"), _SESSION_VEHICLE_COL)
        + f"{t(lang, 'session.matches_short'):>3}"
        + f"{t(lang, 'session.kd_short'):>6}"
        + "\u001b[0m"
    ]
    # Grow the block one vehicle at a time and stop before the value would pass
    # 1024, so a trim can never cut the closing code fence off.
    for vehicle in player["vehicles"]:
        # Bold white, with only the K/D in its band colour. The escape codes
        # take no width, so the columns stay aligned.
        # They do take characters, so the K/D sets only its colour and no reset
        # ends the row: the next row sets bold white again.
        row = (
            "\u001b[1;37m"
            # A backtick in the name would close the code fence early.
            + pad_display_width(vehicle["name"].replace("`", "'"), _SESSION_VEHICLE_COL)
            + f"{vehicle['matches']:>3}"
            + f"\u001b[3{_session_kd_colour(vehicle['kd'])}m{vehicle['kd']:>6.2f}"
        )
        grown = lines + [row]
        if len(summary) + 14 + sum(len(x) + 1 for x in grown) > _SESSION_FIELD_VALUE_CAP:
            break
        lines = grown

    # The "+N more" line counts against the cap too, so drop rows until it fits.
    while True:
        hidden = len(player["vehicles"]) - (len(lines) - 1)
        more = ["\u001b[0m" + t(lang, "session.more_vehicles", count=hidden)] if hidden else []
        if len(lines) == 1 or len(summary) + 14 + sum(len(x) + 1 for x in lines + more) <= _SESSION_FIELD_VALUE_CAP:
            break
        lines.pop()
    lines += more

    return name[:256], (summary + "\n```ansi\n" + "\n".join(lines) + "\n```")


def _session_comp_table(comps: list[dict], lang: str) -> str:
    """Every composition the squadron fielded, with how it did.

    Returns a code block, or an empty string when there is nothing to show.
    The comp reads the way bot/render/scoreboard.py draws it, e.g. ``2F / 1H / 5T``.
    """
    if not comps:
        return ""

    lines = [
        "\u001b[0;1m"
        + pad_display_width(t(lang, "session.comp_header"), _SESSION_COMP_COL)
        + f"{t(lang, 'session.matches_short'):>4}"
        + f"{t(lang, 'session.wl_short'):>6}"
        + f"{t(lang, 'session.points_short'):>7}"
        + f"{t(lang, 'session.kd_short'):>7}"
        + f"{t(lang, 'session.kps_short'):>7}"
        + "\u001b[0m"
    ]
    for comp in comps[:_SESSION_COMP_CAP]:
        # White, with W-L, Δ, K/D and KPS in colour. W-L is green for more
        # wins, red for more losses, yellow when even; Δ is green for a gain
        # and red for a loss; K/D takes its band; KPS reads red below 0.8,
        # yellow to 1.0 and green above. The comp itself is bold only when it
        # both gained points and won more than it lost, so the comps that
        # worked stand out; the rest stay plain.
        wins, losses, kps, points = comp["wins"], comp["losses"], comp["kps"], comp["points"]
        weight = 1 if points > 0 and wins > losses else 0
        wl_colour = 2 if wins > losses else 1 if losses > wins else 3
        kps_colour = 1 if kps < 0.8 else 3 if kps <= 1.0 else 2
        # The comp drops the spaces around "/" so a five-type comp fits the
        # column. No reset ends the row: the next row's first code sets
        # the weight again.
        row = (
            f"\u001b[{weight};37m"
            + pad_display_width(comp["signature"].replace(" / ", "/"), _SESSION_COMP_COL)
            # "1;37", not a lone "1", or Discord paints G in the W-L colour.
            + f"\u001b[1;37m{comp['games']:>4}"
            + _session_cell(f"{wins}-{losses}", 6, wl_colour)
            + _session_cell(_session_points(points), 7,
                            2 if points > 0 else 1 if points < 0 else 7)
            + _session_cell(f"{comp['kdr']:.2f}", 7, _session_kd_colour(comp["kdr"]))
            + _session_cell(f"{kps:.2f}", 7, kps_colour)
        )
        if sum(len(x) + 1 for x in lines + [row]) + 14 > _SESSION_FIELD_VALUE_CAP:
            break
        lines.append(row)

    # The "+N more" line counts against the cap too, so drop rows until it fits.
    while True:
        hidden = len(comps) - (len(lines) - 1)
        more = ["\u001b[0m" + t(lang, "session.more_comps", count=hidden)] if hidden else []
        if len(lines) == 1 or sum(len(x) + 1 for x in lines + more) + 14 <= _SESSION_FIELD_VALUE_CAP:
            break
        lines.pop()
    lines += more
    return "```ansi\n" + "\n".join(lines) + "\n```"


def _session_pages(report: dict, squadron_short: str, lang: str) -> list[list[list[tuple[str, str]]]]:
    """Split the players into pages, each one message's worth.

    A page is a list of rows, and a row is the fields of up to two players.
    Discord caps a message at 10 embeds and 6000 characters summed over all of
    them, and every page carries the overview, so each page gets what the
    overview leaves. A session with no players has no pages.
    """
    # 320 ≈ the overview headline, stat grid and footer.
    reserve = (len(_session_title(report, squadron_short))
               + len(_session_comp_table(report.get("comps") or [], lang)) + 320)
    pages: list[list[list[tuple[str, str]]]] = []
    budget = 0

    for player in report["players"]:
        name, value = _session_player_field(player, lang)
        cost = len(name) + len(value)
        rows = pages[-1] if pages else None
        full = (rows is None or cost > budget
                or (len(rows) >= _SESSION_EMBED_CAP - 1
                    and len(rows[-1]) >= _SESSION_PLAYERS_PER_EMBED))
        if full:
            rows = []
            pages.append(rows)
            budget = _SESSION_CHAR_BUDGET - reserve
        budget -= cost
        if not rows or len(rows[-1]) >= _SESSION_PLAYERS_PER_EMBED:
            rows.append([])
        rows[-1].append((name, value))
    return pages


def build_session_embeds(
    report: dict,
    squadron_short: str,
    lang: str = "en",
    page: int = 0,
) -> list[Embed]:
    """Build one page of the session as one message's worth of embeds.

    Players come first, one embed for each row of two. The overview is the
    last embed, so it sits at the bottom of the message, and every page
    repeats it. Every embed takes the squadron K/D colour, which makes the
    message read as one block.
    """
    colour = _session_color(report["kd"])
    title = _session_title(report, squadron_short)
    comps_table = _session_comp_table(report.get("comps") or [], lang)
    pages = _session_pages(report, squadron_short, lang)
    page = max(0, min(page, len(pages) - 1))
    groups = pages[page] if pages else []

    embeds = []
    for index, group in enumerate(groups):
        embed = Embed(color=colour)
        if index == 0:
            embed.title = title
        for name, value in group:
            embed.add_field(name=name, value=value, inline=True)
        embeds.append(embed)

    overview = Embed(color=colour)
    if not embeds:
        overview.title = title
    if report["players"]:
        # A "###" heading is the only way to draw embed text larger.
        lines = ["### " + t(lang, "session.headline",
                            wins=report["wins"], losses=report["losses"],
                            points=_session_points(report["points"]))]
        grid = [
            (t(lang, "session.matches_field"), str(report["match_count"])),
            (t(lang, "session.wr_field"), f"{report['wr']:.1f}%"),
            (t(lang, "session.players_field"), str(report["player_count"])),
            (t(lang, "session.kills_deaths_field"), f"{report['kills']} / {report['deaths']}"),
            (t(lang, "session.kd_field"), f"{report['kd']:.2f}"),
            (t(lang, "session.kps_field"), f"{report['kps']:.2f}"),
        ]
        for name, value in grid:
            overview.add_field(name=name, value=value, inline=True)
    else:
        lines = [t(lang, "session.no_matches_desc", squadron=esc(squadron_short))]
    overview.description = "\n".join(lines)[:4096]
    if comps_table:
        overview.add_field(name=t(lang, "session.comps_field"),
                           value=comps_table, inline=False)
    overview.set_footer(text=_session_footer(report, lang, page, len(pages)))

    embeds.append(overview)
    return embeds


class SessionView(View):
    """Session browser: a slot picker on row 0, session steps on row 1, and
    player pages on row 2.

    Prev goes one session older, Next goes one session newer, over the slots
    the squadron actually played in. The page row shows only when the players
    need more than one message.
    """

    def __init__(self, report: dict, squadron_short: str, clan_id: Optional[int],
                 author: discord.abc.User, played: list, lang: str = "en"):
        super().__init__(timeout=180)
        self.report = report
        self.squadron_short = squadron_short
        self.clan_id = clan_id
        self.author = author
        self.played = played
        self.lang = lang

        current = report["slot"].label
        # -1 when the caller named a slot the squadron sat out. The steps go
        # dead, and the picker is the only way out of it.
        self.index = next(
            (i for i, slot in enumerate(played) if slot.label == current), -1)

        options = [discord.SelectOption(
            label=t(lang, "session.latest_option"), value=stats.LATEST)]
        for slot in played[:24]:
            options.append(discord.SelectOption(
                label=slot.label, value=slot.label, default=(slot.label == current)))

        self.slot_select = Select(
            placeholder=t(lang, "session.select_placeholder"),
            options=options, min_values=1, max_values=1, row=0,
        )
        self.slot_select.callback = self._slot_callback
        self.add_item(self.slot_select)

        self.prev_btn.label = t(lang, "buttons.prev")
        self.next_btn.label = t(lang, "buttons.next")
        self.page = 0
        self.page_count = len(_session_pages(report, squadron_short, lang))
        if self.page_count <= 1:
            for item in (self.page_prev_btn, self.page_label_btn, self.page_next_btn):
                self.remove_item(item)
        self._update_buttons()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.author.id

    def _update_buttons(self):
        self.prev_btn.disabled = self.index < 0 or self.index >= len(self.played) - 1
        self.next_btn.disabled = self.index <= 0
        self.page_label_btn.label = f"{self.page + 1}/{max(self.page_count, 1)}"
        self.page_prev_btn.disabled = self.page <= 0
        self.page_next_btn.disabled = self.page >= self.page_count - 1

    async def _turn_page(self, interaction: discord.Interaction, delta: int):
        page = self.page + delta
        if not 0 <= page < self.page_count:
            return await interaction.response.defer()
        self.page = page
        self._update_buttons()
        await interaction.response.edit_message(
            embeds=build_session_embeds(self.report, self.squadron_short, self.lang, page),
            view=self,
        )

    async def _open(self, interaction: discord.Interaction, slot):
        """Read one session and replace the whole message with it."""
        report = await stats.build_session_report(
            self.clan_id, self.squadron_short, slot)
        await interaction.edit_original_response(
            embeds=build_session_embeds(report, self.squadron_short, self.lang),
            view=SessionView(report, self.squadron_short, self.clan_id,
                             self.author, self.played, self.lang),
        )

    async def _step(self, interaction: discord.Interaction, delta: int):
        await interaction.response.defer()
        index = self.index + delta
        if not 0 <= index < len(self.played):
            return
        # Re-resolve the label instead of reusing the stored window: a slot
        # that is still running had its end clamped when the list was built.
        slot = stats.resolve_slot(self.played[index].label)
        if slot is None:
            return
        await self._open(interaction, slot)

    async def _slot_callback(self, interaction: discord.Interaction):
        """Jump to the chosen session and rebuild the view so the picker follows."""
        await interaction.response.defer()
        label = self.slot_select.values[0]
        if label == stats.LATEST:
            slot = await stats.resolve_latest_played(self.clan_id, self.squadron_short)
        else:
            slot = stats.resolve_slot(label)
        if slot is None:
            return await interaction.followup.send(
                t(self.lang, "session.unknown_session", session=label), ephemeral=True)

        await self._open(interaction, slot)

    @discord.ui.button(label="Prev", style=discord.ButtonStyle.grey, row=1)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._step(interaction, 1)    # one session older

    @discord.ui.button(label="Next", style=discord.ButtonStyle.grey, row=1)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._step(interaction, -1)   # one session newer

    @discord.ui.button(label="◀", style=discord.ButtonStyle.blurple, row=2)
    async def page_prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._turn_page(interaction, -1)

    @discord.ui.button(label="1/1", style=discord.ButtonStyle.grey, row=2, disabled=True)
    async def page_label_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        pass

    @discord.ui.button(label="▶", style=discord.ButtonStyle.blurple, row=2)
    async def page_next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._turn_page(interaction, 1)


async def _session_squadron(
    interaction: discord.Interaction, squadron: str, lang: str
) -> tuple[str, Optional[int]]:
    """Resolve the squadron and its clan_id for /session.

    Raises ValueError with a translated message when nothing resolves; the
    points join needs a clan_id, and the guild-default path does not carry one.
    """
    clan = await get_guild_squadron(interaction.guild_id, squadron, lang)
    short_name = clan["short_name"]
    clan_id = clan.get("clan_id")
    if clan_id is None:
        resolved = await resolve_clan(short=short_name)
        clan_id = resolved.get("clan_id") if resolved else None
    return short_name, clan_id


async def session_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> List[discord.app_commands.Choice[str]]:
    """Offer only the slots this squadron actually played in.

    The squadron comes from whatever the user typed into the other option, or
    from the guild default. With neither, the list is empty and the command
    itself explains why.
    """
    lang = await guild_lang(interaction.guild.id) if interaction.guild else "en"
    typed = (current or "").strip().lower()

    try:
        short_name, clan_id = await _session_squadron(
            interaction, getattr(interaction.namespace, "squadron", "") or "", lang)
    except ValueError:
        return []

    choices = []
    if not typed or typed in stats.LATEST:
        choices.append(discord.app_commands.Choice(
            name=t(lang, "session.latest_option"), value=stats.LATEST))
    for slot in await stats.list_played_slots(clan_id, short_name):
        if typed and typed not in slot.label.lower():
            continue
        choices.append(discord.app_commands.Choice(name=slot.label, value=slot.label))
        if len(choices) >= 25:
            break
    return choices


@is_blacklisted()
@app_commands.guild_only()
@bot.tree.command(
    name="session",
    description=command_locale("Show how a squadron did in one SQB timeslot", "commands.session.description")
)
@app_commands.describe(
    squadron=command_locale("The short name of the squadron", "commands.common.squadron_short"),
    session=command_locale("Which timeslot to show", "commands.session.session")
)
@discord.app_commands.autocomplete(squadron=squadron_autocomplete, session=session_autocomplete)
async def session_cmd(interaction: discord.Interaction, squadron: str = "", session: str = ""):
    """Break one SQB timeslot down per player and per vehicle.

    With no session argument it opens on the slot that is running now, or on
    the newest slot this squadron played in. The Select on the message switches
    slot without a second command, and lists only slots with matches in them.
    """
    await collect_command_stats(interaction)
    await interaction.response.defer(ephemeral=False)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    try:
        squadron_short, clan_id_val = await _session_squadron(interaction, squadron, lang)
    except ValueError as e:
        if squadron:
            return await interaction.followup.send(
                embed=Embed(title=t(lang, "common.error_title"), description=str(e), color=Color.red())
            )
        # No argument and no server default: point at the command that fixes it.
        return await interaction.followup.send(
            embed=Embed(title=t(lang, "session.no_squadron_title"),
                        description=t(lang, "session.no_squadron_desc"),
                        color=Color.blue())
        )

    if session:
        slot = stats.resolve_slot(session)
    else:
        slot = await stats.resolve_latest_played(clan_id_val, squadron_short)
    if slot is None:
        return await interaction.followup.send(
            embed=Embed(title=t(lang, "common.error_title"),
                        description=t(lang, "session.unknown_session", session=esc(session)),
                        color=Color.red())
        )

    report = await stats.build_session_report(clan_id_val, squadron_short, slot)
    played = await stats.list_played_slots(clan_id_val, squadron_short)
    await interaction.followup.send(
        embeds=build_session_embeds(report, squadron_short, lang),
        view=SessionView(report, squadron_short, clan_id_val, interaction.user, played, lang),
    )


@session_cmd.error
async def session_cmd_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# /recent and /vs.
# ---------------------------------------------------------------------------

# /recent — Last 5 matches for a squadron
# ============================================================================

@is_blacklisted()
@app_commands.guild_only()
@bot.tree.command(
    name="recent",
    description=command_locale("Show recent squadron battles for a squadron", "commands.recent.description")
)
@app_commands.describe(
    squadron=command_locale("Short name of the squadron", "commands.common.squadron_short"),
    length=command_locale("Number of matches to show", "commands.recent.length")
)
@discord.app_commands.autocomplete(squadron=squadron_autocomplete)
async def recent(interaction: discord.Interaction, squadron: str = "", length: int = 10):
    """Show recent SQB match history for a squadron.

    Queries match_summary from SQLite for the squadron's recent wins/losses,
    formats each match with opponent, map, and relative timestamp, then splits
    results across multiple embeds if the content exceeds Discord's character limit.
    """
    await collect_command_stats(interaction)
    await interaction.response.defer(ephemeral=False)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'
    length = max(1, min(length, 100))

    # Resolve squadron
    try:
        clan = await get_guild_squadron(interaction.guild_id, squadron, lang)
    except ValueError as e:
        return await interaction.followup.send(
            embed=Embed(title=t(lang, "common.error_title"), description=str(e), color=Color.red())
        )
    squadron_short = clan["short_name"]
    clan_id_val = clan.get("clan_id") if isinstance(clan, dict) else None

    # Prefer clan_id so post-rename history stays attached. Fall back to
    # short_name lookup for any rows that didn't backfill (orphans).
    async with aiosqlite.connect(SQ_BATTLES_DB_PATH, timeout=30.0) as db:
        await db.execute("PRAGMA busy_timeout=30000;")
        if clan_id_val:
            async with db.execute(
                """SELECT session_id, map_name, endtime_unix, winning_sq, losing_sq
                   FROM match_summary
                   WHERE winning_clan_id = ? OR losing_clan_id = ?
                      OR ((winning_clan_id IS NULL OR losing_clan_id IS NULL)
                          AND (winning_sq = ? OR losing_sq = ?))
                   ORDER BY endtime_unix DESC
                   LIMIT ?""",
                (clan_id_val, clan_id_val, squadron_short, squadron_short, length)
            ) as cursor:
                rows = await cursor.fetchall()
        else:
            async with db.execute(
                """SELECT session_id, map_name, endtime_unix, winning_sq, losing_sq
                   FROM match_summary
                   WHERE winning_sq = ? OR losing_sq = ?
                   ORDER BY endtime_unix DESC
                   LIMIT ?""",
                (squadron_short, squadron_short, length)
            ) as cursor:
                rows = await cursor.fetchall()

    if not rows:
        embed = Embed(
            title=t(lang, "recent.title", squadron=esc(squadron_short)),
            description=t(lang, "recent.no_matches_desc"),
            color=Color.blue()
        )
        embed.set_footer(text=DEFAULT_FOOTER_CAT)
        return await interaction.followup.send(embed=embed)

    lines = []
    for session_id, map_name, endtime_unix, winning_sq, losing_sq in rows:
        is_win = (winning_sq == squadron_short)
        opponent = losing_sq if is_win else winning_sq
        if is_win:
            entry = f"\U0001f451 **{squadron_short}** vs {opponent} \U0001f494"
        else:
            entry = f"\U0001f494 **{squadron_short}** vs {opponent} \U0001f451"
        entry += "\n> " + format_game_line(lang, session_id, map_name, endtime_unix)
        lines.append(entry)

    # Split into multiple embeds if description exceeds 4096 chars
    embeds = []
    current_lines: list[str] = []
    current_len = 0
    for line in lines:
        if current_len + len(line) + 1 > 4000 and current_lines:
            embed = Embed(
                title=t(lang, "recent.title", squadron=esc(squadron_short)) if not embeds else "",
                description="\n".join(current_lines),
                color=Color.blue()
            )
            embeds.append(embed)
            current_lines = []
            current_len = 0
        current_lines.append(line)
        current_len += len(line) + 1

    if current_lines:
        embed = Embed(
            title=t(lang, "recent.title", squadron=esc(squadron_short)) if not embeds else "",
            description="\n".join(current_lines),
            color=Color.blue()
        )
        embeds.append(embed)

    embeds[-1].set_footer(text=DEFAULT_FOOTER_CAT)
    await interaction.followup.send(embeds=embeds)


@recent.error
async def recent_error(interaction, error):
    await permission_fail(interaction, error)


# ============================================================================
# /vs — Head-to-head record against another squadron
# ============================================================================

@is_blacklisted()
@app_commands.guild_only()
@bot.tree.command(
    name="vs",
    description=command_locale("Head-to-head record between two squadrons", "commands.vs.description")
)
@app_commands.describe(
    squadron_a=command_locale("First squadron", "commands.vs.squadron_a"),
    squadron_b=command_locale("Second squadron", "commands.vs.squadron_b")
)
@discord.app_commands.autocomplete(squadron_a=squadron_autocomplete, squadron_b=squadron_autocomplete)
async def vs(interaction: discord.Interaction, squadron_a: str = "", squadron_b: str = ""):
    """Display the head-to-head SQB record between two squadrons.

    Resolves both squadron names (falling back to the server default), queries
    match_summary for all games between them, computes the win/loss record, and
    shows the most recent 5 encounters with map and timestamp details.
    """
    await collect_command_stats(interaction)
    await interaction.response.defer(ephemeral=False)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    # Fill in blanks from server default
    if not squadron_a or not squadron_b:
        if not squadron_a and not squadron_b:
            return await interaction.followup.send(
                embed=Embed(
                    title=t(lang, "h2h.two_required_title"),
                    description=t(lang, "h2h.two_required_desc"),
                    color=Color.red()
                )
            )
        try:
            default_clan = await get_guild_squadron(interaction.guild_id, lang=lang)
            default_short = default_clan["short_name"]
        except ValueError:
            default_short = ""

        if not squadron_a:
            if not default_short:
                return await interaction.followup.send(
                    embed=Embed(title=t(lang, "h2h.two_required_title"),
                                description=t(lang, "h2h.provide_a_desc"),
                                color=Color.red())
                )
            squadron_a = default_short
        elif not squadron_b:
            if not default_short:
                return await interaction.followup.send(
                    embed=Embed(title=t(lang, "h2h.two_required_title"),
                                description=t(lang, "h2h.provide_b_desc"),
                                color=Color.red())
                )
            squadron_b = default_short

    # Resolve squadron A
    try:
        clan_a = await get_guild_squadron(interaction.guild_id, squadron_a, lang)
    except ValueError as e:
        return await interaction.followup.send(
            embed=Embed(title=t(lang, "h2h.squadron_not_found_title"), description=str(e), color=Color.red())
        )
    a_short = clan_a["short_name"]

    # Resolve squadron B
    try:
        clan_b = await get_guild_squadron(interaction.guild_id, squadron_b, lang)
    except ValueError as e:
        return await interaction.followup.send(
            embed=Embed(title=t(lang, "h2h.squadron_not_found_title"), description=str(e), color=Color.red())
        )
    b_short = clan_b["short_name"]

    if a_short == b_short:
        return await interaction.followup.send(
            embed=Embed(
                title=t(lang, "h2h.same_squadron_title"),
                description=t(lang, "h2h.same_squadron_desc"),
                color=Color.orange()
            )
        )

    # Query head-to-head matches (match_summary stores short squadron tags)
    async with aiosqlite.connect(SQ_BATTLES_DB_PATH, timeout=30.0) as db:
        await db.execute("PRAGMA busy_timeout=30000;")
        async with db.execute(
            """SELECT session_id, map_name, endtime_unix, winning_sq, losing_sq
               FROM match_summary
               WHERE (winning_sq = ? AND losing_sq = ?)
                  OR (winning_sq = ? AND losing_sq = ?)
               ORDER BY endtime_unix DESC""",
            (a_short, b_short, b_short, a_short)
        ) as cursor:
            all_matches = await cursor.fetchall()

    all_matches = list(all_matches)
    a_wins = sum(1 for r in all_matches if r[3] == a_short)
    b_wins = sum(1 for r in all_matches if r[3] == b_short)
    total = len(all_matches)

    if a_wins > b_wins:
        color = Color.green()
    elif b_wins > a_wins:
        color = Color.red()
    else:
        color = Color.gold()

    embed = Embed(
        title=f"{a_short} vs {b_short}",
        description=t(lang, "h2h.record_desc", a_wins=a_wins, b_wins=b_wins, total=total),
        color=color
    )

    if not all_matches:
        embed.description = t(lang, "h2h.no_matches_desc", a=a_short, b=b_short)
    else:
        for session_id, map_name, endtime_unix, winning_sq, losing_sq in all_matches[:5]:
            a_won = (winning_sq == a_short)
            if a_won:
                title = f"\U0001f451 {a_short} vs {b_short} \U0001f494"
            else:
                title = f"\U0001f494 {a_short} vs {b_short} \U0001f451"
            embed.add_field(
                name=title,
                value=format_game_line(lang, session_id, map_name, endtime_unix),
                inline=False
            )

    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    await interaction.followup.send(embed=embed)


@vs.error
async def vs_error(interaction, error):
    await permission_fail(interaction, error)
