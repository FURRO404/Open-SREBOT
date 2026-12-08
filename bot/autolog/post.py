"""Autolog posting: render and send one game's scoreboard to its channels
(process_session), the scoreboard buttons (replay, chat log, battle log), the
per-game point diffs, and the record of channels that refused a post."""
import asyncio
import json
import logging
import os
import re
import time as time_module
import traceback
from typing import Any, Dict, List, Optional

import aiohttp
import aiosqlite
import discord

from bot.autolog.store import _read_scoreboard_data_sync, _replay_duration, load_scoreboard_data, parse_channel_id
from bot.autolog.teams import record_session_wl, resolve_team_names, translate_vehicles, winner_squadron
from bot.config import SQ_BATTLES_DB_PATH
from bot.gamedata.data_parser import LangTableReader
from bot.render.scoreboard import create_scoreboard
from bot.services.game_api import get_point_diff, record_frame_points
from bot.storage.files import replay_session_dir
from bot.storage.preferences import load_features
from bot.text import lang_from_features, t

_scoreboard_locks: dict[str, asyncio.Lock] = {}
_sent_channels_by_session: dict[str, set[int]] = {}


# Channels that answered a send with 403, and when. A permission change is
# often temporary, so entries expire instead of deleting the guild's prefs.
_forbidden_channels: dict[int, float] = {}
FORBIDDEN_CHANNEL_COOLDOWN = 3600.0  # seconds


def _can_post_scoreboard(channel) -> bool:
    """Report whether the bot can post a scoreboard in *channel*.

    A scoreboard is an image upload, so it needs view, send, and attach rights.
    DMs and other channels with no guild carry no overwrites, so they pass.

    Args:
        channel: A resolved Discord channel object.

    Returns:
        bool: True when the bot holds every permission the send needs.
    """
    guild = getattr(channel, "guild", None)
    me = getattr(guild, "me", None) if guild is not None else None
    if me is None or not hasattr(channel, "permissions_for"):
        return True
    try:
        perms = channel.permissions_for(me)
    except Exception:
        return True
    return bool(perms.view_channel and perms.send_messages and perms.attach_files)


def _is_recently_forbidden(channel_id: int) -> bool:
    """Report whether *channel_id* answered a send with 403 inside the cooldown."""
    seen = _forbidden_channels.get(channel_id)
    if seen is None:
        return False
    if time_module.monotonic() - seen >= FORBIDDEN_CHANNEL_COOLDOWN:
        del _forbidden_channels[channel_id]
        return False
    return True


def _record_forbidden_channel(channel_id: int) -> None:
    """Note that *channel_id* refused a send, so prune skips it for a while."""
    _forbidden_channels[channel_id] = time_module.monotonic()


# ============================================================================
# SESSION PROCESSING
# ============================================================================

_SEND_RETRIES = 3
_NETWORK_ERRORS = (BrokenPipeError, ConnectionError, TimeoutError, aiohttp.ClientOSError, ConnectionResetError)


def _bar_color(is_draw: bool, guild_squadron: Optional[str], winner: Optional[str], loser: Optional[str]) -> str:
    """The scoreboard's colour from the receiving guild's point of view."""
    if is_draw:
        return "draw"
    if guild_squadron == winner:
        return "win"
    if guild_squadron == loser:
        return "loss"
    if guild_squadron is None:
        return "not_set"
    return "not_involved"


async def _stored_received_unix(session_id: str) -> Optional[int]:
    """When the bot received the game, from its match_summary row."""
    try:
        async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as conn:
            async with conn.execute(
                "SELECT received_unix FROM match_summary WHERE session_id = ?", (session_id,)
            ) as cur:
                row = await cur.fetchone()
    except Exception as e:
        logging.warning(f"[PROCESS] received_unix lookup failed for {session_id}: {e}")
        return None
    return int(row[0]) if row and row[0] is not None else None


async def _match_details(session_id: str, timestamp: int, replay_data: dict, received_time: Optional[int],
                         session_context: Optional[dict]) -> Dict[str, Any]:
    if session_context and session_context.get("match_details"):
        return dict(session_context["match_details"])
    details: Dict[str, Any] = {
        "utc_timestamp": str(timestamp),
        "session_id": session_id,
        "duration": _replay_duration(replay_data),
        "cluster": str(replay_data.get("cluster") or ""),
    }
    received = int(received_time) if received_time is not None else await _stored_received_unix(session_id)
    if received is not None:
        details["received_unix"] = received
    return details


