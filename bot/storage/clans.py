"""Squadron lookup in squadrons.db and the guild's bound squadron."""
from typing import Any, Dict, List, Optional

import aiosqlite

from bot.config import SQUADRONS_DB_PATH, SQUADRONS_JSON_PATH
from bot.storage.files import load_json
from bot.text import t

# ============================================================================
# SQUADRON RESOLUTION
# ============================================================================

async def resolve_clan(short: Optional[str] = None, tag: Optional[str] = None, long: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Resolve a clan by short name, tag, or long name.
    Returns dict with 'short_name', 'tag_name', 'long_name', 'clan_id'.
    """
    async with aiosqlite.connect(SQUADRONS_DB_PATH) as db:
        if short:
            cursor = await db.execute(
                "SELECT short_name, tag_name, long_name, clan_id FROM squadrons_data WHERE LOWER(short_name) = ? LIMIT 1",
                (short.lower(),)
            )
        elif tag:
            cursor = await db.execute(
                "SELECT short_name, tag_name, long_name, clan_id FROM squadrons_data WHERE LOWER(tag_name) = ? LIMIT 1",
                (tag.lower(),)
            )
        elif long:
            cursor = await db.execute(
                "SELECT short_name, tag_name, long_name, clan_id FROM squadrons_data WHERE LOWER(long_name) = ? LIMIT 1",
                (long.lower(),)
            )
        else:
            return None

        row = await cursor.fetchone()
        if row:
            return {
                "short_name": row[0],
                "tag_name": row[1],
                "long_name": row[2],
                "clan_id": int(row[3]) if row[3] is not None else None,
            }

        # Return unresolved placeholder
        return {
            "short_name": short or tag or "",
            "tag_name": tag or short or "",
            "long_name": long or "<unresolved>",
            "clan_id": None,
        }

async def resolve_clan_id(long_name: str) -> Optional[int]:
    """Look up the numeric clan_id for a squadron by its long name.

    Used by commands that hit website endpoints keyed by clan_id (recap
    cards etc.). Returns None if the squadron isn't in squadrons_data.
    """
    async with aiosqlite.connect(SQUADRONS_DB_PATH) as db:
        cursor = await db.execute(
            "SELECT clan_id FROM squadrons_data WHERE LOWER(long_name) = ? LIMIT 1",
            (long_name.lower(),),
        )
        row = await cursor.fetchone()
        if row and row[0] is not None:
            try:
                return int(row[0])
            except (TypeError, ValueError):
                return None
    return None

async def resolve_pref_key(
    key: str, entry: Optional[Dict[str, Any]] = None
) -> Optional[Dict[str, Any]]:
    """Resolve a preferences-dict key to {clan_id, long_name, short_name, tag_name}.

    Preferences keys may be:
      - A numeric clan_id (post-migration shape).
      - A long_name (legacy / orphaned entry the migration couldn't resolve).
      - A short_name (rare, but the migration tolerates it).

    Returns None for unresolvable keys (orphan squadron not in squadrons_data).
    Wildcard keys ("Global", "everything", "all", "*") are NOT this function's
    concern - the caller must handle them upstream.
    """
    if not key:
        return None
    entry = entry or {}
    key_str = str(key).strip()
    key_lc = key_str.lower()

    async with aiosqlite.connect(SQUADRONS_DB_PATH) as db:
        if key_str.isdigit():
            cur = await db.execute(
                "SELECT clan_id, long_name, short_name, tag_name "
                "FROM squadrons_data WHERE clan_id = ? LIMIT 1",
                (int(key_str),),
            )
        else:
            cur = await db.execute(
                "SELECT clan_id, long_name, short_name, tag_name FROM squadrons_data "
                "WHERE LOWER(long_name) = ? OR LOWER(short_name) = ? LIMIT 1",
                (key_lc, key_lc),
            )
        row = await cur.fetchone()
        if row:
            return {
                "clan_id": int(row[0]) if row[0] is not None else None,
                "long_name": row[1],
                "short_name": row[2],
                "tag_name": row[3],
            }

    # Fallback to display-only fields stashed by the migration on the entry itself.
    long_fallback = entry.get("Long") if isinstance(entry, dict) else None
    short_fallback = entry.get("Short") if isinstance(entry, dict) else None
    if long_fallback or short_fallback:
        return {
            "clan_id": int(key_str) if key_str.isdigit() else None,
            "long_name": long_fallback or key_str,
            "short_name": short_fallback or key_str,
            "tag_name": short_fallback or key_str,
        }
    return None

async def resolve_clans(shorts: Optional[List[str]] = None, tags: Optional[List[str]] = None) -> List[Dict[str, str]]:
    """
    Resolve multiple clans by short names or tags.
    Returns list of dicts with 'short_name', 'tag_name', 'long_name'.
    """
    results = []
    shorts = shorts or []
    tags = tags or []

    # Process shorts first — only keep successful resolutions (clan_id present).
    # Unresolved placeholders must not block the tag pass below, because some
    # replays store the tagged form (e.g. "-DSPLA-") in the squadron field
    # rather than the bare short name ("DSPLA"), causing the short lookup to
    # miss even though the tag lookup would succeed.
    for short in shorts:
        if short:
            result = await resolve_clan(short=short)
            if result and result.get("clan_id") is not None:
                results.append(result)

    # Then process tags (for any not already resolved by a successful short lookup)
    resolved_shorts = {r["short_name"].lower() for r in results}
    for tag in tags:
        if tag and tag.lower() not in resolved_shorts:
            result = await resolve_clan(tag=tag)
            if result and result.get("clan_id") is not None:
                results.append(result)

    return results

async def get_guild_squadron(
    guild_id: int | str | None,
    user_input: str = "",
    lang: str = "en",
) -> Dict[str, str]:
    """Resolve a squadron for a guild context.

    If user_input is provided, resolves it via resolve_clan(short=...).
    Otherwise falls back to the guild's default from SQUADRONS.json.

    Returns dict with 'short_name', 'long_name', 'tag_name'.
    Raises ValueError if resolution fails; the message is already translated
    into ``lang``, so callers can surface str(e) directly.
    """
    if user_input:
        clan = await resolve_clan(short=user_input)
        if not clan or clan["long_name"] == "<unresolved>":
            raise ValueError(t(lang, "squadron.not_found_desc", squadron=user_input))
        return clan

    # Fall back to guild default
    squadrons_path = SQUADRONS_JSON_PATH
    squadrons = await load_json(squadrons_path, {})
    guild_sq = squadrons.get(str(guild_id), {})
    if not guild_sq:
        raise ValueError(t(lang, "squadron.not_set_desc"))

    short = guild_sq.get("SQ_ShortHand_Name", "")
    long_name = guild_sq.get("SQ_LongHandName", "")
    if not long_name:
        raise ValueError(t(lang, "squadron.not_set_desc"))

    return {"short_name": short, "long_name": long_name, "tag_name": short}
