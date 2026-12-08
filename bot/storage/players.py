"""Player links (PLAYERS.json) and player lookups shared by several commands."""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

import aiosqlite

from bot.config import PLAYERS_JSON_PATH, SQ_BATTLES_DB_PATH
from bot.storage.files import read_json, write_json_atomic

# ---------------------------------------------------------------------------
# Discord user to War Thunder account links, in PLAYERS.json on the storage volume.
#
# Shape: {discord_user_id: {"uid": str, "linked_unix": int}}
# ---------------------------------------------------------------------------

_LOCK = threading.Lock()


def load_player_links() -> dict[str, dict[str, Any]]:
    """Return all Discord user to WT account links."""
    data = read_json(PLAYERS_JSON_PATH, {})
    return data if isinstance(data, dict) else {}


def get_linked_uid(discord_user_id: int | str) -> Optional[str]:
    """Return the WT UID linked to a Discord user, or None."""
    entry = load_player_links().get(str(discord_user_id))
    if isinstance(entry, dict):
        uid = entry.get("uid")
        return str(uid) if uid not in (None, "") else None
    return None


def save_player_link(discord_user_id: int | str, uid: str) -> bool:
    """Link a Discord user to a WT UID (overwrites any existing link)."""
    with _LOCK:
        links = load_player_links()
        links[str(discord_user_id)] = {"uid": str(uid), "linked_unix": int(time.time())}
        return write_json_atomic(PLAYERS_JSON_PATH, links)


# ---------------------------------------------------------------------------
# Player lookups shared by several commands.
# ---------------------------------------------------------------------------

async def resolve_player_for_link(username: str) -> list:
    """Return [{UID, nick}] rows matching a username (exact, then substring)."""
    async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT UID, MIN(nick) AS nick FROM player_games_hist "
            "WHERE nick = ? COLLATE NOCASE GROUP BY UID ORDER BY nick LIMIT 25",
            (username,),
        ) as cursor:
            results = list(await cursor.fetchall())
        if not results:
            async with db.execute(
                "SELECT UID, MIN(nick) AS nick FROM player_games_hist "
                "WHERE nick LIKE ? COLLATE NOCASE GROUP BY UID ORDER BY nick LIMIT 25",
                (f"%{username}%",),
            ) as cursor:
                results = list(await cursor.fetchall())
    return results


async def latest_nick_for_uid(uid: str) -> str:
    """Best-effort latest nick for a UID; falls back to the UID string."""
    try:
        async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT nick FROM player_games_hist WHERE UID = ? ORDER BY endtime_unix DESC LIMIT 1",
                (uid,),
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    return row["nick"]
    except aiosqlite.Error as e:
        logging.warning(f"[PLAYERS] nick lookup for {uid} failed: {e}")
    return uid
