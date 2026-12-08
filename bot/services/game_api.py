"""War Thunder game API: the calls into the game API backend (see
game_backend), the squadron leaderboard in squadrons.db and the squadron
points per game in points.db.
"""
import asyncio
import logging
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Dict, Optional, Tuple

import aiosqlite

from bot.config import POINTS_DB_PATH, SQUADRONS_DB_PATH
from bot.services import game_backend
from bot.services.game_backend import ClanInfoError, GameApiUnavailable  # noqa: F401 (re-exported)
from bot.storage.files import compress_json, decompress_json

# ---------------------------------------------------------------------------
# Game API calls. The backend does the requests; these check the arguments and
# raise GameApiUnavailable when no backend is installed.
# ---------------------------------------------------------------------------


async def obtain_clans_leaderboard(start=0, count=5):
    """The squadron leaderboard sorted by rating: a list of dicts (``clan_id``,
    ``tag``, ``long_name``, ``clanrating``, ``members``, ...)."""
    return await game_backend.backend().leaderboard(start, count)


async def obtain_clan_new_points(
    clan_name: str,
    max_retries: int = 5,
    base_wait: float = 2.0,
) -> Tuple[Dict[str, Dict[str, Any]], int]:
    """Clan member points by long name: ({uid: {"nick", "points"}}, total),
    highest points first, or ({}, 0) when the caller should retry later.

    Raises:
        ClanInfoError: If all retries are exhausted or the answer is unusable.
    """
    if not clan_name or not clan_name.strip():
        raise ValueError("clan_name must be a non-empty string")
    return await game_backend.backend().clan_points(clan_name, max_retries, base_wait)


async def obtain_player_data_api(player_uid: str, raw: bool = False):
    """A player's profile by uid (nick, userID, clanTag, clanName, clanID,
    lastDay, vehicles), or {} when the caller should retry later."""
    if not player_uid or not player_uid.strip():
        raise ValueError("player_uid must be a non-empty string")
    return await game_backend.backend().player_data(player_uid, raw)


async def obtain_clan_info_api(
    squadron_key: str,
    key_type: str,  # must be one of: "clanName", "clanTag", "clanID"
    max_retries: int = 5,
    base_wait: float = 2.0,
):
    """A squadron's summary (tag, points, ground_kills, air_kills, deaths,
    battles, wins, member_count, member_uids, member_points), or {} when the
    caller should retry later.

    Raises:
        ValueError: If ``squadron_key`` is empty or ``key_type`` is invalid.
        ClanInfoError: If all retries are exhausted or parsing fails.
    """
    if not squadron_key or not squadron_key.strip():
        raise ValueError("squadron_key must be a non-empty string")
    if key_type not in ("clanName", "clanTag", "clanID"):
        raise ValueError("key_type must be one of: 'clanName', 'clanTag', 'clanID'")
    return await game_backend.backend().clan_info(squadron_key, key_type, max_retries, base_wait)


# ---------------------------------------------------------------------------
# squadrons.db: the leaderboard upsert.
# ---------------------------------------------------------------------------

_SQUADRON_COLUMNS = {
    "position": "INTEGER",
    "description": "TEXT",
    "slogan": "TEXT",
    "region": "TEXT",
    "members": "INTEGER",
    "wins": "INTEGER",
    "battles": "INTEGER",
    "a_kills": "INTEGER",
    "g_kills": "INTEGER",
    "deaths": "INTEGER",
    "playtime": "INTEGER",
    "clanrating": "INTEGER",
}

# squadrons_data columns written per clan, in the order of the leaderboard row keys.
_UPSERT_FIELDS = [
    ("clan_id", "clan_id"), ("position", "position"), ("long_name", "long_name"),
    ("short_name", "short_name"), ("tag_name", "tag"), ("description", "description"),
    ("slogan", "slogan"), ("region", "region"), ("members", "members"), ("wins", "wins"),
    ("battles", "battles"), ("a_kills", "a_kills"), ("g_kills", "g_kills"), ("deaths", "deaths"),
    ("playtime", "playtime"), ("clanrating", "clanrating"),
]


