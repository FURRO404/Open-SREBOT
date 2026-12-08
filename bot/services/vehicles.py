"""Vehicle data: the caches built from the game files on startup and the
player vehicle lists in Meta.db (Players_Global).
"""
import asyncio
import json
import logging
import time
from typing import List, Optional, Tuple

import aiosqlite

from bot.config import CACHE_DIR, ICONS_DIR, META_DB_PATH, SQ_BATTLES_DB_PATH, STORAGE_DIR
from bot.gamedata.data_parser import LangTableReader, UnitTags, apply_vehicle_name_filters, normalize_name
from bot.services.game_api import obtain_player_data_api
from bot.storage.files import compress_json, decompress_json

# ---------------------------------------------------------------------------
# Vehicle caches built from the game files on startup.
# ---------------------------------------------------------------------------

# ============================================================================
# (VEHICLE CACHE)
# ============================================================================

# Global caches for vehicle data (populated on demand)
game_data_cache: Optional[List] = None

def _augmented_tags(unit_tags: UnitTags, cdk: str) -> dict:
    """Return the cached tags dict for *cdk*, with a few derived tags folded in.

    ``unittags.blk`` stores some classification info on the entry's top-level
    ``type`` field rather than inside ``tags`` (notably ``type=helicopter`` —
    the per-helicopter-class tags like ``type_attack_helicopter`` are present,
    but not the generic ``type_helicopter``). The bot's ``data_parser._get_tags``
    derives those at lookup time; we mirror that here so the on-disk cache
    consumed by the website classifies vehicles the same way.
    """
    entry = unit_tags.raw.get(cdk, {}) or {}
    tags = dict(entry.get("tags") or {})
    type_field = entry.get("type")
    if type_field:
        tags.setdefault(type_field, True)
        if type_field == "helicopter":
            tags.setdefault("type_helicopter", True)
    return tags

async def init_game_cache():
    """Initialize the vehicle data cache (only vehicles with icons)."""
    global game_data_cache

    unit_tags = UnitTags.get()
    all_names = unit_tags.all_names
    logging.info(f"[GAMES] TOTAL VEHICLES: {len(all_names)}")

    icons_dir = ICONS_DIR / "VEHICLES"
    # Case-insensitive lookup: unittags.blk uses CDKs like "ussr_su_122P" while the
    # icon file on disk is "ussr_su_122p.png". On case-sensitive filesystems an exact
    # match silently drops these vehicles from the cache.
    icons_on_disk = {p.name.lower(): p.name for p in icons_dir.iterdir() if p.suffix == ".png"}
    present = [(cdk, icons_on_disk[f"{cdk}.png".lower()]) for cdk in all_names if f"{cdk}.png".lower() in icons_on_disk]
    logging.info(f"[GAMES] ICON PAIRS FOUND: {len(present)}")

    translate = LangTableReader("English")

    cache = []
    for cdk, icon in present:
        raw = translate.get_translate(cdk)
        human = normalize_name(raw) if raw else cdk
        misc_params = _augmented_tags(unit_tags, cdk)
        cache.append([cdk, human, icon, misc_params])

    out_path = CACHE_DIR / "vehicle_data_cache.json"
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)

    game_data_cache = cache
    return game_data_cache

# Languages exposed by the website (matches web/locales/*.json). Maps the site
# locale code to the column name used inside lang/units.csv. The columns are
# stored with literal angle brackets (e.g. ``<English>``) — without them
# ``update_language()`` silently fails its ``in header_info`` check and every
# reader falls back to column 0 (which happens to be English, masking the bug).
_WEB_LANG_TO_LANG_COLUMN = {
    "en": "<English>",
    "ru": "<Russian>",
    "fr": "<French>",
    "it": "<Italian>",
    "uk": "<Ukrainian>",
    "de": "<German>",
    "es": "<Spanish>",
    "pl": "<Polish>",
    "cs": "<Czech>",
    "zh-CN": "<Chinese>",
}

