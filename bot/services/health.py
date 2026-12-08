"""
Bot health monitoring. Tracks task execution status, WebSocket connectivity,
and game processing metrics. Writes periodic heartbeat to STORAGE/bot_health.json.
"""

# Standard Library Imports
import json
import logging
import time
from collections import deque

# Third-Party Library Imports
import aiofiles
import aiosqlite

# Local Module Imports
from bot.config import HEALTH_PATH, SQ_BATTLES_DB_PATH, get_bot

# Rolling window for games-processed counters
_games_timestamps: deque[float] = deque()

_health_state: dict = {
    "bot_started_at": None,
    "guild_count": 0,
    "last_heartbeat": 0,
    "tasks": {},
    "websocket": {},
    "games_processed_1h": 0,
    "games_processed_24h": 0,
    "autolog_backlog": {},
}


def record_autolog_backlog(
    pending_batches: int,
    pending_games: int,
    oldest_wait_seconds: float,
) -> None:
    """Record how far the Discord dispatch stage is behind ingest.

    Ingest no longer waits for scoreboard sends, so a dispatch that falls behind
    is otherwise invisible: replays keep landing and the stats DB keeps up while
    the scoreboards themselves run late.

    Args:
        pending_batches: Batches waiting in the dispatch queue.
        pending_games: Games across those batches.
        oldest_wait_seconds: Age of the oldest batch still waiting.
    """
    _health_state["autolog_backlog"] = {
        "pending_batches": int(pending_batches),
        "pending_games": int(pending_games),
        "oldest_wait_seconds": round(float(oldest_wait_seconds), 1),
        "updated_at": time.time(),
    }


def init_health(started_at: float, guild_count: int) -> None:
    """Initialize health state on bot startup."""
    _health_state["bot_started_at"] = started_at
    _health_state["guild_count"] = guild_count


async def record_task_run(task_name: str, success: bool, error: str = "") -> None:
    """Record a task execution result."""
    entry = _health_state["tasks"].setdefault(task_name, {
        "status": "unknown",
        "last_run": 0,
        "run_count": 0,
        "error_count": 0,
        "last_error": "",
    })
    entry["last_run"] = time.time()
    entry["run_count"] += 1
    if success:
        entry["status"] = "ok"
    else:
        entry["status"] = "error"
        entry["error_count"] += 1
        entry["last_error"] = str(error)[:200]


async def record_ws_message(ws_name: str) -> None:
    """Record a WebSocket message receipt."""
    entry = _health_state["websocket"].setdefault(ws_name, {
        "connected": True,
        "last_message_at": 0,
        "messages_processed": 0,
    })
    entry["connected"] = True
    entry["last_message_at"] = time.time()
    entry["messages_processed"] += 1


def record_game_processed() -> None:
    """Record that a game was processed (for hourly/daily counters)."""
    _games_timestamps.append(time.time())


def _prune_games_window() -> tuple[int, int]:
    """Count games in the last 1h and 24h, pruning old entries."""
    now = time.time()
    cutoff_24h = now - 86400
    while _games_timestamps and _games_timestamps[0] < cutoff_24h:
        _games_timestamps.popleft()

    cutoff_1h = now - 3600
    count_1h = sum(1 for ts in _games_timestamps if ts >= cutoff_1h)
    return count_1h, len(_games_timestamps)


def get_game_load() -> dict:
    """Summarise how many games are arriving and whether the bot is keeping up.

    The rate comes from a 10-minute window rather than the hourly counter, so a
    session that has only just opened is not averaged down by the quiet hours
    before it.

    Ingest hands the Discord fan-out to a worker, so the two can fall behind
    independently. ``ws_queue`` is replays waiting to be saved; ``pending_games``
    is games saved but not yet posted.

    Returns:
        dict: counts, a per-hour rate, both backlogs, and a "keeping up" flag.
    """
    now = time.time()
    games_1h, games_24h = _prune_games_window()
    cutoff_10m = now - 600
    games_10m = sum(1 for ts in _games_timestamps if ts >= cutoff_10m)

    ws_queue = 0
    try:
        from bot.services.stream import get_replay_queue
        ws_queue = get_replay_queue().qsize()
    except Exception:
        pass

    backlog = _health_state.get("autolog_backlog") or {}
    pending_games = int(backlog.get("pending_games", 0))
    oldest_wait = float(backlog.get("oldest_wait_seconds", 0.0))

    return {
        "games_10m": games_10m,
        "games_1h": games_1h,
        "games_24h": games_24h,
        "per_hour": games_10m * 6,
        "ws_queue": ws_queue,
        "pending_batches": int(backlog.get("pending_batches", 0)),
        "pending_games": pending_games,
        "oldest_wait_seconds": oldest_wait,
        # A healthy run sits at a queue of 0-2 and a backlog that clears inside
        # a few seconds. Measured 2026-09-02: 538 replays, ws_queue never above
        # 2, 500 of 524 batches with exactly one game pending.
        "keeping_up": ws_queue <= 10 and pending_games <= 25 and oldest_wait < 120,
    }


async def write_heartbeat() -> None:
    """Dump current health state to HEALTH_PATH as JSON."""
    try:
        bot = get_bot()
        _health_state["guild_count"] = len(bot.guilds)
    except RuntimeError:
        pass

    _health_state["last_heartbeat"] = time.time()
    games_1h, games_24h = _prune_games_window()
    _health_state["games_processed_1h"] = games_1h
    _health_state["games_processed_24h"] = games_24h

    try:
        HEALTH_PATH.parent.mkdir(parents=True, exist_ok=True)
        async with aiofiles.open(HEALTH_PATH, "w", encoding="utf-8") as f:
            await f.write(json.dumps(_health_state, indent=2, default=str))
    except Exception as e:
        logging.error(f"[HEALTH] Failed to write heartbeat: {e}")


async def get_health_snapshot() -> dict:
    """Return current health state dict (live, not from file)."""
    try:
        bot = get_bot()
        _health_state["guild_count"] = len(bot.guilds)
    except RuntimeError:
        pass

    _health_state["last_heartbeat"] = time.time()
    games_1h, games_24h = _prune_games_window()
    _health_state["games_processed_1h"] = games_1h
    _health_state["games_processed_24h"] = games_24h

    return dict(_health_state)


async def get_recent_ttl_stats(limit: int = 30) -> dict:
    """Return receive-delay stats for the most recent completed games."""
    async with aiosqlite.connect(SQ_BATTLES_DB_PATH, timeout=10.0) as db:
        rows = list(await db.execute_fetchall(
            "SELECT endtime_unix, received_unix FROM match_summary "
            "WHERE received_unix IS NOT NULL AND endtime_unix IS NOT NULL "
            "ORDER BY endtime_unix DESC LIMIT ?",
            (limit,),
        ))

    if not rows:
        return {
            "sample_size": 0,
            "avg_delay": None,
            "min_delay": None,
            "max_delay": None,
            "last_received_ts": None,
        }

    delays = [max(int(received) - int(ended), 0) for ended, received in rows]
    return {
        "sample_size": len(delays),
        "avg_delay": int(sum(delays) / len(delays)),
        "min_delay": min(delays),
        "max_delay": max(delays),
        "last_received_ts": max(int(received) for _, received in rows),
    }
