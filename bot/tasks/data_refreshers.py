"""Data upkeep: the squadrons.db refreshes (leaderboard, points history,
member points), the squadrons_points table, stale squadron cleanup and the
session-end cleanups (W/L, replays, master log, comps).
"""
import asyncio
import logging
import os
import shutil
import time as T

import aiosqlite

from bot.config import (
    COMPS_DIR,
    MASTER_LOG_DIR,
    REPLAYS_DIR,
    SQ_BATTLES_DB_PATH,
    SQUADRONS_DB_PATH,
)
from bot.services.game_api import ClanInfoError, obtain_clan_new_points, save_squadrons_to_db
from bot.services.health import record_task_run
from bot.services.stats import clean_wl
from bot.storage.files import compress_json

# ============================================================================
# CLEANUP FUNCTIONS
# ============================================================================

async def cleanup_WL() -> None:
    """
    Clears WL tables in SQLite (events + standings).
    Keeps the async signature for existing callers.
    """
    loop = asyncio.get_running_loop()
    # run the synchronous DB clear off the event loop
    await loop.run_in_executor(None, clean_wl)


async def cleanup_replays():
    """
    Cleans up replay directories in STORAGE/REPLAYS/SRE/:
    - After 72 hours: deletes regenerable files (PNGs, MP4s)
    - After 6 weeks: deletes entire directory (replay JSON included)

    Age is determined from the mtime of replay_data.json.gz (written
    once at capture time), not the directory mtime — directory mtime is bumped
    whenever files inside are added or removed (including by this cleanup), which
    would otherwise keep dirs perpetually "fresh".
    """
    KEEP_FILES = {"replay_data.json.gz", "RAW_replay_data.json.gz"}

    def _sync_cleanup_replays():
        """Synchronous helper that walks replay dirs and deletes stale files."""
        replay_file_path = REPLAYS_DIR
        if not replay_file_path.exists():
            return

        current_time = T.time()
        cutoff_regen = current_time - (72 * 60 * 60)       # 72h - delete regenerable files
        cutoff_full  = current_time - (42 * 24 * 60 * 60)  # 6w - delete entire directory

        full_deleted: list[str] = []
        regen_cleaned: list[tuple[str, int]] = []

        for entry in os.listdir(replay_file_path):
            entry_path = replay_file_path / entry
            if not entry_path.is_dir():
                continue

            json_path = entry_path / "replay_data.json.gz"
            if json_path.exists():
                entry_mtime = json_path.stat().st_mtime
            else:
                entry_mtime = entry_path.stat().st_mtime

            if entry_mtime < cutoff_full:
                try:
                    shutil.rmtree(entry_path)
                    full_deleted.append(entry)
                except OSError as e:
                    logging.warning(f"cleanup_replays: failed to rmtree {entry_path}: {e}")
            elif entry_mtime < cutoff_regen:
                removed_count = 0
                for fname in os.listdir(entry_path):
                    if fname not in KEEP_FILES:
                        fpath = entry_path / fname
                        try:
                            os.remove(fpath)
                            removed_count += 1
                        except OSError:
                            pass
                if removed_count:
                    regen_cleaned.append((entry, removed_count))

        if full_deleted:
            logging.info(
                f"cleanup_replays: removed {len(full_deleted)} dirs >6w old: "
                f"{', '.join(full_deleted)}"
            )
        if regen_cleaned:
            total_files = sum(n for _, n in regen_cleaned)
            preview = ", ".join(f"{name}({n})" for name, n in regen_cleaned[:10])
            suffix = f" (+{len(regen_cleaned) - 10} more)" if len(regen_cleaned) > 10 else ""
            logging.info(
                f"cleanup_replays: cleaned regen files in {len(regen_cleaned)} dirs "
                f"({total_files} files): {preview}{suffix}"
            )
        if not full_deleted and not regen_cleaned:
            logging.info("cleanup_replays: nothing to clean")

    await asyncio.to_thread(_sync_cleanup_replays)


async def cleanup_masterLog():
    """
    Deletes all files in MASTER_LOG_DIR.
    """
    def _sync_cleanup_masterLog():
        """Synchronous helper that deletes all files in the MASTER_LOG directory."""
        masterLog_dir = MASTER_LOG_DIR
        if not masterLog_dir.exists():
            logging.warning(f"Master log dir does not exist: {masterLog_dir}")
            return

        for entry in masterLog_dir.iterdir():
            if entry.is_file():
                try:
                    entry.unlink()
                except Exception as e:
                    logging.error(f"Failed to delete {entry}: {e}")

    await asyncio.to_thread(_sync_cleanup_masterLog)


