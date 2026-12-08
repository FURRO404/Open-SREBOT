"""
Tests for the permission pruning in bot/autolog/dispatch.py
(no Discord connection, no network — channels and permissions are stubbed).

bot.get_channel serves a cached object, and discord.py keeps that entry after
the bot loses View Channel, so an existence check alone passes a channel that
then answers every send with "403 Missing Access". Measured on 2026-09-01: 18
such channels burned 913 sends in 90 minutes. These tests hold the two guards
that stop it — a local permission check before dispatch, and a cooldown after a
send really returns 403.

Usage:
    pytest tests/test_forbidden_channel_prune.py
"""

import pytest

from bot.autolog import dispatch, post

# parse_channel_id only accepts a 17-19 digit ID, as Discord issues.
CHAN_A = 100000000000000001
CHAN_B = 100000000000000002


class FakePerms:
    def __init__(self, view_channel=True, send_messages=True, attach_files=True):
        self.view_channel = view_channel
        self.send_messages = send_messages
        self.attach_files = attach_files


class FakeGuild:
    def __init__(self, guild_id, name="Guild"):
        self.id = guild_id
        self.name = name
        self.me = object()


class FakeChannel:
    def __init__(self, channel_id, guild, perms):
        self.id = channel_id
        self.guild = guild
        self._perms = perms

    def permissions_for(self, _member):
        return self._perms


class FakeBot:
    def __init__(self, channels):
        self._channels = channels

    def get_channel(self, channel_id):
        return self._channels.get(channel_id)

    async def fetch_channel(self, channel_id):
        raise AssertionError("prune should not need an API call for a cached channel")


@pytest.fixture(autouse=True)
def _restore_autolog():
    real_blacklist = dispatch.blacklisted_guilds
    yield
    dispatch.blacklisted_guilds = real_blacklist
    post._forbidden_channels.clear()


def _mapping(guild, chan_id, squadron_key="SQ"):
    return {"abc": ({"sessionIdHex": "abc"}, [(guild, str(chan_id), squadron_key)])}


def _stub_module():
    """Neutralise the prune helpers this test is not exercising."""
    dispatch.blacklisted_guilds = lambda: set()
    post._forbidden_channels.clear()


async def test_channel_without_send_is_pruned():
    _stub_module()
    guild = FakeGuild(1)
    chan = FakeChannel(CHAN_A, guild, FakePerms(send_messages=False))
    mapping = _mapping(guild, CHAN_A)

    stats = await dispatch.prune_invalid_channels(FakeBot({CHAN_A: chan}), mapping)

    assert stats["missing_permissions"] == 1, stats
    assert stats["valid"] == 0, stats
    assert mapping == {}, "session with no valid target should be dropped"


async def test_channel_without_attach_files_is_pruned():
    """A scoreboard is an image upload, so send_messages alone is not enough."""
    _stub_module()
    guild = FakeGuild(1)
    chan = FakeChannel(CHAN_A, guild, FakePerms(attach_files=False))
    mapping = _mapping(guild, CHAN_A)

    stats = await dispatch.prune_invalid_channels(FakeBot({CHAN_A: chan}), mapping)

    assert stats["missing_permissions"] == 1, stats


async def test_channel_with_permissions_survives():
    _stub_module()
    guild = FakeGuild(1)
    chan = FakeChannel(CHAN_A, guild, FakePerms())
    mapping = _mapping(guild, CHAN_A)

    stats = await dispatch.prune_invalid_channels(FakeBot({CHAN_A: chan}), mapping)

    assert stats["valid"] == 1, stats
    assert stats["missing_permissions"] == 0, stats
    assert mapping["abc"][1] == [(guild, CHAN_A, "SQ")], mapping


async def test_forbidden_send_is_skipped_next_time():
    """A 403 at send time must take the channel out of the next dispatch."""
    _stub_module()
    guild = FakeGuild(1)
    # Permissions read as fine — this is the stale-cache case the local check
    # cannot see, so only the recorded 403 can catch it.
    chan = FakeChannel(CHAN_A, guild, FakePerms())
    bot = FakeBot({CHAN_A: chan})

    stats = await dispatch.prune_invalid_channels(bot, _mapping(guild, CHAN_A))
    assert stats["valid"] == 1, stats

    post._record_forbidden_channel(CHAN_A)

    mapping = _mapping(guild, CHAN_A)
    stats = await dispatch.prune_invalid_channels(bot, mapping)
    assert stats["recently_forbidden"] == 1, stats
    assert stats["valid"] == 0, stats


async def test_forbidden_record_expires():
    """A permission change is often temporary, so the skip must not be permanent."""
    _stub_module()
    guild = FakeGuild(1)
    chan = FakeChannel(CHAN_A, guild, FakePerms())
    bot = FakeBot({CHAN_A: chan})

    post._record_forbidden_channel(CHAN_A)
    # Age the record past the cooldown.
    post._forbidden_channels[CHAN_A] -= post.FORBIDDEN_CHANNEL_COOLDOWN + 1

    mapping = _mapping(guild, CHAN_A)
    stats = await dispatch.prune_invalid_channels(bot, mapping)
    assert stats["valid"] == 1, stats
    assert CHAN_A not in post._forbidden_channels, "expired record should be dropped"


async def test_prune_never_deletes_prefs_on_a_permission_problem():
    """Only a deleted channel should cost the guild its subscription."""
    _stub_module()
    removed = []

    async def _remove(guild_id, key, kind):
        removed.append((guild_id, key, kind))

    real_remove = dispatch.remove_guild_pref_notification
    dispatch.remove_guild_pref_notification = _remove
    try:
        guild = FakeGuild(1)
        chan = FakeChannel(CHAN_A, guild, FakePerms(view_channel=False))
        await dispatch.prune_invalid_channels(FakeBot({CHAN_A: chan}), _mapping(guild, CHAN_A))

        post._record_forbidden_channel(CHAN_B)
        chan2 = FakeChannel(CHAN_B, guild, FakePerms())
        await dispatch.prune_invalid_channels(FakeBot({CHAN_B: chan2}), _mapping(guild, CHAN_B))
    finally:
        dispatch.remove_guild_pref_notification = real_remove

    assert removed == [], f"prefs were deleted on a permission problem: {removed}"
