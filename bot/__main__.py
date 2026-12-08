"""Bot entry point: `python -m bot`."""
import logging
import sys

from bot.config import TOKEN


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO)
    for name in ("httpx", "hpack", "deepl"):
        logging.getLogger(name).setLevel(logging.WARNING)


def build():
    """Import the bot, its event handlers and every command. Returns the bot."""
    from bot import events  # noqa: F401 - registers the event handlers
    from bot.client import bot
    from bot.commands import load_all

    load_all(bot)
    return bot


def main() -> int:
    setup_logging()
    bot = build()
    if not TOKEN:
        logging.error("DISCORD_KEY is not set")
        return 1
    bot.run(TOKEN)
    return 0


if __name__ == "__main__":
    sys.exit(main())
