"""Squadron and player statistics over the battle databases: per-session
stats (/session), win/loss records (wl.db), leaderboard reads and rating
estimates, SQB analytics and the window-scoped Weekly BR scoring.
"""
import asyncio
import hashlib
import json
import logging
import math
import re
import sqlite3
import time
import zlib
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

import aiosqlite

from bot.config import SQ_BATTLES_DB_PATH, SQUADRONS_DB_PATH, WL_DB_PATH
from bot.gamedata.data_parser import apply_vehicle_name_filters, get_unit_type_abbrev
from bot.schedule import SQB_SLOTS_POSTED
from bot.services import game_api
from bot.storage.files import decompress_json

# ---------------------------------------------------------------------------
# Per-session squadron statistics — the data layer behind /session.
#
# A "session" is one posted SQB timeslot for one region, named by the UTC date
# of its start: ``2026-09-24-EU``. The windows come from ``SQB_SLOTS_POSTED`` in
# utils, so a schedule change there moves every label here with it.
#
# The numbers come from two databases:
#
# * ``sq_battles.db`` → ``player_games_hist``, one row per player per vehicle per
#   match. The autolog writes rows as each match ends, so a slot that is still
#   running reads the same way a finished one does.
# * ``points.db`` → ``game_cache``, the point change of each match, per player
#   and per squadron.
#
# K/D is kills over deaths and KPS is kills over matches, the definitions
# ``_load_points_alarm_player_slot_stats`` in tasks/posts.py already uses.
# ---------------------------------------------------------------------------

#: The order the scoreboard draws a comp in (bot/render/scoreboard.py comp_order), so
#: a comp reads the same in both places.
COMP_ORDER: tuple[str, ...] = ("F", "B", "H", "L", "T", "AA", "?")

#: A match that ends just after the posted close still belongs to that session.
#: Matches ``get_most_recent_posted_timeslot_window(..., end_grace_minutes=10)``.
SLOT_END_GRACE_MIN: int = 10

#: The label that means "the slot running now, or the last one to close".
LATEST: str = "latest"

_LABEL_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})-([A-Za-z]+)$")


class SlotWindow(NamedTuple):
    """One posted SQB timeslot, resolved to absolute epoch seconds."""
    label: str
    region: str
    start_ts: int
    end_ts: int
    ongoing: bool


def _now_utc(now: Optional[datetime] = None) -> datetime:
    return now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)


def _build_slot(region: str, day: datetime, now: datetime) -> SlotWindow:
    """Place one region's posted window on `day` and close it against `now`."""
    posted_start, posted_end = next(
        (s, e) for name, s, e in SQB_SLOTS_POSTED if name.upper() == region
    )
    start = day.replace(
        hour=posted_start.hour, minute=posted_start.minute, second=0, microsecond=0
    )
    end = day.replace(
        hour=posted_end.hour, minute=posted_end.minute, second=0, microsecond=0
    )
    if end <= start:
        end += timedelta(days=1)

    ongoing = start <= now < end
    close = now if ongoing else end + timedelta(minutes=SLOT_END_GRACE_MIN)
    return SlotWindow(
        label=f"{start:%Y-%m-%d}-{region}",
        region=region,
        start_ts=int(start.timestamp()),
        end_ts=int(close.timestamp()),
        ongoing=ongoing,
    )


def list_recent_slots(count: int = 25, now: Optional[datetime] = None) -> list[SlotWindow]:
    """Return the `count` most recent slots, newest first.

    A slot that has not started yet is left out. The list is built from the
    calendar, not from the database, so it costs nothing to offer on every
    autocomplete keystroke; a listed slot may hold no matches.
    """
    if count <= 0:
        return []

    now_utc = _now_utc(now)
    # Later start first, so one day's slots read newest-first within the day.
    regions = [name.upper() for name, _s, _e in
               sorted(SQB_SLOTS_POSTED, key=lambda s: s[1], reverse=True)]

    slots: list[SlotWindow] = []
    day = now_utc
    while len(slots) < count:
        for region in regions:
            slot = _build_slot(region, day, now_utc)
            if slot.start_ts > int(now_utc.timestamp()):
                continue
            slots.append(slot)
            if len(slots) >= count:
                break
        day -= timedelta(days=1)
    return slots


def resolve_slot(label: Optional[str], now: Optional[datetime] = None) -> Optional[SlotWindow]:
    """Turn a slot label into a window.

    An empty label, or ``latest``, returns the slot that is running now, or
    the slot that closed most recently when none is running. An unparseable
    label returns None.
    """
    now_utc = _now_utc(now)

    if not label or label.strip().lower() == LATEST:
        recent = list_recent_slots(1, now=now_utc)
        return recent[0] if recent else None

    match = _LABEL_RE.match(label.strip())
    if not match:
        return None

    year, month, day, region = match.groups()
    region = region.upper()
    if region not in {name.upper() for name, _s, _e in SQB_SLOTS_POSTED}:
        return None
    try:
        when = datetime(int(year), int(month), int(day), tzinfo=timezone.utc)
    except ValueError:
        return None

    return _build_slot(region, when, now_utc)


# ============================================================================
# DATABASE READS
# ============================================================================

#: How far back a played-slot listing looks. 25 slots fill about 13 days, so
#: this leaves room for a squadron that skips most of the week.
PLAYED_LOOKBACK_DAYS: int = 60


async def list_played_slots(
    clan_id: Optional[int],
    short_name: str,
    count: int = 25,
    now: Optional[datetime] = None,
) -> list[SlotWindow]:
    """Return the recent slots this squadron actually played in, newest first.

    A match that fell outside every posted slot is ignored, so an off-hours
    game never invents a session.
    """
    if count <= 0:
        return []

    now_utc = _now_utc(now)
    horizon = now_utc - timedelta(days=PLAYED_LOOKBACK_DAYS)

    if clan_id is not None:
        where, params = "clan_id = ?", [clan_id]
    else:
        where, params = "squadron_name = ?", [short_name]
    params.extend([int(horizon.timestamp()), int(now_utc.timestamp())])

    sql = (
        f"SELECT DISTINCT endtime_unix FROM player_games_hist "
        f"WHERE {where} AND endtime_unix >= ? AND endtime_unix <= ?"
    )
    try:
        async with aiosqlite.connect(
            f"file:{SQ_BATTLES_DB_PATH}?mode=ro", uri=True, timeout=30.0
        ) as db:
            await db.execute("PRAGMA busy_timeout=30000;")
            rows = await db.execute_fetchall(sql, params)
    except Exception:
        logging.error("(SESSION) Failed listing played slots", exc_info=True)
        return []

    endtimes = sorted({int(r[0] or 0) for r in rows}, reverse=True)
    if not endtimes:
        return []

    # One slot per calendar day per region over the lookback, newest first.
    # The loop stops as soon as it has `count` slots that hold a match.
    candidates = list_recent_slots(
        len(SQB_SLOTS_POSTED) * (PLAYED_LOOKBACK_DAYS + 1), now=now_utc)

    played: list[SlotWindow] = []
    for slot in candidates:
        if any(slot.start_ts <= ts <= slot.end_ts for ts in endtimes):
            played.append(slot)
            if len(played) >= count:
                break
    return played


async def resolve_latest_played(
    clan_id: Optional[int], short_name: str, now: Optional[datetime] = None
) -> Optional[SlotWindow]:
    """The slot to open on when the caller named none.

    A slot that is running now wins, empty or not, because that is the session
    the user is asking about. Otherwise it is the newest slot with matches in
    it, and failing that the newest slot on the calendar.
    """
    newest = resolve_slot(None, now=now)
    if newest and newest.ongoing:
        return newest

    played = await list_played_slots(clan_id, short_name, count=1, now=now)
    return played[0] if played else newest