async def cleanup_comps():
    """
    Deletes all files in COMPS_DIR.
    """
    def _sync_cleanup_comps():
        """Synchronous helper that deletes all files in the COMPS directory."""
        comps_dir = COMPS_DIR
        if not comps_dir.exists():
            logging.warning(f"Comps dir does not exist: {comps_dir}")
            return

        for entry in comps_dir.iterdir():
            if entry.is_file():
                try:
                    entry.unlink()
                except Exception as e:
                    logging.error(f"Failed to delete {entry}: {e}")

    await asyncio.to_thread(_sync_cleanup_comps)


# ============================================================================
# SQUADRON POINTS TABLE
# ============================================================================

async def init_squadrons_points_table():
    """Initialize the squadrons_points table if it doesn't exist."""
    async with aiosqlite.connect(SQUADRONS_DB_PATH, timeout=30.0) as db:
        await db.execute("PRAGMA busy_timeout=30000;")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS squadrons_points (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                clan_id         INTEGER NOT NULL,
                long_name       TEXT NOT NULL,
                unix_time       INTEGER NOT NULL,
                clan_pts        TEXT NOT NULL,
                total_score     INTEGER NOT NULL
            )
        """)
        # Create index for efficient queries
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_squadrons_points_longname_time
            ON squadrons_points(long_name, unix_time)
        """)
        await db.commit()


# ============================================================================
# SQUADRONS.DB REFRESHES
# ============================================================================

async def execute_squadron_stats_tracker():
    """
    Read all squadrons with clanrating > 0 from squadrons_data table,
    fetch their current clan points, and store in squadrons_points table.
    """

    # Ensure table exists
    await init_squadrons_points_table()

    current_time = int(T.time())
    tracked_count = 0
    error_count = 0

    async with aiosqlite.connect(SQUADRONS_DB_PATH, timeout=30.0) as db:
        await db.execute("PRAGMA busy_timeout=30000;")
        # Get all squadrons with clanrating > 0
        cursor = await db.execute("""
            SELECT clan_id, long_name
            FROM squadrons_data
            WHERE clanrating > 0
            ORDER BY clanrating DESC
        """)
        squadrons = list(await cursor.fetchall())


        # Track each squadron
        for clan_id, long_name in squadrons:
            try:
                # Fetch current clan points using Game_API
                clan_data = await obtain_clan_new_points(long_name)

                if clan_data:
                    members_dict, total_score = clan_data

                    # Store as gzip-compressed JSON blob
                    clan_pts_json = compress_json([members_dict, total_score], ensure_ascii=False)

                    # Insert into database
                    await db.execute("""
                        INSERT INTO squadrons_points (clan_id, long_name, unix_time, clan_pts, total_score)
                        VALUES (?, ?, ?, ?, ?)
                    """, (clan_id, long_name, current_time, clan_pts_json, total_score))
                    # Commit now: an open write transaction would hold the
                    # squadrons.db lock across the next API fetches and starve
                    # the other writers past their busy_timeout.
                    await db.commit()

                    tracked_count += 1

                # Small delay to avoid rate limiting
                await asyncio.sleep(0.5)

            except Exception as e:
                error_count += 1
                logging.error(f"Error tracking squadron {long_name}: {e}")
                continue

        # Final commit
        await db.commit()


async def execute_update_squadrons_db_task(count: int = 1000):
    """Refresh squadrons.db by fetching the leaderboard from the Game API.

    Args:
        count: Number of top squadrons to fetch and upsert.
    """
    try:
        await save_squadrons_to_db(count)
    except Exception as e:
        logging.error(f"[SQ-DB] Error during squadrons.db update: {e}")