async def init_vehicle_translation_cache():
    """Generate ``vehicle_translations.json`` with localized names per vehicle.

    Output schema (served by the Node API at ``/api/i18n/vehicles``):

        { "ussr_t_34_85": { "en": "T-34-85", "ru": "Т-34-85", ... }, ... }

    Uses the same lang.vromfs.bin source the Discord bot reads when it
    translates scoreboards on /language switch.
    """
    unit_tags = UnitTags.get()
    all_names = unit_tags.all_names

    available_columns = list(LangTableReader.header_info)
    logging.info(f"[I18N] Vehicle translations: {len(all_names)} vehicles, lang columns available: {available_columns}")

    translators: dict[str, LangTableReader] = {}
    for site_code, lang_column in _WEB_LANG_TO_LANG_COLUMN.items():
        reader = LangTableReader(lang_column)
        if not reader.update_language(lang_column):
            logging.warning(
                f"[I18N] Vehicle translations: lang column '{lang_column}' not found for site lang '{site_code}', "
                f"available columns: {available_columns}"
            )
            continue
        translators[site_code] = reader

    if not translators:
        logging.error(
            "[I18N] Vehicle translations: no usable language columns matched. "
            f"Wanted {list(_WEB_LANG_TO_LANG_COLUMN.values())}, got {available_columns}. "
            "Output will be an empty {} until the column-name map is corrected."
        )

    out: dict[str, dict[str, str]] = {}
    for cdk in all_names:
        names: dict[str, str] = {}
        for site_code, reader in translators.items():
            raw = reader.get_translate(cdk)
            if raw is None:
                continue
            # Keep visible decoration glyphs (▄ ◢ ◊ etc.) so country / event
            # indicators survive to the website. Discord-side renderers still
            # call apply_vehicle_name_filters() with default strip_decorations=True.
            cleaned = apply_vehicle_name_filters(raw, strip_decorations=False)
            if cleaned:
                names[site_code] = cleaned
        if names:
            out[cdk] = names

    out_path = CACHE_DIR / "vehicle_translations.json"
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)

    logging.info(f"[I18N] Wrote vehicle translations for {len(out)} vehicles in {len(translators)} languages → {out_path}")
    return out


# ---------------------------------------------------------------------------
# Player vehicle data in Meta.db (Players_Global), refreshed by a background task.
# Fetches vehicle data for all players from sq_battles.db; /meta reads it back.
# ---------------------------------------------------------------------------

# Standard Library Imports

# Third-Party Library Imports

# Local Module Imports

STORAGE_DIR.mkdir(parents=True, exist_ok=True)

# Database paths

# Language translator for vehicle names
translate = LangTableReader("English")


