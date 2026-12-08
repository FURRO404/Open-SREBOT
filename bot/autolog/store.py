"""Autolog storage: the player stats tables (player_games_hist and its rollups),
the comps and match summaries written per game, the track-free scoreboard copy
of each replay, and small file helpers shared by the other autolog modules."""
import asyncio
import gzip
import json
import logging
import re
import time as time_module
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiofiles
import aiosqlite

from bot.autolog.teams import translate_vehicles
from bot.config import (
    COMPS_DIR,
    SQ_BATTLES_DB_PATH,
    SQUADRONS_DB_PATH,
    SQUADRONS_JSON_PATH,
    STORAGE_DIR,
)
from bot.gamedata.data_parser import LangTableReader
from bot.storage import battles
from bot.storage.files import (
    compress_json,
    replay_data_path,
    scoreboard_data_path,
    to_scoreboard_data,
)

# Squadron-name → clan_id resolution cache used when persisting player_games_hist
# rows so each row carries a stable clan_id and survives a future squadron rename.
# Bounded TTL refresh — squadrons_data is the source of truth and renames are rare.
_PGH_CLAN_ID_CACHE: dict[str, int] = {}
_PGH_CLAN_ID_CACHE_AT: float = 0.0
_PGH_CLAN_ID_CACHE_TTL = 300.0


def _resolve_clan_id_for_pgh(short_or_long_name: str) -> Optional[int]:
    """Resolve a clan_id from short_name or long_name. Returns None on miss."""
    global _PGH_CLAN_ID_CACHE, _PGH_CLAN_ID_CACHE_AT
    import sqlite3 as _sqlite

    now = time_module.time()
    if now - _PGH_CLAN_ID_CACHE_AT > _PGH_CLAN_ID_CACHE_TTL:
        _PGH_CLAN_ID_CACHE = {}
        _PGH_CLAN_ID_CACHE_AT = now

    key = (short_or_long_name or "").lower()
    if not key or key == "unknown":
        return None
    if key in _PGH_CLAN_ID_CACHE:
        cached = _PGH_CLAN_ID_CACHE[key]
        return cached if cached >= 0 else None

    try:
        with _sqlite.connect(SQUADRONS_DB_PATH) as con:
            row = con.execute(
                "SELECT clan_id FROM squadrons_data "
                "WHERE LOWER(short_name) = ? OR LOWER(long_name) = ? LIMIT 1",
                (key, key),
            ).fetchone()
            cid = int(row[0]) if row and row[0] is not None else -1
    except Exception:
        cid = -1

    _PGH_CLAN_ID_CACHE[key] = cid
    return cid if cid >= 0 else None


# ============================================================================
# Module Level DB init 
# ============================================================================

