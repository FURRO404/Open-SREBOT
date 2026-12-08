"""Scheduled posts and refreshers against the synthetic volume, the fake char
server and fake Discord: the points update, the join/leave alarm, the
leaderboard alarm, the Weekly BR report and the squadron data refreshers.

Each test runs on a scratch copy of the volume, so what the tasks write
(snapshots, refreshed tables, markers, deleted files) does not reach the
other tests.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import time

import discord
import pytest
from fixtures import world as fx
from world.conftest import reset_module_state

DAY = 86400


@pytest.fixture
def scratch(storage, tmp_path):
    """Back the volume up before the test and put it back afterwards."""
    root = storage["root"]
    backup = tmp_path / "volume"
    shutil.copytree(root, backup)
    yield root
    for child in root.iterdir():
        shutil.rmtree(child) if child.is_dir() else child.unlink()
    shutil.copytree(backup, root, dirs_exist_ok=True)
    reset_module_state()


class _NoWaitAsyncio:
    """The asyncio module for a refresher, with its rate-limit sleeps cut to a yield."""

    def __getattr__(self, name):
        return getattr(asyncio, name)

    @staticmethod
    async def sleep(_delay, *args, **kwargs):
        await asyncio.sleep(0)


@pytest.fixture
def world(discord_world, scratch, monkeypatch):
    """discord_world, with unknown channels answering NotFound as Discord would."""
    async def fetch_channel(channel_id):
        raise discord.NotFound(_Gone(), "Unknown Channel")

    monkeypatch.setattr(discord_world.bot, "fetch_channel", fetch_channel)
    return discord_world


class _Gone:
    status = 404
    reason = "Not Found"


def _sent(world, channel_id):
    channel = world.guild.get_channel(channel_id)
    return [payload for action, payload in world.transcript.events if action == f"channel[{channel.name}].send"]


def _prefs_path(root):
    return root / "PREFERENCES" / f"{fx.GUILD_ID}-preferences.json"


def _edit_prefs(root, change):
    path = _prefs_path(root)
    prefs = json.loads(path.read_text(encoding="utf-8"))
    change(prefs)
    path.write_text(json.dumps(prefs), encoding="utf-8")
    from bot.storage import preferences

    preferences._CACHE = None


def _edit_snapshot(root, name, change):
    path = root / "SNAPSHOTS" / name
    snap = json.loads(path.read_text(encoding="utf-8"))
    change(snap)
    path.write_text(json.dumps(snap), encoding="utf-8")


# -- the points update -------------------------------------------------------

async def test_points_update_posts_the_change_since_the_other_region(world, scratch):
    from bot.tasks import posts

    # The first run (NA) only records where the squadron stands.
    await posts.execute_points_alarm_task("NA")
    assert _sent(world, fx.POINTS_CHANNEL_ID) == []
    assert (scratch / "SNAPSHOTS" / "Alpha Wolves-NA.json").is_file()

    # Pretend the squadron stood lower before the EU session.
    def lower(snap):
        uids = list(snap["members"])
        snap["members"][uids[0]]["points"] -= 40
        snap["members"][uids[1]]["points"] += 25
        snap["members"]["919999"] = {"nick": "Gone_Player", "points": 900}
        snap["total_points"] -= 120
        snap["placement"] = (snap.get("placement") or 2) + 1

    _edit_snapshot(scratch, "Alpha Wolves-NA.json", lower)
    await posts.execute_points_alarm_task("EU")

    posts_made = _sent(world, fx.POINTS_CHANNEL_ID)
    assert len(posts_made) == 1, posts_made
    embed = posts_made[0]["embeds"][0]
    assert "Alpha Wolves" in embed["title"] and "EU" in embed["title"]
    body = "\n".join(f["value"] for f in embed["fields"])
    assert "Gone_Player" in body and "🔻 900" in body
    assert "🌲 40" in body and "🔻 25" in body
    assert (scratch / "SNAPSHOTS" / "Alpha Wolves-EU.json").is_file()


async def test_points_update_drops_a_deleted_channel(world, scratch):
    from bot.tasks import posts

    _edit_prefs(scratch, lambda p: p["5000001"].update(Points="200000000000000777"))
    await posts.execute_points_alarm_task("NA")
    _edit_snapshot(scratch, "Alpha Wolves-NA.json", lambda s: s.update(total_points=s["total_points"] - 10)
                   or s["members"][next(iter(s["members"]))].update(points=1))
    await posts.execute_points_alarm_task("EU")
    prefs = json.loads(_prefs_path(scratch).read_text(encoding="utf-8"))
    assert "Points" not in prefs["5000001"]


# -- joins and leaves ---------------------------------------------------------

async def test_join_and_leave_alarm(world, scratch):
    from bot.tasks import posts

    await posts.execute_leave_alarm_task()
    assert _sent(world, fx.POINTS_CHANNEL_ID) == []
    snap_name = "Alpha Wolves-GLOBAL.json"
    assert (scratch / "SNAPSHOTS" / snap_name).is_file()

    joined = {}

    def change(snap):
        uid = next(iter(snap["members"]))
        joined[uid] = snap["members"].pop(uid)["nick"]
        snap["members"]["919998"] = {"nick": "Left_Player", "points": 1234}

    _edit_snapshot(scratch, snap_name, change)
    await posts.execute_leave_alarm_task()

    embeds = [p["embeds"][0] for p in _sent(world, fx.POINTS_CHANNEL_ID)]
    assert len(embeds) == 2, embeds
    leave = next(e for e in embeds if "(919998)" in e["description"])
    join = next(e for e in embeds if e is not leave)
    assert "Left\\_Player" in leave["description"] and "1234" in leave["description"]
    assert f"({next(iter(joined))})" in join["description"]
    assert join["fields"], "a join lists the player's earlier squadrons"


# -- the leaderboard alarm ------------------------------------------------------

async def test_leaderboard_alarm_refreshes_and_posts_the_top_thirty(world, scratch, game_backend):
    from bot.tasks import posts

    calls_before = len(game_backend.calls)
    await posts.execute_ldb_alarm_task()
    assert any(name == "leaderboard" for name, _ in game_backend.calls[calls_before:])

    embeds = [e for p in _sent(world, fx.REPORTS_CHANNEL_ID) for e in p["embeds"]]
    assert len(embeds) == 2, embeds
    assert len(embeds[0]["fields"]) == 15 and len(embeds[1]["fields"]) == 5
    assert embeds[0]["fields"][0]["name"].startswith("**#1 ")
    saved = json.loads((scratch / "LEADERBOARDS" / "5000001.json").read_text(encoding="utf-8"))
    assert {"position", "clanrating", "kd_ratio", "session_kd"} <= set(saved)


def test_leaderboard_change_needs_an_earlier_snapshot():
    from bot.tasks import posts

    _, data = posts._leaderboard_entry((5000099, 3, "NEWSQ", "[NEWSQ]", 40, 60, 90, 110, 80, 3600, 2500, 21))
    data["session_wr"] = data["session_kd"] = None
    clans = [("5000099", data)]
    by_position = {3: data}

    field = posts._leaderboard_embed(clans, by_position, {}, "t", "d", "en").fields[0]
    assert "🆕" in field.name
    assert "🌲" not in field.value and "🔻" not in field.value, field.value

    earlier = {"5000099": {"position": 3, "clanrating": 2400, "battles": 60, "wins": 40,
                           "total_kills": 200, "deaths": 80}}
    field = posts._leaderboard_embed(clans, by_position, earlier, "t", "d", "en").fields[0]
    assert "(🌲 100)" in field.value and "(🔻" not in field.value  # members: no earlier value


async def test_switched_off_report_routes_do_not_post(world, scratch, storage):
    from bot.tasks import posts

    off = f"<#DISABLED-{fx.REPORTS_CHANNEL_ID}>"
    _edit_prefs(scratch, lambda p: p["Global"].update(Leaderboard=off, WeeklyBR=off))
    await posts.execute_ldb_alarm_task()
    await posts.execute_weekly_br_report_task(
        {"max_br": 12.0, "start": storage["now"] - 40 * DAY, "end": storage["now"]})

    assert _sent(world, fx.REPORTS_CHANNEL_ID) == []
    prefs = json.loads(_prefs_path(scratch).read_text(encoding="utf-8"))
    assert prefs["Global"] == {"Leaderboard": off, "WeeklyBR": off}, "a switched-off route is kept"


def test_parse_channel_id_skips_switched_off_routes():
    from bot.text import parse_channel_id

    assert parse_channel_id("<#200000000000000003>") == 200000000000000003
    assert parse_channel_id("200000000000000003") == 200000000000000003
    assert parse_channel_id("<#DISABLED-200000000000000003>") is None
    assert parse_channel_id("DISABLED-200000000000000003") is None


# -- the Weekly BR report --------------------------------------------------------

async def test_weekly_br_report_once_per_window(world, scratch, storage):
    from bot.tasks import posts

    _edit_prefs(scratch, lambda p: p["5000002"].update(WeeklyBR=str(fx.POINTS_CHANNEL_ID)))
    window = {"max_br": 12.0, "start": storage["now"] - 40 * DAY, "end": storage["now"]}
    await posts.execute_weekly_br_report_task(window)

    wildcard = _sent(world, fx.REPORTS_CHANNEL_ID)
    assert len(wildcard) == 1 and wildcard[0]["embeds"]
    assert "12" in wildcard[0]["embeds"][0]["title"]
    squadron = _sent(world, fx.POINTS_CHANNEL_ID)
    assert len(squadron) == 1
    assert "Bravo Company" in squadron[0]["embeds"][0]["title"]

    marker = json.loads((scratch / "WEEKLY_BR" / "last_fired.json").read_text(encoding="utf-8"))
    assert marker["br_window_start"] == window["start"]

    await posts.execute_weekly_br_report_task(window)
    assert len(_sent(world, fx.REPORTS_CHANNEL_ID)) == 1, "a window is reported once"


def test_weekly_br_window_detection(monkeypatch, tmp_path):
    from bot.tasks import loops

    now = 1_800_000_000
    end = now - loops._WEEKLY_BR_FIRE_OFFSET_S - 30
    path = tmp_path / "SCHEDULE.json"
    path.write_text(json.dumps([{"max_br": 10.3, "start": now - 15 * DAY, "end": now - 8 * DAY},
                                {"max_br": 11.0, "start": now - 8 * DAY, "end": end}]), encoding="utf-8")
    monkeypatch.setattr(loops, "_SCHEDULE_PATH", path)
    assert loops._just_ended_br_window(now)["max_br"] == 11.0
    assert loops._just_ended_br_window(now + 600) is None
    monkeypatch.setattr(loops, "_SCHEDULE_PATH", tmp_path / "missing.json")
    assert loops._just_ended_br_window(now) is None


# -- the refreshers -----------------------------------------------------------------

async def test_squadron_refreshers(world, scratch, game_backend, monkeypatch):
    from bot.tasks import data_refreshers as dr

    monkeypatch.setattr(dr, "asyncio", _NoWaitAsyncio())
    db = scratch / "squadrons.db"

    def rows(sql):
        with sqlite3.connect(db) as con:
            return con.execute(sql).fetchall()

    samples = rows("SELECT COUNT(*) FROM squadrons_points")[0][0]
    await dr.execute_squadron_stats_tracker()
    assert rows("SELECT COUNT(*) FROM squadrons_points")[0][0] > samples

    with sqlite3.connect(db) as con:
        con.execute("DELETE FROM squadron_members WHERE clan_id = 5000001")
    await dr.execute_sync_squadron_members_bulk(count=4, delay=0)
    assert rows("SELECT COUNT(*) FROM squadron_members WHERE clan_id = 5000001")[0][0] == 12

    await dr.execute_update_squadrons_db_task(count=20)
    assert rows("SELECT COUNT(*) FROM squadrons_data WHERE clanrating > 0")[0][0] >= 4

    removed = await dr.execute_cleanup_stale_squadrons()
    assert removed == 16  # the reserve squadrons never played
    assert {r[0] for r in rows("SELECT short_name FROM squadrons_data")} == {"ALPHA", "BRAVO", "CHRLY", "DELTA"}


async def test_session_end_cleanups(world, scratch):
    from bot.tasks import data_refreshers as dr

    sessions = sorted(p for p in (scratch / "REPLAYS" / "SRE").iterdir())
    old = sessions[0]
    stale = time.time() - 50 * DAY
    for f in old.iterdir():
        os.utime(f, (stale, stale))
    await dr.cleanup_replays()
    await dr.cleanup_comps()
    await dr.cleanup_masterLog()
    await dr.cleanup_WL()
    assert not old.exists(), "a replay older than six weeks is removed"
    assert sessions[-1].exists()
    with sqlite3.connect(scratch / "wl.db") as con:
        for table in ("wl_events", "wl_standings"):
            assert con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
