"""Autolog end to end: a Spectra frame in, a scoreboard posted to the subscribed channel."""
import asyncio
import copy
import sqlite3
import time

import pytest
from fixtures import world as fx
from world.test_commands import ART_PRESENT


def _frame(storage, *, frame_id: str, winner_tag="-ALPHA-", loser_tag="=BRAVO=", draw=False):
    frame = copy.deepcopy(fx.load_template())
    frame["_id"] = frame_id
    end = int(time.time()) - 60
    frame["start_ts"], frame["end_ts"] = end - frame["duration"], end
    frame["winner"] = frame["winner_tag"] = winner_tag
    frame["loser"] = frame["loser_tag"] = loser_tag
    frame["draw"] = draw
    return frame


async def _wait_for(predicate, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return False


@pytest.fixture
def ingest_patches(monkeypatch):
    """No relay outbox writes and the fixture vehicle names, as in production minus the network."""
    from bot.autolog import ingest, store
    from bot.services import stream

    monkeypatch.setattr(store, "LangTableReader", fx.FakeLangTable)
    published = []

    async def publish(batch):
        published.append([r.get("session_id_hex") for r in batch])

    monkeypatch.setattr(ingest, "publish_replay_batch", publish)
    monkeypatch.setattr(stream, "publish_replay_batch", publish)
    return published


async def test_frame_is_stored_and_posted(discord_world, storage, ingest_patches):
    if not ART_PRESENT:
        pytest.skip("the scoreboard needs the game art (SREBOT_GAMEDATA_DIR)")
    from bot.autolog import ingest

    frame = _frame(storage, frame_id="1234567890123499999")
    session = format(int(frame["_id"]), "x")
    channel = discord_world.guild.get_channel(fx.LOGS_CHANNEL_ID)
    transcript = discord_world.transcript

    await ingest.process_ws_replays([frame])

    sent = lambda: [e for e in transcript.events if e[0] == f"channel[{channel.name}].send"]  # noqa: E731
    assert await _wait_for(lambda: sent()), "no scoreboard was posted"
    await asyncio.sleep(0.2)
    posts = sent()
    # ALPHA and BRAVO both log to the same channel: one post, not two.
    assert len(posts) == 1, posts
    payload = posts[0][1]
    assert payload["files"][0]["filename"] == "game_result.png"
    assert payload["files"][0]["size"][0] > 800
    labels = [b.get("label") for b in payload["view"]]
    assert "View Replay" in labels and "View Log" in labels
    assert ingest_patches == [[session]]

    root = storage["root"]
    with sqlite3.connect(root / "sq_battles.db") as con:
        rows = con.execute("SELECT COUNT(*), COUNT(DISTINCT UID) FROM player_games_hist WHERE session_id=?",
                           (session,)).fetchone()
        summary = con.execute("SELECT winning_sq, losing_sq, winning_clan_id FROM match_summary WHERE session_id=?",
                              (session,)).fetchone()
    assert rows == (16, 16)
    assert summary == ("ALPHA", "BRAVO", 5000001)
    with sqlite3.connect(root / "points.db") as con:
        assert con.execute("SELECT COUNT(*) FROM game_cache WHERE game_id=?", (session,)).fetchone()[0] == 2
    assert (root / "REPLAYS" / "SRE" / session / "replay_data.json.gz").is_file()
    assert (root / "REPLAYS" / "SRE" / session / "scoreboard_data.json").is_file()
    assert (root / "REPLAYS" / "SRE" / session / "game_result-win-English.png").is_file()


async def test_duplicate_and_invalid_frames_are_skipped(discord_world, storage, ingest_patches):
    from bot.autolog import ingest

    frame = _frame(storage, frame_id=str(int(fx.load_template()["_id"])))  # already ingested by the fixture
    bad = _frame(storage, frame_id="1234567890123488888")
    bad["players"] = {}
    other = _frame(storage, frame_id="1234567890123477777")
    other["type"] = "tss"
    await ingest.process_ws_replays([frame, bad, other])
    assert ingest_patches == []


async def test_points_and_wl_records(storage):
    from bot.services import stats

    standings = stats.get_standings(["ALPHA", "BRAVO"])
    assert set(standings) == {"ALPHA", "BRAVO"}
    assert all(v["wins"] + v["losses"] > 0 for v in standings.values())