_DB_INIT_LOCK = asyncio.Lock()
_DB_INITIALIZED = False

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS player_games_hist (
    UID TEXT NOT NULL,
    nick TEXT NOT NULL,
    squadron_name TEXT NOT NULL,
    squadron_tagged TEXT NOT NULL,
    session_id TEXT NOT NULL,
    vehicle TEXT,
    vehicle_internal TEXT,
    ground_kills INTEGER NOT NULL DEFAULT 0,
    air_kills INTEGER NOT NULL DEFAULT 0,
    assists INTEGER NOT NULL DEFAULT 0,
    captures INTEGER NOT NULL DEFAULT 0,
    deaths INTEGER NOT NULL DEFAULT 0,
    victor_bool TEXT NOT NULL DEFAULT 'Loss',
    endtime_unix INTEGER NOT NULL DEFAULT 0,
    clan_id INTEGER,
    UNIQUE (UID, session_id, vehicle_internal)
)
"""

# The bot owns every index on player_games_hist. idx_player_games_hist_session
# is gone: idx_player_games_hist_session_squadron starts with session_id.
INDEXES_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_player_games_hist_uid_time ON player_games_hist(UID, endtime_unix)",
    "CREATE INDEX IF NOT EXISTS idx_player_games_hist_squad_time ON player_games_hist(squadron_tagged, endtime_unix)",
    "CREATE INDEX IF NOT EXISTS idx_player_games_hist_squadron_name ON player_games_hist(squadron_name, endtime_unix)",
    "CREATE INDEX IF NOT EXISTS idx_player_games_hist_endtime ON player_games_hist(endtime_unix)",
    "CREATE INDEX IF NOT EXISTS idx_player_games_hist_nick ON player_games_hist(nick COLLATE NOCASE)",
    # Composite index for the self-join in gather_player_frequent_teammate
    # (session_id, squadron_name) — without this the planner falls back to a
    # wide squadron_name scan and the recap call takes >1s.
    "CREATE INDEX IF NOT EXISTS idx_player_games_hist_session_squadron ON player_games_hist(session_id, squadron_name)",
    # API reads: vehicle pages (any case). A player's newest games use
    # idx_player_games_hist_uid_time: session ids do not sort by time.
    "CREATE INDEX IF NOT EXISTS idx_pgh_vehicle_internal_nocase ON player_games_hist(vehicle_internal COLLATE NOCASE)",
]

UPSERT_SQL = """
INSERT INTO player_games_hist
  (UID, nick, squadron_name, squadron_tagged, session_id, vehicle, vehicle_internal,
   ground_kills, air_kills, assists, captures, deaths,
   victor_bool, endtime_unix, clan_id)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(UID, session_id, vehicle_internal) DO UPDATE SET
  nick=excluded.nick,
  squadron_name=excluded.squadron_name,
  squadron_tagged=excluded.squadron_tagged,
  vehicle=excluded.vehicle,
  ground_kills=excluded.ground_kills,
  air_kills=excluded.air_kills,
  assists=excluded.assists,
  captures=excluded.captures,
  deaths=excluded.deaths,
  victor_bool=excluded.victor_bool,
  endtime_unix=excluded.endtime_unix,
  clan_id=COALESCE(excluded.clan_id, player_games_hist.clan_id)
