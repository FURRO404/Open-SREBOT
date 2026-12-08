"""Scheduled posts: the points update after each SQB session (with the
session-end cleanups it triggers), the member join/leave alarm, the
leaderboard alarm and the Weekly BR report.
"""
import asyncio
import json
import logging
import math
import time as T
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import aiofiles
import aiosqlite
import discord
from discord import TextChannel, Thread

from bot.commands.admin import count_reports_for_uid
from bot.config import (
    LEADERBOARDS_DIR,
    POINTS_DB_PATH,
    PREFERENCES_DIR,
    SNAPSHOTS_DIR,
    SQ_BATTLES_DB_PATH,
    SQUADRONS_DB_PATH,
    WEEKLY_BR_DIR,
    get_bot,
)
from bot.schedule import get_most_recent_posted_timeslot_window
from bot.services.game_api import ClanInfoError, obtain_clan_new_points, save_squadrons_to_db
from bot.services.stats import (
    br_color_int,
    get_standings,
    squadron_report_for_variants_from_maps,
    top_n_squadrons_with_top_k_players_from_maps,
)
from bot.services.stats import player_scores as _wbr_player_scores
from bot.services.stats import squadron_scores as _wbr_squadron_scores
from bot.storage.clans import resolve_clan, resolve_pref_key
from bot.storage.files import decompress_json
from bot.storage.preferences import (
    WILDCARD_KEYS,
    blacklisted_guilds,
    enabled_pref_keys_for,
    is_route_disabled,
    load_features,
    remove_guild_pref_notification,
)
from bot.tasks.data_refreshers import (
    cleanup_comps,
    cleanup_masterLog,
    cleanup_replays,
    cleanup_WL,
    execute_update_squadrons_db_task,
)
from bot.text import DEFAULT_FOOTER_CAT, discord_len, esc, lang_from_features, pad_display_width, parse_channel_id, t

# ---------------------------------------------------------------------------
# Squadron alarms: the points update posted after each SQB session (with the
# session-end cleanups it triggers) and the member join/leave alarm, both driven
# by per-squadron snapshots.
# ---------------------------------------------------------------------------

# ============================================================================
# SNAPSHOT FUNCTIONS (for points alarm)
# ============================================================================

ORDINAL_SUFFIXES = {
    "en": lambda n: f"{n}th" if 11 <= n % 100 <= 13 else f"{n}{['th','st','nd','rd','th'][min(n%10,4)]}",
    "de": lambda n: f"{n}.",
    "fr": lambda n: f"{n}er" if n == 1 else f"{n}e",
    "es": lambda n: f"{n}\u00ba",
    "it": lambda n: f"{n}\u00ba",
    "pt": lambda n: f"{n}\u00ba",
    "pl": lambda n: f"{n}.",
    "ru": lambda n: f"{n}-е",
    "uk": lambda n: f"{n}-е",
    "cs": lambda n: f"{n}.",
}


def ordinal(n: int, lang: str) -> str:
    """Format an integer as an ordinal string for the given language."""
    fmt = ORDINAL_SUFFIXES.get(lang, ORDINAL_SUFFIXES["en"])
    return fmt(n)


async def get_squadron_placement(squadron_name: str) -> int | None:
    """Return 1-based leaderboard placement for a squadron, or None if not ranked."""
    try:
        async with aiosqlite.connect(f"file:{SQUADRONS_DB_PATH}?mode=ro", uri=True) as con:
            async with con.execute(
                """
                SELECT long_name FROM squadrons_data
                WHERE clanrating IS NOT NULL AND clanrating > 0
                ORDER BY clanrating DESC
                """
            ) as cur:
                rank = 1
                async for row in cur:
                    if row[0] and row[0].lower() == squadron_name.lower():
                        return rank
                    rank += 1
    except Exception as e:
        logging.error("[PLACEMENT] Error fetching placement for %s: %s", squadron_name, e)
    return None


async def take_snapshot(squadron_name: str, region: str) -> dict | None:
    """
    Return { total_points, members, placement } or None if we hit ANY problem or get no members.
    """
    try:
        ratings, total = await obtain_clan_new_points(squadron_name)
    except ClanInfoError:
        return None

    if not ratings:
        return None

    placement = await get_squadron_placement(squadron_name)

    return {"total_points": total, "members": ratings, "placement": placement}


async def save_snapshot(snapshot: dict, squadron_name: str, region: str) -> None:
    """Save a squadron points snapshot to a JSON file in the snapshots directory.

    Args:
        snapshot: Dict containing total_points and members data.
        squadron_name: Squadron identifier used in the filename.
        region: Region string used in the filename.
    """
    SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    path = SNAPSHOTS_DIR / f"{squadron_name}-{region}.json"
    async with aiofiles.open(path, "w", encoding="utf-8") as f:
        await f.write(json.dumps(snapshot, ensure_ascii=False, indent=2))


async def load_snapshot(squadron_name: str, region: str) -> dict | None:
    """Load a previously saved squadron points snapshot from disk.

    Args:
        squadron_name: Squadron identifier used in the filename.
        region: Region string used in the filename.

    Returns:
        The parsed snapshot dict, or None if not found or on error.
    """
    filename = f"{squadron_name}-{region}.json"
    path = SNAPSHOTS_DIR / filename
    try:
        async with aiofiles.open(path, "r", encoding="utf-8") as f:
            return json.loads(await f.read())
    except FileNotFoundError:
        return None
    except Exception as e:
        logging.error(f"Error loading snapshot {filename}: {e}")
        return None


def compare_points(old_snapshot: dict, new_snapshot: dict) -> tuple[dict, int]:
    """
    Compare `old_snapshot` vs `new_snapshot`, returning:
      - diffs: { uid: (delta_points:int, new_points:int), ... }
        • delta_points: how much the player's points changed (positive/negative)
        • new_points: the player's current total points (0 if they left)
      - old_total: total points from the old snapshot
    """
    if not old_snapshot or not new_snapshot:
        return {}, 0

    old_members = old_snapshot.get("members", {})
    new_members = new_snapshot.get("members", {})
    old_total   = old_snapshot.get("total_points", 0)

    diffs = {}

    # Pass 1: check all UIDs that exist in the new snapshot
    for uid, info in new_members.items():
        new_pts = info.get("points", 0)
        old_pts = old_members.get(uid, {}).get("points", 0)
        delta = new_pts - old_pts
        if delta != 0:
            diffs[uid] = (delta, new_pts)

    # Pass 2: check for UIDs that existed before but are missing now
    for uid, info in old_members.items():
        if uid not in new_members:
            old_pts = info.get("points", 0)
            if old_pts > 0:
                diffs[uid] = (-old_pts, 0)

    return diffs, old_total


