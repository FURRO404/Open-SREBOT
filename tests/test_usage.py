"""Tests for the anonymous usage counters in bot/storage/usage.py."""
import asyncio
import sqlite3
from types import SimpleNamespace

import discord

from bot.storage.usage import UsageCounter, command_name


def _rows(path):
    con = sqlite3.connect(path)
    try:
        return {r[0] + ":" + r[1]: r[2:] for r in con.execute(
            "SELECT kind, name, hits, first_used, last_used FROM usage")}
    finally:
        con.close()


def test_hits_are_batched_until_flush(tmp_path):
    db = tmp_path / "usage.db"
    counter = UsageCounter(db, "command")
    counter.hit("comp", now=100)
    counter.hit("comp", now=105)
    counter.hit("meta", now=101)
    assert not db.exists(), "hit() must not touch the disk"
    assert counter.pending() == {"comp": 2, "meta": 1}

    assert counter.flush() == 2
    assert counter.pending() == {}
    assert _rows(db) == {"command:comp": (2, 100, 105), "command:meta": (1, 101, 101)}


def test_flushes_add_up(tmp_path):
    db = tmp_path / "usage.db"
    counter = UsageCounter(db, "command")
    counter.hit("comp", now=200)
    counter.flush()
    counter.hit("comp", now=150)
    counter.hit("comp", now=300)
    counter.flush()
    assert _rows(db)["command:comp"] == (3, 150, 300)


def test_empty_flush_writes_nothing(tmp_path):
    db = tmp_path / "usage.db"
    assert UsageCounter(db, "command").flush() == 0
    assert not db.exists()


def test_kinds_share_one_table(tmp_path):
    db = tmp_path / "usage.db"
    commands = UsageCounter(db, "command")
    routes = UsageCounter(db, "route")
    commands.hit("leaderboard", now=1)
    routes.hit("GET /api/leaderboard/players", now=2)
    commands.flush()
    routes.flush()
    assert set(_rows(db)) == {"command:leaderboard", "route:GET /api/leaderboard/players"}


def test_only_names_counts_and_times_are_stored(tmp_path):
    db = tmp_path / "usage.db"
    counter = UsageCounter(db, "command")
    counter.hit("comp", now=1)
    counter.flush()
    con = sqlite3.connect(db)
    cols = [r[1] for r in con.execute("PRAGMA table_info(usage)")]
    con.close()
    assert cols == ["kind", "name", "hits", "first_used", "last_used"]


def test_failed_flush_keeps_the_hits(tmp_path):
    bad = tmp_path / "missing-dir" / "usage.db"
    counter = UsageCounter(bad, "command")
    counter.hit("comp", now=10)
    counter.hit("comp", now=20)
    assert counter.flush() == 0
    assert counter.pending() == {"comp": 2}

    counter.db_path = tmp_path / "usage.db"
    counter.hit("comp", now=30)
    assert counter.flush() == 1
    assert _rows(counter.db_path)["command:comp"] == (3, 10, 30)


def test_stop_writes_what_is_left(tmp_path):
    db = tmp_path / "usage.db"

    async def run():
        counter = UsageCounter(db, "command")
        counter.start(interval=3600)
        counter.hit("news", now=5)
        await counter.stop()

    asyncio.run(run())
    assert _rows(db) == {"command:news": (1, 5, 5)}


def _interaction(kind, command=None, data=None):
    return SimpleNamespace(type=kind, command=command, data=data or {})


def test_command_name_uses_the_qualified_name():
    cmd = SimpleNamespace(name="manage", qualified_name="stack manage")
    assert command_name(_interaction(discord.InteractionType.application_command, cmd)) == "stack manage"


def test_command_name_falls_back_to_the_payload():
    data = {"name": "stack", "options": [{"type": 1, "name": "manage", "options": [{"type": 3, "name": "x"}]}]}
    assert command_name(_interaction(discord.InteractionType.application_command, None, data)) == "stack manage"


def test_components_and_autocomplete_are_not_counted():
    assert command_name(_interaction(discord.InteractionType.component)) is None
    assert command_name(_interaction(discord.InteractionType.autocomplete)) is None
    assert command_name(_interaction(discord.InteractionType.modal_submit)) is None


def test_the_bot_counts_command_interactions():
    from bot.client import bot, count_command_use

    bot.usage._pending.clear()
    cmd = SimpleNamespace(name="comp", qualified_name="comp")
    asyncio.run(count_command_use(_interaction(discord.InteractionType.application_command, cmd)))
    asyncio.run(count_command_use(_interaction(discord.InteractionType.component)))
    assert bot.usage.pending() == {"comp": 1}
    bot.usage._pending.clear()
