"""sq_battles.db tables: match_logs and the rollup summary tables."""
from __future__ import annotations

import json
import sqlite3
import time

# ---------------------------------------------------------------------------
# Summary tables built from player_games_hist, so the API reads thousands of
# rows for a leaderboard instead of millions.
#
# - pgh_day: one row per (UTC day, player, squadron, vehicle) with summed stats.
# - player_profile: latest nick and squadron per player.
# - player_nicks: every nick a player used, for search and rename history.
#
# Each table is derived. A day is rebuilt from player_games_hist with a delete
# and an insert in one transaction, so a rebuild is always exact, also when a
# session is written again by the upsert.
# ---------------------------------------------------------------------------

DAY_SECONDS = 86400

SCHEMA_SQL = [
    """
    CREATE TABLE IF NOT EXISTS pgh_day (
        day              INTEGER NOT NULL,
        uid              TEXT    NOT NULL,
        clan_id          INTEGER NOT NULL,
        squadron_name    TEXT    NOT NULL,
        vehicle_internal TEXT    NOT NULL,
        vehicle          TEXT,
        battles          INTEGER NOT NULL,
        wins             INTEGER NOT NULL,
        ground_kills     INTEGER NOT NULL,
        air_kills        INTEGER NOT NULL,
        assists          INTEGER NOT NULL,
        captures         INTEGER NOT NULL,
        deaths           INTEGER NOT NULL,
        heavy            REAL    NOT NULL DEFAULT 0,
        PRIMARY KEY (day, uid, clan_id, squadron_name, vehicle_internal)
    ) WITHOUT ROWID
    """,
    "CREATE INDEX IF NOT EXISTS idx_pghd_uid ON pgh_day(uid, day)",
    "CREATE INDEX IF NOT EXISTS idx_pghd_vehicle ON pgh_day(vehicle_internal, day)",
    """
    CREATE TABLE IF NOT EXISTS player_profile (
        uid           TEXT PRIMARY KEY,
        nick          TEXT NOT NULL,
        squadron_name TEXT,
        clan_id       INTEGER,
        first_seen    INTEGER NOT NULL,
        last_seen     INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS player_nicks (
        uid       TEXT    NOT NULL,
        nick      TEXT    NOT NULL,
        last_seen INTEGER NOT NULL,
        PRIMARY KEY (uid, nick)
    ) WITHOUT ROWID
    """,
    "CREATE INDEX IF NOT EXISTS idx_player_nicks_last_seen ON player_nicks(last_seen)",
    """
    CREATE TABLE IF NOT EXISTS rollup_state (
        key   TEXT PRIMARY KEY,
        value INTEGER
    )
    """,
]

# clan_id 0 means "not known"; the WITHOUT ROWID key cannot hold NULL.
DELETE_DAYS_SQL = "DELETE FROM pgh_day WHERE day >= ? AND day <= ?"
# heavy: the performance rating's "carried the game" score. A player gets it
# when they are the only top killer of the session with 3 or more kills.
# Coop rows do not take part, as in the old API rating query.
INSERT_DAYS_SQL = """
    WITH r AS (
        SELECT endtime_unix, UID, clan_id, squadron_name, vehicle_internal, vehicle,
               victor_bool, ground_kills, air_kills, assists, captures, deaths, session_id,
               CASE WHEN nick LIKE 'coop/%' THEN NULL ELSE ground_kills + air_kills END AS k
        FROM player_games_hist
        WHERE endtime_unix >= ? AND endtime_unix < ?
    ), r1 AS (
        SELECT r.*, MAX(k) OVER (PARTITION BY session_id) AS mx FROM r
    ), r2 AS (
        SELECT r1.*,
               SUM(CASE WHEN k = mx THEN 1 ELSE 0 END) OVER (PARTITION BY session_id) AS top_count,
               MAX(CASE WHEN k < mx THEN k END) OVER (PARTITION BY session_id) AS second
        FROM r1
    )
    INSERT INTO pgh_day
        (day, uid, clan_id, squadron_name, vehicle_internal, vehicle,
         battles, wins, ground_kills, air_kills, assists, captures, deaths, heavy)
    SELECT
        endtime_unix / 86400,
        UID,
        COALESCE(clan_id, 0),
        squadron_name,
        COALESCE(vehicle_internal, ''),
        MAX(vehicle),
        COUNT(*),
        SUM(CASE WHEN UPPER(victor_bool) = 'WIN' THEN 1 ELSE 0 END),
        SUM(ground_kills),
        SUM(air_kills),
        SUM(assists),
        SUM(captures),
        SUM(deaths),
        SUM(CASE
                WHEN k >= 3 AND k = mx AND top_count = 1 AND k - COALESCE(second, 0) >= 2
                    THEN MIN(1.0, (k - 2) / 2.0)
                WHEN k >= 3 AND k = mx AND top_count = 1
                    THEN 0.6 * MIN(1.0, (k - 2) / 2.0)
                ELSE 0
            END)
    FROM r2
    GROUP BY 1, 2, 3, 4, 5
"""