async def _load_points_alarm_player_slot_stats(
    uids: List[str], region: str
) -> Dict[str, Dict[str, float]]:
    """Return per-UID KDR/KPS for the most recently completed posted slot."""
    slot = get_most_recent_posted_timeslot_window(region, end_grace_minutes=10)
    if not slot or not uids:
        return {}

    start_ts, end_ts = slot
    clean_uids = [str(uid) for uid in uids if str(uid)]
    if not clean_uids:
        return {}

    placeholders = ",".join("?" for _ in clean_uids)
    sql = f"""
        WITH player_sessions AS (
            SELECT
                UID,
                session_id,
                SUM(ground_kills + air_kills) AS kills,
                SUM(deaths) AS deaths
            FROM player_games_hist
            WHERE UID IN ({placeholders})
              AND endtime_unix >= ?
              AND endtime_unix <= ?
            GROUP BY UID, session_id
        )
        SELECT
            UID,
            COUNT(*) AS games,
            SUM(kills) AS total_kills,
            SUM(deaths) AS total_deaths
        FROM player_sessions
        GROUP BY UID
    """

    out: Dict[str, Dict[str, float]] = {}
    try:
        async with aiosqlite.connect(
            f"file:{SQ_BATTLES_DB_PATH}?mode=ro", uri=True, timeout=30.0
        ) as db:
            await db.execute("PRAGMA busy_timeout=30000;")
            params = [*clean_uids, start_ts, end_ts]
            async with db.execute(sql, params) as cursor:
                async for uid, games, total_kills, total_deaths in cursor:
                    games_i = max(0, int(games or 0))
                    kills_i = max(0, int(total_kills or 0))
                    deaths_i = max(0, int(total_deaths or 0))
                    if games_i <= 0:
                        continue
                    out[str(uid)] = {
                        "kdr": (kills_i / deaths_i) if deaths_i > 0 else float(kills_i),
                        "kps": (kills_i / games_i),
                    }
    except Exception as e:
        logging.error("(POINTS) Failed loading slot-scoped KDR/KPS stats: %s", e)

    return out


# ============================================================================
# SHARED
# ============================================================================

async def _guild_prefs(guild_id: int, tag: str) -> Optional[dict]:
    """A guild's preferences, or None when it has none or the file is unreadable."""
    try:
        async with aiofiles.open(PREFERENCES_DIR / f"{guild_id}-preferences.json", "r", encoding="utf-8") as fp:
            return json.loads(await fp.read())
    except FileNotFoundError:
        return None
    except Exception as e:
        logging.error("(%s) Error loading prefs for guild %s: %s", tag, guild_id, e)
        return None


async def _get_channel(bot, channel_id: int, on_not_found=None):
    """The channel from the cache or the API; None when it is gone or hidden.
    `on_not_found` runs when Discord says the channel no longer exists."""
    channel = bot.get_channel(channel_id)
    if channel:
        return channel
    try:
        return await bot.fetch_channel(channel_id)
    except discord.NotFound:
        if on_not_found is not None:
            await on_not_found()
    except discord.Forbidden:
        pass
    return None


def _is_squadron_key(pref_key: Any) -> bool:
    """False for the wildcard and Global entries, which name no squadron."""
    key = str(pref_key).lower()
    return key not in WILDCARD_KEYS and key != "global"


async def _current_long_name(pref_key: str, entry: dict) -> str:
    """The squadron's long name today. A prefs key is the stable clan id, while
    the long name follows renames; an unknown key is used as it is."""
    resolved = await resolve_pref_key(pref_key, entry)
    return resolved["long_name"] if resolved and resolved.get("long_name") else pref_key


# ============================================================================
# THE POINTS UPDATE
# ============================================================================

_FIELD_MAX = 1024
_TRUNCATED = "\n```(truncated)```"
# "0;1", not a lone "1", or Discord colours the header.
_POINTS_HEADER = (
    "```ansi\n\u001b[0;1m" + pad_display_width("Name", 20) + "Δ   " + f" {'Now':>6} {'KDR':>5}\u001b[0m\n"
)


def _top_kdr(uids: List[str], slot_stats: Dict[str, Dict[str, float]]) -> set:
    """The top tenth of `uids` by slot KDR, at least one."""
    ranked = sorted((uid for uid in uids if "kdr" in slot_stats.get(uid, {})),
                    key=lambda uid: float(slot_stats[uid]["kdr"]), reverse=True)
    return set(ranked[:math.ceil(len(ranked) / 10)])


def _points_row(name: str, delta: int, now: int, stats: Dict[str, float], bold: bool) -> str:
    """One player: name, the change (green gain, red loss), the new total and
    the slot KDR. Only the colour changes inside a row and no reset ends it:
    the next row's first code sets the weight again."""
    kdr = f"{float(stats['kdr']):.2f}" if "kdr" in stats else "-"
    arrow = "🌲" if delta > 0 else "🔻"
    return (
        f"\u001b[{1 if bold else 0};37m{pad_display_width(name, 16)} "
        f"\u001b[3{2 if delta > 0 else 1}m{arrow} {abs(delta):<4}"
        f"\u001b[37m {now:>6} {kdr:>5}\n"
    )


def _clamp_field(chunk: str) -> str:
    """Cut a field to the embed limit by display width, marking the cut."""
    if discord_len(chunk) <= _FIELD_MAX:
        return chunk
    budget = _FIELD_MAX - discord_len(_TRUNCATED)
    trimmed, width = "", 0
    for ch in chunk:
        ch_w = discord_len(ch)
        if width + ch_w > budget:
            break
        trimmed += ch
        width += ch_w
    return trimmed + _TRUNCATED


def _points_fields(changes: List[Tuple[str, Tuple[int, int]]], old_snap: dict, new_snap: dict,
                   slot_stats: Dict[str, Dict[str, float]]) -> List[str]:
    """The change list as ansi code blocks of at most one embed field each.
    Every block repeats the header, so a long list still reads."""
    top = _top_kdr([uid for uid, _ in changes], slot_stats)
    chunks, buf = [], _POINTS_HEADER
    for uid, (delta, now) in changes:
        name = (new_snap["members"].get(uid, {}).get("nick")
                or old_snap["members"].get(uid, {}).get("nick") or uid)
        line = _points_row(name, delta, now, slot_stats.get(uid, {}), uid in top)
        # Escape codes count against the field cap.
        if discord_len(buf) + discord_len(line) + 3 > _FIELD_MAX:
            chunks.append(buf + "```")
            buf = _POINTS_HEADER + line
        else:
            buf += line
    chunks.append(buf + "```")
    return [_clamp_field(c) for c in chunks]