"""

async def init_players_db(conn: aiosqlite.Connection):
    """Idempotent: safe to call every time; only does real work once."""
    global _DB_INITIALIZED
    if _DB_INITIALIZED:
        return

    async with _DB_INIT_LOCK:
        if _DB_INITIALIZED:
            return

        # Pragmas
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("PRAGMA synchronous=NORMAL;")
        await conn.execute("PRAGMA busy_timeout=5000;")
        await conn.execute("PRAGMA temp_store=MEMORY;")

        await conn.execute(CREATE_TABLE_SQL)

        # Migrations
        cols = {row[1] for row in await conn.execute_fetchall("PRAGMA table_info(player_games_hist)")}
        if "victor_bool" not in cols:
            await conn.execute("ALTER TABLE player_games_hist ADD COLUMN victor_bool TEXT NOT NULL DEFAULT 'Loss'")
        if "endtime_unix" not in cols:
            await conn.execute("ALTER TABLE player_games_hist ADD COLUMN endtime_unix INTEGER NOT NULL DEFAULT 0")
        if "squadron_name" not in cols:
            await conn.execute("ALTER TABLE player_games_hist ADD COLUMN squadron_name TEXT NOT NULL DEFAULT 'UNKNOWN'")
        if "squadron_tagged" not in cols:
            await conn.execute("ALTER TABLE player_games_hist ADD COLUMN squadron_tagged TEXT NOT NULL DEFAULT 'UNKNOWN'")
        if "clan_id" not in cols:
            await conn.execute("ALTER TABLE player_games_hist ADD COLUMN clan_id INTEGER")

        # Indexes for read performance
        for sql in INDEXES_SQL:
            await conn.execute(sql)
        # clan_id index added by the clan_id migration; ensure it exists for fresh installs.
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pgh_clanid_endtime ON player_games_hist(clan_id, endtime_unix)"
        )

        await conn.commit()

        # Summary tables for the API. Build the days the bot missed while it
        # was down; after this, process_stats keeps them current.
        await battles.ensure_schema(conn)
        await _rollup_catch_up(conn)
        _DB_INITIALIZED = True


async def _rollup_catch_up(conn: aiosqlite.Connection) -> None:
    row = await (await conn.execute(
        "SELECT value FROM rollup_state WHERE key = 'pgh_day_built_to'"
    )).fetchone()
    today = int(time_module.time()) // battles.DAY_SECONDS
    if row is None or row[0] is None:
        # Never built: build every day that has games (none on a fresh install).
        first = await (await conn.execute("SELECT MIN(endtime_unix) FROM player_games_hist")).fetchone()
        day = int(first[0]) // battles.DAY_SECONDS if first and first[0] else today
        logging.warning(f"(STAT-MANAGER) Summary tables are empty; building them from day {day}")
    else:
        # Start at built_to itself: an older bot can have added games to that
        # day after it was built.
        day = int(row[0])
    while day <= today:
        last = min(day + 6, today)
        try:
            await battles.rebuild_days(conn, day, last)
        except Exception as e:
            logging.error(f"(STAT-MANAGER) Summary catch-up failed at day {day}: {e}")
            return
        day = last + 1


async def _rollup_rebuild(conn: aiosqlite.Connection, end_times: list[int]) -> None:
    """Rebuild the summary rows for the UTC days of these games."""
    for day in sorted({ts // battles.DAY_SECONDS for ts in end_times if ts}):
        try:
            await battles.rebuild_days(conn, day, day)
        except Exception as e:
            logging.error(f"(STAT-MANAGER) Summary rebuild failed for day {day}: {e}")

# ===========================
# CACHE for DB
# ===========================

_TRANSLATE = None

def get_translator():
    """Return a cached English LangTableReader singleton.

    Returns:
        LangTableReader: Shared translator instance for English vehicle names.
    """
    global _TRANSLATE
    if _TRANSLATE is None:
        _TRANSLATE = LangTableReader("English")
    return _TRANSLATE

# ============================================================================
# TIME WINDOW
# ============================================================================


# ============================================================================
# APERF HELPERS
# ============================================================================


# ============================================================================
# UTILITY FUNCTIONS
# ============================================================================

def ensure_squadrons_path() -> Path:
    """Ensure the configured storage root exists and return the SQUADRONS.json path.

    Returns:
        Path: Absolute path to SQUADRONS.json (file may not yet exist).
    """
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    return SQUADRONS_JSON_PATH


async def load_json_async(path: Path, default):
    """Async version of load_json for use in autologging."""
    try:
        async with aiofiles.open(path, "r", encoding="utf-8") as f:
            return json.loads(await f.read())
    except FileNotFoundError:
        return default


async def load_or_init_json(path: Path, default):
    """Load JSON from *path*, falling back to *default* on corruption.

    If the file is corrupt (invalid JSON or OS error), the file is deleted
    and a copy of *default* is returned.

    Args:
        path: Path to the JSON file.
        default: Fallback value returned when the file is missing or corrupt.

    Returns:
        Parsed JSON content, or a copy of *default* on failure.
    """
    try:
        return await load_json_async(path, default)
    except (json.JSONDecodeError, OSError):
        logging.warning(f"Corrupt JSON at {path!r}, resetting.")
        try:
            path.unlink()
        except OSError:
            pass
        return default.copy() if isinstance(default, dict) else default


def parse_channel_id(raw: str) -> int | None:
    """
    Given a raw prefs string, return an int channel ID or None if invalid/disabled.
    """
    if not raw:
        return None

    # If the word "DISABLED" appears anywhere, treat as explicitly off
    if "DISABLED" in raw.upper():
        return None

    # Search for a 17-19 digit sequence
    m = re.search(r"\b(\d{17,19})\b", raw)
    if not m:
        return None

    return int(m.group(1))


def _replay_duration(replay_data: dict) -> Optional[int]:
    """Return the match length in seconds, or None when the replay cannot say.

    Spectra sends ``duration`` on the replay itself. Replays stored before that
    field existed still carry start and end stamps, so fall back to their span.

    Args:
        replay_data: Transformed replay dict loaded from disk.

    Returns:
        Optional[int]: Whole seconds, or None when neither source is usable.
    """
    duration = replay_data.get("duration")
    if duration is not None:
        try:
            return int(duration)
        except (TypeError, ValueError):
            pass
    try:
        span = int(replay_data.get("end_ts") or 0) - int(replay_data.get("start_ts") or 0)
    except (TypeError, ValueError):
        return None
    return span if span > 0 else None


def _read_scoreboard_data_sync(session_id: str) -> Optional[dict]:
    """Load a session's track-free replay copy, building it if it is missing.

    Every scoreboard stage reads through here. Sessions saved before the sidecar
    existed fall back to the full replay, which costs what it always did.

    Args:
        session_id: Hex session ID.

    Returns:
        The replay dict without movement tracks, or None when nothing is stored.
    """
    path = scoreboard_data_path(session_id)
    if path.is_file():
        try:
            return json.loads(path.read_bytes())
        except (OSError, json.JSONDecodeError) as e:
            logging.warning(f"[SCOREBOARD-DATA] {session_id} unreadable, using the full replay: {e}")

    full_path = replay_data_path(session_id)
    if not full_path.is_file():
        return None
    data = to_scoreboard_data(json.loads(gzip.decompress(full_path.read_bytes())))
    try:
        write_scoreboard_data_sync(session_id, data)
    except Exception as e:
        logging.debug(f"[SCOREBOARD-DATA] could not backfill {session_id}: {e}")
    return data


def write_scoreboard_data_sync(session_id: str, replay_data: dict) -> None:
    """Write a session's track-free replay copy.

    Args:
        session_id: Hex session ID.
        replay_data: A transformed replay dict, with or without the tracks.
    """
    path = scoreboard_data_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(to_scoreboard_data(replay_data), ensure_ascii=False).encode("utf-8")
    tmp = path.with_suffix(".json.tmp")
    tmp.write_bytes(payload)
    tmp.replace(path)


async def load_scoreboard_data(session_id: str) -> Optional[dict]:
    """Load a session's track-free replay copy off the event loop."""
    return await asyncio.to_thread(_read_scoreboard_data_sync, session_id)


