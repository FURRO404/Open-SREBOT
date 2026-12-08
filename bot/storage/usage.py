"""Command and route usage: anonymous counters (usage.db) and the per-call
command log (COMMAND_DATA.db, read by /query).
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import aiosqlite
import discord

from bot.config import COMMAND_DATA_DB_PATH

# ---------------------------------------------------------------------------
# Anonymous usage counters, to see which commands and API routes go unused.
#
# STORAGE/usage.db holds one row per (kind, name): a hit count, the first and
# the last time it was used. Nothing else is stored: no user, guild or channel
# ids and no arguments. The API writes `route` rows to the same table (see
# api/shared/usage.js), the website `page`, `web` and `download` rows
# (web/lib/usage.js); the bot writes `command` rows. The website keeps search
# terms (no visitor data, purged 30 days after last use) in search_terms.
#
# Hits are counted in memory and written in one transaction every
# FLUSH_SECONDS, and once more when the bot closes.
#
#     sqlite3 usage.db "SELECT kind, name, hits, datetime(last_used, 'unixepoch')
#                       FROM usage ORDER BY kind, hits"
# ---------------------------------------------------------------------------

log = logging.getLogger(__name__)

FLUSH_SECONDS = 60.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage (
    kind       TEXT    NOT NULL,
    name       TEXT    NOT NULL,
    hits       INTEGER NOT NULL,
    first_used INTEGER NOT NULL,
    last_used  INTEGER NOT NULL,
    PRIMARY KEY (kind, name)
) WITHOUT ROWID
"""

UPSERT = """
INSERT INTO usage (kind, name, hits, first_used, last_used) VALUES (?, ?, ?, ?, ?)
ON CONFLICT (kind, name) DO UPDATE SET
    hits = hits + excluded.hits,
    first_used = MIN(first_used, excluded.first_used),
    last_used = MAX(last_used, excluded.last_used)
"""


class UsageCounter:
    """Counts hits per name in memory and writes them to usage.db in batches."""

    def __init__(self, db_path: Path, kind: str):
        self.db_path = Path(db_path)
        self.kind = kind
        # name -> [hits, first_used, last_used]
        self._pending: dict[str, list[int]] = {}
        self._lock = threading.Lock()
        self._task: asyncio.Task | None = None

    def hit(self, name: str, now: float | None = None) -> None:
        """Count one use of `name`. Cheap: no I/O."""
        if not name:
            return
        ts = int(now if now is not None else time.time())
        with self._lock:
            entry = self._pending.get(name)
            if entry is None:
                self._pending[name] = [1, ts, ts]
            else:
                entry[0] += 1
                entry[1] = min(entry[1], ts)
                entry[2] = max(entry[2], ts)

    def pending(self) -> dict[str, int]:
        """Hits counted but not yet written, by name."""
        with self._lock:
            return {name: entry[0] for name, entry in self._pending.items()}

    def flush(self) -> int:
        """Write the pending hits in one transaction. Returns the rows written.

        On failure the hits go back into the pending batch for the next flush.
        """
        with self._lock:
            batch, self._pending = self._pending, {}
        if not batch:
            return 0
        rows = [(self.kind, name, e[0], e[1], e[2]) for name, e in batch.items()]
        try:
            con = sqlite3.connect(self.db_path, timeout=5.0)
            try:
                con.execute("PRAGMA journal_mode=WAL")
                con.execute(SCHEMA)
                with con:
                    con.executemany(UPSERT, rows)
            finally:
                con.close()
        except sqlite3.Error:
            log.warning("usage flush failed; keeping %d names for the next one", len(rows), exc_info=True)
            with self._lock:
                for _, name, hits, first, last in rows:
                    entry = self._pending.setdefault(name, [0, first, last])
                    entry[0] += hits
                    entry[1] = min(entry[1], first)
                    entry[2] = max(entry[2], last)
            return 0
        return len(rows)

    async def flush_async(self) -> int:
        return await asyncio.to_thread(self.flush)

    def start(self, interval: float = FLUSH_SECONDS) -> None:
        """Start the background flush loop on the running event loop."""
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run(interval))

    async def stop(self) -> None:
        """Stop the loop and write what is left."""
        if self._task is not None:
            self._task.cancel()
            self._task = None
        await self.flush_async()

    async def _run(self, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            await self.flush_async()


def command_name(interaction: Any) -> str | None:
    """The full name of the application command an interaction invokes.

    Includes subcommand groups ("stack manage"). Returns None for buttons,
    selects, modals and autocomplete, which are not counted.
    """
    if getattr(interaction, "type", None) != discord.InteractionType.application_command:
        return None
    try:
        command = interaction.command
    except Exception:
        command = None
    if command is not None:
        return getattr(command, "qualified_name", None) or command.name
    data = getattr(interaction, "data", None) or {}
    parts = [data.get("name", "")]
    options = data.get("options") or []
    while options and options[0].get("type") in (1, 2):  # subcommand, subcommand group
        parts.append(options[0].get("name", ""))
        options = options[0].get("options") or []
    return " ".join(p for p in parts if p) or None


# ---------------------------------------------------------------------------
# COMMAND_DATA.db: per-call command log (read by /query).
# ---------------------------------------------------------------------------

# ============================================================================
# COMMAND STATS
# ============================================================================

_CMD_STATS_INIT_DONE = False

async def init_command_stats_db() -> None:
    """Create the command_usage table and indexes if they don't exist."""
    global _CMD_STATS_INIT_DONE
    if _CMD_STATS_INIT_DONE:
        return

    async with aiosqlite.connect(COMMAND_DATA_DB_PATH, timeout=10.0) as db:
        await db.execute("PRAGMA journal_mode=WAL;")
        await db.execute("PRAGMA synchronous=NORMAL;")
        await db.execute("PRAGMA busy_timeout=5000;")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS command_usage (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                command_name TEXT    NOT NULL,
                user_id      TEXT    NOT NULL,
                guild_id     TEXT,
                channel_id   TEXT,
                timestamp    INTEGER NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_cmd_usage_command   ON command_usage(command_name)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_cmd_usage_timestamp ON command_usage(timestamp)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_cmd_usage_guild     ON command_usage(guild_id)")
        await db.commit()

    _CMD_STATS_INIT_DONE = True
    logging.info("Initialized COMMAND_DATA.db")

async def collect_command_stats(interaction) -> None:
    """Record a single command invocation. Never raises."""
    try:
        cmd_name = interaction.command.name if interaction.command else "unknown"
        async with aiosqlite.connect(COMMAND_DATA_DB_PATH, timeout=5.0) as db:
            await db.execute("PRAGMA busy_timeout=5000;")
            await db.execute(
                "INSERT INTO command_usage (command_name, user_id, guild_id, channel_id, timestamp) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    cmd_name,
                    str(interaction.user.id),
                    str(interaction.guild_id) if interaction.guild_id else None,
                    str(interaction.channel_id) if interaction.channel_id else None,
                    int(time.time()),
                ),
            )
            await db.commit()
    except Exception:
        logging.debug("command_stats insert failed", exc_info=True)