def _chart(new_total: int, old_total: int) -> str:
    if new_total > old_total:
        return "📈"
    if new_total < old_total:
        return "📉"
    return "ᓚᘏᗢ"


async def _session_record(squadron_name: str) -> Tuple[int, int]:
    """The squadron's wins and losses this session. wl.db stores the short
    name of the replay, while prefs give the long name."""
    lookup = squadron_name
    try:
        clan = await resolve_clan(long=squadron_name)
        if clan and clan.get("short_name") and clan["long_name"] != "<unresolved>":
            lookup = clan["short_name"]
    except Exception as e:
        logging.warning("(POINTS) Could not resolve short name for WL lookup: %s", e)
    standings = get_standings([lookup]).get(lookup, {})
    return standings.get("wins", 0), standings.get("losses", 0)


def _placement_line(lang: str, squadron_name: str, old: Optional[int], new: Optional[int]) -> str:
    """A line when the leaderboard place changed, else nothing."""
    if old is None or new is None or old == new:
        return ""
    key = "autolog.placement_rose" if new < old else "autolog.placement_fell"
    return t(lang, key, squadron=esc(squadron_name), old_place=ordinal(old, lang), new_place=ordinal(new, lang))


async def _points_channel(bot, guild_id: int, raw_chan: Any, pref_key: str):
    """The channel a points subscription names; a bad or deleted one is unsubscribed."""
    unsubscribe = lambda: remove_guild_pref_notification(guild_id, pref_key, "Points")  # noqa: E731
    channel_id = parse_channel_id(str(raw_chan))
    if channel_id is None:
        logging.error("(POINTS) Invalid channel ID '%s' for guild %s", raw_chan, guild_id)
        await unsubscribe()
        return None
    channel = await _get_channel(bot, channel_id, unsubscribe)
    if not channel:
        logging.error("(POINTS) Channel %s not found in guild %s", channel_id, guild_id)
        return None
    if not isinstance(channel, (TextChannel, Thread)):
        logging.error("(POINTS) Channel %s in guild %s is not a sendable channel (type=%s)",
                      channel_id, guild_id, type(channel).__name__)
        return None
    return channel


async def _post_points_update(squadron_name: str, region: str, old_snap: dict, new_snap: dict,
                              changes: dict, channels: list[tuple[int, str, str]]) -> None:
    bot = get_bot()
    old_total, new_total = old_snap["total_points"], new_snap["total_points"]
    # Biggest new totals first.
    ordered = sorted(changes.items(), key=lambda kv: kv[1][1], reverse=True)
    slot_stats = await _load_points_alarm_player_slot_stats([uid for uid, _ in ordered], region)
    fields = _points_fields(ordered, old_snap, new_snap, slot_stats)
    chart = _chart(new_total, old_total)
    wins, losses = await _session_record(squadron_name)

    for guild_id, raw_chan, pref_key in channels:
        channel = await _points_channel(bot, guild_id, raw_chan, pref_key)
        if channel is None:
            continue
        lang = lang_from_features(await load_features(guild_id))
        wl_line = (t(lang, "autolog.wl_line", squadron=esc(squadron_name), wins=wins, losses=losses)
                   if (wins or losses) else "")
        placement = _placement_line(lang, squadron_name, old_snap.get("placement"), new_snap.get("placement"))
        embed = discord.Embed(
            title=t(lang, "autolog.points_update_title", squadron=esc(squadron_name), region=region),
            description=t(lang, "autolog.points_update_desc", old_total=old_total, new_total=new_total,
                          chart=chart, wl_line=wl_line, placement_line=placement),
            color=discord.Color.blue(),
        )
        for field in fields:
            embed.add_field(name=" ", value=field, inline=False)
        embed.set_footer(text=DEFAULT_FOOTER_CAT)
        try:
            await channel.send(embed=embed)
        except Exception as e:
            logging.error("(POINTS) Error sending update: %s", e)


async def _process_squadron_points(
    squadron_name: str,
    region: str,
    opposite_region: str,
    channels: list[tuple[int, str, str]],
) -> None:
    """Post one squadron's change since the other region's session to every
    channel that follows it (one game API call however many guilds do), then
    keep the new snapshot for the next session."""
    old_snap = await load_snapshot(squadron_name, opposite_region)
    new_snap = await take_snapshot(squadron_name, region)
    if not new_snap or not new_snap.get("members"):
        return
    if old_snap is None:  # first run for this squadron
        await save_snapshot(new_snap, squadron_name, region)
        return

    changes, _old_total = compare_points(old_snap, new_snap)
    if changes:
        await _post_points_update(squadron_name, region, old_snap, new_snap, changes, channels)
    await save_snapshot(new_snap, squadron_name, region)


async def _points_subscriptions(bot) -> dict[str, list[tuple[int, str, str]]]:
    """Squadron long name -> [(guild id, channel, prefs key)] for enabled points updates."""
    subscriptions: dict[str, list[tuple[int, str, str]]] = {}
    blacklist = blacklisted_guilds()
    for guild in bot.guilds:
        if guild.id in blacklist:
            continue
        prefs = await _guild_prefs(guild.id, "POINTS")
        if prefs is None:
            continue
        enabled = set(enabled_pref_keys_for(prefs, "Points"))
        for pref_key, entry in prefs.items():
            if (not isinstance(entry, dict) or "Points" not in entry or not _is_squadron_key(pref_key)
                    or pref_key not in enabled):
                continue
            name = await _current_long_name(pref_key, entry)
            subscriptions.setdefault(name, []).append((guild.id, entry["Points"], pref_key))
    return subscriptions