# ============================================================================
# COMPANION PROCESSING
# ============================================================================

async def process_comps(new_games):
    """Track team composition updates for each squadron.

    For every game, reads replay data, translates vehicles, and compares the
    player roster against existing compositions stored in per-squadron JSON
    files under ``COMPS_DIR``. If a roster matches an existing
    comp (fewer than 2 additions and 2 removals), the comp is updated in place;
    otherwise a new comp entry is created.

    Args:
        new_games: List of game dicts, each containing ``sessionIdHex`` and
            ``endTime`` keys.
    """
    comp_dir = COMPS_DIR
    comp_dir.mkdir(parents=True, exist_ok=True)

    for game in new_games:
        session_id = game.get('sessionIdHex')
        endtime_raw = game.get('endTime')

        try:
            replay_data = await load_scoreboard_data(session_id)
        except (OSError, json.JSONDecodeError) as e:
            logging.warning(f"(COMP-WRITE) Invalid replay for {session_id}: {e}")
            continue
        if replay_data is None:
            logging.warning(f"(COMP-WRITE) Replay file not found for {session_id}")
            continue

        translate_vehicles(replay_data.get("teams", []), LangTableReader("English"), internal_fallback=False)

        # Compare to existing comps and write new/updated ones
        for team in replay_data.get("teams", []):
            squadron = re.sub(r'^[^A-Za-z0-9]+|[^A-Za-z0-9]+$', '',
                              team.get("squadron", "UNKNOWN")).upper() or "UNKNOWN"
            squad_file = comp_dir / f"{squadron}.json"

            # Load existing comps_data (or start fresh)
            comps_data = {}
            if squad_file.exists():
                try:
                    async with aiofiles.open(squad_file, "r", encoding="utf-8") as f:
                        comps_data = json.loads(await f.read())
                except json.JSONDecodeError:
                    comps_data = {}

            # Build this game's player list
            players_list = [
                {
                    "UID": p["uid"],
                    "nick": (p.get("nick") or "").replace("coop/", "") or "Unknown",
                    "vehicle": p.get("vehicle_new") or "DISCONNECTED",
                    "vehicle_internal": p.get("vehicle") or "DISCONNECTED"
                }
                for p in team.get("players", [])
            ]
            new_uids = {p["UID"]: p for p in players_list}

            # Try to match an existing COMP by roster similarity
            matched_key = None
            added = set()
            removed = set()
            vehicle_diff = 0

            for comp_key, comp in comps_data.items():
                old_players = comp.get("Players", [])
                old_uids = {p["UID"]: p for p in old_players}

                added = set(new_uids) - set(old_uids)
                removed = set(old_uids) - set(new_uids)
                shared = set(new_uids) & set(old_uids)
                vehicle_diff = sum(
                    1 for uid in shared
                    if new_uids[uid]["vehicle"] != old_uids[uid]["vehicle"]
                )

                # Treat as same comp if fewer than 2 added and fewer than 2 removed
                if len(added) < 2 and len(removed) < 2:
                    matched_key = comp_key
                    break

            if matched_key:
                # Always update roster + timestamp when matched
                comps_data[matched_key]["Players"] = players_list
                comps_data[matched_key]["upd"] = endtime_raw
                async with aiofiles.open(squad_file, "w", encoding="utf-8") as f:
                    await f.write(json.dumps(comps_data, ensure_ascii=False, indent=2))
                logging.info(f"(COMP-WRITE) Updated {matched_key} for {squadron} | added={len(added)} removed={len(removed)} veh_diff={vehicle_diff} | upd={endtime_raw}")
                continue

            # No match => create a new COMP entry
            new_comp_key = f"COMP{len(comps_data) + 1}"
            comps_data[new_comp_key] = {
                "reg": endtime_raw,
                "upd": endtime_raw,
                "Players": players_list
            }
            async with aiofiles.open(squad_file, "w", encoding="utf-8") as f:
                await f.write(json.dumps(comps_data, ensure_ascii=False, indent=2))
            logging.info(f"(COMP-WRITE) Created {new_comp_key} for {squadron} | {len(players_list)} players | reg={endtime_raw}")


