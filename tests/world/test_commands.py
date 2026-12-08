"""Every slash command, run through its checks and callback against the synthetic volume."""
import discord
import pytest
from discord_fakes import FakeMessage
from fixtures import world as fx
from world.cases import CASES
from world.conftest import find_command

from bot.config import FONTS_DIR

#: The scoreboard needs the game's font and icons (not in git).
ART_PRESENT = (FONTS_DIR / "arial_unicode_ms.otf").is_file()


def _png(t, minimum=(400, 200)):
    files = t.files()
    assert files, "expected an image"
    assert all(f.get("size", (0, 0)) >= minimum for f in files)


def _has(*needles):
    def check(t):
        text = t.text()
        for needle in needles:
            assert needle in text, f"{needle!r} not in reply:\n{text[:800]}"
    return check


def _live_news_titles():
    import json
    import time

    from bot.config import DATA_DIR

    news = json.loads((DATA_DIR / "NEWS.json").read_text(encoding="utf-8"))
    live = [n["title"] for n in news if int(n.get("expires") or 0) > time.time()]
    return live[:1] or ["No News"]


# What each case must show. Keyed by the case's position in CASES.
EXPECT = {
    "website": _has("https://sre.pawjob.us/"),
    "credits": _has("Credits"),
    "schedule": _has("SEASON SCHEDULE", "<t:"),
    "news": lambda t: _has(*_live_news_titles())(t),
    "help": _has("Bot Guide"),
    "donate": _has("Support SRE Bot"),
    "bot-status": _has("Bot Status"),
    "sq-info": _has("Alpha Wolves"),
    "sq-info-graph": lambda t: (_has("Alpha Wolves", "Roster Composition")(t), _png(t)),
    "squadron": _has("BRAVO"),
    "leaderboard": _has("leaderboard/players"),
    "top": _has("Top 20 Squadrons", "ALPHA"),
    "sq-stats": lambda t: (_has("SQUADRON")(t), _png(t)),
    "analytics": lambda t: t.embeds(),
    "meta": _has("Gepard", "Matches Found"),
    "player-stats": lambda t: t.events,
    "set-player": _has("Linked your Discord account", "Pilot10"),
    "compare": lambda t: t.events,
    "sq-card": lambda t: _png(t, (1000, 600)),
    "card": lambda t: _png(t, (1000, 600)),
    "view-player-games": _has("Pilot09", "Squadron"),
    "view-match": lambda t: t.events,
    "comp": lambda t: t.embeds(),
    "session": _has("ALPHA"),
    "recent": _has("Recent Matches"),
    "vs": _has("ALPHA vs BRAVO", "Record"),
    "gain-calculator": lambda t: t.events,
    "loss-calculator": _has("Point Loss", "Alpha Wolves"),
    "stack-create": _has("Stack"),
    "set-squadron": lambda t: t.embeds(),
    "setup": _has("Set up the bot", "Alpha Wolves"),
    "autolog-management": _has("notification type"),
    "diagnose-perms": _has("Autolog Diagnostics"),
    "quick-log": _has("alarm"),
    "language": _has("server language"),
    "bot-status-dev": lambda t: t.events,
    "query": lambda t: t.embeds(),
    "view-guild-perms": _has("Autolog Diagnostics", "ALPHA"),
    "report": _has("Report #"),
    "report-search": _has("Report #"),
}


def test_every_command_has_a_case(bot):
    names = {c.qualified_name for c in bot.tree.walk_commands() if isinstance(c, discord.app_commands.Command)}
    assert names == {name for name, _, _ in CASES}
    assert len(names) == 40


@pytest.mark.parametrize("name,options,who", CASES, ids=[f"{n}-{c[0]}" for n, c in enumerate(CASES)])
async def test_command(discord_world, run, name, options, who):
    if name == "view-match" and options.get("match_id") == fx.TEMPLATE_SESSION and not ART_PRESENT:
        pytest.skip("the scoreboard needs the game art (SREBOT_GAMEDATA_DIR)")
    interaction = discord_world.interaction(getattr(discord_world, who))
    transcript = await run(interaction, name, **options)
    assert transcript.events, "the command sent nothing"
    if who == "blacklisted":
        assert "Blacklisted" in transcript.text()
        return
    assert "Unexpected error" not in transcript.text()
    if "NOSUCH" in options.values() or "ffffffffffffff" in options.values():
        assert "not found" in transcript.text().lower()
        return
    EXPECT[name](transcript)


async def test_owner_commands_refuse_others(discord_world, run):
    for name, options in (("bot-status-dev", {}), ("query", {"query": "sq_top20"}),
                          ("view-guild-perms", {"server_id": str(fx.GUILD_ID)})):
        t = await run(discord_world.interaction(discord_world.admin), name, **options)
        assert "restricted to the bot" in t.text() or "Access Denied" in t.text(), name


async def test_admin_commands_refuse_members(discord_world, run):
    for name in ("setup", "autolog-management", "diagnose-perms", "language"):
        t = await run(discord_world.interaction(discord_world.member), name)
        assert "administrator" in t.text(), name


async def test_translate_message_without_deepl_key(discord_world, bot):
    cmd = find_command(bot, "Translate Message")
    interaction = discord_world.interaction(discord_world.member)
    message = FakeMessage(interaction.transcript, discord_world.channel, content="Hallo zusammen")
    await cmd.callback(interaction, message)
    assert interaction.transcript.events


async def test_quick_log_writes_the_route(discord_world, run, storage):
    import json

    await run(discord_world.interaction(discord_world.admin), "quick-log", squadron_name="DELTA", type="Points")
    prefs = json.loads((storage["root"] / "PREFERENCES" / f"{fx.GUILD_ID}-preferences.json").read_text())
    assert prefs["5000004"]["Points"] == f"<#{fx.LOGS_CHANNEL_ID}>"


async def test_report_is_stored_and_found(discord_world, run):
    await run(discord_world.interaction(discord_world.admin), "report",
              discord_id="300000000000000777", wt_ids="910101, 910102", reason="smurfing")
    t = await run(discord_world.interaction(discord_world.admin), "report-search", query="910102")
    assert "smurfing" in t.text()


async def test_buttons_and_selects_answer(discord_world, run):
    """Press every button and pick the first option of every select the commands post."""
    pressed = 0
    for name, options, who in CASES:
        if who != "member" or (not ART_PRESENT and options.get("match_id") == fx.TEMPLATE_SESSION):
            continue
        t = await run(discord_world.interaction(discord_world.member), name, **options)
        view = t.last_view
        if view is None:
            continue
        for item in view.children:
            if isinstance(item, discord.ui.Button) and item.url:
                continue
            if isinstance(item, discord.ui.Select):
                if not item.options:
                    continue
                item._values = [item.options[0].value]
            elif not isinstance(item, discord.ui.Button):
                continue
            click = discord_world.interaction(discord_world.member)
            click.type = discord.InteractionType.component
            try:
                await item.callback(click)
            except OSError:
                if ART_PRESENT:
                    raise
                continue  # a scoreboard, which needs the game art
            assert click.transcript.events, f"{name}: {getattr(item, 'label', item)} sent nothing"
            pressed += 1
    assert pressed >= 15
