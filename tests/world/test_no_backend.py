"""Without a game API backend the bot still runs: the commands that need live
game data say so, the others keep working, and no game API task starts."""
import discord
import pytest
from discord import app_commands
from world.conftest import find_command

from bot.services import game_backend as gb
from bot.text import t

UNAVAILABLE = t("en", "common.game_api_unavailable")


@pytest.fixture
def no_backend(game_backend):
    gb.install(None)
    yield
    gb.install(game_backend)


async def _run_live(bot, interaction, name, **options):
    """Run a command and send its exception to the tree's error handler, as discord.py does."""
    cmd = find_command(bot, name)
    interaction.command = cmd
    params = {}
    for p in cmd.parameters:
        value = options.get(p.name, p.default)
        params[p.name] = None if value is discord.utils.MISSING else value
    try:
        await cmd.callback(interaction, **params)
    except Exception as e:
        await bot.tree.on_error(interaction, app_commands.CommandInvokeError(cmd, e))
    return interaction.transcript


@pytest.mark.parametrize("name,options", [
    ("top", {}),
    ("sq-info", {"squadron": "ALPHA"}),
    ("sq-info-graph", {"squadron": "ALPHA"}),
    ("squadron", {"squadron": "BRAVO"}),
    ("loss-calculator", {"player1": "Pilot09", "squadron_short": "ALPHA", "player2": "Pilot10"}),
])
async def test_live_data_commands_say_not_available(discord_world, bot, no_backend, name, options):
    transcript = await _run_live(bot, discord_world.interaction(discord_world.member), name, **options)
    assert UNAVAILABLE in transcript.text()
    assert "Unexpected error" not in transcript.text()


async def test_stored_data_commands_still_work(discord_world, bot, no_backend):
    transcript = await _run_live(bot, discord_world.interaction(discord_world.member), "recent", squadron="ALPHA")
    assert "Recent Matches" in transcript.text()


async def test_meta_falls_back_to_stored_rosters(discord_world, bot, no_backend):
    transcript = await _run_live(bot, discord_world.interaction(discord_world.member), "meta", vehicle="Gepard")
    assert UNAVAILABLE not in transcript.text()
    assert transcript.events


async def test_point_diff_without_backend_asks_to_retry(no_backend, monkeypatch):
    from bot.services import game_api

    for name in ("_POINTS_DB", "_POINTS_DB_READY"):
        monkeypatch.setattr(game_api, name, getattr(game_api, name))

    team = {"squadron_long": "Nobody Here", "players": [{"uid": "1"}]}
    assert await game_api.get_point_diff("feedfacecafe", team) == ({}, 0, {})


async def test_no_game_api_task_starts(no_backend, monkeypatch):
    from discord.ext import tasks

    from bot.tasks import loops

    started = []
    for name, value in vars(loops).items():
        if isinstance(value, tasks.Loop):
            monkeypatch.setattr(value, "start", lambda name=name: started.append(name))

    def no_task(coro):
        later.append(coro)

    later = []
    monkeypatch.setattr(loops.asyncio, "create_task", no_task)

    async def no_cleanup():
        return 0

    monkeypatch.setattr(loops, "execute_cleanup_stale_squadrons", no_cleanup)
    await loops.start_all_tasks()
    for coro in later:
        await coro
    game_tasks = {"ldb_alarm_task", "squadron_stats_boundary_task", "points_alarm_task",
                  "update_squadrons_db_task", "squadron_stats_tracker_task", "leave_alarm_task",
                  "squadron_points_loop_task", "update_meta_data_task"}
    assert "ws_autolog_task" in started
    assert not game_tasks & set(started), started