def as_int(x, default=0):
    """Safely convert *x* to int, returning *default* on failure.

    Args:
        x: Value to convert.
        default: Returned when conversion raises TypeError or ValueError.

    Returns:
        int: Converted value or *default*.
    """
    try:
        return int(x)
    except (TypeError, ValueError):
        return default


async def process_stats(new_games):
    """Upsert per-player game statistics into the SQLite player_games_hist table.

    Loads replay data for each new game, translates vehicle names, and inserts
    one row per player per session (skipping AI bot backfills). Sessions already
    present in the database are skipped for deduplication.

    Args:
        new_games: List of game dicts with ``sessionIdHex`` and ``endTime``.
    """
    if not new_games:
        return

    async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as conn:
        await init_players_db(conn)

        # Collect session IDs once
        session_ids = []
        end_times = {}
        for game in new_games:
            sid = game.get("sessionIdHex")
            if sid:
                session_ids.append(sid)
                end_times[sid] = int(game.get("endTime", 0) or 0)

        if not session_ids:
            return

        # Skip sessions already in DB
        placeholders = ",".join("?" for _ in session_ids)
        existing = await conn.execute_fetchall(
            f"SELECT DISTINCT session_id FROM player_games_hist WHERE session_id IN ({placeholders})",
            session_ids
        )
        existing_sessions = {row[0] for row in existing}
        sessions_to_process = [sid for sid in session_ids if sid not in existing_sessions]

        if not sessions_to_process:
            return

        translate = get_translator()

        all_rows = []
        await conn.execute("BEGIN;")

        for sid in sessions_to_process:
            endtime_raw = end_times.get(sid, 0)

            try:
                replay_data = await load_scoreboard_data(sid)
            except (OSError, json.JSONDecodeError):
                continue
            if replay_data is None:
                continue

            winning_team = replay_data.get("winning_team_squadron")
            teams = replay_data.get("teams") or []

            for team in teams:
                # WT replay JSON occasionally leaks decorative tag glyphs (box-drawing
                # chars, brackets, "=" etc.) into the "squadron" field, producing
                # duplicate squadron_name variants for the same clan. Strip to plain
                # short-name alphanumerics; fall back to UNKNOWN if stripping empties.
                squadron_name = re.sub(r"[^A-Za-z0-9_-]", "", team.get("squadron", "UNKNOWN")) or "UNKNOWN"
                squadron_tagged = team.get("squadron_tagged", "UNKNOWN")
                victor_text = "Win" if (winning_team and squadron_name == winning_team) else "Loss"
                team_clan_id = _resolve_clan_id_for_pgh(squadron_name)

                players = team.get("players") or []
                for p in players:
                    uid = str(p.get("uid") or "").strip()
                    nick = str(p.get("nick") or "").strip()
                    if not (uid and nick and sid):
                        continue
                    # Skip AI bot backfills (e.g. "coop/Bot340") —
                    # these replace disconnected players but keep their UID,
                    # polluting the nick column for real players.
                    if nick.startswith("coop/"):
                        continue

                    veh_internal = p.get("vehicle") or "DISCONNECTED"
                    veh_display = p.get("vehicle_new")

                    if not veh_display:
                        if veh_internal != "DISCONNECTED":
                            veh_display = translate.get_translate(str(veh_internal))
                        else:
                            veh_display = "DISCONNECTED"

                    all_rows.append((
                        uid,
                        nick,
                        squadron_name,
                        squadron_tagged,
                        sid,
                        veh_display,
                        veh_internal,
                        as_int(p.get("ground_kills")),
                        as_int(p.get("air_kills")),
                        as_int(p.get("assists")),
                        as_int(p.get("captures")),
                        as_int(p.get("deaths")),
                        victor_text,
                        endtime_raw,
                        team_clan_id,
                    ))

        if not all_rows:
            await conn.execute("ROLLBACK;")
            return

        try:
            await conn.executemany(UPSERT_SQL, all_rows)
            await conn.commit()
        except Exception as e:
            await conn.execute("ROLLBACK;")
            logging.error(f"(STAT-MANAGER) DB upsert failed: {e}")
            return

        await _rollup_rebuild(conn, [row[13] for row in all_rows])