async def _ensure_squadrons_schema(db) -> None:
    """Create squadrons_data, and add the columns an older file lacks."""
    await db.execute("""
        CREATE TABLE IF NOT EXISTS squadrons_data (
            clan_id       INTEGER PRIMARY KEY,
            long_name     TEXT UNIQUE,
            short_name    TEXT UNIQUE,
            tag_name      TEXT
        )
    """)
    await db.commit()
    async with db.execute("PRAGMA table_info(squadrons_data);") as cursor:
        existing_cols = {row[1] for row in await cursor.fetchall()}
    for col, typ in _SQUADRON_COLUMNS.items():
        if col in existing_cols:
            continue
        try:
            await db.execute(f"ALTER TABLE squadrons_data ADD COLUMN {col} {typ}")
            logging.info(f"[SQ-DB] Added missing column: {col} ({typ})")
        except Exception as e:
            logging.warning(f"[SQ-DB] Could not add column {col}: {e}")
    await db.commit()


async def _scalar(db, sql: str, params=()) -> Any:
    async with db.execute(sql, params) as cursor:
        row = await cursor.fetchone()
    return row[0] if row is not None else 0


async def _replace_board(db, clans: list) -> int:
    """Zero every rating and rank, then write the fresh board, in one commit:
    a squadron that left the top N keeps no stale rank, and no reader sees a
    board of zeros. Returns the number of squadrons written."""
    await db.execute("UPDATE squadrons_data SET clanrating = 0, position = NULL")
    columns = ", ".join(col for col, _ in _UPSERT_FIELDS)
    sql = f"INSERT OR REPLACE INTO squadrons_data ({columns}) VALUES ({', '.join('?' * len(_UPSERT_FIELDS))})"
    inserted = 0
    for clan in clans:
        try:
            await db.execute(sql, tuple(clan[key] for _, key in _UPSERT_FIELDS))
            inserted += 1
        except Exception as e:
            logging.error(f"[SQ-DB] Failed to insert {clan.get('long_name')}: {e}")
    await db.commit()
    return inserted


async def _reset_members_after_season_end(db, old_total: int) -> None:
    """A total under half a sizeable earlier one means the season rolled
    over: zero the member points so squadron pages do not show last season's
    numbers until the slower points loop catches up."""
    new_total = await _scalar(db, "SELECT COALESCE(SUM(clanrating), 0) FROM squadrons_data")
    if old_total > 10000 and new_total < old_total * 0.5:
        logging.warning(
            f"[SQ-DB] Season reset detected (old={old_total}, new={new_total}). "
            "Resetting squadron_members.points to 0."
        )
        await db.execute("UPDATE squadron_members SET points = 0")
        await db.commit()
        logging.info("[SQ-DB] Member points reset complete.")


async def _log_board_stats(db) -> None:
    async with db.execute("""
        SELECT
            COUNT(*) AS total_rows,
            SUM(CASE WHEN clanrating > 0 THEN 1 ELSE 0 END) AS active_rows,
            SUM(CASE WHEN clanrating = 0 AND position IS NOT NULL THEN 1 ELSE 0 END) AS stale_ranked_rows
        FROM squadrons_data
    """) as cursor:
        row = await cursor.fetchone()
    total_rows, active_rows, stale_ranked_rows = row if row else (0, 0, 0)
    logging.info("[SQ-DB] Post-refresh stats: total=%s active=%s stale_ranked=%s",
                 total_rows, active_rows, stale_ranked_rows)