async def execute_sync_squadron_members_points_loop(count: int = 1000, delay: float = 3.0):
    """
    Continuously update points for existing squadron members forever.
    Does NOT add/remove members - only updates points for members already in DB.
    Very slow, runs indefinitely in the background.
    """
    cycle = 0

    while True:
        cycle += 1

        try:
            async with aiosqlite.connect(SQUADRONS_DB_PATH, timeout=30.0) as db:
                await db.execute("PRAGMA busy_timeout=30000;")
                # Only process clans that are currently active in the latest
                # leaderboard snapshot. Stale rows may still exist in the DB.
                async with db.execute("""
                    SELECT clan_id, long_name FROM squadrons_data
                    WHERE clanrating > 0
                    ORDER BY position ASC
                    LIMIT ?
                """, (count,)) as cursor:
                    squadrons = list(await cursor.fetchall())

            if not squadrons:
                logging.warning("[SQ-POINTS] No squadrons found, sleeping 5 min...")
                await asyncio.sleep(300)
                continue

            total_squadrons = len(squadrons)
            updated_count = 0
            failed_count = 0
            members_updated = 0

            for i, (clan_id, long_name) in enumerate(squadrons):
                try:
                    members_data, total_score = await obtain_clan_new_points(long_name)
                    current_time = int(T.time())

                    if not members_data:
                        failed_count += 1
                    else:
                        async with aiosqlite.connect(SQUADRONS_DB_PATH, timeout=30.0) as db:
                            await db.execute("PRAGMA busy_timeout=30000;")
                            # Only update points for existing members (don't insert new ones)
                            for uid, info in members_data.items():
                                result = await db.execute("""
                                    UPDATE squadron_members
                                    SET points = ?, updated_at = ?
                                    WHERE clan_id = ? AND uid = ?
                                """, (info.get('points', 0), current_time, clan_id, uid))
                                members_updated += result.rowcount

                            await db.commit()

                        updated_count += 1
                except ClanInfoError as e:
                    logging.info(f"[SQ-POINTS] Skipped {long_name}: {e}")
                    failed_count += 1
                except Exception as e:
                    logging.error(f"[SQ-POINTS] Error for {long_name}: {e}")
                    failed_count += 1

                # Slow delay between clans (skip after the last one)
                if i < total_squadrons - 1:
                    await asyncio.sleep(delay)

            logging.info(
                f"[SQ-POINTS] Cycle {cycle} done: "
                f"{updated_count}/{total_squadrons} clans updated, "
                f"{members_updated} member rows written, "
                f"{failed_count} failures"
            )
            await record_task_run("squadron_points_loop", True)

        except Exception as e:
            logging.error(f"[SQ-POINTS] Cycle {cycle} error: {e}")
            try:
                await record_task_run("squadron_points_loop", False, str(e))
            except Exception as record_err:
                logging.warning(f"[SQ-POINTS] could not record the failed run: {record_err}")
            await asyncio.sleep(60)  # Wait a bit before retrying


