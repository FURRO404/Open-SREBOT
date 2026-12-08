"""
End-to-end test of the websocket ingest path in bot/autolog/ingest.py
(no Discord connection, no network — every downstream stage is stubbed).

process_ws_replays is what the websocket queue processor awaits, so what it
does inline decides how fast the bot reads the next replay. This test drives a
real Spectra-shaped frame through it and holds the shape the ingest work now
has: both files written, Discord handed off rather than awaited, and the point
diffs taken from the frame.

Usage:
    pytest tests/test_ws_ingest_pipeline.py
"""
import gzip
import json
import shutil

import pytest

from bot.autolog import dispatch, ingest, post, store, teams
from bot.storage import files

# A Spectra frame, trimmed to what the transform reads, with the elo fields.
FRAME = {
    "_id": "4100000000000000001",
    "type": "sqb",
    "status": "completed",
    "mission_mode": "Domination",
    "mission_name": "Red Desert",
    "level_path": "levels/avg_red_desert.bin",
    "start_ts": 1788299832,
    "end_ts": 1788300501,
    "duration": 669,
    "difficulty": "realistic",
    "cluster": "EU",
    "draw": False,
    "winner_team": 1,
    "loser_team": 2,
    "winner": "-AAA-",
    "loser": "-BBB-",
    "winner_tag": "-AAA-",
    "loser_tag": "-BBB-",
    "clan_elo": [
        {"tag": "-AAA-", "start": 11026, "end": 11282},
        {"tag": "-BBB-", "start": 7256, "end": 7248},
    ],
    "players": {
        "1": {"uid": "1", "name": "a1", "tag": "-AAA-", "team": 1, "score": 100,
              "units": [{"unit": "us_m1a2_abrams", "used": True}], "elo": {"start": 666, "end": 700}},
        "2": {"uid": "2", "name": "b1", "tag": "-BBB-", "team": 2, "score": 90,
              "units": [{"unit": "ussr_t_80u", "used": True}], "elo": {"start": 500, "end": 495}},
    },
    "chat": [], "events": {}, "entities": [{"id": i, "t": [0] * 500} for i in range(40)],
    "projectiles": [{"id": i} for i in range(40)],
    "zones": {}, "tickets": {},
}
SESSION = format(int(FRAME["_id"]), "x")


class Recorder:
    """Captures the calls process_ws_replays makes to its downstream stages."""

    def __init__(self):
        self.dispatch_batches = []
        self.bridge_batches = []
        self.stages = []
        self.point_api_calls = []


_MODULES = (ingest, post, dispatch, store, teams)


@pytest.fixture
def rec(monkeypatch):
    recorder = Recorder()
    _install(recorder, monkeypatch)
    return recorder


def _install(rec, monkeypatch):
    def _patch(name, value):
        """Replace a name in every autolog module that holds it."""
        for module in _MODULES:
            if hasattr(module, name):
                monkeypatch.setattr(module, name, value)

    _patch("process_comps", lambda games: _stage(rec, "comps", games))
    _patch("process_stats", lambda games: _stage(rec, "stats", games))
    _patch("process_match_summaries", lambda games: _stage(rec, "summaries", games))

    async def _publish(replays):
        rec.bridge_batches.append(len(replays))

    _patch("publish_replay_batch", _publish)
    _patch("queue_batch_for_dispatch", lambda games, sq: rec.dispatch_batches.append(
        [g["sessionIdHex"] for g in games]
    ))

    async def _point_diff(sid, team):
        rec.point_api_calls.append(team.get("squadron_long"))
        return {}, 0, {}

    _patch("get_point_diff", _point_diff)
    _patch("record_frame_points", lambda *a, **k: None)
    _patch("record_game_processed", lambda: None)

    async def _resolve_clans(shorts=None, tags=None):
        name = (shorts or tags or [""])[0]
        return [{"short_name": name, "tag_name": name, "long_name": name, "clan_id": 1}]

    _patch("resolve_clans", _resolve_clans)
    _patch("get_standings", lambda squads: {})
    _patch("record_result", _record_wl)
    _patch("record_draw", _record_wl)


async def _stage(rec, name, games):
    rec.stages.append((name, [g["sessionIdHex"] for g in games]))


async def _record_wl(*a, **k):
    return {}


async def test_ingest_writes_both_files_and_hands_off(rec):
    # Under pytest another test module can write this session first.
    shutil.rmtree(files.replay_session_dir(SESSION), ignore_errors=True)
    await ingest.process_ws_replays([FRAME])

    # Both files exist. The sidecar must be written at ingest, not rebuilt on
    # the first read: rebuilding costs a full 12 MB parse per session.
    assert files.replay_data_path(SESSION).is_file(), "full replay not written"
    assert files.scoreboard_data_path(SESSION).is_file(), "sidecar not written at ingest"

    small = json.loads(files.scoreboard_data_path(SESSION).read_bytes())
    assert "entities" not in small and "projectiles" not in small
    full = json.loads(gzip.decompress(files.replay_data_path(SESSION).read_bytes()))
    assert len(full["entities"]) == 40, "the full replay must keep its tracks"

    # The data stages ran inline; Discord was handed off, not awaited.
    assert [name for name, _ in rec.stages] == ["comps", "stats", "summaries"], rec.stages
    assert rec.dispatch_batches == [[SESSION]], rec.dispatch_batches
    assert rec.bridge_batches == [1], rec.bridge_batches
    print("PASS ingest writes both files and hands Discord off")


async def test_point_diffs_come_from_the_frame(rec):
    shutil.rmtree(files.replay_session_dir(SESSION), ignore_errors=True)
    await ingest.process_ws_replays([FRAME])

    assert rec.point_api_calls == [], f"the game API was called: {rec.point_api_calls}"
    small = json.loads(files.scoreboard_data_path(SESSION).read_bytes())
    teams = {t["squadron"]: t for t in small["teams"]}
    assert teams["AAA"]["points_end"] - teams["AAA"]["points_start"] == 256
    assert teams["BBB"]["points_end"] - teams["BBB"]["points_start"] == -8
    print("PASS point diffs come from the frame, with no API call")


async def test_a_second_delivery_is_skipped(rec):
    """Dedup is by file existence, so a repeat frame must not re-run the stages."""
    await ingest.process_ws_replays([FRAME])

    assert rec.stages == [], f"a duplicate re-ran the stages: {rec.stages}"
    assert rec.dispatch_batches == [], rec.dispatch_batches
    print("PASS a second delivery of the same replay is skipped")
