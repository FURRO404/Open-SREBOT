"""The bot class, the bot instance and the fallback command error handler."""
import discord
from discord import app_commands
from discord.ext import commands

from bot.commands import permission_fail
from bot.config import USAGE_DB_PATH, set_bot
from bot.storage.usage import UsageCounter, command_name
from bot.text import LocaleJsonTranslator

intents = discord.Intents.default()
intents.message_content = False
intents.reactions = True
intents.messages = True


class MyBot(commands.Bot):
    """Bot subclass with a guard against syncing the command tree twice."""

    def __init__(self):
        super().__init__(command_prefix="~", intents=intents)
        self.synced = False
        self.usage = UsageCounter(USAGE_DB_PATH, "command")

    async def setup_hook(self):
        """Sync the slash-command tree with Discord on first startup."""
        self.usage.start()
        await self.tree.set_translator(LocaleJsonTranslator())
        await self.tree.sync()
        self.synced = True

    async def close(self):
        await self.usage.stop()
        await super().close()


bot = MyBot()
set_bot(bot)


@bot.listen("on_interaction")
async def count_command_use(interaction: discord.Interaction):
    """Count each slash command and context menu call in usage.db (name only)."""
    name = command_name(interaction)
    if name:
        bot.usage.hit(name)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    """Fallback slash-command error handler for commands without local handlers."""
    await permission_fail(interaction, error)