async def save_squadrons_to_db(count: int = 1000):
    """Fetch top squadrons via Game API and upsert into squadrons.db.

    Adds missing columns, writes the fresh board, and when the total rating
    fell by more than half (a season reset) zeroes the member points.

    Args:
        count: Number of top squadrons to fetch from the leaderboard.

    Returns:
        Number of squadrons inserted or updated.
    """
    logging.info(f"[SQ-DB] Fetching top {count} squadrons via Game API...")
    try:
        clans = await obtain_clans_leaderboard(start=0, count=count)
    except Exception as e:
        logging.error(f"[SQ-DB] Failed to fetch leaderboard: {e}")
        raise
    if not clans:
        logging.warning("[SQ-DB] No clans returned from API")
        return 0

    async with aiosqlite.connect(SQUADRONS_DB_PATH, timeout=30.0) as db:
        await db.execute("PRAGMA busy_timeout=30000;")
        await _ensure_squadrons_schema(db)
        # The old top N only, so a refresh with a smaller count compares like
        # with like and is not read as a season reset.
        old_total = await _scalar(
            db,
            "SELECT COALESCE(SUM(clanrating), 0) FROM "
            "(SELECT clanrating FROM squadrons_data ORDER BY clanrating DESC LIMIT ?)",
            (len(clans),),
        )
        inserted = await _replace_board(db, clans)
        await _reset_members_after_season_end(db, old_total)
        await _log_board_stats(db)

    logging.info(f"[SQ-DB] Done. Inserted/updated {inserted} squadrons.")
    return inserted


# ---------------------------------------------------------------------------
# Squadron points per game (points.db): the frame-points cache written at
# ingest and the per-game point diffs, with a short-lived cache of live squadron
# points for the ingest path.
# ---------------------------------------------------------------------------

_POINTS_DB = POINTS_DB_PATH
_POINTS_DB_READY = False

# In-process cache of squadron-name → clan_id resolutions used by _apply_game_points.
# Cleared periodically — squadrons_data is the authority and renames are rare.
_CLAN_ID_CACHE: dict[str, int] = {}
_CLAN_ID_CACHE_AT: float = 0.0
_CLAN_ID_CACHE_TTL = 300.0


def _resolve_clan_id_for_points(squadron_name: str) -> int:
    """Resolve a squadron's clan_id by name (long_name preferred, then short_name).

    Returns -1 if not found - the caller treats this as "orphan" but still
    persists data under that sentinel so it isn't lost.
    """
    global _CLAN_ID_CACHE, _CLAN_ID_CACHE_AT
    now = time.time()
    if now - _CLAN_ID_CACHE_AT > _CLAN_ID_CACHE_TTL:
        _CLAN_ID_CACHE = {}
        _CLAN_ID_CACHE_AT = now

    key = (squadron_name or "").lower()
    if not key:
        return -1
    cached = _CLAN_ID_CACHE.get(key)
    if cached is not None:
        return cached

    try:
        with sqlite3.connect(SQUADRONS_DB_PATH) as con:
            row = con.execute(
                "SELECT clan_id FROM squadrons_data "
                "WHERE LOWER(long_name) = ? OR LOWER(short_name) = ? LIMIT 1",
                (key, key),
            ).fetchone()
            cid = int(row[0]) if row and row[0] is not None else -1
    except sqlite3.Error as e:
        logging.warning("[POINTS] clan id lookup failed for %s: %s", squadron_name, e)
        cid = -1

    _CLAN_ID_CACHE[key] = cid
    return cid