def _find_winner_loser(replay_data: Dict[str, Any]) -> Optional[Tuple[Dict, Dict]]:
    """Extract the winner and loser team dicts from replay data.

    Args:
        replay_data: Parsed replay JSON containing ``teams``,
            ``winning_team_squadron``, and ``losing_team_squadron`` keys.

    Returns:
        A ``(winner_team, loser_team)`` tuple of team dicts, or ``None`` if
        fewer than two teams exist or either tag cannot be resolved.
    """
    teams: List[Dict] = replay_data.get("teams") or []
    if len(teams) < 2:
        return None

    winner_tag = replay_data.get("winning_team_squadron")
    loser_tag = replay_data.get("losing_team_squadron")

    # Map tags to team dicts
    tag_to_team = {(t or {}).get("squadron"): (t or {}) for t in teams}
    winner_team_dict = tag_to_team.get(winner_tag)
    loser_team_dict = tag_to_team.get(loser_tag)

    if winner_team_dict and loser_team_dict:
        return winner_team_dict, loser_team_dict


_MS_INITIALIZED = False


async def _init_match_summary(conn: aiosqlite.Connection) -> None:
    """Create and migrate match_summary. Runs once per process."""
    global _MS_INITIALIZED
    if _MS_INITIALIZED:
        return
    # Fresh DBs
    await conn.execute("""
    CREATE TABLE IF NOT EXISTS match_summary (
        session_id TEXT PRIMARY KEY,
        map_name     TEXT,
        endtime_unix INTEGER,
        winning_sq   TEXT,
        losing_sq    TEXT,
        winning_team_json TEXT,
        losing_team_json  TEXT
    )
    """)
    # Migrate (add any missing columns)
    cols = {r[1] for r in await conn.execute_fetchall("PRAGMA table_info(match_summary)")}
    wanted = {
        "session_id", "map_name", "endtime_unix", "winning_sq", "losing_sq",
        "winning_team_json", "losing_team_json", "game_type", "mission_mode"
    }
    for col in (wanted - cols):
        await conn.execute(f"ALTER TABLE match_summary ADD COLUMN {col} TEXT")
    if "received_unix" not in cols:
        await conn.execute("ALTER TABLE match_summary ADD COLUMN received_unix INTEGER")
    if "winning_clan_id" not in cols:
        await conn.execute("ALTER TABLE match_summary ADD COLUMN winning_clan_id INTEGER")
    if "losing_clan_id" not in cols:
        await conn.execute("ALTER TABLE match_summary ADD COLUMN losing_clan_id INTEGER")
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ms_winning_clanid ON match_summary(winning_clan_id)"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ms_losing_clanid ON match_summary(losing_clan_id)"
    )
    # Used by the API (time lists, squadron filters, map filter).
    for col in ("endtime_unix", "winning_sq", "losing_sq", "map_name"):
        short = {"endtime_unix": "endtime"}.get(col, col)
        await conn.execute(f"CREATE INDEX IF NOT EXISTS idx_ms_{short} ON match_summary({col})")
    await conn.commit()

    # One-time backfill: older rows embed the gamemode in map_name as a
    # "[Conquest #1] <map>" prefix (sometimes with a leading space). Split
    # that into mission_mode and a clean map_name. Idempotent — only touches
    # rows where mission_mode is unset and the prefix is still present.
    await conn.execute("""
        UPDATE match_summary
        SET mission_mode = TRIM(SUBSTR(TRIM(map_name), 2, INSTR(TRIM(map_name), ']') - 2)),
            map_name     = LTRIM(SUBSTR(TRIM(map_name), INSTR(TRIM(map_name), ']') + 1))
        WHERE TRIM(map_name) LIKE '[%]%'
          AND (mission_mode IS NULL OR mission_mode = '')
    """)
    await conn.commit()
    _MS_INITIALIZED = True


