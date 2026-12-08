"""Fixtures for the tests that run against the synthetic storage volume.

The volume (tests/fixtures/world.py) is built once per test session into the
storage root that tests/conftest.py set up. Building it wipes that root first,
so these tests do not see files other tests left there.
"""
from __future__ import annotations

import asyncio
import inspect
import shutil
import time

import discord
import pytest
from discord_fakes import World
from fakes_game import FakeGameBackend
from fixtures import world as fx

#: The clock the volume was built at. Battles sit in the 40 days before it.
NOW = int(time.time())


def reset_module_state() -> None:
    """Forget the per-process caches that remember the old volume."""
    from bot.autolog import store
    from bot.services import game_api, stats
    from bot.storage import preferences

    store._DB_INITIALIZED = False
    store._MS_INITIALIZED = False
    store._PGH_CLAN_ID_CACHE.clear()
    stats._INITIALIZED = False
    stats._CLAN_ID_CACHE.clear()
    game_api._POINTS_DB = game_api.POINTS_DB_PATH
    game_api._POINTS_DB_READY = False
    game_api._CLAN_ID_CACHE.clear()
    preferences._CACHE = None


@pytest.fixture(scope="session")
def game_tables():
    """The real game tables when the game files are present, else the fixture stand-ins."""
    from fixtures import gamedata_stub

    from bot.gamedata import GAMEDATA_DIR

    if (GAMEDATA_DIR / "char.vromfs.bin").is_file():
        yield "real"
        return
    gamedata_stub.install()
    yield "stub"
    gamedata_stub.uninstall()


@pytest.fixture(scope="session")
def storage(game_tables):
    from bot import config

    root = config.STORAGE_DIR
    for child in root.iterdir():
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    reset_module_state()
    frames = fx.build_storage(root, NOW)
    reset_module_state()
    return {"root": root, "frames": frames, "now": NOW}


@pytest.fixture(scope="session")
def game_backend():
    backend = FakeGameBackend()
    with backend.patch():
        yield backend


@pytest.fixture(scope="session")
def bot(storage):
    from bot import config
    from bot.__main__ import build

    config.OWNER_DISCORD_ID = fx.OWNER_USER_ID
    import bot.commands as commands_pkg

    commands_pkg.OWNER_DISCORD_ID = fx.OWNER_USER_ID
    return build()


@pytest.fixture
def discord_world(bot, storage, game_backend):
    return World(bot, guild_id=fx.GUILD_ID, other_guild_id=fx.OTHER_GUILD_ID,
                 channel_ids=(fx.LOGS_CHANNEL_ID, fx.POINTS_CHANNEL_ID, fx.REPORTS_CHANNEL_ID),
                 admin_id=fx.ADMIN_USER_ID, member_id=fx.MEMBER_USER_ID, owner_id=fx.OWNER_USER_ID,
                 blacklisted_id=fx.BLACKLISTED_USER_ID)


def find_command(bot, name):
    for cmd in bot.tree.walk_commands():
        if cmd.qualified_name == name:
            return cmd
    for cmd in bot.tree.get_commands(type=discord.AppCommandType.message):
        if cmd.name == name:
            return cmd
    raise KeyError(name)


def _wants_choice(cmd, name) -> bool:
    annotation = inspect.signature(cmd.callback).parameters[name].annotation
    return "Choice" in str(annotation)


async def invoke(bot, interaction, name, /, **kwargs):
    """Run a slash command the way the command tree does: checks, then the callback.

    A failed check goes to the tree's error handler, as it would live.
    """
    from discord import app_commands

    cmd = find_command(bot, name)
    interaction.command = cmd
    try:
        if not await cmd._check_can_run(interaction):
            raise app_commands.CheckFailure(f"checks failed for {name}")
    except app_commands.AppCommandError as error:
        await cmd._invoke_error_handlers(interaction, error)
        await bot.tree.on_error(interaction, error)
        return interaction.transcript
    params = {}
    for p in cmd.parameters:
        value = kwargs.get(p.name, p.default)
        if value is discord.utils.MISSING:
            value = None
        if p.choices and isinstance(value, str) and _wants_choice(cmd, p.name):
            value = next(c for c in p.choices if c.value == value)
        params[p.name] = value
    await cmd.callback(interaction, **params)
    # Let tasks the command started (thread offloads, follow-ups) finish.
    await asyncio.sleep(0)
    return interaction.transcript


@pytest.fixture
def run(bot):
    return lambda interaction, name, **kwargs: invoke(bot, interaction, name, **kwargs)
