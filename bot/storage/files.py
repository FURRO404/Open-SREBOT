"""Replay file paths and JSON helpers (plain, atomic, gzip blobs, async files)."""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
from pathlib import Path
from typing import Any

import aiofiles

from bot.config import REPLAYS_DIR

# ---------------------------------------------------------------------------
# Replay file paths and JSON helpers (plain, gzip blobs, async files).
# ---------------------------------------------------------------------------

# ============================================================================
# CONSTANTS
# ============================================================================

def replay_session_dir(session_id: str | int) -> Path:
    """Return the canonical on-disk replay directory for a hex session ID."""
    session = str(session_id).strip().lower()
    if session.startswith("0x"):
        session = session[2:]
    return REPLAYS_DIR / session

def replay_data_path(session_id: str | int) -> Path:
    return replay_session_dir(session_id) / "replay_data.json.gz"

def raw_replay_data_path(session_id: str | int) -> Path:
    """Path to the unmodified Spectra payload for a session (pre-transform)."""
    return replay_session_dir(session_id) / "RAW_replay_data.json.gz"

# The replay minus its movement tracks. Measured on a real session: the
# transformed replay is 12.02 MB of JSON, of which "entities" is 11.993 MB and
# "projectiles" most of the rest. The scoreboard, the comps, the stats, and the
# match summary read none of it, but every one of them used to parse the whole
# file — ~250 ms each, once per guild target. Only the website and the replay
# viewer need the tracks, and they read replay_data.json.gz as before.
SCOREBOARD_EXCLUDED_KEYS = ("entities", "projectiles")

def scoreboard_data_path(session_id: str | int) -> Path:
    """Path to the track-free copy of a replay, used by every scoreboard stage."""
    return replay_session_dir(session_id) / "scoreboard_data.json"

def to_scoreboard_data(replay_data: dict) -> dict:
    """Return *replay_data* without the movement tracks.

    Args:
        replay_data: A transformed replay dict.

    Returns:
        dict: A shallow copy with SCOREBOARD_EXCLUDED_KEYS removed.
    """
    return {k: v for k, v in replay_data.items() if k not in SCOREBOARD_EXCLUDED_KEYS}

# ============================================================================
# JSON COMPRESSION HELPERS
# ============================================================================

# Compression level for stored replay JSON. A replay serializes to roughly
# 6-7 MB. Measured on one real payload:
#   level 9 (gzip's default): 2928 ms -> 0.79 MB
#   level 6:                   236 ms -> 0.87 MB
#   level 3:                    82 ms -> 1.07 MB
# The ingest loop compresses two blobs per replay, so the default cost ~5.8 s of
# the ~4.9 s measured per-replay budget on 2026-09-01 and was the largest single
# source of autolog lag. Disk is cheap here, so trade the 35% size for 36x speed.
REPLAY_GZIP_LEVEL = 3

def compress_json(obj, **kwargs) -> bytes:
    """Serialize obj to JSON and gzip-compress it for BLOB storage."""
    return gzip.compress(json.dumps(obj, **kwargs).encode("utf-8"), compresslevel=REPLAY_GZIP_LEVEL)

def decompress_json(data):
    """Parse a JSON column that may be gzip-compressed (bytes) or plain TEXT (str)."""
    if isinstance(data, (bytes, memoryview)):
        return json.loads(gzip.decompress(bytes(data)))
    return json.loads(data)

# ============================================================================
# JSON UTILITIES
# ============================================================================

async def load_json(path: Path, default: Any = None) -> Any:
    """Load JSON from a file asynchronously, returning default if file doesn't exist."""
    try:
        async with aiofiles.open(path, "r", encoding="utf-8") as f:
            return json.loads(await f.read())
    except FileNotFoundError:
        return default if default is not None else {}
    except Exception as e:
        logging.error(f"Error loading JSON from {path}: {e}")
        return default if default is not None else {}

async def write_json(path: Path, data: Any, indent: int = 4) -> bool:
    """Write data to a JSON file atomically. Returns True on success.

    Writes a temporary file, flushes it to disk, then renames it over the target,
    so a reader sees either the old file or the new one. The fsync matters as much
    as the rename: without it the rename can reach disk before the data does, and
    a crash then leaves a zero-length file behind.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        async with aiofiles.open(tmp, "w", encoding="utf-8") as f:
            await f.write(json.dumps(data, indent=indent, ensure_ascii=False))
            await f.flush()
            await asyncio.to_thread(os.fsync, f.fileno())
        os.replace(tmp, path)
        return True
    except Exception as e:
        logging.error(f"Error writing JSON to {path}: {e}")
        return False


# ---------------------------------------------------------------------------
# Small synchronous JSON read and atomic write helpers.
# ---------------------------------------------------------------------------

log = logging.getLogger(__name__)


def read_json(path: Path, default: Any) -> Any:
    """The parsed file, or `default` when it is missing or unreadable."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (json.JSONDecodeError, OSError) as e:
        log.error("failed reading %s: %s", path, e)
        return default


def write_json_atomic(path: Path, data: Any) -> bool:
    """Write through a temp file and rename it over `path`."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
        os.replace(tmp, path)
        return True
    except OSError as e:
        log.error("failed writing %s: %s", path, e)
        return False