async def process_match_summaries(new_games: List[Dict[str, Any]]) -> None:
    """Create or update match_summary records for processed games.

    Stores session_id, map_name, endtime_unix, winning_sq, losing_sq,
    winning_team_json, and losing_team_json. Runs schema migration for
    any missing columns on first call.

    Args:
        new_games: List of replay dicts containing match details.
    """
    async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as conn:
        await _init_match_summary(conn)

        rows: List[Tuple[str, str, int, str, str, bytes, bytes, str, str, Optional[int], Optional[int], Optional[int]]] = []

        for game in new_games:
            session_id: str = game.get("sessionIdHex") or ""

            if not session_id:
                continue

            received_raw = game.get("receivedTime")
            received_unix: Optional[int] = int(received_raw) if received_raw else None

            # Load replay JSON, without the movement tracks
            try:
                replay_data = await load_scoreboard_data(session_id)
            except (OSError, json.JSONDecodeError):
                continue
            if replay_data is None:
                continue

            translate_vehicles(replay_data.get("teams", []), LangTableReader("English"), internal_fallback=False)

            # Map fields
            map_name: str = str(game.get("missionName", "") or "")
            endtime_unix: int = int(game.get("endTime", 0) or 0)

            # Winner / loser
            wl = _find_winner_loser(replay_data)
            if not wl:
                continue
            winner_team, loser_team = wl

            winning_sq = str(winner_team.get("squadron") or "")
            losing_sq = str(loser_team.get("squadron") or "")
            winning_clan_id = _resolve_clan_id_for_pgh(winning_sq)
            losing_clan_id = _resolve_clan_id_for_pgh(losing_sq)

            rows.append((
                session_id,
                str(map_name),
                int(endtime_unix),
                winning_sq,
                losing_sq,
                compress_json(winner_team, ensure_ascii=False, separators=(",", ":")),
                compress_json(loser_team, ensure_ascii=False, separators=(",", ":")),
                str(replay_data.get("type", "")),
                str(replay_data.get("mode", "")),
                received_unix,
                winning_clan_id,
                losing_clan_id,
            ))

        if not rows:
            return

        # Upsert (one row per session)
        try:
            await conn.executemany("""
                INSERT INTO match_summary
                  (session_id, map_name, endtime_unix, winning_sq, losing_sq,
                   winning_team_json, losing_team_json, game_type, mission_mode,
                   received_unix, winning_clan_id, losing_clan_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                  map_name          = excluded.map_name,
                  endtime_unix      = excluded.endtime_unix,
                  winning_sq        = excluded.winning_sq,
                  losing_sq         = excluded.losing_sq,
                  winning_team_json = excluded.winning_team_json,
                  losing_team_json  = excluded.losing_team_json,
                  game_type         = excluded.game_type,
                  mission_mode      = excluded.mission_mode,
                  received_unix     = COALESCE(excluded.received_unix, match_summary.received_unix),
                  winning_clan_id   = COALESCE(excluded.winning_clan_id, match_summary.winning_clan_id),
                  losing_clan_id    = COALESCE(excluded.losing_clan_id, match_summary.losing_clan_id)
            """, rows)
            await conn.commit()
        except Exception as e:
            logging.error(f"(MATCH-SUMMARY) DB upsert failed: {e}")