async def init_meta_db():
    """Create the Players_Global table in Meta.db if missing. Safe on every startup."""
    async with aiosqlite.connect(META_DB_PATH) as db:
        # Create Players_Global table - ONE ROW PER PLAYER with vehicles as JSON
        await db.execute("""
            CREATE TABLE IF NOT EXISTS Players_Global (
                userID TEXT PRIMARY KEY,
                nick TEXT NOT NULL,
                clanTag TEXT,
                clanName TEXT,
                clanID TEXT,
                lastDay INTEGER,
                vehicles TEXT NOT NULL,
                updated_unix INTEGER NOT NULL
            )
        """)

        # Create index for efficient queries
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_players_global_updated
            ON Players_Global(updated_unix)
        """)

        await db.commit()
        logging.info("Meta.db initialized")


def _fuzzy_match(search_terms: List[str], target: str) -> bool:
    """
    Check if all search terms appear in the target string.
    This allows searches like "leopard 2a7" to match "Leopard 2A7V".

    Args:
        search_terms: List of lowercase search terms
        target: Target string to match against

    Returns:
        True if all terms found in target
    """
    target_lower = target.lower()
    return all(term in target_lower for term in search_terms)


def _score_match(search_terms: List[str], target: str) -> int:
    """
    Score how well search terms match a target.
    Higher score = better match.

    Args:
        search_terms: List of lowercase search terms
        target: Target string to match against

    Returns:
        Match score (0 = no match)
    """
    target_lower = target.lower()
    score = 0

    for term in search_terms:
        if term in target_lower:
            score += 10
            # Bonus for exact word match
            if term in target_lower.split():
                score += 5
            # Bonus for start of word match
            if target_lower.startswith(term) or f" {term}" in target_lower or f"-{term}" in target_lower:
                score += 3

    return score


async def search_players_by_vehicle(
    vehicle_name: str,
    uids: Optional[List[str]] = None,
    clan_name: Optional[str] = None,
    exact_only: bool = False,
) -> List[dict]:
    """Find players in Players_Global who have a vehicle.

    The player set is ``uids`` when given, else every player whose stored
    ``clanName`` equals ``clan_name``. Supports fuzzy matching on the
    human-readable name ("leopard 2a7" matches "Leopard 2A7V").

    Args:
        vehicle_name: Vehicle name (internal name, or partial human name).
        uids: Player UIDs to search.
        clan_name: Squadron long name, used when ``uids`` is empty.
        exact_only: If True, only return exact internal-name matches.

    Returns:
        List of dicts with player info and vehicle stats.
    """
    async with aiosqlite.connect(META_DB_PATH) as db:
        if uids:
            marks = ",".join("?" * len(uids))
            cursor = await db.execute(
                f"SELECT userID, nick, clanTag, clanName, vehicles FROM Players_Global WHERE userID IN ({marks})",
                tuple(uids),
            )
        elif clan_name:
            cursor = await db.execute(
                "SELECT userID, nick, clanTag, clanName, vehicles FROM Players_Global WHERE clanName = ?",
                (clan_name,),
            )
        else:
            return []
        guild_players = await cursor.fetchall()

        results = []

        # Prepare search terms (split by spaces, remove empty)
        search_input = vehicle_name.strip().lower()
        search_terms = [t for t in search_input.split() if t]

        # First pass: try exact internal name match (from autocomplete)
        # Second pass: fall back to fuzzy match on human-readable name only
        exact_results = []
        fuzzy_results = []

        for user_id, nick, clan_tag, clan_name, vehicles_blob in guild_players:
            if not vehicles_blob:
                continue

            # Parse vehicles array (may be gzip-compressed BLOB or legacy TEXT)
            try:
                vehicles_array = decompress_json(vehicles_blob)
            except (json.JSONDecodeError, TypeError, OSError):
                continue

            # Search through vehicles array for matching vehicles
            for vehicle in vehicles_array:
                vehicle_name_internal = vehicle.get("vehicle_name", "")
                vehicle_human = vehicle.get("vehicle_human", "") or ""

                # Exact internal name match (highest priority)
                if vehicle_name_internal.lower() == search_input:
                    match_score = 100
                    exact_results.append((user_id, nick, clan_tag, clan_name, vehicle, match_score))
                    continue

                # Fuzzy matching on human-readable name only (not internal name)
                # This prevents "so_4050_vautour_2n" from matching "so_4050_vautour_2n_late"
                human_lower = vehicle_human.lower()

                match_score = 0
                if search_terms:
                    if _fuzzy_match(search_terms, human_lower):
                        match_score = _score_match(search_terms, human_lower)

                if search_input in human_lower:
                    match_score = max(match_score, 15)

                if match_score > 0:
                    fuzzy_results.append((user_id, nick, clan_tag, clan_name, vehicle, match_score))

        # Use exact results if found, otherwise fall back to fuzzy (unless exact_only)
        if exact_results:
            matched = exact_results
        elif exact_only:
            matched = []
        else:
            matched = fuzzy_results

        for user_id, nick, clan_tag, clan_name, vehicle, match_score in matched:
            stats = vehicle.get("stats", {})

            results.append({
                "userID": user_id,
                "nick": nick,
                "clanTag": clan_tag,
                "clanName": clan_name,
                "intname": vehicle.get("vehicle_name", ""),
                "vehicle_human": vehicle.get("vehicle_human", "") or "",
                "mode": vehicle.get("mode", ""),
                "flyouts": vehicle.get("flyouts", 0),
                "was_in_session": vehicle.get("was_in_session", 0),
                "deaths": stats.get("deaths", 0),
                "ground_kills": stats.get("ground_kills", 0),
                "air_kills": stats.get("air_kills", 0),
                "_match_score": match_score
            })

        # Sort by match score (best matches first), then by player name
        results.sort(key=lambda x: (-x.get("_match_score", 0), x.get("nick", "").lower()))

        # Remove the internal match score before returning
        for r in results:
            r.pop("_match_score", None)

        return results


async def get_all_player_uids() -> List[Tuple[str, str]]:
    """
    Get all unique player UIDs and nicknames from sq_battles.db.

    Returns:
        List of tuples (UID, nick)
    """
    if not SQ_BATTLES_DB_PATH.exists():
        logging.error(f"❌ {SQ_BATTLES_DB_PATH} does not exist!")
        return []

    async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as db:
        cursor = await db.execute("""
            SELECT DISTINCT UID, nick
            FROM player_games_hist
            WHERE UID IS NOT NULL AND UID != ''
            ORDER BY UID
        """)
        rows = await cursor.fetchall()
        result = [(str(row[0]), str(row[1])) for row in rows]
        logging.info(f"📊 Found {len(result)} unique players in sq_battles.db")
        return result


def translate_vehicle_name(vehicle_cdk: str) -> Optional[str]:
    """
    Translate vehicle CDK (code name) to human-readable name.

    Args:
        vehicle_cdk: Internal vehicle code name

    Returns:
        Human-readable vehicle name or None if not found
    """
    try:
        raw = translate.get_translate(vehicle_cdk)
        if raw:
            return normalize_name(raw)
        return None
    except Exception:
        return None


async def fetch_player_vehicles(uid: str, max_retries: int = 3) -> Optional[dict]:
    """
    Fetch player vehicle data from Game API with retry logic.

    Args:
        uid: Player UID
        max_retries: Maximum number of retry attempts for 503 errors

    Returns:
        Cleaned player data dict or None on failure
    """
    for attempt in range(max_retries):
        try:
            data = await obtain_player_data_api(uid, raw=False)

            # An empty dict means "retry later"
            if not data or not isinstance(data, dict):
                return None

            return data
        except Exception as e:
            error_msg = str(e)
            # Check if it's a rate limit error (503)
            if "503" in error_msg or "RETRY" in error_msg or "Network request failed" in error_msg:
                if attempt < max_retries - 1:
                    wait_time = (attempt + 1) * 2  # Exponential backoff: 2s, 4s, 6s
                    # Silently retry - don't spam logs
                    await asyncio.sleep(wait_time)
                    continue
                else:
                    # Only log after all retries exhausted
                    logging.info(f"⚠️ Rate limited UID {uid} after {max_retries} attempts")
                    return None
            else:
                # Non-rate-limit error - log it
                logging.error(f"❌ Failed to fetch UID {uid}: {error_msg}")
                return None

    return None


async def insert_player_vehicles(db, player_data: dict, updated_unix: int):
    """
    Insert or update player vehicle data in Meta.db.
    Stores ONE ROW PER PLAYER with all vehicles as JSON array.

    Args:
        db: Database connection
        player_data: Cleaned player data from Game API
        updated_unix: Unix timestamp of when this data was fetched

    Returns:
        None. The row is upserted into Players_Global.
    """
    user_id = player_data.get("userID", "")
    nick = player_data.get("nick", "")
    clan_tag = player_data.get("clanTag", "")
    clan_name = player_data.get("clanName", "")
    clan_id = player_data.get("clanID", "")
    last_day = player_data.get("lastDay", 0)
    vehicles_raw = player_data.get("vehicles", [])

    if not user_id:
        logging.warning("⚠️ Skipping player with no userID")
        return

    # Build vehicles array with translated names
    vehicles_array = []
    for vehicle in vehicles_raw:
        vehicle_name = vehicle.get("name", "")
        mode = vehicle.get("mode", "")
        flyouts = vehicle.get("flyouts", 0)
        was_in_session = vehicle.get("was_in_session", 0)

        if not vehicle_name or not mode:
            continue

        # Translate vehicle name to human-readable
        vehicle_human = translate_vehicle_name(vehicle_name)

        # Extract stats
        stats_dict = {k: v for k, v in vehicle.items()
                     if k not in ["name", "mode", "flyouts", "was_in_session"]}

        vehicles_array.append({
            "vehicle_name": vehicle_name,
            "vehicle_human": vehicle_human,
            "mode": mode,
            "flyouts": flyouts,
            "was_in_session": was_in_session,
            "stats": stats_dict
        })

    # Compress vehicles array for BLOB storage
    vehicles_json = compress_json(vehicles_array)

    # Insert or update - ONE ROW PER PLAYER
    await db.execute("""
        INSERT INTO Players_Global
        (userID, nick, clanTag, clanName, clanID, lastDay, vehicles, updated_unix)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(userID) DO UPDATE SET
            nick = excluded.nick,
            clanTag = excluded.clanTag,
            clanName = excluded.clanName,
            clanID = excluded.clanID,
            lastDay = excluded.lastDay,
            vehicles = excluded.vehicles,
            updated_unix = excluded.updated_unix
    """, (user_id, nick, clan_tag, clan_name, clan_id, last_day, vehicles_json, updated_unix))


async def process_player_batch(players_batch: List[Tuple[str, str]], meta_db, skip_existing: bool, semaphore):
    """
    Process a batch of players concurrently.

    Args:
        players_batch: List of (uid, nick) tuples
        meta_db: Database connection
        skip_existing: If True, skip players with recent data
        semaphore: Asyncio semaphore for rate limiting

    Returns:
        Dict with keys ``"success"``, ``"errors"``, and ``"skipped"``
        containing integer counts for each outcome.
    """
    results = {"success": 0, "errors": 0, "skipped": 0}

    async def process_single_player(uid: str, nick: str):
        async with semaphore:
            try:
                # Check if player was recently updated (within 2 days)
                if skip_existing:
                    cursor = await meta_db.execute("""
                        SELECT updated_unix FROM Players_Global WHERE userID = ?
                    """, (uid,))
                    row = await cursor.fetchone()
                    if row and row[0]:
                        days_old = (time.time() - row[0]) / 86400
                        if days_old < 2:
                            return "skipped"

                # Fetch player data
                player_data = await fetch_player_vehicles(uid)

                if player_data:
                    # Insert vehicle data
                    updated_unix = int(time.time())
                    await insert_player_vehicles(meta_db, player_data, updated_unix)
                    return "success"
                else:
                    return "error"

            except Exception as e:
                logging.error(f"❌ Error processing UID {uid}: {e}")
                return "error"

    # Process all players in batch concurrently
    tasks = [process_single_player(uid, nick) for uid, nick in players_batch]
    batch_results = await asyncio.gather(*tasks, return_exceptions=True)

    # Count results
    for result in batch_results:
        if isinstance(result, Exception):
            results["errors"] += 1
        elif result == "success":
            results["success"] += 1
        elif result == "skipped":
            results["skipped"] += 1
        elif result == "error":
            results["errors"] += 1

    return results


async def process_all_players(limit: Optional[int] = None, skip_existing: bool = True, batch_size: int = 20, max_concurrent: int = 5):
    """
    Process all players and fetch their vehicle data.

    Args:
        limit: Optional limit on number of players to process
        skip_existing: If True, skip players already in Meta.db with recent data (within 2 days)
        batch_size: Number of players to process in each batch before committing
        max_concurrent: Maximum number of concurrent API requests (default 5 to avoid rate limits)

    Returns:
        None. Results are committed to Meta.db and logged.
    """
    # Initialize Meta.db
    await init_meta_db()

    # Get all player UIDs
    players = await get_all_player_uids()

    if limit:
        players = players[:limit]
        logging.info(f"📌 Processing limited to {limit} players")

    total = len(players)
    processed = 0
    success = 0
    errors = 0
    skipped = 0

    # Create semaphore for rate limiting
    semaphore = asyncio.Semaphore(max_concurrent)

    async with aiosqlite.connect(META_DB_PATH) as meta_db:
        # Process in batches
        for i in range(0, total, batch_size):
            batch = players[i:i + batch_size]
            batch_results = await process_player_batch(batch, meta_db, skip_existing, semaphore)

            # Update counters
            success += batch_results["success"]
            errors += batch_results["errors"]
            skipped += batch_results["skipped"]
            processed += len(batch)

            # Commit after each batch
            await meta_db.commit()


            # Small delay between batches to avoid overwhelming the API
            await asyncio.sleep(1)

        # Final commit
        await meta_db.commit()


async def main():
    """CLI entry point for meta_manager.

    Fetches and stores vehicle data for all players in sq_battles.db,
    skipping recently-updated entries.
    """
    # Process all players with concurrent batch processing
    # max_concurrent=5 means up to 5 API requests running at once (reduced to avoid 503 errors)
    # batch_size=50 means commit to DB every 50 players
    await process_all_players(
        limit=None,           # No limit - process all players
        skip_existing=True,   # Skip players updated within 2 days
        batch_size=50,        # Commit every 50 players
        max_concurrent=5      # 5 concurrent API requests (conservative to avoid rate limits)
    )


if __name__ == "__main__":
    asyncio.run(main())