def _points_db_init(db_path: str | None = None) -> None:
    """Initialize the points SQLite database schema.

    Creates the ``profile_member_points``, ``profile_totals``, and
    ``game_cache`` tables if they do not already exist, and enables
    WAL journal mode. Subsequent calls are no-ops unless ``db_path``
    changes the target file.

    Args:
        db_path: Optional override for the database file path.
            Defaults to ``_POINTS_DB`` under the storage volume.
    """
    global _POINTS_DB, _POINTS_DB_READY
    if db_path: _POINTS_DB = db_path
    if _POINTS_DB_READY: return
    # Schema is keyed on clan_id.
    with sqlite3.connect(_POINTS_DB) as con:
        con.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        PRAGMA foreign_keys=ON;

        CREATE TABLE IF NOT EXISTS profile_member_points(
          clan_id  INTEGER NOT NULL,
          squadron TEXT NOT NULL,
          uid      TEXT NOT NULL,
          points   INTEGER NOT NULL,
          PRIMARY KEY (clan_id, uid)
        );
        CREATE INDEX IF NOT EXISTS idx_pmp_squadron ON profile_member_points(squadron);

        CREATE TABLE IF NOT EXISTS profile_totals(
          clan_id  INTEGER PRIMARY KEY,
          squadron TEXT NOT NULL,
          total    INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS game_cache(
          game_id      TEXT NOT NULL,
          clan_id      INTEGER NOT NULL,
          squadron     TEXT NOT NULL,
          diffs_json   TEXT NOT NULL,
          diff_total   INTEGER NOT NULL,
          updated_json TEXT NOT NULL,
          created_at   REAL NOT NULL DEFAULT (strftime('%s','now')),
          PRIMARY KEY (game_id, clan_id)
        );
        """)
    _POINTS_DB_READY = True

def _points_conn() -> sqlite3.Connection:
    """Open a WAL-mode SQLite connection to the points database.

    Returns:
        A ``sqlite3.Connection`` with ``isolation_level=None`` (autocommit),
        WAL journal mode, and ``NORMAL`` synchronous pragma already set.
    """
    con = sqlite3.connect(_POINTS_DB, timeout=10, isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA synchronous=NORMAL;")
    return con

def _cached_game_points(
    game_id: str,
    squadron: str,
) -> Optional[tuple[dict[str, int], int, dict[str, int]]]:
    """Return this game's stored diffs for *squadron*, or None when not stored.

    ``_apply_game_points`` consults the same row, but only after the caller has
    already paid for a live points fetch. Checking first lets a re-processed
    game skip the network entirely.

    Args:
        game_id: Hex session ID.
        squadron: Squadron long name.

    Returns:
        The ``(diffs, diff_total, updated)`` triple, or None on a miss.
    """
    clan_id = _resolve_clan_id_for_points(squadron)
    try:
        with _points_conn() as con:
            row = con.execute(
                "SELECT diffs_json, diff_total, updated_json FROM game_cache WHERE game_id=? AND clan_id=?",
                (game_id, clan_id)
            ).fetchone()
    except Exception as e:
        logging.warning("[POINTS] game_cache lookup failed for %s/%s: %s", game_id, squadron, e)
        return None
    if not row:
        return None
    return decompress_json(row[0]), int(row[1]), decompress_json(row[2])


def _write_game_points(con: sqlite3.Connection, game_id: str, clan_id: int, squadron: str,
                       member_points: list[tuple[str, int]], total: int,
                       diffs: dict[str, int], diff_total: int, updated: dict[str, int],
                       cache_verb: str = "INSERT") -> None:
    """Upsert the members' and the squadron's points and cache this game's
    result (inside the caller's transaction)."""
    if member_points:
        con.executemany(
            """INSERT INTO profile_member_points (clan_id, squadron, uid, points)
               VALUES (?,?,?,?)
               ON CONFLICT(clan_id, uid) DO UPDATE SET
                 points=excluded.points,
                 squadron=excluded.squadron""",
            [(clan_id, squadron, uid, int(pts)) for uid, pts in member_points]
        )
    con.execute(
        """INSERT INTO profile_totals (clan_id, squadron, total)
           VALUES (?,?,?)
           ON CONFLICT(clan_id) DO UPDATE SET
             total=excluded.total,
             squadron=excluded.squadron""",
        (clan_id, squadron, int(total))
    )
    con.execute(
        f"""{cache_verb} INTO game_cache
           (game_id, clan_id, squadron, diffs_json, diff_total, updated_json, created_at)
           VALUES (?,?,?,?,?,?,?)""",
        (game_id, clan_id, squadron, compress_json(diffs), int(diff_total), compress_json(updated), time.time())
    )


@contextmanager
def _immediate_transaction(con: sqlite3.Connection):
    con.execute("BEGIN IMMEDIATE")
    try:
        yield
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def record_frame_points(
    game_id: str,
    squadron: str,
    diffs: dict[str, int],
    diff_total: int,
    updated: dict[str, int],
) -> None:
    """Store a diff that came from the Spectra frame, not from the game API.

    The snapshot tables are what the game API path subtracts from. A squadron
    whose games all come from the frame would leave them frozen, so the next
    game that does fall back would report the change of every game since. This
    writes the same rows ``_apply_game_points`` would have written.

    Args:
        game_id: Hex session ID.
        squadron: Squadron long name.
        diffs: Per-UID point change for this match.
        diff_total: Squadron point change for this match.
        updated: Per-UID points after the match, plus a ``"total"`` key.
    """
    _points_db_init(str(_POINTS_DB))
    clan_id = _resolve_clan_id_for_points(squadron)
    members = [(uid, pts) for uid, pts in updated.items() if uid != "total"]
    try:
        with _points_conn() as con, _immediate_transaction(con):
            _write_game_points(con, game_id, clan_id, squadron, members, int(updated.get("total", 0)),
                               diffs, diff_total, updated, cache_verb="INSERT OR REPLACE")
    except Exception as e:
        logging.warning("[POINTS] failed to store frame points for %s/%s: %s", game_id, squadron, e)


def _previous_points(con: sqlite3.Connection, clan_id: int, team_uids: set[str]) -> tuple[dict[str, int], int]:
    """({uid: points}, squadron total) as last stored."""
    prev_rows = []
    if team_uids:
        placeholders = ",".join("?" * len(team_uids))
        prev_rows = con.execute(
            f"SELECT uid, points FROM profile_member_points WHERE clan_id=? AND uid IN ({placeholders})",
            (clan_id, *team_uids)
        ).fetchall()
    total_row = con.execute("SELECT total FROM profile_totals WHERE clan_id=?", (clan_id,)).fetchone()
    return {u: int(p) for u, p in prev_rows}, int(total_row[0]) if total_row else 0


def _apply_game_points(
    game_id: str,
    squadron: str,
    team_uids: set[str],
    curr_points_by_uid: dict[str, int],
    curr_total: int,
) -> tuple[dict[str, int], int, dict[str, int]]:
    """
    Returns (diffs, diff_total, updated_snapshot)
      diffs:      {uid: delta} with rule: if previous==0 → delta=0
      diff_total: curr_total - prev_total
      updated:    {uid: curr, ..., "total": curr_total}
    Cached by (game_id, squadron) for replay idempotency.
    """
    team_uids = {str(u) for u in team_uids}
    clan_id = _resolve_clan_id_for_points(squadron)

    with _points_conn() as con:
        row = con.execute(
            "SELECT diffs_json, diff_total, updated_json FROM game_cache WHERE game_id=? AND clan_id=?",
            (game_id, clan_id)
        ).fetchone()
        if row:
            return decompress_json(row[0]), int(row[1]), decompress_json(row[2])

        with _immediate_transaction(con):
            return _diff_and_store(con, game_id, clan_id, squadron, team_uids, curr_points_by_uid, curr_total)


def _diff_and_store(con: sqlite3.Connection, game_id: str, clan_id: int, squadron: str, team_uids: set[str],
                    curr_points_by_uid: dict[str, int], curr_total: int):
    """The game's diffs against the stored points, stored in turn."""
    prev, prev_total = _previous_points(con, clan_id, team_uids)
    updated = {uid: int(curr_points_by_uid.get(uid, 0)) for uid in team_uids}
    # A member with no earlier points has no change to show.
    diffs = {uid: 0 if prev.get(uid, 0) == 0 else updated[uid] - prev[uid] for uid in team_uids}
    diff_total = int(curr_total) - prev_total
    updated["total"] = int(curr_total)

    if diff_total == 0 and any(d != 0 for d in diffs.values()):
        logging.warning(
            f"[POINTS-DEBUG] Squadron diff=0 but players changed! "
            f"game={game_id}, squadron={squadron}, "
            f"curr_total={curr_total}, prev_total={prev_total}, "
            f"player_diffs={diffs}"
        )

    _write_game_points(con, game_id, clan_id, squadron,
                       [(uid, updated[uid]) for uid in team_uids], int(curr_total),
                       diffs, diff_total, updated)
    return diffs, diff_total, updated


# Short-lived cache of live squadron points, used by the autolog ingest path
# only. A squadron that plays several games in one batch would otherwise send an
# identical live points request for each one.
#
# This does not change the diffs. obtain_clan_new_points returns the squadron's
# points as they stand right now, which already include every game they have
# finished. Two calls seconds apart return the same number, so the second game
# already diffs to zero today. The TTL is short enough that a squadron finishing
# a new game mid-batch is picked up on their next game instead.
#
# Deliberately not inside obtain_clan_new_points: the points loop, /points, and
# /meta all call that directly and want a live read.
_INGEST_POINTS_CACHE: dict[str, tuple[float, Tuple[Dict[str, Dict[str, Any]], int]]] = {}
_INGEST_POINTS_TTL = 60.0
_INGEST_POINTS_LOCKS: dict[str, asyncio.Lock] = {}


async def _ingest_clan_points(squadron: str) -> Tuple[Dict[str, Dict[str, Any]], int]:
    """Fetch a squadron's points for the ingest path, reusing a recent result.

    Args:
        squadron: Squadron long name.

    Returns:
        The ``(ratings, total)`` pair from ``obtain_clan_new_points``.
    """
    now = time.monotonic()
    hit = _INGEST_POINTS_CACHE.get(squadron)
    if hit is not None and now - hit[0] < _INGEST_POINTS_TTL:
        return hit[1]

    # One fetch per squadron even when several games for it start together.
    lock = _INGEST_POINTS_LOCKS.setdefault(squadron, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        hit = _INGEST_POINTS_CACHE.get(squadron)
        if hit is not None and now - hit[0] < _INGEST_POINTS_TTL:
            return hit[1]

        result = await obtain_clan_new_points(squadron)
        # ({}, 0) asks the caller to retry later, so don't
        # cache that or the whole batch inherits the empty answer.
        if result[0] or result[1]:
            _INGEST_POINTS_CACHE[squadron] = (time.monotonic(), result)
            if len(_INGEST_POINTS_CACHE) > 512:
                cutoff = time.monotonic() - _INGEST_POINTS_TTL
                for name in [k for k, v in _INGEST_POINTS_CACHE.items() if v[0] < cutoff]:
                    _INGEST_POINTS_CACHE.pop(name, None)
                    _INGEST_POINTS_LOCKS.pop(name, None)
        return result


async def get_point_diff(
    game_id: str,
    team: Dict[str, Any],
) -> Tuple[Dict[str, int], int, Dict[str, int]]:
    """
    Fast per-game diffs using SQLite (no JSON files).
    Returns (per-UID diffs, total diff, updated snapshot).
    """
    _points_db_init(str(_POINTS_DB))

    squadron = team["squadron_long"]
    team_uids = { str(p["uid"]) for p in team.get("players", []) }

    # A game already in game_cache needs no live points at all. Check first, so a
    # re-processed game costs one SQLite read instead of a game API round trip.
    cached = _cached_game_points(game_id, squadron)
    if cached is not None:
        return cached
    if not game_backend.available():
        return {}, 0, {}

    # Pull current snapshot from your (already correct) parser
    clan_ratings, total_score = await _ingest_clan_points(squadron)
    if not clan_ratings and total_score == 0:
        # no live points now (or no backend): the caller can retry later
        return {}, 0, {}

    # per-UID points for this team
    curr_points_by_uid = { uid: int((clan_ratings.get(uid) or {}).get("points", 0)) for uid in team_uids }

    diffs, diff_total, updated = _apply_game_points(
        game_id=game_id,
        squadron=squadron,
        team_uids=team_uids,
        curr_points_by_uid=curr_points_by_uid,
        curr_total=int(total_score),
    )
    return diffs, diff_total, updated