async def execute_sync_squadron_members_bulk(count: int = 1000, delay: float = 1.0):
    """
    Sync squadron member rosters using the War Thunder game API.

    For each tracked squadron in squadrons_data, calls obtain_clan_new_points
    to get the authoritative member list (including zero-point players), then:
    - Removes players who left the clan
    - Adds new members with their current points
    - Updates nicks and points for existing members
    """

    try:
        async with aiosqlite.connect(SQUADRONS_DB_PATH, timeout=30.0) as db:
            await db.execute("PRAGMA busy_timeout=30000;")
            # Ensure table exists
            await db.execute("""
                CREATE TABLE IF NOT EXISTS squadron_members (
                    clan_id INTEGER,
                    uid TEXT,
                    nick TEXT,
                    points INTEGER DEFAULT 0,
                    updated_at INTEGER,
                    PRIMARY KEY (clan_id, uid)
                )
            """)
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_squadron_members_clan
                ON squadron_members(clan_id)
            """)
            await db.commit()

            # Only process clans that are currently active in the latest
            # leaderboard snapshot. Stale rows may still exist in the DB.
            async with db.execute("""
                SELECT clan_id, long_name FROM squadrons_data
                WHERE clanrating > 0
                ORDER BY position ASC
                LIMIT ?
            """, (count,)) as cursor:
                squadrons = list(await cursor.fetchall())

        if not squadrons:
            logging.warning("[SQ-MEMBERS] No squadrons found in squadrons_data")
            return 0

        total_squadrons = len(squadrons)
        logging.info("[SQ-MEMBERS] Starting sync for %d squadrons", total_squadrons)
        updated_count = 0
        failed_count = 0
        total_members_added = 0
        total_members_removed = 0
        current_time = int(T.time())

        for i, (clan_id, long_name) in enumerate(squadrons):
            try:
                members_data, _ = await obtain_clan_new_points(long_name)

                if not members_data:
                    logging.info("[SQ-MEMBERS] No members returned for %s (clan %s), skipping", long_name, clan_id)
                    failed_count += 1
                    continue

                #logging.info("[SQ-MEMBERS] Updated %s (clan %s) — %d members", long_name, clan_id, len(members_data))

                async with aiosqlite.connect(SQUADRONS_DB_PATH, timeout=30.0) as db:
                    await db.execute("PRAGMA busy_timeout=30000;")

                    # Get current member UIDs from DB
                    async with db.execute(
                        "SELECT uid, points FROM squadron_members WHERE clan_id = ?",
                        (clan_id,)
                    ) as cursor:
                        existing = {row[0]: row[1] for row in await cursor.fetchall()}

                    # Build new member set from game API
                    new_members = {uid: info for uid, info in members_data.items()}

                    # Remove players who left the clan
                    to_remove = set(existing.keys()) - set(new_members.keys())
                    if to_remove:
                        await db.execute(
                            f"DELETE FROM squadron_members WHERE clan_id = ? AND uid IN ({','.join('?' * len(to_remove))})",
                            (clan_id, *to_remove)
                        )
                        total_members_removed += len(to_remove)

                    # Upsert all current members with fresh points and nicks
                    new_uids = set(new_members.keys()) - set(existing.keys())
                    total_members_added += len(new_uids)

                    for uid, info in new_members.items():
                        await db.execute("""
                            INSERT INTO squadron_members (clan_id, uid, nick, points, updated_at)
                            VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT(clan_id, uid) DO UPDATE SET
                                nick = excluded.nick,
                                points = excluded.points,
                                updated_at = excluded.updated_at
                        """, (clan_id, uid, info.get("nick", ""), info.get("points", 0), current_time))

                    await db.commit()

                updated_count += 1

            except ClanInfoError as e:
                logging.warning("[SQ-MEMBERS] Failed to update %s (clan %s): %s", long_name, clan_id, e)
                failed_count += 1
            except Exception as e:
                logging.error("[SQ-MEMBERS] Failed to update %s (clan %s): %s", long_name, clan_id, e)
                failed_count += 1

            # Throttle between clans
            if i < total_squadrons - 1:
                await asyncio.sleep(delay)

        logging.info(
            "[SQ-MEMBERS] Sync done: %d/%d clans updated, +%d members, -%d members, %d failures",
            updated_count, total_squadrons, total_members_added, total_members_removed, failed_count
        )
        return updated_count

    except Exception as e:
        logging.error("[SQ-MEMBERS] Sync error: %s", e)
        return 0


async def execute_cleanup_stale_squadrons() -> int:
    """Remove squadrons from squadrons.db that have never played SQB.

    A squadron is stale if none of its members (by clan long_name matching
    squadron_name in player_games_hist) have any recorded game data.

    Returns the number of squadrons removed.
    """
    try:
        # Step 1: Get all squadron_names that have game data
        active_names: set[str] = set()
        async with aiosqlite.connect(
            f"file:{SQ_BATTLES_DB_PATH}?mode=ro", uri=True
        ) as battles_db:
            cursor = await battles_db.execute(
                "SELECT DISTINCT squadron_name FROM player_games_hist "
                "WHERE squadron_name IS NOT NULL AND squadron_name != 'UNKNOWN'"
            )
            rows = await cursor.fetchall()
            active_names = {row[0] for row in rows}

        logging.info(
            "[SQ-CLEANUP] %d squadron names have game data", len(active_names)
        )

        # Step 2: Find and delete stale squadrons
        async with aiosqlite.connect(SQUADRONS_DB_PATH, timeout=30.0) as db:
            cursor = await db.execute(
                "SELECT clan_id, long_name, short_name, tag_name "
                "FROM squadrons_data"
            )
            all_squads = list(await cursor.fetchall())

            stale_clan_ids: list[int] = []
            for clan_id, long_name, short_name, tag_name in all_squads:
                # A squadron is active if any of its names appear in game data
                names_to_check = {
                    n for n in (long_name, short_name, tag_name) if n
                }
                if not names_to_check & active_names:
                    stale_clan_ids.append(clan_id)

            if not stale_clan_ids:
                logging.info("[SQ-CLEANUP] No stale squadrons found")
                return 0

            logging.info(
                "[SQ-CLEANUP] Removing %d stale squadrons (of %d total)",
                len(stale_clan_ids),
                len(all_squads),
            )

            # Batch delete in chunks of 500
            for i in range(0, len(stale_clan_ids), 500):
                chunk = stale_clan_ids[i : i + 500]
                placeholders = ",".join("?" * len(chunk))
                await db.execute(
                    f"DELETE FROM squadron_members WHERE clan_id IN ({placeholders})",
                    chunk,
                )
                await db.execute(
                    f"DELETE FROM squadrons_points WHERE clan_id IN ({placeholders})",
                    chunk,
                )
                await db.execute(
                    f"DELETE FROM squadrons_data WHERE clan_id IN ({placeholders})",
                    chunk,
                )
            await db.commit()

            logging.info(
                "[SQ-CLEANUP] Purged %d stale squadrons", len(stale_clan_ids)
            )
            return len(stale_clan_ids)

    except Exception as e:
        logging.error("[SQ-CLEANUP] Cleanup error: %s", e)
        return 0