#: The column order every consumer of gather_session_rows expects.
_ROW_COLUMNS = (
    "UID, nick, vehicle, vehicle_internal, session_id, "
    "ground_kills, air_kills, deaths, endtime_unix, victor_bool"
)


async def gather_session_rows(
    clan_id: Optional[int], short_name: str, start_ts: int, end_ts: int
) -> list[tuple]:
    """Read every player_games_hist row for one squadron inside one window.

    `clan_id` survives a squadron rename and hits idx_pgh_clanid_endtime, so it
    is preferred. A squadron the bot has never resolved falls back to
    `squadron_name`, which stores the short name.
    """
    if clan_id is not None:
        where, params = "clan_id = ?", [clan_id]
    else:
        where, params = "squadron_name = ?", [short_name]

    sql = (
        f"SELECT {_ROW_COLUMNS} FROM player_games_hist "
        f"WHERE {where} AND endtime_unix >= ? AND endtime_unix <= ?"
    )
    params.extend([start_ts, end_ts])

    try:
        async with aiosqlite.connect(
            f"file:{SQ_BATTLES_DB_PATH}?mode=ro", uri=True, timeout=30.0
        ) as db:
            await db.execute("PRAGMA busy_timeout=30000;")
            return list(await db.execute_fetchall(sql, params))
    except Exception:
        logging.error("(SESSION) Failed reading session rows", exc_info=True)
        return []


async def gather_session_points(
    clan_id: Optional[int], session_ids: Sequence[str]
) -> tuple[dict[str, int], int, dict[str, int]]:
    """Return ``({uid: delta}, squadron_delta, {game_id: delta})``.

    Reads the diffs the ingest path already stored per match, so an ongoing
    session is as current as its last processed replay. The per-game map is
    what lets a comp carry the points of the matches it was fielded in.
    """
    if clan_id is None or not session_ids:
        return {}, 0, {}

    placeholders = ",".join("?" for _ in session_ids)
    sql = (
        f"SELECT game_id, diffs_json, diff_total FROM game_cache "
        f"WHERE clan_id = ? AND game_id IN ({placeholders})"
    )

    diffs: dict[str, int] = {}
    per_game: dict[str, int] = {}
    total = 0
    try:
        # Read through the module attribute, not a from-import: game_api owns
        # the path and a test can point it somewhere else.
        async with aiosqlite.connect(
            f"file:{game_api._POINTS_DB}?mode=ro", uri=True, timeout=30.0
        ) as db:
            await db.execute("PRAGMA busy_timeout=30000;")
            rows = await db.execute_fetchall(sql, [clan_id, *session_ids])
    except Exception:
        logging.error("(SESSION) Failed reading session points", exc_info=True)
        return {}, 0, {}

    for game_id, diffs_json, diff_total in rows:
        delta = int(diff_total or 0)
        per_game[str(game_id)] = delta
        total += delta
        try:
            per_uid = decompress_json(diffs_json)
        except (OSError, EOFError, TypeError, ValueError, zlib.error):
            continue
        for uid, player_delta in (per_uid or {}).items():
            diffs[str(uid)] = diffs.get(str(uid), 0) + int(player_delta or 0)

    return diffs, total, per_game


# ============================================================================
# AGGREGATION
# ============================================================================

def _kd(kills: int, deaths: int) -> float:
    """Kills over deaths, or the kill count itself when the player never died."""
    return round(kills / deaths, 2) if deaths > 0 else float(kills)


def _kps(kills: int, matches: int) -> float:
    return round(kills / matches, 2) if matches > 0 else 0.0


def comp_signature(internal_names: Iterable[str]) -> str:
    """Render a team composition the way the scoreboard writes it.

    One vehicle in, one slot out: ``["ussr_t_80u", "nt_mig_23mld"]`` gives
    ``"1F / 1T"``. Types nobody brought are left out, and the order follows
    COMP_ORDER so the same comp always reads the same.
    """
    counts: dict[str, int] = {}
    for name in internal_names:
        if not name or name == "DISCONNECTED":
            continue
        abbrev = get_unit_type_abbrev(name)
        counts[abbrev] = counts.get(abbrev, 0) + 1
    return " / ".join(
        f"{counts[code]}{code}" for code in COMP_ORDER if counts.get(code)
    )


def _session_comps(
    per_session: dict[str, dict[str, dict[str, Any]]],
    per_game_points: dict[str, int],
    results: dict[str, bool],
) -> list[dict[str, Any]]:
    """Fold each match's composition into one row per distinct comp.

    Args:
        per_session: ``{session_id: {uid: {"vehicle", "kills", "deaths"}}}``,
            one entry per player per match.
        per_game_points: The squadron point change of each match.
        results: ``{session_id: won}``.
    """
    comps: dict[str, dict[str, Any]] = {}
    for session_id, players in per_session.items():
        signature = comp_signature(p["vehicle"] for p in players.values())
        if not signature:
            continue
        entry = comps.setdefault(signature, {
            "signature": signature, "games": 0, "wins": 0, "points": 0,
            "kills": 0, "deaths": 0, "player_games": 0,
        })
        entry["games"] += 1
        entry["wins"] += results.get(session_id, False)
        entry["points"] += int(per_game_points.get(session_id, 0))
        entry["player_games"] += len(players)
        for player in players.values():
            entry["kills"] += player["kills"]
            entry["deaths"] += player["deaths"]

    out = []
    for entry in comps.values():
        out.append({
            "signature": entry["signature"],
            "games": entry["games"],
            "wins": entry["wins"],
            "losses": entry["games"] - entry["wins"],
            "points": entry["points"],
            "kills": entry["kills"],
            "deaths": entry["deaths"],
            "kdr": _kd(entry["kills"], entry["deaths"]),
            "kps": _kps(entry["kills"], entry["player_games"]),
        })
    out.sort(key=lambda c: (c["games"], c["points"]), reverse=True)
    return out