async def _resolve_channel(bot, channel_id: int, session_id: str, guild_name: str):
    channel = bot.get_channel(channel_id)
    if channel is not None:
        return channel
    try:
        return await bot.fetch_channel(channel_id)
    except discord.NotFound:
        logging.warning(f"[SEND] Channel not found for {session_id}: {channel_id} in {guild_name}")
    except discord.Forbidden:
        logging.warning(f"[SEND] No access to channel for {session_id}: {channel_id} in {guild_name}")
    return None


async def _send_with_retry(channel, output_path, make_view, where: str, channel_id: int) -> None:
    """Upload the scoreboard, retrying network errors with a 1 s, 2 s backoff."""
    for attempt in range(_SEND_RETRIES):
        try:
            with open(output_path, "rb") as f:
                await channel.send(file=discord.File(f, filename="game_result.png"), view=make_view())
            logging.info(f"[SEND] Scoreboard sent for {where}")
            return
        except _NETWORK_ERRORS as e:
            if attempt < _SEND_RETRIES - 1:
                await asyncio.sleep(2 ** attempt)
                continue
            logging.error(f"[SEND] Network failure after {_SEND_RETRIES} retries for {where}: {e}")
        except discord.Forbidden as e:
            # The bot cannot post here. Note it so prune skips this channel
            # for the cooldown rather than retrying it on every game.
            _record_forbidden_channel(channel_id)
            logging.warning(f"[SEND] Forbidden for {where}: {e}; "
                            f"skipping this channel for {int(FORBIDDEN_CHANNEL_COOLDOWN)}s")
        except discord.HTTPException as e:
            logging.error(f"[SEND] Discord HTTP error for {where}: {e}")
        except Exception as e:
            logging.error(f"[SEND] Unexpected error for {where}: {e}")
        return


