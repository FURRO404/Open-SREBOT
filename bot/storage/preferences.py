"""Guild preference and feature files, and the blacklist."""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Dict, List, Optional

import aiofiles

from bot.config import BLACKLIST_PATH, FEATURES_DIR, PREFERENCES_DIR
from bot.storage.files import load_json, read_json, write_json

# ---------------------------------------------------------------------------
# Guild preference and feature files under STORAGE.
#
# PREFERENCES/<guild>-preferences.json is shared with another bot; entries it
# owns carry a Type and are skipped here.
# ---------------------------------------------------------------------------

# ============================================================================
# PREFERENCES
# ============================================================================

async def load_guild_preferences(guild_id: int) -> Dict[str, Any]:
    """Load preferences for a guild from STORAGE/PREFERENCES/."""
    prefs_dir = PREFERENCES_DIR
    pref_path = prefs_dir / f"{guild_id}-preferences.json"
    return await load_json(pref_path, {})

async def save_guild_preferences(guild_id: int, preferences: Dict[str, Any]) -> bool:
    """Save preferences for a guild to STORAGE/PREFERENCES/."""
    prefs_dir = PREFERENCES_DIR
    prefs_dir.mkdir(parents=True, exist_ok=True)
    pref_path = prefs_dir / f"{guild_id}-preferences.json"
    return await write_json(pref_path, preferences)

async def remove_guild_pref_notification(
    guild_id: int,
    pref_key: str,
    notif_type: str,
    *,
    preferences: Optional[Dict[str, Any]] = None,
) -> bool:
    """Remove one stored notification route; drop the whole entry if nothing usable remains."""
    prefs = preferences if preferences is not None else await load_guild_preferences(guild_id)
    entry = prefs.get(pref_key)
    if not isinstance(entry, dict) or notif_type not in entry:
        return False

    entry.pop(notif_type, None)

    remaining_route_keys = [
        k for k in entry.keys()
        if k not in {"Short", "Long"}
    ]
    if not remaining_route_keys:
        prefs.pop(pref_key, None)

    return await save_guild_preferences(guild_id, prefs)

# ── Preference helpers ──────────────────────────────────────────────────────

# Squadron keys that match every squadron.
WILDCARD_KEYS: set[str] = {"*", "all", "everything"}

def is_route_disabled(raw: Any) -> bool:
    """True for a route switched off in /autolog-management ('<#DISABLED-id>')."""
    return "DISABLED" in str(raw or "").upper()

def is_notif_enabled(entry: Any, notif_type: str) -> bool:
    """True if entry[notif_type] resolves to a real (non-DISABLED) channel ID."""
    if not isinstance(entry, dict):
        return False
    raw = str(entry.get(notif_type, ""))
    if not raw or is_route_disabled(raw):
        return False
    return bool(re.search(r"\d{17,19}", raw))

def is_foreign_pref_entry(entry: Any) -> bool:
    """True if a preferences entry belongs to another bot and must be skipped.

    ``STORAGE/PREFERENCES/<guild>-preferences.json`` can be shared with a second
    bot. Its entries carry a ``Type`` starting with ``tss``; ours have no Type.
    """
    return isinstance(entry, dict) and str(entry.get("Type", "")).lower().startswith("tss")

def enabled_pref_keys_for(prefs: Dict[str, Any], notif_type: str) -> List[str]:
    """Squadron keys (in JSON insertion order) whose entry has this notif enabled."""
    return [
        k for k, v in prefs.items()
        if not is_foreign_pref_entry(v) and is_notif_enabled(v, notif_type)
    ]

async def load_features(guild_id: int) -> Dict[str, Any]:
    """
    Reads FEATURES_DIR / "{guild_id}-features.json" and returns its parsed content.
    If the file doesn't exist, creates it with default values and returns those.
    """
    features_dir = FEATURES_DIR
    features_dir.mkdir(parents=True, exist_ok=True)
    features_path = features_dir / f"{guild_id}-features.json"

    defaults = {"Translate": "False", "Language": "<English>"}
    try:
        async with aiofiles.open(features_path, "r", encoding="utf-8") as f:
            features = json.loads(await f.read())
        if isinstance(features, dict):
            return features
        logging.error(f"Features for guild {guild_id} are not an object; rewriting defaults")
    except FileNotFoundError:
        await write_json(features_path, defaults)
        return defaults
    except Exception as e:
        logging.error(f"Error loading features for guild {guild_id}: {e}")

    # Unreadable rather than absent: rewrite the defaults instead of returning
    # them and leaving the bad file in place. Before this, a truncated file kept
    # failing every read and the guild silently stayed on English forever.
    await write_json(features_path, defaults)
    return defaults

