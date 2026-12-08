"""
Tests for the game load metric in bot/services/health.py
(no Discord connection, no network — the websocket queue is stubbed).

/bot-status and /bot-status-dev report this. Ingest hands the Discord fan-out
to a worker, so the websocket queue and the dispatch queue fall behind
independently and each needs its own reading. Squadron battles also run in
fixed time slots, so an idle reading must not look like a fault.

"""
import time

import pytest

from bot.services import health, stream


@pytest.fixture(autouse=True)
def _restore_queue(monkeypatch):
    """The tests swap stream.get_replay_queue; put it back afterwards."""
    monkeypatch.setattr(stream, "get_replay_queue", stream.get_replay_queue)
    health._games_timestamps.clear()


class FakeQueue:
    def __init__(self, size):
        self._size = size

    def qsize(self):
        return self._size


def _setup(*, games_at=(), ws_queue=0, pending_batches=0, pending_games=0, oldest=0.0):
    health._games_timestamps.clear()
    now = time.time()
    for age in games_at:
        health._games_timestamps.append(now - age)
    health._health_state["autolog_backlog"] = {
        "pending_batches": pending_batches,
        "pending_games": pending_games,
        "oldest_wait_seconds": oldest,
        "updated_at": now,
    }
    stream.get_replay_queue = lambda: FakeQueue(ws_queue)


def test_rate_comes_from_the_ten_minute_window():
    """A session that just opened must not be averaged down by the quiet hours."""
    # 30 games in the last 10 min, plus 30 older ones inside the hour.
    _setup(games_at=[60] * 30 + [3000] * 30)
    load = health.get_game_load()
    assert load["games_10m"] == 30, load
    assert load["games_1h"] == 60, load
    assert load["per_hour"] == 180, load  # 30 in 10 min, not the 60/h average
    print("PASS rate comes from the ten-minute window")


def test_idle_reads_as_idle_not_broken():
    _setup()
    load = health.get_game_load()
    assert load["games_10m"] == 0 and load["games_1h"] == 0
    assert load["keeping_up"] is True, "an idle bot must not report as behind"
    print("PASS idle reads as idle, not broken")


def test_healthy_load_keeps_up():
    """Measured on 2026-09-02: ws_queue never above 2, one game pending."""
    _setup(games_at=[30] * 40, ws_queue=2, pending_batches=1, pending_games=1, oldest=0.4)
    load = health.get_game_load()
    assert load["keeping_up"] is True, load
    print("PASS healthy load keeps up")


def test_backed_up_websocket_is_flagged():
    """The 2026-09-01 failure: the queue climbed to 68 while dispatch ran."""
    _setup(games_at=[30] * 40, ws_queue=68)
    assert health.get_game_load()["keeping_up"] is False
    print("PASS backed-up websocket is flagged")


def test_backed_up_dispatch_is_flagged():
    """Ingest can be fine while scoreboards run late — that must still show."""
    _setup(games_at=[30] * 40, ws_queue=0, pending_batches=3, pending_games=189, oldest=600.0)
    load = health.get_game_load()
    assert load["keeping_up"] is False, load
    assert load["pending_games"] == 189
    print("PASS backed-up dispatch is flagged")


def test_a_stale_batch_alone_is_enough():
    _setup(games_at=[30] * 40, ws_queue=0, pending_batches=1, pending_games=1, oldest=900.0)
    assert health.get_game_load()["keeping_up"] is False
    print("PASS a single stale batch is flagged")


def test_missing_queue_does_not_raise():
    """A status command must never fail because a counter is unavailable."""
    _setup(games_at=[30] * 5)
    def _boom():
        raise RuntimeError("no loop")

    stream.get_replay_queue = _boom
    load = health.get_game_load()
    assert load["ws_queue"] == 0
    print("PASS a missing queue does not raise")