async def process_session(
    bot,
    guild_id: int,
    guild_name: str,
    squadron_pref,
    session_id: str,
    map_name: str,
    timestamp: int,
    squadrons_data: dict,
    guild_prefs: dict,
    received_time: Optional[int] = None,
    session_context: Optional[dict[str, Any]] = None,
):
    """Render one game's scoreboard for a guild and post it to the guild's channel.

    The image is rendered once per session, colour and language and reused by
    every guild that shares them. A channel gets each session at most once.

    Args:
        bot: The Discord bot instance.
        guild_id: Discord guild ID receiving the scoreboard.
        guild_name: Guild name, for the log.
        squadron_pref: The guild's channel preference string.
        session_id: Hex session ID of the replay.
        map_name: Display name of the map played.
        timestamp: UTC Unix timestamp of the match.
        squadrons_data: Mapping of guild IDs to squadron metadata.
        guild_prefs: The guild's preferences.
        received_time: When the bot received the game, if known.
        session_context: The ingest's scoreboard context (match details,
            winner, W/L and point diffs), if built.
    """
    try:
        replay_data = await load_scoreboard_data(session_id)
    except (OSError, json.JSONDecodeError) as e:
        logging.error(f"Replay file for session ID {session_id} is invalid: {e}")
        return
    if replay_data is None:
        logging.error(f"Replay file not found for session ID {session_id}")
        return

    # Raw squadron names: wrappers live in squadron_tagged, and a raw name
    # may itself start or end with a symbol.
    winner = replay_data.get("winning_team_squadron")
    is_draw = replay_data.get("draw", False)
    loser = next((sq for sq in replay_data.get("squadrons", []) if sq != winner), None)
    guild_squadron = squadrons_data.get(str(guild_id), {}).get("SQ_ShortHand_Name")

    # The units table's columns keep their angle brackets ("<Russian>"); the
    # bare name is only used in the file name.
    guild_features = await load_features(guild_id)
    lang = lang_from_features(guild_features)
    language_column = guild_features.get("Language", "<English>")
    language = language_column.strip("<>")

    teams: List[Dict[str, Any]] = replay_data.get("teams", [])
    translate_vehicles(teams, LangTableReader(language_column), internal_fallback=True)
    await resolve_team_names(teams)

    match_details = await _match_details(session_id, timestamp, replay_data, received_time, session_context)
    bar_color = _bar_color(is_draw, guild_squadron, winner, loser)
    base_dir = replay_session_dir(session_id)
    os.makedirs(base_dir, exist_ok=True)
    output_path = base_dir / f"game_result-{bar_color}-{language}.png"

    context = session_context or {}
    new_wl = context.get("wl", {})
    diffs = context.get("points_diffs", {})
    if not new_wl:
        known = context.get("winner") if session_context else winner
        new_wl = await record_session_wl(teams, winner_squadron(replay_data, teams, known), is_draw, session_id)

    async with _scoreboard_locks.setdefault(session_id, asyncio.Lock()):
        if not output_path.exists():
            try:
                if not diffs:
                    diffs = await get_points_diffs(session_id, guild_id, guild_name, guild_prefs, replay_data)
                await create_scoreboard(
                    match_details, winner, teams[0] or {}, teams[1] or {}, map_name, str(output_path),
                    bar_color, diffs, WL=new_wl, is_draw=is_draw,
                    level_path=str(replay_data.get("level_path") or ""),
                )
            except Exception as e:
                logging.error(f"create_scoreboard failed: {e}")
                logging.error(traceback.format_exc())
                return
            if not output_path.exists():
                logging.error(f"Scoreboard image still missing: {output_path}")
                return

    channel_id = parse_channel_id(str(squadron_pref))
    if channel_id is None:
        logging.warning(f"[PROCESS] Invalid channel ID format: {squadron_pref} for {guild_name} ({guild_id})")
        return
    sent_set = _sent_channels_by_session.setdefault(session_id, set())
    if channel_id in sent_set:
        logging.info(f"[SEND] Skipped {session_id} → {guild_name} ({channel_id}): already sent")
        return
    sent_set.add(channel_id)

    try:
        if not output_path.exists() or output_path.stat().st_size == 0:
            logging.error(f"[SEND] Scoreboard file missing or empty for {session_id}: {output_path}")
            return
        channel = await _resolve_channel(bot, channel_id, session_id, guild_name)
        if channel is None:
            return
        await _send_with_retry(
            channel, output_path, lambda: build_scoreboard_view(guild_id, session_id, lang=lang),
            f"{session_id} → {guild_name} ({channel_id})", channel_id,
        )
    except Exception as e:
        logging.error(f"[SEND] Critical error for {session_id} → {guild_name} ({guild_id}): {e}")
        logging.error(traceback.format_exc())


def build_scoreboard_view(guild_id: int, session_id: str, lang: str = "en") -> discord.ui.View:
    """Create a Discord UI View with interactive buttons for a scoreboard message.

    Buttons included: View Replay (link), View on Website (link), View Log,
    and View Chat (only if a chat log exists in replay data).

    Args:
        guild_id: Discord guild ID.
        session_id: Hex session ID used to build the replay URL and callbacks.

    Returns:
        discord.ui.View: Persistent view with the assembled buttons.
    """
    view = discord.ui.View(timeout=None)
    session_url = f"https://warthunder.com/en/tournament/replay/{int(session_id, 16)}"
    web_url = f"https://sre.pawjob.us/games/{session_id}"

    replay_button = discord.ui.Button(
        label=t(lang, "buttons.view_replay"),
        style=discord.ButtonStyle.link,
        url=session_url,
    )
    view.add_item(replay_button)

    website_button = discord.ui.Button(
        label=t(lang, "buttons.view_website"),
        style=discord.ButtonStyle.link,
        url=web_url,
        emoji="🌐",
    )
    view.add_item(website_button)

    battlelog_button = discord.ui.Button(
        label=t(lang, "buttons.view_log"),
        style=discord.ButtonStyle.green,
        emoji="📜",
    )

    async def on_battlelog_click(interaction):
        await handle_view_battlelog(interaction, session_id)

    battlelog_button.callback = on_battlelog_click
    view.add_item(battlelog_button)

    # Check if chat_log exists. This runs once per guild target on the event
    # loop, so it reads the track-free copy rather than the full replay.
    replay_data = _read_scoreboard_data_sync(session_id)
    if replay_data and replay_data.get("chat_log"):
        chatlog_button = discord.ui.Button(
            label=t(lang, "buttons.view_chat"),
            style=discord.ButtonStyle.green,
            emoji="💬",
        )

        async def on_chatlog_click(interaction):
            await handle_view_chatlog(interaction, session_id)

        chatlog_button.callback = on_chatlog_click
        view.add_item(chatlog_button)

    return view