async def execute_points_alarm_task(region: str):
    """After a region's session: clean old files, then post each followed
    squadron's points change once to all its channels, then clear the
    session W/L record (the posts show it, so it goes last)."""
    bot = get_bot()
    for result in await asyncio.gather(cleanup_replays(), cleanup_masterLog(), cleanup_comps(),
                                       return_exceptions=True):
        if isinstance(result, Exception):
            logging.error(f"[TASK] cleanup sub-task failed: {result}")

    subscriptions = await _points_subscriptions(bot)
    if subscriptions:
        # The placement in each snapshot comes from squadrons_data. The hourly
        # refresh runs at a minute set by the bot start time, so without this
        # the board can be from before the session ended and point the wrong way.
        try:
            await save_squadrons_to_db(1000)
        except Exception as e:
            logging.error("(POINTS) Leaderboard refresh before the alarm failed: %s", e)

        opposite_region = "EU" if region == "NA" else "NA"
        results = await asyncio.gather(
            *[_process_squadron_points(name, region, opposite_region, channels)
              for name, channels in subscriptions.items()],
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                logging.error(f"[TASK] points alarm sub-task failed: {result}")

    await cleanup_WL()


# ============================================================================
# THE JOIN/LEAVE ALARM
# ============================================================================

def _plain_channel_id(raw: Any) -> Optional[int]:
    """A channel id stored as digits or <#digits>; anything else (a disabled
    route included) is None."""
    try:
        return int(raw.strip("<#>"))
    except (AttributeError, ValueError):
        return None


async def _leave_subscriptions(bot) -> dict[str, list[tuple[int, int]]]:
    """Squadron long name -> [(guild id, channel id)]. The Leave channel and,
    for older setups, the Points channel: both when both are set."""
    subscriptions: dict[str, list[tuple[int, int]]] = {}
    for guild in bot.guilds:
        prefs = await _guild_prefs(guild.id, "LEAVE")
        if prefs is None:
            continue
        for pref_key, entry in prefs.items():
            if not isinstance(entry, dict) or not _is_squadron_key(pref_key):
                continue
            routes = [entry.get("Leave"), entry.get("Points")]
            if not any(routes):
                continue
            name = await _current_long_name(pref_key, entry)
            for raw in routes:
                channel_id = _plain_channel_id(raw) if raw else None
                if channel_id is None:
                    continue
                targets = subscriptions.setdefault(name, [])
                if (guild.id, channel_id) not in targets:
                    targets.append((guild.id, channel_id))
    return subscriptions


async def _earlier_squadrons(uid: str) -> List[Tuple[str, int]]:
    """[(short name, peak points)] of the squadrons a player was in, highest first.

    game_cache holds every member's points after each game, keyed by the game
    and the clan. The roster rows add the squadron the player just left, which
    the hourly sync has not dropped yet.
    """
    peaks: dict[int, int] = {}
    names: dict[int, str] = {}
    try:
        async with aiosqlite.connect(f"file:{SQ_BATTLES_DB_PATH}?mode=ro", uri=True, timeout=30.0) as db:
            games = await db.execute_fetchall(
                "SELECT session_id, clan_id, MAX(squadron_name) FROM player_games_hist "
                "WHERE UID = ? AND clan_id IS NOT NULL GROUP BY session_id, clan_id",
                (uid,),
            )
        for _, clan_id, short in games:
            names.setdefault(clan_id, short)
        if games:
            played = {(sid, clan_id) for sid, clan_id, _ in games}
            sids = sorted({sid for sid, _ in played})
            async with aiosqlite.connect(f"file:{POINTS_DB_PATH}?mode=ro", uri=True, timeout=30.0) as db:
                for k in range(0, len(sids), 500):
                    chunk = sids[k:k + 500]
                    rows = await db.execute_fetchall(
                        "SELECT game_id, clan_id, updated_json FROM game_cache "
                        f"WHERE game_id IN ({','.join('?' * len(chunk))})",
                        chunk,
                    )
                    for game_id, clan_id, updated_json in rows:
                        if (game_id, clan_id) not in played:
                            continue
                        pts = decompress_json(updated_json).get(uid)
                        if pts is not None:
                            peaks[clan_id] = max(peaks.get(clan_id, 0), int(pts))
        async with aiosqlite.connect(f"file:{SQUADRONS_DB_PATH}?mode=ro", uri=True, timeout=30.0) as db:
            for clan_id, pts in await db.execute_fetchall(
                "SELECT clan_id, points FROM squadron_members WHERE uid = ?", (uid,)
            ):
                peaks[clan_id] = max(peaks.get(clan_id, 0), int(pts or 0))
            if peaks:
                for clan_id, short in await db.execute_fetchall(
                    "SELECT clan_id, short_name FROM squadrons_data "
                    f"WHERE clan_id IN ({','.join('?' * len(peaks))})",
                    list(peaks),
                ):
                    if short:
                        names[clan_id] = short
    except Exception as e:
        logging.error("(LEAVE) Squadron history lookup failed for %s: %s", uid, e)
    return sorted(((names.get(clan_id, str(clan_id)), pts) for clan_id, pts in peaks.items() if pts > 0),
                  key=lambda item: item[1], reverse=True)


async def _member_events(old_snap: dict, new_snap: dict) -> list:
    """(uid, nick, old points or None for a join, report count, earlier
    squadrons) per leaver who had points and per joiner. A joiner starts on
    zero points."""
    old_members, new_members = old_snap.get("members", {}), new_snap.get("members", {})
    events = []
    for uid, info in old_members.items():
        if uid not in new_members and info.get("points", 0) > 0:
            events.append((uid, info.get("nick", uid), info.get("points", 0), await count_reports_for_uid(uid), []))
    for uid in new_members:
        if uid not in old_members:
            nick = new_members.get(uid, {}).get("nick", uid)
            history = await _earlier_squadrons(uid)
            events.append((uid, nick, None, await count_reports_for_uid(uid), history))
    return events


def _member_embed(lang: str, squadron_name: str, event) -> discord.Embed:
    uid, nick, old_pts, report_count, history = event
    report_line = t(lang, "autolog.report_count_line", count=report_count, uid=uid) if report_count else ""
    if old_pts is not None:
        embed = discord.Embed(
            title=t(lang, "autolog.leave_title", squadron=esc(squadron_name)),
            description=t(lang, "autolog.leave_desc", nick=esc(nick), uid=uid, points=old_pts) + report_line,
            color=discord.Color.red(),
        )
    else:
        embed = discord.Embed(
            title=t(lang, "autolog.join_title", squadron=esc(squadron_name)),
            description=t(lang, "autolog.join_desc", nick=esc(nick), uid=uid) + report_line,
            color=discord.Color.green(),
        )
        embed.add_field(
            name=t(lang, "autolog.join_history_field"),
            value="\n".join(f"`{short.replace('`', '')}` {pts:,}" for short, pts in history[:10])
            or t(lang, "autolog.join_no_history"),
            inline=False,
        )
    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    return embed


async def execute_leave_alarm_task():
    """Post who joined and who left each followed squadron since the last run,
    then keep the new rosters. A squadron's first run only records its roster."""
    bot = get_bot()
    subscriptions = await _leave_subscriptions(bot)
    if not subscriptions:
        return

    api_slots = asyncio.Semaphore(5)

    async def snapshots(name):
        async with api_slots:
            return name, await load_snapshot(name, "GLOBAL"), await take_snapshot(name, "GLOBAL")

    notifications = []  # (channel, embed)
    to_save = []
    for result in await asyncio.gather(*[snapshots(name) for name in subscriptions], return_exceptions=True):
        if isinstance(result, BaseException):
            logging.error(f"(LEAVE) Error fetching snapshot: {result}")
            continue
        name, old_snap, new_snap = result
        if not new_snap or not new_snap.get("members"):
            continue
        if old_snap and old_snap.get("members"):
            for event in await _member_events(old_snap, new_snap):
                for guild_id, channel_id in subscriptions[name]:
                    channel = await _get_channel(bot, channel_id)
                    if not channel:
                        logging.error("(LEAVE) Channel %s not found in guild %s", channel_id, guild_id)
                        continue
                    lang = lang_from_features(await load_features(guild_id))
                    notifications.append((channel, _member_embed(lang, name, event)))
        to_save.append((name, new_snap))

    send_slots = asyncio.Semaphore(10)

    async def send(channel, embed):
        async with send_slots:
            try:
                await channel.send(embed=embed)
            except Exception as e:
                logging.error("(LEAVE) Error sending leave notice: %s", e)

    await asyncio.gather(*[send(channel, embed) for channel, embed in notifications])
    for name, new_snap in to_save:
        await save_snapshot(new_snap, name, "GLOBAL")


# ---------------------------------------------------------------------------
# The leaderboard alarm: refresh squadrons.db, then post the top-30 squadrons,
# with the change since the previous snapshot, to every server with a
# leaderboard channel.
# ---------------------------------------------------------------------------

async def _leaderboard_rows() -> Optional[list]:
    try:
        async with aiosqlite.connect(SQUADRONS_DB_PATH, timeout=30.0) as db:
            await db.execute("PRAGMA busy_timeout=30000;")
            async with db.execute("""
                SELECT clan_id, position, short_name, tag_name, wins, battles,
                       a_kills, g_kills, deaths, playtime, clanrating, members
                FROM squadrons_data
                WHERE position IS NOT NULL AND position < 50
                ORDER BY position ASC
            """) as cursor:
                return list(await cursor.fetchall())
    except Exception as e:
        logging.error(f"(LDB) Fatal error loading squadrons from DB: {e}")
        return None


def _leaderboard_entry(row) -> Tuple[str, Dict[str, Any]]:
    clan_id, position, short_name, tag_name, wins, battles, a_kills, g_kills, deaths, playtime, rating, members = row
    wins, battles, deaths = wins or 0, battles or 0, deaths or 0
    a_kills, g_kills = a_kills or 0, g_kills or 0
    total_kills = a_kills + g_kills
    return str(clan_id), {
        "position": position,
        "short_name": short_name,
        "tag_name": tag_name,
        "wins": wins,
        "battles": battles,
        "a_kills": a_kills,
        "g_kills": g_kills,
        "deaths": deaths,
        "playtime": playtime or 0,
        "clanrating": rating or 0,
        "members": members or 0,
        "win_rate": (wins / battles * 100) if battles > 0 else 0.0,
        "total_kills": total_kills,
        "kd_ratio": (total_kills / deaths) if deaths > 0 else 0.0,
    }


async def _previous_leaderboard(clan_ids) -> Dict[str, Dict[str, Any]]:
    previous = {}
    for clan_id in clan_ids:
        path = LEADERBOARDS_DIR / f"{clan_id}.json"
        if not path.exists():
            continue
        try:
            async with aiofiles.open(path, "r", encoding="utf-8") as fp:
                previous[clan_id] = json.loads(await fp.read())
        except Exception as e:
            logging.error(f"(LDB) Error loading previous data for clan {clan_id}: {e}")
    return previous


def _add_session_stats(current: Dict[str, Dict[str, Any]], previous: Dict[str, Dict[str, Any]]) -> None:
    """K/D and win rate over the games since the previous post (None without one)."""
    for clan_id, data in current.items():
        prev = previous.get(clan_id, {})
        data["session_kd"] = data["session_wr"] = None
        if not prev:
            continue
        kills = data["total_kills"] - prev.get("total_kills", 0)
        deaths = data["deaths"] - prev.get("deaths", 0)
        data["session_kd"] = (kills / deaths) if deaths > 0 else None
        wins = data["wins"] - prev.get("wins", 0)
        battles = data["battles"] - prev.get("battles", 0)
        data["session_wr"] = (wins / battles * 100) if battles > 0 else None


def _change(current, previous, precision=0, suffix="", show_diff=True) -> str:
    """"(🌲 n)" or "(🔻 n)" for a rise or fall: the difference, or with
    show_diff=False the current value. No earlier value: nothing."""
    if previous is None or current == previous:
        return ""
    shown = abs(current - previous) if show_diff else current
    text = f"{shown:.{precision}f}" if isinstance(current, float) else f"{shown}"
    return f"(🌲 {text}{suffix})" if current > previous else f"(🔻 {text}{suffix})"


def _position_change(data: dict, prev: dict, by_position: dict) -> Tuple[str, str]:
    """The place change ("🆕" when new) and the points to the place above."""
    if prev:
        moved = prev.get("position", 999) - data["position"]
        indicator = f"(🌲 {moved})" if moved > 0 else f"(🔻 {abs(moved)})" if moved < 0 else ""
    else:
        indicator = "🆕"
    ahead = by_position.get(data["position"] - 1) if data["position"] > 0 else None
    details = f"({ahead['clanrating'] - data['clanrating']:,} Behind)" if ahead else ""
    return indicator, details


def _leaderboard_embed(clans, by_position, previous, title: str, description: str, lang: str) -> discord.Embed:
    embed = discord.Embed(title=title, description=description, color=discord.Color.gold())
    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    for clan_id, data in clans:
        prev = previous.get(clan_id, {})
        position, details = _position_change(data, prev, by_position)
        # Win rate and K/D compare this session with the overall figure.
        session_wr, session_kd = data.get("session_wr"), data.get("session_kd")
        wr_change = (_change(session_wr, data["win_rate"], precision=1, suffix="%", show_diff=False)
                     if session_wr is not None else "")
        kd_change = (_change(session_kd, data["kd_ratio"], precision=2, show_diff=False)
                     if session_kd is not None else "")
        name = f"**#{data['position'] + 1} {esc(data['short_name'])} {position}\n{details}**"
        value = (
            f"**{t(lang, 'common.rating_field')}:** {data['clanrating']:,} {_change(data['clanrating'], prev.get('clanrating'))}\n"
            f"**{t(lang, 'common.battles_field')}:** {data['battles']:,} {_change(data['battles'], prev.get('battles'))}\n"
            f"**{t(lang, 'common.wins_field')}:** {data['wins']:,} {_change(data['wins'], prev.get('wins'))}\n"
            f"**WR:** {data['win_rate']:.1f}% {wr_change}\n"
            f"**{t(lang, 'common.kills_field')}:** {data['total_kills']:,} {_change(data['total_kills'], prev.get('total_kills'))}\n"
            f"**{t(lang, 'common.deaths_field')}:** {data['deaths']:,} {_change(data['deaths'], prev.get('deaths'))}\n"
            f"**{t(lang, 'common.kd_field')}:** {data['kd_ratio']:.2f} {kd_change}\n"
            f"**{t(lang, 'common.members_field')}:** {data['members']} {_change(data['members'], prev.get('members'))}"
            "​"
        )
        embed.add_field(name=name, value=value, inline=True)
    return embed


async def _leaderboard_channel(bot, guild, prefs: dict):
    """The first usable Leaderboard channel in a guild's prefs; bad and
    deleted ones are removed on the way."""
    # A copy: removing a route can drop its entry from prefs.
    for pref_key, entry in list(prefs.items()):
        if not (isinstance(entry, dict) and "Leaderboard" in entry) or is_route_disabled(entry["Leaderboard"]):
            continue
        unsubscribe = lambda key=pref_key: remove_guild_pref_notification(  # noqa: E731
            guild.id, key, "Leaderboard", preferences=prefs)
        channel_id = parse_channel_id(str(entry["Leaderboard"]))
        if channel_id is None:
            logging.warning(f"(LDB) Invalid channel ID '{entry['Leaderboard']}' for {pref_key} in {guild.name}")
            await unsubscribe()
            continue
        channel = bot.get_channel(channel_id)
        if channel is not None:
            return channel
        try:
            return await bot.fetch_channel(channel_id)
        except discord.NotFound:
            logging.warning(f"(LDB) Removing stale Leaderboard channel {channel_id} for {pref_key} in {guild.name}")
            await unsubscribe()
        except discord.Forbidden:
            pass
    return None


async def execute_ldb_alarm_task():
    """Refresh squadrons.db, then post the top 30 squadrons with their change
    since the last post (places 1-15 and 16-30 in two embeds) to every guild
    with a leaderboard channel, and keep this board for the next comparison."""
    bot = get_bot()
    try:
        # Must be the full 1000: the refresh zeroes every rating first, so a
        # smaller count de-ranks the rest of the board until the next hourly run.
        await execute_update_squadrons_db_task(count=1000)
    except Exception as e:
        logging.error(f"(LDB) Error refreshing squadrons.db: {e}")

    rows = await _leaderboard_rows()
    if rows is None:
        return
    if not rows:
        logging.warning("(LDB) No squadron data available; skipping")
        return

    current = dict(_leaderboard_entry(row) for row in rows)
    LEADERBOARDS_DIR.mkdir(parents=True, exist_ok=True)
    previous = await _previous_leaderboard(current)
    _add_session_stats(current, previous)

    now = int(datetime.now(timezone.utc).timestamp())
    ordered = sorted(current.items(), key=lambda x: x[1]["position"])
    by_position = {data["position"]: data for _, data in ordered}
    top15 = [(cid, data) for cid, data in ordered if data["position"] < 15]
    next15 = [(cid, data) for cid, data in ordered if 15 <= data["position"] < 30]

    for guild in bot.guilds:
        prefs = await _guild_prefs(guild.id, "LDB")
        if prefs is None:
            continue
        channel = await _leaderboard_channel(bot, guild, prefs)
        if channel is None:
            continue
        lang = lang_from_features(await load_features(guild.id))
        title = t(lang, "leaderboard_alarm.title")
        embeds = []
        if top15:
            embeds.append(_leaderboard_embed(top15, by_position, previous, title,
                                             t(lang, "leaderboard_alarm.top15_desc", timestamp=now), lang))
        if next15:
            embeds.append(_leaderboard_embed(next15, by_position, previous, title,
                                             t(lang, "leaderboard_alarm.top30_desc"), lang))
        try:
            for embed in embeds:
                await channel.send(embed=embed)
        except Exception as e:
            logging.error(f"(LDB) Failed to send embeds to guild {guild.name}: {e}")

    for clan_id, data in current.items():
        try:
            async with aiofiles.open(LEADERBOARDS_DIR / f"{clan_id}.json", "w", encoding="utf-8") as fp:
                await fp.write(json.dumps(data, indent=2))
        except Exception as e:
            logging.error(f"(LDB) Error saving data for clan {clan_id}: {e}")


# ---------------------------------------------------------------------------
# The Weekly BR report: once per BR window, post each subscribed server its
# squadron's report or the top squadrons, and remember that the window fired.
# ---------------------------------------------------------------------------

# Marks the last BR window reported, so each window is reported once.
WEEKLY_BR_MARKER_PATH = WEEKLY_BR_DIR / "last_fired.json"


# ============================================================================
# WEEKLY BR REPORT
# ============================================================================


async def _load_squadron_name_lookup() -> Dict[str, Dict[str, Any]]:
    """Build a name->squadron_data map keyed by long_name, tag_name, short_name.

    Used to resolve `squadron_name` strings from player_games_hist back to the
    canonical (clan_id, tag_name, long_name, short_name) for display.
    """
    out: Dict[str, Dict[str, Any]] = {}
    try:
        async with aiosqlite.connect(
            f"file:{SQUADRONS_DB_PATH}?mode=ro", uri=True, timeout=30.0
        ) as db:
            await db.execute("PRAGMA busy_timeout=30000;")
            async with db.execute(
                "SELECT clan_id, long_name, tag_name, short_name FROM squadrons_data"
            ) as cur:
                async for clan_id, long_name, tag_name, short_name in cur:
                    info = {
                        "clan_id": int(clan_id) if clan_id is not None else None,
                        "long_name": str(long_name or ""),
                        "tag_name": str(tag_name or ""),
                        "short_name": str(short_name or ""),
                    }
                    for n in (long_name, tag_name, short_name):
                        if n:
                            out.setdefault(str(n), info)
    except Exception as e:
        logging.error("(WBR) Failed to load squadron name lookup: %s", e)
    return out


def _br_window_already_fired(window_start: int) -> bool:
    """Idempotency: returns True if the marker file already records this window."""
    try:
        if not WEEKLY_BR_MARKER_PATH.exists():
            return False
        with open(WEEKLY_BR_MARKER_PATH, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        return int(data.get("br_window_start") or 0) == int(window_start)
    except Exception:
        return False


def _mark_br_window_fired(window: Dict[str, Any]) -> None:
    try:
        payload = {
            "br_window_start": int(window["start"]),
            "br_window_end": int(window["end"]),
            "max_br": float(window["max_br"]),
            "fired_at": int(T.time()),
        }
        WEEKLY_BR_MARKER_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(WEEKLY_BR_MARKER_PATH, "w", encoding="utf-8") as fp:
            json.dump(payload, fp)
    except Exception as e:
        logging.error("(WBR) Failed to write marker: %s", e)


def _strip_tag_decoration(tag: str) -> str:
    """Strip the decorative glyph chars surrounding a WT squadron tag.

    Tags in WT often appear as `┤CLAN├` or `[CLAN]` -- one decoration char on
    each side. Slice both off only if neither end is alphanumeric, so plain
    short tags like `ABC` are left alone.
    """
    if len(tag) >= 3 and not tag[0].isalnum() and not tag[-1].isalnum():
        return tag[1:-1]
    return tag


_TROPHY = "\U0001F3C6"


def _format_player_line_short(
    rank: int, nick: str, score: float, games: int, is_top: bool
) -> str:
    """Render one player row in the wildcard roster.

    Bold-rank prefix (`**1.**`) dodges Discord's ordered-list detection so
    items 2-5 don't render as continuation lines under item 1.
    """
    safe_nick = discord.utils.escape_markdown(nick)
    line = f"**{rank}.** {safe_nick} • {score:.2f} • {games}g"
    if is_top:
        line += f" {_TROPHY}"
    return line


def _format_player_line_full(
    rank: int, nick: str, score: float, games: int, kdr: float, is_top: bool
) -> str:
    """Render one player row in the per-squadron roster (top-15 listing)."""
    safe_nick = discord.utils.escape_markdown(nick)
    line = f"**{rank}.** {safe_nick} • {score:.2f} • {games}g • K/D {kdr:.2f}"
    if is_top:
        line += f" {_TROPHY}"
    return line


def _build_wildcard_embeds(
    window: Dict[str, Any],
    payload: List[Dict[str, Any]],
    name_lookup: Dict[str, Dict[str, Any]],
    lang: str,
) -> List[discord.Embed]:
    """Build the two wildcard-mode embeds (ranks 1-10, 11-20)."""
    color = discord.Color(br_color_int(float(window["max_br"])))
    title = t(lang, "weekly_br.title_wildcard", br=window["max_br"])
    window_line = t(
        lang,
        "weekly_br.window_label",
        start=f"<t:{int(window['start'])}:D>",
        end=f"<t:{int(window['end'])}:D>",
    )

    # The highest-scoring person for the entire week -- single trophy on the
    # top-scoring player across all squadrons in the payload.
    top_uid: Optional[str] = None
    top_score = -1.0
    for sq in payload:
        for p in sq.get("top_players") or []:
            score = float(p.get("score") or 0.0)
            if score > top_score:
                top_score = score
                top_uid = str(p.get("uid") or "")

    def _format_squadron_field(rank: int, sq: Dict[str, Any]) -> tuple[str, str]:
        sq_name = str(sq.get("squadron_name") or "")
        info = name_lookup.get(sq_name) or {}
        raw_tag = info.get("tag_name") or info.get("short_name") or sq_name
        tag = _strip_tag_decoration(raw_tag)
        long_name = info.get("long_name") or sq_name
        score = float(sq.get("score") or 0.0)
        games = int(sq.get("games") or 0)
        kdr = float(sq.get("kdr") or 0.0)
        wr = float(sq.get("win_rate") or 0.0)

        safe_tag = discord.utils.escape_markdown(tag)
        safe_long = discord.utils.escape_markdown(long_name)
        field_name = f"{rank}. [{safe_tag}] {safe_long} - {score:.2f}"

        stats_line = t(
            lang,
            "weekly_br.squadron_stats_line",
            games=games,
            kdr=f"{kdr:.2f}",
            wr=f"{wr:.0f}",
        )

        roster = sq.get("top_players") or []
        roster_lines: List[str] = []
        for i, p in enumerate(roster, start=1):
            nick = str(p.get("nick") or "?")
            p_score = float(p.get("score") or 0.0)
            p_games = int(p.get("games") or 0)
            is_top = top_uid is not None and str(p.get("uid") or "") == top_uid
            roster_lines.append(
                _format_player_line_short(i, nick, p_score, p_games, is_top)
            )

        if roster_lines:
            value = stats_line + "\n" + "\n".join(roster_lines)
        else:
            value = stats_line
        return field_name, value

    half_n = (len(payload) + 1) // 2  # split point (eg. 20 -> 10)
    first, second = payload[:half_n], payload[half_n:]
    embeds: List[discord.Embed] = []

    if first:
        e1 = discord.Embed(
            title=title,
            description=window_line + "\n" + t(
                lang,
                "weekly_br.wildcard_desc_first",
                count=len(payload),
                low=1,
                high=len(first),
            ),
            color=color,
        )
        for i, sq in enumerate(first, start=1):
            name, value = _format_squadron_field(i, sq)
            e1.add_field(name=name, value=value, inline=False)
        e1.set_footer(text=DEFAULT_FOOTER_CAT)
        embeds.append(e1)

    if second:
        e2 = discord.Embed(
            title=title,
            description=t(
                lang,
                "weekly_br.wildcard_desc_second",
                count=len(payload),
                low=len(first) + 1,
                high=len(payload),
            ),
            color=color,
        )
        for i, sq in enumerate(second, start=len(first) + 1):
            name, value = _format_squadron_field(i, sq)
            e2.add_field(name=name, value=value, inline=False)
        e2.set_footer(text=DEFAULT_FOOTER_CAT)
        embeds.append(e2)

    return embeds


def _build_squadron_embed(
    window: Dict[str, Any],
    sq_info: Dict[str, Any],
    sq_row: Optional[Dict[str, Any]],
    roster: List[Dict[str, Any]],
    lang: str,
) -> discord.Embed:
    """Build the per-squadron embed (top-K players for one squadron)."""
    color = discord.Color(br_color_int(float(window["max_br"])))
    raw_tag = sq_info.get("tag_name") or sq_info.get("short_name") or "?"
    tag = _strip_tag_decoration(raw_tag)
    long_name = sq_info.get("long_name") or sq_info.get("short_name") or "?"

    safe_tag = discord.utils.escape_markdown(tag)
    safe_long = discord.utils.escape_markdown(long_name)

    title = t(
        lang,
        "weekly_br.title_squadron",
        tag=safe_tag,
        long=safe_long,
        br=window["max_br"],
    )
    window_line = t(
        lang,
        "weekly_br.window_label",
        start=f"<t:{int(window['start'])}:D>",
        end=f"<t:{int(window['end'])}:D>",
    )

    if sq_row is None and not roster:
        embed = discord.Embed(
            title=title,
            description=window_line + "\n\n" + t(lang, "weekly_br.no_data", tag=safe_tag),
            color=color,
        )
        embed.set_footer(text=DEFAULT_FOOTER_CAT)
        return embed

    if sq_row is not None:
        sq_score = float(sq_row.get("score") or 0.0)
        sq_games = int(sq_row.get("games") or 0)
        sq_kdr = float(sq_row.get("kdr") or 0.0)
        sq_wr = float(sq_row.get("win_rate") or 0.0)
        header = t(
            lang,
            "weekly_br.squadron_header_line",
            score=f"{sq_score:.2f}",
            games=sq_games,
            kdr=f"{sq_kdr:.2f}",
            wr=f"{sq_wr:.0f}",
        )
    else:
        header = t(lang, "weekly_br.squadron_header_no_aggregate")

    parts = [window_line, header]

    roster_lines: List[str] = []
    for i, p in enumerate(roster, start=1):
        nick = str(p.get("nick") or "?")
        p_score = float(p.get("score") or 0.0)
        p_games = int(p.get("games") or 0)
        p_kdr = float(p.get("kdr") or 0.0)
        roster_lines.append(
            _format_player_line_full(i, nick, p_score, p_games, p_kdr, is_top=(i == 1))
        )

    if roster_lines:
        parts.append("")  # blank line before roster
        parts.append("\n".join(roster_lines))

    embed = discord.Embed(title=title, description="\n".join(parts), color=color)
    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    return embed


async def _weekly_br_routes(guild, prefs: dict):
    """(wildcard channel id, its prefs key, [(channel id, prefs key, squadron
    names)]) for a guild; invalid channels are removed on the way."""
    wildcard: Tuple[Optional[int], Optional[str]] = (None, None)
    squadrons: List[Tuple[int, str, Dict[str, Any]]] = []
    for pref_key, entry in prefs.items():
        if not isinstance(entry, dict) or not entry.get("WeeklyBR") or is_route_disabled(entry["WeeklyBR"]):
            continue
        channel_id = parse_channel_id(str(entry["WeeklyBR"]))
        if channel_id is None:
            logging.warning("(WBR) Invalid channel '%s' for key %s in %s", entry["WeeklyBR"], pref_key, guild.name)
            await remove_guild_pref_notification(guild.id, pref_key, "WeeklyBR", preferences=prefs)
            continue
        if pref_key.lower() in WILDCARD_KEYS:
            wildcard = (channel_id, pref_key)
            continue
        resolved = await resolve_pref_key(pref_key, entry) or {}
        squadrons.append((channel_id, pref_key, {
            "long_name": str(resolved.get("long_name") or entry.get("Long") or ""),
            "tag_name": str(resolved.get("tag_name") or ""),
            "short_name": str(resolved.get("short_name") or entry.get("Short") or ""),
            "clan_id": resolved.get("clan_id"),
        }))
    return wildcard[0], wildcard[1], squadrons


async def _send_weekly_br(bot, guild, prefs: dict, channel_id: int, pref_key: str, kind: str, build) -> bool:
    """Send one report (`build()` gives the send kwargs, or None for nothing);
    a channel Discord says is gone is unsubscribed. True when it went out."""
    unsubscribe = lambda: remove_guild_pref_notification(  # noqa: E731
        guild.id, pref_key, "WeeklyBR", preferences=prefs)
    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except discord.NotFound:
            await unsubscribe()
        except discord.Forbidden:
            pass
    if channel is None:
        logging.warning("(WBR) %s channel %s missing in guild %s", kind, channel_id, guild.name)
        return False
    if not isinstance(channel, (TextChannel, Thread)):
        logging.warning("(WBR) %s channel %s is not text-capable in guild %s", kind, channel_id, guild.name)
        return False
    try:
        kwargs = build()
        if not kwargs:
            return False
        await channel.send(**kwargs)
        return True
    except discord.Forbidden:
        logging.warning("(WBR) Forbidden sending %s report to %s in %s", kind.lower(), channel_id, guild.name)
    except discord.NotFound:
        await unsubscribe()
        logging.warning("(WBR) %s channel %s not found in %s", kind, channel_id, guild.name)
    except Exception as e:
        logging.error("(WBR) %s send failed in %s: %s", kind, guild.name, e)
    return False


async def execute_weekly_br_report_task(window: Dict[str, Any]) -> None:
    """Send the Weekly BR Report for a just-closed BR window to all subscribers.

    `window` is a SCHEDULE.json entry (max_br, start, end). A marker file makes
    it fire once per window. The scores are computed once and reused for every
    guild: the wildcard report (top 20 squadrons, top 5 players each) and each
    per-squadron report (its top 15 players). A guild may get both in one
    channel. A failed send skips only that channel.
    """
    bot = get_bot()
    start_ts, end_ts = int(window["start"]), int(window["end"])
    if _br_window_already_fired(start_ts):
        logging.info("(WBR) Skip — marker says window %s already fired", start_ts)
        return

    sq_map = await _wbr_squadron_scores(start_ts, end_ts)
    pl_map = await _wbr_player_scores(start_ts, end_ts)
    wildcard_payload = top_n_squadrons_with_top_k_players_from_maps(sq_map, pl_map, n=20, k=5)
    name_lookup = await _load_squadron_name_lookup()
    if not wildcard_payload:
        logging.warning("(WBR) No squadron activity in window %s..%s — skipping all sends", start_ts, end_ts)
        _mark_br_window_fired(window)
        return
    logging.info("(WBR) Window %.1f BR [%s..%s] — %d squadrons, %d players in cached maps",
                 float(window["max_br"]), start_ts, end_ts, len(sq_map), len(pl_map))

    sent_guilds = sent_channels = 0
    for guild in bot.guilds:
        prefs = await _guild_prefs(guild.id, "WBR")
        if not prefs:
            continue
        wildcard_id, wildcard_key, squadrons = await _weekly_br_routes(guild, prefs)
        if wildcard_id is None and not squadrons:
            continue
        lang = lang_from_features(await load_features(guild.id))

        sent = 0
        if wildcard_id is not None:
            def wildcard_report():
                embeds = _build_wildcard_embeds(window, wildcard_payload, name_lookup, lang)
                return {"embeds": embeds} if embeds else None
            sent += await _send_weekly_br(bot, guild, prefs, wildcard_id, wildcard_key, "Wildcard", wildcard_report)
        for channel_id, pref_key, sq_info in squadrons:
            def squadron_report(sq_info=sq_info):
                variants = [sq_info.get("long_name") or "", sq_info.get("tag_name") or "",
                            sq_info.get("short_name") or ""]
                sq_row, roster = squadron_report_for_variants_from_maps(sq_map, pl_map, variants, k=15)
                return {"embed": _build_squadron_embed(window, sq_info, sq_row, roster, lang)}
            sent += await _send_weekly_br(bot, guild, prefs, channel_id, pref_key, "Squadron", squadron_report)
        sent_channels += sent
        sent_guilds += bool(sent)

    logging.info("(WBR) Dispatched window %s..%s to %d guilds across %d channels",
                 start_ts, end_ts, sent_guilds, sent_channels)
    _mark_br_window_fired(window)
