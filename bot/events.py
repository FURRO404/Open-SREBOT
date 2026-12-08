"""Gateway event handlers: startup, guild join/leave."""
import logging
import time as time_module
from typing import Awaitable, Callable, cast

import aiosqlite
import discord
from discord import Color, Embed

from bot.autolog.store import init_players_db
from bot.client import bot
from bot.config import GUILDS_REPORT_PATH, SQ_BATTLES_DB_PATH
from bot.services.health import init_health
from bot.services.stats import wl_bootstrap
from bot.services.vehicles import init_game_cache, init_meta_db, init_vehicle_translation_cache
from bot.storage.usage import init_command_stats_db
from bot.tasks.loops import start_all_tasks
from bot.text import DEFAULT_FOOTER_CAT, t


@bot.event
async def on_ready():
    """Handle bot startup: write guild report, refresh presence, init caches, and start tasks."""
    GUILD_TOTAL = len(bot.guilds)

    out_path = GUILDS_REPORT_PATH
    with out_path.open("w", encoding="utf-8") as f:
        f.write(f"We have logged in as {bot.user} in the following Guilds:\n\n")
        for guild in bot.guilds:
            created = guild.created_at.strftime("%Y-%m-%d")
            f.write(
                f" - {guild.name} (id: {guild.id}) | Members: {guild.member_count} | Created: {created}\n"
            )

    logging.info(f"Guild report written to {out_path.resolve()}")
    logging.info(f' - Total Guilds: {GUILD_TOTAL}')

    await _refresh_presence()

    if not bot.synced:
        await bot.tree.sync()
        bot.synced = True

    try:
        await init_game_cache()
        logging.info("Initialized game cache . . .")
    except Exception as e:
        logging.error(f"Error initializing game cache in startup: {e}")

    try:
        await init_vehicle_translation_cache()
    except Exception as e:
        logging.error(f"Error initializing vehicle translation cache in startup: {e}")

    try:
        await cast(Callable[[], Awaitable[None]], init_meta_db)()
        logging.info("Initialized Meta.db . . .")
    except Exception as e:
        logging.error(f"Error initializing Meta.db in startup: {e}")

    try:
        async with aiosqlite.connect(SQ_BATTLES_DB_PATH) as conn:
            await init_players_db(conn)
        logging.info("Initialized sq_battles.db . . .")
    except Exception as e:
        logging.error(f"Error initializing sq_battles.db in startup: {e}")

    try:
        await init_command_stats_db()
    except Exception as e:
        logging.error(f"Error initializing COMMAND_DATA.db in startup: {e}")

    try:
        # Initialize health monitoring
        init_health(started_at=time_module.time(), guild_count=GUILD_TOTAL)

        # Start all background tasks from tasks.py
        await cast(Callable[[], Awaitable[None]], start_all_tasks)()

        # Start the W/L queue consumer
        wl_bootstrap()

        logging.info("Engines 1-3 are a go . . .")
        logging.info("We have liftoff ! ! !")

    except Exception as e:
        logging.error(f"Error starting tasks in startup: {e}")


    

@bot.event
async def on_guild_join(guild):
    """Handle joining a new guild: update presence and send setup hint.

    Args:
        guild: The Discord guild the bot just joined.
    """
    GUILD_TOTAL = len(bot.guilds)

    logging.info(f"Joined new guild: {guild.name} (id: {guild.id})")
    logging.info(f"Updated total guilds: {GUILD_TOTAL}")

    try:
        await _refresh_presence()
    except Exception as e:
        logging.error(f"Error changing bot status after guild join: {e}")

    # Send setup hint to system channel or first available text channel
    try:
        target = guild.system_channel
        if not target:
            for ch in guild.text_channels:
                if ch.permissions_for(guild.me).send_messages:
                    target = ch
                    break
        if target:
            lang = 'en'
            embed = Embed(
                title=t(lang, "events.guild_join_title"),
                description=t(lang, "events.guild_join_desc"),
                color=Color.blue()
            )
            embed.set_footer(text=DEFAULT_FOOTER_CAT)
            await target.send(embed=embed)
    except Exception as e:
        logging.error(f"Error sending setup hint to guild {guild.id}: {e}")


@bot.event
async def on_guild_remove(guild):
    """Handle being removed from a guild: update presence.

    Args:
        guild: The Discord guild the bot was removed from.
    """
    GUILD_TOTAL = len(bot.guilds)

    logging.info(f"Removed from guild: {guild.name} (id: {guild.id})")
    logging.info(f"Updated total guilds: {GUILD_TOTAL}")

    try:
        await _refresh_presence()
    except Exception as e:
        logging.error(f"Error changing bot status after guild removal: {e}")


async def _refresh_presence():
    """Update the bot's Discord presence."""
    logging.info("Refreshing status . . .")

    await bot.change_presence(
        activity=discord.CustomActivity(name="Use /news for updates")
    )