# Discord allows 2000 characters a message; the header and fences need the rest.
_SINGLE_MESSAGE_LIMIT = 1900
_CHUNK_LIMIT = 1800

# [timestamp] [TEAM/ALL] [squadron] `username`: message. The scope comes in
# either case ("team" as well as "TEAM").
_CHAT_LINE = re.compile(r'\[([^\]]+)\]\s*\[([A-Za-z]+)\]\s*\[([^\]]+)\]\s*`([^`]+)`:\s*(.+)')


def _chunk_lines(lines: List[str], limit: int = _CHUNK_LIMIT) -> List[str]:
    chunks: List[str] = []
    current: List[str] = []
    length = 0
    for line in lines:
        size = len(line) + 1
        if length + size > limit:
            chunks.append("\n".join(current))
            current, length = [line], size
        else:
            current.append(line)
            length += size
    if current:
        chunks.append("\n".join(current))
    return chunks


def _format_chat_lines(replay_data: dict) -> List[str]:
    """Chat lines in ansi colours: winners green, losers red, other lines
    white, team chat bold. Every line opens with its own full code."""
    winning = replay_data.get("winning_team_squadron", "")
    losing = replay_data.get("losing_team_squadron", "")
    lines = []
    for line in replay_data.get("chat_log", []):
        match = _CHAT_LINE.match(line)
        if not match:
            lines.append(f"\u001b[0;37m{line}")
            continue
        timestamp, scope, squadron, username, message = match.groups()
        team_chat = scope.upper() == "TEAM"
        colour = "32" if squadron == winning else "31" if squadron == losing else "37"
        text = f"[{timestamp}] [{'T' if team_chat else 'A'}] {f'[{squadron}]':<7} {username}: {message}"
        lines.append(f"\u001b[{'1' if team_chat else '0'};{colour}m{text}")
    return lines


async def _send_log(interaction: discord.Interaction, session_id: str, kind: str, fence: str, build_lines) -> None:
    """Answer a log button with the game's `kind` log ("chat" or "battle"),
    split over several ephemeral messages when it is long."""
    session_url = f"https://warthunder.com/en/tournament/replay/{int(session_id, 16)}"
    try:
        await interaction.response.defer(thinking=True, ephemeral=True)
    except Exception as e:
        logging.warning(f"[{kind.upper()}LOG] defer failed for {session_id}: {e}")
        return
    send = interaction.followup.send
    try:
        features = await load_features(interaction.guild_id) if interaction.guild_id else {}
        lang = lang_from_features(features)
        replay_data = await load_scoreboard_data(session_id)  # both logs are in the track-free copy
        if replay_data is None:
            await send(t(lang, "autolog.replay_not_found", session_id=session_id), ephemeral=True)
            return
        lines = build_lines(replay_data)
        if not lines:
            await send(t(lang, f"autolog.no_{kind}_log", session_id=session_id), ephemeral=True)
            return

        text = "\n".join(lines)
        if len(text) <= _SINGLE_MESSAGE_LIMIT:
            await send(t(lang, f"autolog.{kind}_log_title", session_id=session_id, url=session_url)
                       + f"\n```{fence}\n{text}\n```", ephemeral=True)
            return
        chunks = _chunk_lines(lines)
        for part, chunk in enumerate(chunks, start=1):
            if part == 1:
                header = t(lang, f"autolog.{kind}_log_part_title", session_id=session_id, url=session_url,
                           part=1, total=len(chunks))
            else:
                header = t(lang, f"autolog.{kind}_log_part_only", part=part, total=len(chunks))
            await send(header + f"\n```{fence}\n{chunk}\n```", ephemeral=True)
    except Exception as e:
        try:
            await send(t("en", f"autolog.{kind}_log_error", error=str(e)[:1800]), ephemeral=True)
        except Exception:
            logging.exception(f"[{kind.upper()}LOG] could not report an error for {session_id}")