async def save_features(guild_id: int, features: Dict[str, Any]) -> bool:
    """
    Serializes `features` (a dict) to JSON and writes it to
    FEATURES_DIR / "{guild_id}-features.json", creating directories if needed.
    """
    features_dir = FEATURES_DIR
    features_dir.mkdir(parents=True, exist_ok=True)
    features_path = features_dir / f"{guild_id}-features.json"

    return await write_json(features_path, features)


# ---------------------------------------------------------------------------
# Blacklisted Discord users, Discord guilds and squadrons.
#
# Read from BLACKLIST.json (`SREBOT_BLACKLIST_PATH`, default
# `$STORAGE_VOL_PATH/BLACKLIST.json`). The file is admin-curated and not in the
# repo; `data/BLACKLIST.example.json` shows the shape. Sections:
#
# * `discord_users` and `guilds`: each entry is a plain id, `[id, comment, reason]`,
#   or `{"id": id, "comment": "...", "reason": "..."}`. The comment is only for
#   people reading the file; the reason is shown to the blocked user.
# * `squadrons`: plain strings, each a squadron's short tag (no decoration,
#   e.g. "ABC" not "-ABC-") or long name, matched case-insensitively. List
#   both: servers can track a squadron by either name.
# ---------------------------------------------------------------------------

log = logging.getLogger(__name__)

_CACHE: Optional[dict[str, Any]] = None
_CACHE_TS: float = 0.0
_TTL = 60.0
_warned_missing = False


def _default() -> dict[str, list]:
    return {"discord_users": [], "squadrons": [], "guilds": []}


def load_blacklist(force: bool = False) -> dict[str, Any]:
    """Return the blacklist dict, cached for a short TTL (reloadable with force)."""
    global _CACHE, _CACHE_TS, _warned_missing
    now = time.time()
    if not force and _CACHE is not None and (now - _CACHE_TS) < _TTL:
        return _CACHE
    if not BLACKLIST_PATH.exists() and not _warned_missing:
        log.warning("%s not found; nobody is blacklisted", BLACKLIST_PATH)
        _warned_missing = True
    data = read_json(BLACKLIST_PATH, _default())
    if not isinstance(data, dict):
        data = _default()
    data.setdefault("discord_users", [])
    data.setdefault("squadrons", [])
    data.setdefault("guilds", [])
    _CACHE = data
    _CACHE_TS = now
    return data


def _entry_id_reason(entry: Any, *id_keys: str) -> tuple[Any, Optional[str]]:
    if isinstance(entry, dict):
        raw = next((entry[k] for k in id_keys if k in entry), None)
        return raw, entry.get("reason")
    if isinstance(entry, (list, tuple)):
        return (entry[0] if entry else None), (entry[2] if len(entry) > 2 else None)
    return entry, None


def blacklisted_squadrons() -> list[str]:
    """Return blacklisted squadron names (short tags and long names)."""
    return [str(s) for s in load_blacklist().get("squadrons", [])]


def blacklisted_guilds() -> list[int]:
    """Return blacklisted Discord guild ids. Unparseable entries are skipped."""
    out: list[int] = []
    for entry in load_blacklist().get("guilds", []):
        raw, _ = _entry_id_reason(entry, "id", "guild_id")
        if raw is None:
            continue
        try:
            out.append(int(raw))
        except (TypeError, ValueError):
            continue
    return out


def check_guild_blacklist(guild_id: int | str) -> tuple[bool, Optional[str]]:
    """Return (is_blacklisted, reason) for a Discord guild. An empty reason is None."""
    target = str(guild_id)
    for entry in load_blacklist().get("guilds", []):
        blocked_id, reason = _entry_id_reason(entry, "id", "guild_id")
        if str(blocked_id) == target:
            return True, (reason or None)
    return False, None


def check_user_blacklist(discord_user_id: int | str) -> tuple[bool, Optional[str]]:
    """Return (is_blacklisted, reason) for a Discord user."""
    target = str(discord_user_id)
    for entry in load_blacklist().get("discord_users", []):
        blocked_id, reason = _entry_id_reason(entry, "id", "discord_id")
        if str(blocked_id) == target:
            return True, reason
    return False, None