# Bare columns come from the row that holds MAX(endtime_unix) (SQLite rule for
# a query with one MAX aggregate).
UPSERT_PROFILES_SQL = """
    INSERT INTO player_profile (uid, nick, squadron_name, clan_id, first_seen, last_seen)
    SELECT UID, nick, squadron_name, clan_id, MIN(endtime_unix), MAX(endtime_unix)
    FROM player_games_hist
    WHERE endtime_unix >= ? AND endtime_unix < ?
      AND nick NOT LIKE 'coop/%'
    GROUP BY UID
    ON CONFLICT(uid) DO UPDATE SET
        nick          = CASE WHEN excluded.last_seen >= player_profile.last_seen THEN excluded.nick ELSE player_profile.nick END,
        squadron_name = CASE WHEN excluded.last_seen >= player_profile.last_seen THEN excluded.squadron_name ELSE player_profile.squadron_name END,
        clan_id       = CASE WHEN excluded.last_seen >= player_profile.last_seen THEN COALESCE(excluded.clan_id, player_profile.clan_id) ELSE player_profile.clan_id END,
        first_seen    = MIN(player_profile.first_seen, excluded.first_seen),
        last_seen     = MAX(player_profile.last_seen, excluded.last_seen)
"""

UPSERT_NICKS_SQL = """
    INSERT INTO player_nicks (uid, nick, last_seen)
    SELECT UID, nick, MAX(endtime_unix)
    FROM player_games_hist
    WHERE endtime_unix >= ? AND endtime_unix < ?
      AND nick IS NOT NULL AND nick <> '' AND nick NOT LIKE 'coop/%'
    GROUP BY UID, nick
    ON CONFLICT(uid, nick) DO UPDATE SET
        last_seen = MAX(player_nicks.last_seen, excluded.last_seen)
"""

# pgh_day_built_to: every day up to this one is in pgh_day. A rebuild that
# starts after a gap does not move it, so readers never skip unbuilt days.
SET_BUILT_TO_SQL = """
    INSERT INTO rollup_state (key, value) VALUES ('pgh_day_built_to', ?)
    ON CONFLICT(key) DO UPDATE SET value = CASE
        WHEN ? <= rollup_state.value + 1 THEN MAX(rollup_state.value, excluded.value)
        ELSE rollup_state.value
    END
"""


def _range_params(first_day: int, last_day: int) -> tuple[int, int]:
    return first_day * DAY_SECONDS, (last_day + 1) * DAY_SECONDS


# Columns added after the first release. pgh_day is derived, so a rebuild
# fills them.
ADDED_COLUMNS = [("pgh_day", "heavy", "REAL NOT NULL DEFAULT 0")]


def _missing_columns(existing: dict[str, set[str]]) -> list[str]:
    return [
        f"ALTER TABLE {table} ADD COLUMN {column} {decl}"
        for table, column, decl in ADDED_COLUMNS
        if column not in existing.get(table, set())
    ]


# Covering indexes: the API reads the sums from the index and never visits
# the table. idx_pghd_uv serves all-time per-player and per-player-vehicle
# sums in group order. idx_pghd_clan_cv serves squadron sums, for one clan
# or all, and replaces idx_pghd_clan(clan_id, day). They name heavy, so they
# come after ADDED_COLUMNS.
INDEX_AFTER_COLUMNS_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_pghd_uv ON pgh_day(uid, vehicle_internal, day, battles, wins,"
    " ground_kills, air_kills, assists, captures, deaths, heavy, vehicle)",
    "CREATE INDEX IF NOT EXISTS idx_pghd_clan_cv ON pgh_day(clan_id, day, squadron_name, battles, wins,"
    " ground_kills, air_kills, assists, captures, deaths, heavy)",
    "DROP INDEX IF EXISTS idx_pghd_clan",
]


async def ensure_schema(conn) -> None:
    for sql in SCHEMA_SQL:
        await conn.execute(sql)
    existing = {}
    for table, _, _ in ADDED_COLUMNS:
        async with conn.execute(f"PRAGMA table_info({table})") as cur:
            existing[table] = {row[1] for row in await cur.fetchall()}
    for sql in _missing_columns(existing):
        await conn.execute(sql)
    for sql in INDEX_AFTER_COLUMNS_SQL:
        await conn.execute(sql)
    await conn.commit()


async def rebuild_days(conn, first_day: int, last_day: int) -> None:
    """Async rebuild for an aiosqlite connection that has no open transaction."""
    start, end = _range_params(first_day, last_day)
    await conn.execute("BEGIN IMMEDIATE")
    try:
        await conn.execute(DELETE_DAYS_SQL, (first_day, last_day))
        await conn.execute(INSERT_DAYS_SQL, (start, end))
        await conn.execute(UPSERT_PROFILES_SQL, (start, end))
        await conn.execute(UPSERT_NICKS_SQL, (start, end))
        await conn.execute(SET_BUILT_TO_SQL, (last_day, first_day))
        await conn.execute("COMMIT")
    except Exception:
        await conn.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------------------
# match_logs table for sq_battles.db.
#
# Stores pre-formatted chat/battle log string arrays keyed by hex session id,
# matching how the rest of sq_battles.db keys match data.
# ---------------------------------------------------------------------------

MATCH_LOGS_SQL = """
CREATE TABLE IF NOT EXISTS match_logs (
    session_id      TEXT PRIMARY KEY,
    chat_log_json   TEXT,
    battle_log_json TEXT,
    built_unix      INTEGER
)
"""


def upsert_match_logs_sync(db_path, session_id, chat_log, battle_log) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(MATCH_LOGS_SQL)
        conn.execute(
            """INSERT INTO match_logs (session_id, chat_log_json, battle_log_json, built_unix)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(session_id) DO UPDATE SET
                   chat_log_json=excluded.chat_log_json,
                   battle_log_json=excluded.battle_log_json,
                   built_unix=excluded.built_unix""",
            (str(session_id), json.dumps(chat_log, ensure_ascii=False),
             json.dumps(battle_log, ensure_ascii=False), int(time.time())),
        )
        conn.commit()
    finally:
        conn.close()