async def handle_view_chatlog(interaction: discord.Interaction, session_id: str):
    """The "View Chat" button: the game's chat log."""
    await _send_log(interaction, session_id, "chat", "ansi",
                    lambda replay_data: _format_chat_lines(replay_data) if replay_data.get("chat_log") else [])


async def handle_view_battlelog(interaction: discord.Interaction, session_id: str):
    """The "View Log" button: the game's battle log."""
    await _send_log(interaction, session_id, "battle", "diff",
                    lambda replay_data: replay_data.get("battle_log", []))


async def get_points_diffs(
    sid: str,
    guild_id: int,
    guild_name: str,
    guild_prefs: dict[str, Any],
    replay_data: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """
    Calls the PTS API for both teams in a replay and returns a structured diffs dict.
    Always processes both teams regardless of guild preferences.
    """

    diffs: dict[str, dict[str, Any]] = {}
    all_teams = [
        team for team in (replay_data.get("teams") or [])[:2]
        if team and (team.get("squadron_long") or "")
    ]
    if not all_teams:
        return diffs

    # Prefer the numbers Spectra sends with the replay. They are point-in-time,
    # so they stay correct however late the replay is processed, and they cost
    # no War Thunder round trip. A live lookup on a backlogged replay returns
    # the squadron's points as they stand now, which is why a late scoreboard
    # used to show a diff of zero.
    # Coverage is per squadron, not per game: one team can carry the numbers
    # while the other does not, so the two sources mix within one scoreboard.
    api_teams = []
    for team in all_teams:
        from_frame = _points_from_frame(team)
        if from_frame is None:
            api_teams.append(team)
            continue
        long_name = team["squadron_long"]
        diffs[long_name] = from_frame
        # Keep the snapshot the API path subtracts from in step with the frame.
        await asyncio.to_thread(
            record_frame_points,
            sid,
            long_name,
            from_frame["points_diff"],
            from_frame["diff_total"],
            from_frame["current_points"],
        )

    if not api_teams:
        return diffs

    # Both remaining teams at once. Each call is a War Thunder API round trip,
    # and the ingest loop awaits this per replay, so running them in sequence
    # doubled the latency of every game for no reason.
    results = await asyncio.gather(
        *[get_point_diff(sid, team) for team in api_teams],
        return_exceptions=True,
    )

    for team, result in zip(api_teams, results):
        long_name = team["squadron_long"]
        if isinstance(result, BaseException):
            logging.error(f"Failed to get point diff for {long_name}: {result}")
            continue
        points_diff, diff_total, current_points = result
        diffs[long_name] = {
            "points_diff": points_diff,
            "diff_total": diff_total,
            "current_points": current_points,
        }

    return diffs


def _points_from_frame(team: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Build a team's points diff from the values Spectra sent, or None.

    Needs the squadron total on the team and a start/end pair on every player.
    A partial team falls through to the game API. Spectra omits the numbers for
    a whole squadron at a time, so in practice a team either has all of them or
    none.

    Args:
        team: A team dict from the transformed replay.

    Returns:
        The same shape ``get_point_diff`` returns, or None when the frame does
        not carry the numbers.
    """
    start, end = team.get("points_start"), team.get("points_end")
    if not isinstance(start, int) or not isinstance(end, int):
        return None

    players = team.get("players") or []
    if not players:
        return None

    points_diff: dict[str, int] = {}
    current_points: dict[str, int] = {}
    for player in players:
        p_start, p_end = player.get("points_start"), player.get("points_end")
        if not isinstance(p_start, int) or not isinstance(p_end, int):
            return None
        uid = str(player.get("uid") or "")
        if not uid:
            return None
        # Matches the game API path: a player who held no points before the
        # match reports no change rather than a jump from zero.
        points_diff[uid] = 0 if p_start == 0 else p_end - p_start
        current_points[uid] = p_end

    current_points["total"] = end
    return {
        "points_diff": points_diff,
        "diff_total": end - start,
        "current_points": current_points,
    }
