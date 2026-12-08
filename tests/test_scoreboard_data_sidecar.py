"""
Tests for the track-free replay copy in bot/autolog/store.py
(no Discord connection, no network — files are written to a temp storage root).

A transformed replay is ~12 MB of JSON, of which "entities" is ~11.99 MB. The
scoreboard, comps, stats, and match-summary stages read none of it, but each
used to parse the whole file, once per guild target. These tests hold the
sidecar contract: it carries everything except the movement tracks, it is
written at ingest, and a session saved before it existed still works.

"""
import gzip
import json
import shutil

from bot.autolog import store
from bot.storage import files

SESSION = "72bacc6001b8bfd"

REPLAY = {
    "session_id_hex": SESSION,
    "teams": [
        {"squadron": "AAA", "squadron_tagged": "-AAA-", "players": [{"uid": "1", "nick": "a"}]},
        {"squadron": "BBB", "squadron_tagged": "-BBB-", "players": [{"uid": "2", "nick": "b"}]},
    ],
    "squadrons": ["AAA", "BBB"],
    "winning_team_squadron": "AAA",
    "draw": False,
    "map": "Red Desert",
    "chat_log": [{"msg": "gg"}],
    "battle_log": [{"msg": "kill"}],
    # The movement tracks. In production these are ~99.8% of the file.
    "entities": [{"id": i, "track": [0] * 200} for i in range(50)],
    "projectiles": [{"id": i} for i in range(50)],
}


def _clean_session():
    shutil.rmtree(files.replay_session_dir(SESSION), ignore_errors=True)


def _write_full_replay():
    d = files.replay_session_dir(SESSION)
    d.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(REPLAY, ensure_ascii=False).encode("utf-8")
    (d / "replay_data.json.gz").write_bytes(gzip.compress(payload, files.REPLAY_GZIP_LEVEL))


def test_sidecar_drops_only_the_tracks():
    small = files.to_scoreboard_data(REPLAY)
    assert "entities" not in small
    assert "projectiles" not in small
    for key in REPLAY:
        if key not in ("entities", "projectiles"):
            assert small[key] == REPLAY[key], key
    full = len(json.dumps(REPLAY))
    trimmed = len(json.dumps(small))
    assert trimmed < full / 10, f"sidecar is {trimmed} of {full} bytes; the tracks are still in it"
    print(f"PASS sidecar drops only the tracks ({full} -> {trimmed} bytes)")


async def test_written_sidecar_is_read_back():
    _clean_session()
    store.write_scoreboard_data_sync(SESSION, REPLAY)
    assert files.scoreboard_data_path(SESSION).is_file()

    data = await store.load_scoreboard_data(SESSION)
    assert data["winning_team_squadron"] == "AAA"
    assert data["chat_log"] == [{"msg": "gg"}]
    assert data["battle_log"] == [{"msg": "kill"}]
    assert "entities" not in data
    print("PASS written sidecar is read back")


async def test_old_session_falls_back_to_the_full_replay():
    """Sessions saved before the sidecar existed must still work."""
    _clean_session()
    _write_full_replay()
    assert not files.scoreboard_data_path(SESSION).exists()

    data = await store.load_scoreboard_data(SESSION)
    assert data["winning_team_squadron"] == "AAA"
    assert "entities" not in data, "fallback must still drop the tracks"
    assert files.scoreboard_data_path(SESSION).is_file(), "fallback should backfill the sidecar"
    print("PASS old session falls back to the full replay and backfills")


async def test_corrupt_sidecar_falls_back():
    _clean_session()
    _write_full_replay()
    files.scoreboard_data_path(SESSION).write_text("{not json", encoding="utf-8")

    data = await store.load_scoreboard_data(SESSION)
    assert data["winning_team_squadron"] == "AAA"
    print("PASS corrupt sidecar falls back to the full replay")


async def test_missing_session_returns_none():
    _clean_session()
    assert await store.load_scoreboard_data(SESSION) is None
    print("PASS missing session returns None")
