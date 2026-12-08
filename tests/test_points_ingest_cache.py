"""
Tests for the ingest-path squadron points cache in bot/services/game_api.py
(no network — obtain_clan_new_points is stubbed).

get_point_diff used to fetch live points before checking whether the game was
already in game_cache, and get_points_diffs awaited the two teams one after the
other. On day one of a season that put two serial War Thunder round trips in
front of every replay. These tests hold the three guards that removed them.

Usage:
    pytest tests/test_points_ingest_cache.py
"""
import asyncio

import pytest

from bot.services import game_api, game_backend


@pytest.fixture(autouse=True)
def _restore_game_api(monkeypatch):
    """The tests assign stubs and a points db path; put the real ones back after.
    A stand-in backend is installed; the stubs answer for it."""
    for name in ("obtain_clan_new_points", "_POINTS_DB", "_POINTS_DB_READY"):
        monkeypatch.setattr(game_api, name, getattr(game_api, name))
    game_backend.install(object())
    yield
    game_backend.reset()


class FetchSpy:
    """Stands in for obtain_clan_new_points; counts calls per squadron."""

    def __init__(self, result=None, delay=0.0):
        self.result = result if result is not None else ({"1": {"nick": "a", "points": 10}}, 100)
        self.delay = delay
        self.calls = []

    async def __call__(self, squadron, *args, **kwargs):
        self.calls.append(squadron)
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.result


def _reset():
    game_api._INGEST_POINTS_CACHE.clear()
    game_api._INGEST_POINTS_LOCKS.clear()


async def test_repeat_squadron_fetches_once():
    """A squadron playing several games in one batch must cost one fetch."""
    _reset()
    spy = FetchSpy()
    game_api.obtain_clan_new_points = spy

    for _ in range(5):
        await game_api._ingest_clan_points("Death Sentence")

    assert spy.calls == ["Death Sentence"], spy.calls
    print("PASS repeat squadron fetches once")


async def test_concurrent_calls_fetch_once():
    """Both teams now run together, so the same squadron must not double-fetch."""
    _reset()
    spy = FetchSpy(delay=0.01)
    game_api.obtain_clan_new_points = spy

    await asyncio.gather(*[game_api._ingest_clan_points("Death Sentence") for _ in range(4)])

    assert spy.calls == ["Death Sentence"], spy.calls
    print("PASS concurrent calls fetch once")


async def test_different_squadrons_each_fetch():
    _reset()
    spy = FetchSpy()
    game_api.obtain_clan_new_points = spy

    await game_api._ingest_clan_points("AAA")
    await game_api._ingest_clan_points("BBB")

    assert spy.calls == ["AAA", "BBB"], spy.calls
    print("PASS different squadrons each fetch")


async def test_empty_result_is_not_cached():
    """obtain_clan_new_points returns ({}, 0) when it asks for a retry."""
    _reset()
    spy = FetchSpy(result=({}, 0))
    game_api.obtain_clan_new_points = spy

    await game_api._ingest_clan_points("AAA")
    await game_api._ingest_clan_points("AAA")

    assert spy.calls == ["AAA", "AAA"], f"an empty answer was cached: {spy.calls}"
    print("PASS empty result is not cached")


async def test_expired_entry_refetches():
    _reset()
    spy = FetchSpy()
    game_api.obtain_clan_new_points = spy

    await game_api._ingest_clan_points("AAA")
    stamp, value = game_api._INGEST_POINTS_CACHE["AAA"]
    game_api._INGEST_POINTS_CACHE["AAA"] = (stamp - game_api._INGEST_POINTS_TTL - 1, value)
    await game_api._ingest_clan_points("AAA")

    assert spy.calls == ["AAA", "AAA"], spy.calls
    print("PASS expired entry refetches")


async def test_cached_game_skips_the_network(tmp_path):
    """A game already in game_cache must not fetch live points at all."""
    _reset()
    game_api._points_db_init(str(tmp_path / "points_test.db"))
    spy = FetchSpy()
    game_api.obtain_clan_new_points = spy

    team = {"squadron_long": "Death Sentence", "players": [{"uid": "1"}]}
    await game_api.get_point_diff("deadbeef", team)
    assert spy.calls == ["Death Sentence"], spy.calls

    # Same game again: the row is stored, so nothing should reach the network.
    _reset()
    spy.calls.clear()
    await game_api.get_point_diff("deadbeef", team)
    assert spy.calls == [], f"a stored game still fetched: {spy.calls}"
    print("PASS cached game skips the network")
