"""
_leaderboard_channel in bot/tasks/posts.py removes bad Leaderboard routes
while it walks a guild's prefs. Removing the last route of an entry drops the
entry from the dict, which must not break the walk.

Usage:
    pytest tests/test_leaderboard_channel.py
"""

from bot.storage import preferences
from bot.tasks import posts

GOOD_CHAN = 100000000000000003


class FakeGuild:
    id = 1
    name = "Guild"


class FakeBot:
    def __init__(self, channels):
        self._channels = channels

    def get_channel(self, channel_id):
        return self._channels.get(channel_id)

    async def fetch_channel(self, channel_id):
        raise AssertionError("not expected")


async def test_bad_routes_are_dropped_while_walking(monkeypatch):
    saved = []

    async def fake_save(guild_id, prefs):
        saved.append(dict(prefs))
        return True

    monkeypatch.setattr(preferences, "save_guild_preferences", fake_save)
    channel = object()
    prefs = {
        "A": {"Leaderboard": "not-a-channel"},
        "B": {"Leaderboard": "also-bad"},
        "C": {"Leaderboard": f"<#{GOOD_CHAN}>"},
    }
    got = await posts._leaderboard_channel(FakeBot({GOOD_CHAN: channel}), FakeGuild(), prefs)
    assert got is channel
    assert list(prefs) == ["C"]
    assert len(saved) == 2