def aggregate_session(
    rows: Iterable[tuple],
    point_diffs: dict[str, int],
    squadron_points: int,
    per_game_points: Optional[dict[str, int]] = None,
) -> dict[str, Any]:
    """Fold session rows into the per-player, per-comp and overall numbers.

    Args:
        rows: Tuples in `_ROW_COLUMNS` order.
        point_diffs: Per-UID point change, from `gather_session_points`.
        squadron_points: Squadron point change for the same matches.
        per_game_points: Per-match squadron point change, which is what lets
            each comp carry the points of the matches it was fielded in.

    Returns:
        A dict holding ``players`` (each with its own ``vehicles`` list),
        ``comps``, ``player_count``, ``match_count``, ``wins``, ``losses``,
        ``wr``, ``kills``, ``deaths``, ``kd``, ``kps`` and ``points``.
    """
    players: dict[str, dict[str, Any]] = {}
    all_sessions: set[str] = set()
    # {session_id: {uid: {"vehicle", "kills", "deaths"}}}. A squadron battle
    # locks a player into the vehicle they spawn in, so this is one row per
    # player per match; keying on uid keeps it that way.
    per_session: dict[str, dict[str, dict[str, Any]]] = {}
    # {session_id: won}. Every row of one match carries the same result.
    results: dict[str, bool] = {}

    for (uid, nick, vehicle, internal, session_id,
         ground, air, deaths, endtime, victor) in rows:
        uid = str(uid)
        all_sessions.add(session_id)
        results[session_id] = str(victor or "").upper() == "WIN"
        kills = int(ground or 0) + int(air or 0)
        deaths = int(deaths or 0)

        key = internal or vehicle
        slot = per_session.setdefault(session_id, {}).setdefault(
            uid, {"vehicle": key, "kills": 0, "deaths": 0})
        slot["kills"] += kills
        slot["deaths"] += deaths

        player = players.setdefault(uid, {
            "uid": uid, "nick": nick, "nick_at": -1,
            "sessions": set(), "vehicles": {},
        })
        if (endtime or 0) >= player["nick_at"]:
            player["nick"] = nick
            player["nick_at"] = endtime or 0
        player["sessions"].add(session_id)

        key = internal or vehicle
        entry = player["vehicles"].setdefault(key, {
            "name": apply_vehicle_name_filters(vehicle or "") or (internal or ""),
            "sessions": set(), "kills": 0, "deaths": 0,
        })
        entry["sessions"].add(session_id)
        entry["kills"] += kills
        entry["deaths"] += deaths

    out_players = []
    total_kills = total_deaths = player_matches = 0

    for uid, player in players.items():
        vehicles = []
        for entry in player["vehicles"].values():
            matches = len(entry["sessions"])
            vehicles.append({
                "name": entry["name"],
                "matches": matches,
                "kills": entry["kills"],
                "deaths": entry["deaths"],
                "kd": _kd(entry["kills"], entry["deaths"]),
                "kps": _kps(entry["kills"], matches),
            })
        vehicles.sort(key=lambda v: (v["matches"], v["kills"]), reverse=True)

        matches = len(player["sessions"])
        kills = sum(v["kills"] for v in vehicles)
        deaths = sum(v["deaths"] for v in vehicles)
        total_kills += kills
        total_deaths += deaths
        player_matches += matches

        out_players.append({
            "uid": uid,
            "nick": player["nick"],
            "matches": matches,
            "kills": kills,
            "deaths": deaths,
            "kd": _kd(kills, deaths),
            "kps": _kps(kills, matches),
            "points": int(point_diffs.get(uid, 0)),
            "vehicles": vehicles,
        })

    out_players.sort(key=lambda p: (p["matches"], p["kills"]), reverse=True)
    wins = sum(results.values())

    return {
        "players": out_players,
        "comps": _session_comps(per_session, per_game_points or {}, results),
        "player_count": len(out_players),
        "match_count": len(all_sessions),
        "wins": wins,
        "losses": len(results) - wins,
        # Percent, over matches.
        "wr": round(100 * wins / len(results), 1) if results else 0.0,
        "kills": total_kills,
        "deaths": total_deaths,
        "kd": _kd(total_kills, total_deaths),
        # Over player-matches, not over sessions, so the squadron figure stays
        # on the same scale as the per-player and per-vehicle ones.
        "kps": _kps(total_kills, player_matches),
        "points": int(squadron_points),
    }


async def build_session_report(
    clan_id: Optional[int], short_name: str, slot: SlotWindow
) -> dict[str, Any]:
    """Read one session and fold it, in one call. Carries the slot through."""
    rows = await gather_session_rows(clan_id, short_name, slot.start_ts, slot.end_ts)
    session_ids = sorted({r[4] for r in rows})
    point_diffs, squadron_points, per_game = await gather_session_points(
        clan_id, session_ids)
    report = aggregate_session(rows, point_diffs, squadron_points, per_game)
    report["slot"] = slot
    return report


# ---------------------------------------------------------------------------
# Win/Loss tracking database. Manages the wl.db SQLite database which stores
# per-squadron win/loss/draw records and match history.
#
# Post clan_id migration: wl_standings is keyed by clan_id (stable) with the
# squadron short tag denormalized for display and joins. Callers still pass
# short squadron tags from the replay JSON; this module resolves them to
# clan_id via squadrons.db internally and returns dicts keyed by the input
# squadron text so the renderer doesn't need to change.
# ---------------------------------------------------------------------------

# Standard Library Imports


_DB_PATH: str = str(WL_DB_PATH)
_INITIALIZED = False

# Bounded cache for squadron-name → clan_id lookups. Squadrons rarely change
# clan_id, so a 5-minute TTL is plenty and keeps the hot path off disk.
_CLAN_ID_CACHE: dict[str, Optional[int]] = {}
_CLAN_ID_CACHE_AT: float = 0.0
_CLAN_ID_CACHE_TTL = 300.0


# ============================================================================
# DATABASE INITIALIZATION
# ============================================================================

def init(db_path: Optional[str] = None) -> None:
    """Initialize the W/L database."""
    global _DB_PATH, _INITIALIZED
    _DB_PATH = db_path or str(WL_DB_PATH)
    _ensure_db()
    _INITIALIZED = True


def wl_bootstrap():
    """Bootstrap the W/L database (alias for init)."""
    init(str(WL_DB_PATH))


def _conn() -> sqlite3.Connection:
    """Create a database connection."""
    con = sqlite3.connect(_DB_PATH, timeout=10, isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA foreign_keys=ON;")
    return con


def _ensure_db() -> None:
    """Ensure database tables exist (clan_id-keyed schema)."""
    with _conn() as con:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS wl_events (
              id             INTEGER PRIMARY KEY AUTOINCREMENT,
              external_id    TEXT UNIQUE,
              session_id     TEXT,
              winner         TEXT NOT NULL,
              winner_clan_id INTEGER,
              squads_json    TEXT NOT NULL,
              created_at     TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS wl_standings (
              clan_id  INTEGER PRIMARY KEY,
              squadron TEXT NOT NULL,
              wins     INTEGER NOT NULL DEFAULT 0,
              losses   INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_wl_standings_squadron
                ON wl_standings(squadron);
        """)
        # Best-effort ALTER for installs that predate the winner_clan_id column.
        cols = {r[1] for r in con.execute("PRAGMA table_info(wl_events)").fetchall()}
        if "winner_clan_id" not in cols:
            try:
                con.execute("ALTER TABLE wl_events ADD COLUMN winner_clan_id INTEGER")
            except sqlite3.OperationalError:
                pass


# ============================================================================
# INTERNAL HELPERS
# ============================================================================

def _normalize(s: Optional[str]) -> Optional[str]:
    """Normalize squadron name for consistency."""
    if not s:
        return None
    s = s.strip()
    return s if s and s.upper() != "UNKNOWN" else None


def _resolve_clan_id(name: str) -> Optional[int]:
    """Resolve a squadron short_name / long_name / tag_name → clan_id.

    Returns None if the squadron can't be found in squadrons_data (orphan).
    Cached with a TTL since squadrons_data is the source of truth.
    """
    global _CLAN_ID_CACHE, _CLAN_ID_CACHE_AT
    now = time.time()
    if now - _CLAN_ID_CACHE_AT > _CLAN_ID_CACHE_TTL:
        _CLAN_ID_CACHE = {}
        _CLAN_ID_CACHE_AT = now

    key = (name or "").strip().lower()
    if not key or key == "unknown":
        return None
    if key in _CLAN_ID_CACHE:
        return _CLAN_ID_CACHE[key]

    cid: Optional[int] = None
    try:
        with sqlite3.connect(str(SQUADRONS_DB_PATH), timeout=5) as con:
            row = con.execute(
                "SELECT clan_id FROM squadrons_data "
                "WHERE LOWER(short_name) = ? OR LOWER(long_name) = ? OR LOWER(tag_name) = ? "
                "LIMIT 1",
                (key, key, key),
            ).fetchone()
            if row and row[0] is not None:
                cid = int(row[0])
    except Exception:
        cid = None

    _CLAN_ID_CACHE[key] = cid
    return cid


def _idempotency_key(session_id: Optional[str], winner: str, squads: List[str]) -> str:
    """Generate a unique key to prevent duplicate entries."""
    base = f"{session_id or ''}|{winner}|{','.join(sorted(squads))}"
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:20]


def _upsert_standing(
    con: sqlite3.Connection, *,
    clan_id: int,
    squadron: str,
    wins_delta: int,
    losses_delta: int,
) -> None:
    """Upsert a wl_standings row keyed by clan_id, refreshing the squadron text."""
    con.execute(
        """
        INSERT INTO wl_standings (clan_id, squadron, wins, losses)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(clan_id) DO UPDATE SET
            squadron = excluded.squadron,
            wins     = wl_standings.wins   + excluded.wins,
            losses   = wl_standings.losses + excluded.losses
        """,
        (int(clan_id), squadron, int(wins_delta), int(losses_delta)),
    )


def _tx_upsert_event_and_apply(
    con: sqlite3.Connection, *,
    external_id: str,
    session_id: Optional[str],
    winner: str,
    squads: List[str],
) -> None:
    """Insert event and update standings within a transaction.

    Squadrons that can't be resolved to a clan_id (orphan / not in
    squadrons_data) are skipped for the standings upsert but still recorded
    on the event so a later rebuild can replay them.
    """
    winner_cid = _resolve_clan_id(winner)
    con.execute(
        "INSERT OR IGNORE INTO wl_events "
        "(external_id, session_id, winner, winner_clan_id, squads_json) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            external_id,
            session_id,
            winner,
            winner_cid,
            json.dumps(squads, ensure_ascii=False),
        ),
    )
    if con.execute("SELECT changes()").fetchone()[0] == 0:
        return  # duplicate, already applied

    if winner_cid is not None:
        _upsert_standing(con, clan_id=winner_cid, squadron=winner, wins_delta=1, losses_delta=0)
    else:
        logging.warning("[W/L] winner '%s' has no clan_id; skipping standings update", winner)

    for los in (s for s in squads if s != winner):
        los_cid = _resolve_clan_id(los)
        if los_cid is None:
            logging.warning("[W/L] loser '%s' has no clan_id; skipping standings update", los)
            continue
        _upsert_standing(con, clan_id=los_cid, squadron=los, wins_delta=0, losses_delta=1)


# ============================================================================
# PUBLIC API - ASYNC
# ============================================================================

async def record_result(
    winner: str,
    squadrons: List[str],
    session_id: Optional[str] = None
) -> Dict[str, Dict[str, int]]:
    """
    Record a match result (async).
    Returns updated standings for all squadrons involved (keyed by squadron text).
    """
    if not _INITIALIZED:
        _ensure_db()

    w = _normalize(winner)
    sqs = [s for s in (_normalize(x) for x in squadrons) if s]
    if w is None or len(sqs) < 2 or w not in sqs:
        return {}
    external_id = _idempotency_key(session_id, w, sqs)

    def _work() -> Dict[str, Dict[str, int]]:
        with _conn() as con:
            con.execute("BEGIN IMMEDIATE")
            try:
                _tx_upsert_event_and_apply(
                    con, external_id=external_id,
                    session_id=session_id, winner=w, squads=sqs
                )
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
            return _read_standings_for(con, sqs)

    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _work)


async def record_draw(
    squadrons: List[str],
    session_id: Optional[str] = None
) -> Dict[str, Dict[str, int]]:
    """
    Record a draw (async) — counts as a loss for all involved squadrons.
    Returns updated standings (keyed by squadron text).
    """
    if not _INITIALIZED:
        _ensure_db()

    sqs = [s for s in (_normalize(x) for x in squadrons) if s]
    if len(sqs) < 2:
        return {}
    external_id = _idempotency_key(session_id, "DRAW", sqs)

    def _work() -> Dict[str, Dict[str, int]]:
        with _conn() as con:
            con.execute("BEGIN IMMEDIATE")
            try:
                con.execute(
                    "INSERT OR IGNORE INTO wl_events "
                    "(external_id, session_id, winner, winner_clan_id, squads_json) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (external_id, session_id, "DRAW", None,
                     json.dumps(sqs, ensure_ascii=False)),
                )
                if con.execute("SELECT changes()").fetchone()[0] > 0:
                    for sq in sqs:
                        cid = _resolve_clan_id(sq)
                        if cid is None:
                            logging.warning(
                                "[W/L] draw participant '%s' has no clan_id; "
                                "skipping standings update", sq
                            )
                            continue
                        _upsert_standing(
                            con, clan_id=cid, squadron=sq,
                            wins_delta=0, losses_delta=1,
                        )
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
            return _read_standings_for(con, sqs)

    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _work)


# ============================================================================
# PUBLIC API - SYNC
# ============================================================================


# ============================================================================
# PUBLIC API - QUERIES
# ============================================================================

def _read_standings_for(
    con: sqlite3.Connection, squadrons: List[str]
) -> Dict[str, Dict[str, int]]:
    """Return {squadron_text: {wins, losses}} for the given input squadrons.

    Looks up each squadron's clan_id then reads by clan_id so a squadron that
    just renamed still finds its row. Falls back to a squadron-text match for
    orphans.
    """
    out: Dict[str, Dict[str, int]] = {sq: {"wins": 0, "losses": 0} for sq in squadrons}
    if not squadrons:
        return out

    cid_by_input: Dict[str, Optional[int]] = {sq: _resolve_clan_id(sq) for sq in squadrons}
    cids = [c for c in cid_by_input.values() if c is not None]

    if cids:
        rows = con.execute(
            f"SELECT clan_id, wins, losses FROM wl_standings "
            f"WHERE clan_id IN ({','.join(['?']*len(cids))})",
            cids,
        ).fetchall()
        by_cid = {int(r[0]): (int(r[1]), int(r[2])) for r in rows}
        for sq, cid in cid_by_input.items():
            if cid is not None and cid in by_cid:
                w, l = by_cid[cid]
                out[sq] = {"wins": w, "losses": l}

    # Fallback by squadron text for orphans (no clan_id resolved).
    orphans = [sq for sq, cid in cid_by_input.items() if cid is None]
    if orphans:
        rows = con.execute(
            f"SELECT squadron, wins, losses FROM wl_standings "
            f"WHERE squadron IN ({','.join(['?']*len(orphans))})",
            orphans,
        ).fetchall()
        for s, w, l in rows:
            out[s] = {"wins": int(w), "losses": int(l)}

    return out


def get_standings(squadrons: List[str]) -> Dict[str, Dict[str, int]]:
    """Get W/L standings for a list of squadrons (keyed by squadron text)."""
    if not _INITIALIZED:
        _ensure_db()
    if not squadrons:
        return {}

    with _conn() as con:
        return _read_standings_for(con, list(squadrons))


# ============================================================================
# MAINTENANCE
# ============================================================================


def clean_wl() -> None:
    """Clear all W/L data (events and standings)."""
    con = sqlite3.connect(str(_DB_PATH), timeout=10, isolation_level=None)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM wl_events")
        con.execute("DELETE FROM wl_standings")
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()


# ---------------------------------------------------------------------------
# Squadron leaderboard reads and personal rating estimates.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Squadron leaderboard reads: current rank and projected rank.
# ---------------------------------------------------------------------------

async def load_leaderboard_readonly(db_path: Path) -> tuple[list[tuple[str, str, float]], list[float]]:
    """
    Async read-only snapshot of the leaderboard from squadrons.db.

    Returns:
      rows: [(long_name, short_name, clanrating), ...] sorted DESC by clanrating
      ratings_desc: [clanrating, ...] sorted DESC
    """
    rows: list[tuple[str, str, float]] = []
    async with aiosqlite.connect(f"file:{db_path}?mode=ro", uri=True) as con:
        con.row_factory = aiosqlite.Row
        async with con.execute(
            """
            SELECT long_name, short_name, clanrating
            FROM squadrons_data
            WHERE clanrating IS NOT NULL AND clanrating > 0
            ORDER BY clanrating DESC
            """
        ) as cur:
            async for r in cur:
                rows.append((r["long_name"], r["short_name"], float(r["clanrating"])))
    ratings_desc = [r[2] for r in rows]
    return rows, ratings_desc


def find_current_rank(
    rows: list[tuple[str, str, float]],
    squadron_long: str,
    squadron_short: str,
) -> tuple[Optional[float], Optional[int]]:
    """Find this squadron's current rating and 1-based rank in the rows snapshot."""
    long_lower = (squadron_long or "").lower()
    short_lower = (squadron_short or "").lower()
    for idx, (long_name, short_name, rating) in enumerate(rows, start=1):
        if ((long_name and long_name.lower() == long_lower) or
            (short_name and short_name.lower() == short_lower)):
            return float(rating), idx
    return None, None


async def get_current_squadron_placement(
    squadron_long: str, squadron_short: str
) -> tuple[Optional[int], Optional[float]]:
    """Return (1-based rank, rating) for a squadron, or (None, None) if not found."""
    rows, _ = await load_leaderboard_readonly(SQUADRONS_DB_PATH)
    rating, rank = find_current_rank(rows, squadron_long, squadron_short)
    return rank, rating


def project_rank(ratings_desc: list[float], projected_rating: float) -> int:
    """Return 1-based projected rank for a DESC list of ratings."""
    for idx, rating in enumerate(ratings_desc, start=1):
        if projected_rating >= rating:
            return idx
    return len(ratings_desc) + 1  # below all current entries


# ---------------------------------------------------------------------------
# Estimate SRE personal rating changes from recorded squadron battles.
#
# The game server's full rating function is not published. The curve below fits
# observed 2026 SQB realistic replay Elo changes well from 0 to about 2100, but
# individual displayed awards can differ by a point. Do not present projections
# as guaranteed match counts.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RatingProjection:
    wins: int
    projected_points: float
    start_win_gain: float
    target_win_gain: float
    start_loss: float
    target_loss: float
    start_break_even: float
    target_break_even: float


def _rating_k(points: float) -> float:
    # char.vromfs.bin/config/game_settings.blk, clanDuel.
    if points < 2100:
        return 32.0
    if points < 2400:
        return 24.0
    return 16.0


def estimated_win_gain(points: float) -> float:
    """Fitted SRE win gain at a player's personal rating."""
    return _rating_k(points) / (1.0 + 10.0 ** ((points - 1500.0) / 400.0))


def estimated_loss(points: float) -> float:
    """Magnitude of a loss; low rated players usually lose at least one point."""
    return max(1.0, _rating_k(points) - estimated_win_gain(points))


def break_even_win_rate(points: float) -> float:
    """Win fraction needed for positive expected point change at this rating."""
    gain = estimated_win_gain(points)
    loss = estimated_loss(points)
    return loss / (gain + loss)


def project_consecutive_wins(current_points: float, target_points: float) -> RatingProjection:
    """Iterate the fitted gain as rating rises after each consecutive win."""
    if (not math.isfinite(current_points) or not math.isfinite(target_points)
            or current_points < 0 or target_points < current_points or target_points > 2200):
        raise ValueError("Expected 0 <= current_points <= target_points <= 2200")

    points = float(current_points)
    wins = 0
    while points < target_points:
        points += estimated_win_gain(points)
        wins += 1

    return RatingProjection(
        wins=wins,
        projected_points=points,
        start_win_gain=estimated_win_gain(current_points),
        target_win_gain=estimated_win_gain(target_points),
        start_loss=estimated_loss(current_points),
        target_loss=estimated_loss(target_points),
        start_break_even=break_even_win_rate(current_points),
        target_break_even=break_even_win_rate(target_points),
    )


# ---------------------------------------------------------------------------
# SQB session analytics: map win rates, team composition analysis,
# player consistency, time-of-day performance, and opponent difficulty.
# ---------------------------------------------------------------------------

# Standard Library Imports

# Third-Party Library Imports

# Local Module Imports


async def get_map_stats(squadron_short: str, start_ts: int = 0) -> list[dict]:
    """Win rate by map for a squadron.

    Returns list of dicts sorted by total games desc:
        [{map_name, wins, losses, total, win_rate}, ...]
    """
    async with aiosqlite.connect(SQ_BATTLES_DB_PATH, timeout=30.0) as db:
        await db.execute("PRAGMA busy_timeout=30000;")
        rows = await db.execute_fetchall(
            """SELECT map_name, winning_sq, losing_sq
               FROM match_summary
               WHERE (winning_sq = ? OR losing_sq = ?)
                 AND endtime_unix >= ?""",
            (squadron_short, squadron_short, start_ts),
        )

    seen: dict[str, str] = {}  # lowercase key -> first clean spelling

    def _normalize_map(raw: str) -> tuple[str, str]:
        clean = re.sub(r"^\s*\[[^\]]+\]\s*", "", raw).strip() or "Unknown"
        key = clean.lower()
        if key not in seen:
            seen[key] = clean
        return key, seen[key]

    stats: dict[str, dict] = {}
    for raw_name, winning_sq, losing_sq in rows:
        key, name = _normalize_map(raw_name or "Unknown")
        entry = stats.setdefault(key, {"map_name": name, "wins": 0, "losses": 0})
        if winning_sq == squadron_short:
            entry["wins"] += 1
        else:
            entry["losses"] += 1

    result = list(stats.values())
    for r in result:
        r["total"] = r["wins"] + r["losses"]
        r["win_rate"] = round(r["wins"] / r["total"] * 100, 1) if r["total"] else 0
    result.sort(key=lambda x: x["total"], reverse=True)
    return result


async def get_comp_analysis(squadron_short: str, start_ts: int = 0) -> list[dict]:
    """Vehicle type composition vs win rate.

    Parses winning_team_json/losing_team_json, classifies vehicles,
    builds comp signatures (e.g. "3T 1H 1F"), correlates with outcomes.

    Returns list sorted by usage:
        [{comp_signature, wins, losses, total, win_rate}, ...]
    """
    async with aiosqlite.connect(SQ_BATTLES_DB_PATH, timeout=30.0) as db:
        await db.execute("PRAGMA busy_timeout=30000;")
        rows = await db.execute_fetchall(
            """SELECT winning_sq, losing_sq, winning_team_json, losing_team_json
               FROM match_summary
               WHERE (winning_sq = ? OR losing_sq = ?)
                 AND endtime_unix >= ?""",
            (squadron_short, squadron_short, start_ts),
        )

    stats: dict[str, dict] = {}
    for winning_sq, losing_sq, w_json, l_json in rows:
        is_win = winning_sq == squadron_short
        team_json = w_json if is_win else l_json
        if not team_json:
            continue

        try:
            team = decompress_json(team_json)
        except (json.JSONDecodeError, TypeError, OSError):
            continue

        # Classify vehicles
        type_counts: Counter = Counter()
        players = team.get("players", [])
        for p in players:
            veh_internal = p.get("vehicle", "")
            if not veh_internal or veh_internal == "DISCONNECTED":
                continue
            vtype = get_unit_type_abbrev(veh_internal)
            type_counts[vtype] += 1

        if not type_counts:
            continue

        # Build signature: sorted by count desc, then alpha
        sig_parts = sorted(type_counts.items(), key=lambda x: (-x[1], x[0]))
        signature = " ".join(f"{count}{abbr}" for abbr, count in sig_parts)

        entry = stats.setdefault(signature, {"comp_signature": signature, "wins": 0, "losses": 0})
        if is_win:
            entry["wins"] += 1
        else:
            entry["losses"] += 1

    result = list(stats.values())
    for r in result:
        r["total"] = r["wins"] + r["losses"]
        r["win_rate"] = round(r["wins"] / r["total"] * 100, 1) if r["total"] else 0
    result.sort(key=lambda x: x["total"], reverse=True)
    return result[:20]


async def get_player_consistency(squadron_short: str, min_games: int = 50) -> list[dict]:
    """Per-player performance variance.

    Returns list sorted by most recently played:
        [{uid, nick, avg_kills, std_kills, avg_deaths, std_deaths, games, consistency_score, last_played}, ...]
    """
    async with aiosqlite.connect(SQ_BATTLES_DB_PATH, timeout=30.0) as db:
        await db.execute("PRAGMA busy_timeout=30000;")
        # squadron_name in player_games_hist stores the short name (e.g. "DSPL")
        rows = await db.execute_fetchall(
            """SELECT UID, nick,
                      SUM(ground_kills + air_kills) as total_kills,
                      SUM(deaths) as total_deaths,
                      session_id,
                      MAX(endtime_unix) as last_played
               FROM player_games_hist
               WHERE squadron_name = ?
               GROUP BY UID, session_id""",
            (squadron_short,),
        )

    # Aggregate per-player
    player_data: dict[str, dict] = {}
    for uid, nick, kills, deaths, session_id, last_played in rows:
        entry = player_data.setdefault(uid, {"uid": uid, "nick": nick, "kills": [], "deaths": [], "last_played": 0})
        entry["nick"] = nick  # keep latest nick
        entry["kills"].append(kills or 0)
        entry["deaths"].append(deaths or 0)
        entry["last_played"] = max(entry["last_played"], last_played or 0)

    result = []
    for uid, data in player_data.items():
        games = len(data["kills"])
        if games < min_games:
            continue

        avg_kills = sum(data["kills"]) / games
        avg_deaths = sum(data["deaths"]) / games

        std_kills = math.sqrt(sum((k - avg_kills) ** 2 for k in data["kills"]) / games)
        std_deaths = math.sqrt(sum((d - avg_deaths) ** 2 for d in data["deaths"]) / games)

        # Consistency score: lower is more consistent (normalized std dev)
        consistency = (std_kills + std_deaths) / max(avg_kills + avg_deaths, 1)

        result.append({
            "uid": uid,
            "nick": data["nick"],
            "avg_kills": round(avg_kills, 2),
            "std_kills": round(std_kills, 2),
            "avg_deaths": round(avg_deaths, 2),
            "std_deaths": round(std_deaths, 2),
            "games": games,
            "consistency_score": round(consistency, 3),
            "last_played": data["last_played"],
        })

    result.sort(key=lambda x: x["avg_kills"] / max(x["avg_deaths"], 0.01), reverse=True)
    return result[:128]


async def get_matchup_history(squadron_short: str, start_ts: int = 0) -> dict:
    """Top opponents this squadron has won against and lost to.

    Returns:
        {
            "won_against":  [{opponent, wins, losses, total, win_rate}, ...up to 10],
            "lost_against": [{opponent, wins, losses, total, win_rate}, ...up to 10],
            "total_opponents": int,
        }
    """
    async with aiosqlite.connect(SQ_BATTLES_DB_PATH, timeout=30.0) as db:
        await db.execute("PRAGMA busy_timeout=30000;")
        rows = await db.execute_fetchall(
            """SELECT winning_sq, losing_sq
               FROM match_summary
               WHERE (winning_sq = ? OR losing_sq = ?)
                 AND endtime_unix >= ?""",
            (squadron_short, squadron_short, start_ts),
        )

    stats: dict[str, dict] = {}
    for winning_sq, losing_sq in rows:
        if not winning_sq or not losing_sq or winning_sq == losing_sq:
            continue
        opponent = losing_sq if winning_sq == squadron_short else winning_sq
        if not opponent:
            continue
        entry = stats.setdefault(opponent, {"opponent": opponent, "wins": 0, "losses": 0})
        if winning_sq == squadron_short:
            entry["wins"] += 1
        else:
            entry["losses"] += 1

    enriched = []
    for r in stats.values():
        r["total"] = r["wins"] + r["losses"]
        r["win_rate"] = round(r["wins"] / r["total"] * 100, 1) if r["total"] else 0
        enriched.append(r)

    won_against = sorted(enriched, key=lambda x: (x["wins"], x["total"]), reverse=True)[:10]
    lost_against = sorted(enriched, key=lambda x: (x["losses"], x["total"]), reverse=True)[:10]

    return {
        "won_against": won_against,
        "lost_against": lost_against,
        "total_opponents": len(enriched),
    }


async def get_time_performance(squadron_short: str) -> dict:
    """Win rate bucketed by hour of day (UTC).

    Returns dict keyed by hour (0-23):
        {hour: {wins, losses, total, win_rate}, ...}
    """
    async with aiosqlite.connect(SQ_BATTLES_DB_PATH, timeout=30.0) as db:
        await db.execute("PRAGMA busy_timeout=30000;")
        rows = await db.execute_fetchall(
            """SELECT endtime_unix, winning_sq, losing_sq
               FROM match_summary
               WHERE (winning_sq = ? OR losing_sq = ?)
                 AND endtime_unix > 0""",
            (squadron_short, squadron_short),
        )

    stats: dict[int, dict] = {}
    for endtime_unix, winning_sq, losing_sq in rows:
        hour = datetime.fromtimestamp(endtime_unix, tz=timezone.utc).hour
        entry = stats.setdefault(hour, {"wins": 0, "losses": 0})
        if winning_sq == squadron_short:
            entry["wins"] += 1
        else:
            entry["losses"] += 1

    result = {}
    for hour in sorted(stats.keys()):
        e = stats[hour]
        total = e["wins"] + e["losses"]
        result[hour] = {
            "wins": e["wins"],
            "losses": e["losses"],
            "total": total,
            "win_rate": round(e["wins"] / total * 100, 1) if total else 0,
        }
    return result


# ---------------------------------------------------------------------------
# Window-scoped player & squadron scoring. Python port of the
# computePerformanceScore + ratingCtes pipeline from server.js, used by the
# Weekly BR Report executor.
#
# The percentile distribution (benchmark) is built from the same in-window
# dataset, so scores represent ranking against peers who also played that week.
# ---------------------------------------------------------------------------

# Standard Library Imports

# Third-Party Library Imports

# Local Module Imports

# Score weights (mirror server.js:631 computePerformanceScore)
_W_KDR = 0.32
_W_HEAVY_RATE = 0.23
_W_KILLS_PER_GAME = 0.14
_W_GAMES_LOG = 0.10
_W_WIN_RATE = 0.06
_W_ASSISTS_PER_GAME = 0.06
_W_CAPTURES_PER_GAME = 0.04
_W_DEATHS_PER_GAME = 0.05  # lower-is-better

_METRIC_KEYS: Tuple[str, ...] = (
    "kdr",
    "kills_per_game",
    "heavy_rate",
    "win_rate",
    "assists_per_game",
    "captures_per_game",
    "deaths_per_game",
    "games_log",
)


def _rating_ctes(entity_expr: str) -> str:
    """Return the WITH-clause CTEs that produce per-session heavy scores.

    Direct port of server.js:647 ratingCtes(). The window predicate uses
    `endtime_unix BETWEEN ? AND ?` -- params order: (start_ts, end_ts).
    """
    return f"""
    WITH player_sessions AS (
        SELECT
            {entity_expr} AS entity_key,
            p.UID,
            p.session_id,
            SUM(p.ground_kills + p.air_kills) AS kills,
            SUM(p.assists) AS assists,
            SUM(p.captures) AS captures,
            SUM(p.deaths) AS deaths,
            MAX(CASE WHEN UPPER(p.victor_bool) = 'WIN' THEN 1 ELSE 0 END) AS win
        FROM player_games_hist p
        WHERE p.UID IS NOT NULL
            AND p.nick NOT LIKE 'coop/%'
            AND p.endtime_unix >= ?
            AND p.endtime_unix <= ?
        GROUP BY entity_key, p.UID, p.session_id
    ),
    leader_stats AS (
        SELECT ps.session_id, MAX(ps.kills) AS max_kills
        FROM player_sessions ps
        GROUP BY ps.session_id
    ),
    leader_counts AS (
        SELECT ps.session_id, COUNT(*) AS top_count
        FROM player_sessions ps
        JOIN leader_stats ls ON ls.session_id = ps.session_id
            AND ls.max_kills = ps.kills
        GROUP BY ps.session_id
    ),
    second_stats AS (
        SELECT ps.session_id, MAX(ps.kills) AS second_kills
        FROM player_sessions ps
        JOIN leader_stats ls ON ls.session_id = ps.session_id
        WHERE ps.kills < ls.max_kills
        GROUP BY ps.session_id
    ),
    scored_sessions AS (
        SELECT
            ps.*,
            CASE
                WHEN ps.kills >= 3
                    AND ps.kills = ls.max_kills
                    AND lc.top_count = 1
                    AND (ps.kills - COALESCE(ss.second_kills, 0)) >= 2
                    THEN MIN(1.0, (ps.kills - 2) / 2.0)
                WHEN ps.kills >= 3
                    AND ps.kills = ls.max_kills
                    AND lc.top_count = 1
                    THEN 0.6 * MIN(1.0, (ps.kills - 2) / 2.0)
                ELSE 0
            END AS heavy_score
        FROM player_sessions ps
        JOIN leader_stats ls ON ls.session_id = ps.session_id
        JOIN leader_counts lc ON lc.session_id = ps.session_id
        LEFT JOIN second_stats ss ON ss.session_id = ps.session_id
    )
    """


async def _fetch_rows(sql: str, params: Tuple[Any, ...]) -> List[Dict[str, Any]]:
    """Run a read-only query against sq_battles.db and return list-of-dicts."""
    async with aiosqlite.connect(
        f"file:{SQ_BATTLES_DB_PATH}?mode=ro", uri=True, timeout=30.0
    ) as db:
        await db.execute("PRAGMA busy_timeout=30000;")
        async with db.execute(sql, params) as cursor:
            cols = [c[0] for c in (cursor.description or [])]
            rows = await cursor.fetchall()
            return [dict(zip(cols, r)) for r in rows]


async def _query_player_aggregates(
    start_ts: int, end_ts: int
) -> List[Dict[str, Any]]:
    sql = _rating_ctes("p.UID") + """
        SELECT
            entity_key AS uid,
            COUNT(*) AS games,
            SUM(kills) AS total_kills,
            SUM(assists) AS total_assists,
            SUM(captures) AS total_captures,
            SUM(deaths) AS total_deaths,
            SUM(win) AS wins,
            SUM(heavy_score) AS heavy_score
        FROM scored_sessions
        GROUP BY entity_key
    """
    return await _fetch_rows(sql, (start_ts, end_ts))


async def _query_squadron_aggregates(
    start_ts: int, end_ts: int
) -> List[Dict[str, Any]]:
    sql = _rating_ctes("p.squadron_name") + """,
        squadron_sessions AS (
            SELECT
                entity_key,
                session_id,
                SUM(kills) AS kills,
                SUM(assists) AS assists,
                SUM(captures) AS captures,
                SUM(deaths) AS deaths,
                MAX(win) AS win,
                SUM(heavy_score) AS heavy_score
            FROM scored_sessions
            WHERE entity_key IS NOT NULL
                AND entity_key != 'UNKNOWN'
                AND entity_key != ''
            GROUP BY entity_key, session_id
        )
        SELECT
            entity_key AS squadron_name,
            COUNT(*) AS games,
            SUM(kills) AS total_kills,
            SUM(assists) AS total_assists,
            SUM(captures) AS total_captures,
            SUM(deaths) AS total_deaths,
            SUM(win) AS wins,
            SUM(heavy_score) AS heavy_score
        FROM squadron_sessions
        GROUP BY entity_key
    """
    return await _fetch_rows(sql, (start_ts, end_ts))


async def _query_uid_to_meta(
    start_ts: int, end_ts: int
) -> Dict[str, Tuple[str, str]]:
    """Map UID -> (most-recent nick, most-recent squadron_name) within window."""
    sql = """
        SELECT
            p.UID AS uid,
            p.nick AS nick,
            p.squadron_name AS squadron_name,
            MAX(p.endtime_unix) AS last_seen
        FROM player_games_hist p
        WHERE p.UID IS NOT NULL
            AND p.nick NOT LIKE 'coop/%'
            AND p.endtime_unix >= ?
            AND p.endtime_unix <= ?
        GROUP BY p.UID
    """
    rows = await _fetch_rows(sql, (start_ts, end_ts))
    out: Dict[str, Tuple[str, str]] = {}
    for r in rows:
        uid = str(r.get("uid") or "")
        if not uid:
            continue
        out[uid] = (str(r.get("nick") or ""), str(r.get("squadron_name") or ""))
    return out


def _normalize_rating_stats(row: Dict[str, Any]) -> Dict[str, float]:
    games = max(0, int(row.get("games") or 0))
    kills = max(0, int(row.get("total_kills") or 0))
    deaths = max(0, int(row.get("total_deaths") or 0))
    assists = max(0, int(row.get("total_assists") or 0))
    captures = max(0, int(row.get("total_captures") or 0))
    wins = max(0, int(row.get("wins") or 0))
    heavy = max(0.0, float(row.get("heavy_score") or 0))
    return {
        "games": float(games),
        "kdr": (kills / deaths) if deaths > 0 else float(kills),
        "kills_per_game": (kills / games) if games > 0 else 0.0,
        "heavy_rate": (heavy / games) if games > 0 else 0.0,
        "win_rate": (wins / games * 100.0) if games > 0 else 0.0,
        "assists_per_game": (assists / games) if games > 0 else 0.0,
        "captures_per_game": (captures / games) if games > 0 else 0.0,
        "deaths_per_game": (deaths / games) if games > 0 else 0.0,
        "games_log": math.log1p(games),
    }


def _build_benchmark(rows: List[Dict[str, Any]]) -> Dict[str, List[float]]:
    """Build sorted percentile distributions for each scoring metric."""
    normalized = [_normalize_rating_stats(r) for r in rows]
    return {m: sorted(float(n[m]) for n in normalized) for m in _METRIC_KEYS}


def _upper_bound(values: List[float], v: float) -> int:
    lo, hi = 0, len(values)
    while lo < hi:
        mid = (lo + hi) // 2
        if values[mid] <= v:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _lower_bound(values: List[float], v: float) -> int:
    lo, hi = 0, len(values)
    while lo < hi:
        mid = (lo + hi) // 2
        if values[mid] < v:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _metric_percentile(
    value: float, values: List[float], lower_is_better: bool = False
) -> float:
    if not values:
        return 0.0
    if lower_is_better:
        return (len(values) - _lower_bound(values, value)) / len(values)
    return _upper_bound(values, value) / len(values)


def _compute_performance_score(
    row: Dict[str, Any], benchmark: Dict[str, List[float]]
) -> float:
    s = _normalize_rating_stats(row)
    weighted = (
        _W_KDR * _metric_percentile(s["kdr"], benchmark["kdr"])
        + _W_HEAVY_RATE * _metric_percentile(s["heavy_rate"], benchmark["heavy_rate"])
        + _W_KILLS_PER_GAME
        * _metric_percentile(s["kills_per_game"], benchmark["kills_per_game"])
        + _W_GAMES_LOG * _metric_percentile(s["games_log"], benchmark["games_log"])
        + _W_WIN_RATE * _metric_percentile(s["win_rate"], benchmark["win_rate"])
        + _W_ASSISTS_PER_GAME
        * _metric_percentile(s["assists_per_game"], benchmark["assists_per_game"])
        + _W_CAPTURES_PER_GAME
        * _metric_percentile(s["captures_per_game"], benchmark["captures_per_game"])
        + _W_DEATHS_PER_GAME
        * _metric_percentile(
            s["deaths_per_game"], benchmark["deaths_per_game"], lower_is_better=True
        )
    )
    sample = max(0.0, min(1.0, math.sqrt(s["games"] / 10.0)))
    return round(max(0.0, min(5.0, 5.0 * weighted * sample)), 2)


async def player_scores(start_ts: int, end_ts: int) -> Dict[str, Dict[str, Any]]:
    """Return {uid: {nick, squadron_name, score, games, kdr, win_rate, kills_per_game}}."""
    rows = await _query_player_aggregates(start_ts, end_ts)
    if not rows:
        return {}
    benchmark = _build_benchmark(rows)
    meta = await _query_uid_to_meta(start_ts, end_ts)
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        uid = str(r.get("uid") or "")
        if not uid:
            continue
        norm = _normalize_rating_stats(r)
        score = _compute_performance_score(r, benchmark)
        nick, squadron = meta.get(uid, ("", ""))
        out[uid] = {
            "uid": uid,
            "nick": nick,
            "squadron_name": squadron,
            "score": score,
            "games": int(norm["games"]),
            "kdr": norm["kdr"],
            "win_rate": norm["win_rate"],
            "kills_per_game": norm["kills_per_game"],
        }
    return out


async def squadron_scores(start_ts: int, end_ts: int) -> Dict[str, Dict[str, Any]]:
    """Return {squadron_name: {score, games, kdr, win_rate, kills_per_game}}."""
    rows = await _query_squadron_aggregates(start_ts, end_ts)
    if not rows:
        return {}
    benchmark = _build_benchmark(rows)
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        sq = str(r.get("squadron_name") or "")
        if not sq:
            continue
        norm = _normalize_rating_stats(r)
        score = _compute_performance_score(r, benchmark)
        out[sq] = {
            "squadron_name": sq,
            "score": score,
            "games": int(norm["games"]),
            "kdr": norm["kdr"],
            "win_rate": norm["win_rate"],
            "kills_per_game": norm["kills_per_game"],
        }
    return out


def top_n_squadrons_with_top_k_players_from_maps(
    sq_map: Dict[str, Dict[str, Any]],
    pl_map: Dict[str, Dict[str, Any]],
    n: int = 20,
    k: int = 5,
) -> List[Dict[str, Any]]:
    """Sync helper: top N squadrons + top K players from already-computed maps.

    Lets a caller pay the cost of `squadron_scores`/`player_scores` once and
    then synthesize multiple report payloads (wildcard + per-squadron) from
    the same data without re-hitting the DB.
    """
    ranked = sorted(
        sq_map.values(),
        key=lambda r: (-float(r["score"]), -int(r["games"]), str(r["squadron_name"])),
    )[:n]

    by_squadron: Dict[str, List[Dict[str, Any]]] = {}
    for p in pl_map.values():
        s = str(p.get("squadron_name") or "")
        if not s:
            continue
        by_squadron.setdefault(s, []).append(p)

    payload: List[Dict[str, Any]] = []
    for r in ranked:
        s = str(r["squadron_name"])
        roster = sorted(
            by_squadron.get(s, []),
            key=lambda p: (-float(p["score"]), -int(p["games"]), str(p.get("nick") or "")),
        )[:k]
        payload.append({**r, "top_players": roster})
    return payload


def squadron_report_for_variants_from_maps(
    sq_map: Dict[str, Dict[str, Any]],
    pl_map: Dict[str, Dict[str, Any]],
    name_variants: List[str],
    k: int = 15,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Sync helper: per-squadron payload from already-computed maps."""
    sq_row: Optional[Dict[str, Any]] = None
    for v in name_variants:
        if not v:
            continue
        if v in sq_map:
            sq_row = sq_map[v]
            break

    variant_set = {v for v in name_variants if v}
    roster = [p for p in pl_map.values() if str(p.get("squadron_name") or "") in variant_set]
    roster.sort(
        key=lambda p: (-float(p["score"]), -int(p["games"]), str(p.get("nick") or ""))
    )
    return sq_row, roster[:k]


async def top_n_squadrons_with_top_k_players(
    start_ts: int, end_ts: int, n: int = 20, k: int = 5
) -> List[Dict[str, Any]]:
    """Wildcard-mode payload: top N squadrons by score, each with their top K players.

    Convenience wrapper that fetches the maps then calls the `_from_maps` helper.
    Prefer the explicit two-step (compute maps once, call from-maps multiple
    times) when building reports for many subscribers.
    """
    sq_map = await squadron_scores(start_ts, end_ts)
    pl_map = await player_scores(start_ts, end_ts)
    return top_n_squadrons_with_top_k_players_from_maps(sq_map, pl_map, n=n, k=k)


async def squadron_report_for_variants(
    start_ts: int,
    end_ts: int,
    name_variants: List[str],
    k: int = 15,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Per-squadron mode payload: best-matching squadron row + its top K players.

    Tries name_variants in order against the squadron name appearing in
    player_games_hist (long_name, tag_name, short_name). Returns (None, [])
    if no variant matched and no players in window carry any of the variants.
    """
    sq_map = await squadron_scores(start_ts, end_ts)
    pl_map = await player_scores(start_ts, end_ts)
    return squadron_report_for_variants_from_maps(sq_map, pl_map, name_variants, k=k)


def br_color_int(max_br: float) -> int:
    """Map a BR value to an embed sidebar color (matches /schedule color bands)."""
    if max_br >= 13.0:
        return 0xE74C3C
    if max_br >= 10.0:
        return 0xE67E22
    if max_br >= 7.0:
        return 0xF1C40F
    if max_br >= 4.0:
        return 0x2ECC71
    return 0x3498DB


__all__ = [
    "player_scores",
    "squadron_scores",
    "top_n_squadrons_with_top_k_players",
    "top_n_squadrons_with_top_k_players_from_maps",
    "squadron_report_for_variants",
    "squadron_report_for_variants_from_maps",
    "br_color_int",
]
