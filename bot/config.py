"""Runtime configuration.

Every environment variable the bot reads, and every path under the storage
volume, is defined here. Values are read once, at import. A `.env` file in the
repo root is loaded first; real environment variables win over it.
"""
import os
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from dotenv import load_dotenv

from bot.gamedata import GAMEDATA_DIR

if TYPE_CHECKING:
    from discord.ext import commands

load_dotenv()


def _str(name: str, default: str = "") -> str:
    """The variable's value, or `default` when it is unset or empty."""
    return os.environ.get(name, "").strip() or default


def _flag(name: str, default: str = "0") -> bool:
    return _str(name, default).lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int = 0) -> int:
    raw = _str(name)
    return int(raw) if raw.lstrip("-").isdigit() else default


def _require_storage_dir() -> Path:
    raw = _str("STORAGE_VOL_PATH")
    if not raw:
        raise RuntimeError("STORAGE_VOL_PATH must be set")
    return Path(raw)


# ── Discord ─────────────────────────────────────────────────────────────────
TOKEN: str | None = os.environ.get("DISCORD_KEY")
DEEPL_KEY: str | None = os.environ.get("DEEPL_KEY")

# Bot owner user id. Runs the owner-only commands and passes admin checks in
# every guild.
OWNER_DISCORD_ID: int = _int("SREBOT_OWNER_ID")

# ── Replay stream (Spectra) ─────────────────────────────────────────────────
SPECTRA_WS_SQB_URL: str = _str("SPECTRA_WS_SQB_URL")
SPECTRA_API_URL: str = _str("SPECTRA_API_URL")
SPECTRA_API_KEY: str = _str("SPECTRA_API_KEY")
# Key for the replay WebSocket only. Falls back to SPECTRA_API_KEY when unset.
SQB_WS_API_KEY: str = _str("SQB_WS_API_KEY")

# ── War Thunder game API ────────────────────────────────────────────────────
# Directory holding the game API backend package (services/game_backend.py).
# The backend reads its own settings.
PRIVATE_DIR: str = _str("SREBOT_PRIVATE_DIR")

# ── Alerts ──────────────────────────────────────────────────────────────────
TTL_ALERT_WEBHOOK_URL: str = _str("SREBOT_TTL_ALERT_WEBHOOK_URL")

# ── Replay storage ──────────────────────────────────────────────────────────
# Keep the untouched Spectra payload next to each transformed replay.
STORE_RAW_REPLAY: bool = _flag("SRE_STORE_RAW_REPLAY")

# ── Website ─────────────────────────────────────────────────────────────────
SITE_BASE_URL: str = "https://sre.pawjob.us"

# ── Paths ───────────────────────────────────────────────────────────────────
REPO_ROOT: Path = Path(__file__).resolve().parents[1]
DATA_DIR: Path = REPO_ROOT / "data"
LOCALES_DIR: Path = Path(__file__).resolve().parent / "locales"
# Game files (vromfs, ICONS, FONTS, MAPS): $SREBOT_GAMEDATA_DIR or gamedata/.
GAMEDATA_DIR: Path = GAMEDATA_DIR
ICONS_DIR: Path = GAMEDATA_DIR / "ICONS"
FONTS_DIR: Path = GAMEDATA_DIR / "FONTS"
MAPS_DIR: Path = GAMEDATA_DIR / "MAPS"
# A War-Thunder-Datamine clone, used only for mission files not under MAPS/LEVELS.
WT_DATAMINE_DIR: Path = Path(_str("WT_DATAMINE_DIR") or GAMEDATA_DIR.parent / "War-Thunder-Datamine")

STORAGE_DIR: Path = _require_storage_dir()
STORAGE_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR: Path = STORAGE_DIR / "CACHE"
STACKS_DIR: Path = STORAGE_DIR / "STACKS"
REPLAYS_DIR: Path = STORAGE_DIR / "REPLAYS" / "SRE"
PREFERENCES_DIR: Path = STORAGE_DIR / "PREFERENCES"
FEATURES_DIR: Path = STORAGE_DIR / "FEATURES"
COMPS_DIR: Path = STORAGE_DIR / "COMPS"
TRACKS_DIR: Path = STORAGE_DIR / "TRACKS"
SNAPSHOTS_DIR: Path = STORAGE_DIR / "SNAPSHOTS"
WEEKLY_BR_DIR: Path = STORAGE_DIR / "WEEKLY_BR"
LEADERBOARDS_DIR: Path = STORAGE_DIR / "LEADERBOARDS"
MASTER_LOG_DIR: Path = STORAGE_DIR / "PROFILES" / "MASTER_LOG"
SQUADRON_RECAP_CACHE_DIR: Path = STORAGE_DIR / "RECAPS" / "squadrons"
PLAYER_RECAP_CACHE_DIR: Path = STORAGE_DIR / "RECAPS" / "players"
SQUADRONS_JSON_PATH: Path = STORAGE_DIR / "SQUADRONS.json"
PLAYERS_JSON_PATH: Path = STORAGE_DIR / "PLAYERS.json"
BLACKLIST_PATH: Path = Path(_str("SREBOT_BLACKLIST_PATH") or STORAGE_DIR / "BLACKLIST.json")
GUILDS_REPORT_PATH: Path = STORAGE_DIR / "SREBOT_GUILDS.txt"
HEALTH_PATH: Path = STORAGE_DIR / "bot_health.json"
TTL_ALERT_STATE_PATH: Path = STORAGE_DIR / "ttl_alert_state.json"
EXTERNAL_OUTBOX_PATH: Path = Path(
    _str("SREBOT_EXTERNAL_OUTBOX_PATH") or STORAGE_DIR / "external_bridge_outbox.jsonl"
)

SQ_BATTLES_DB_PATH: Path = STORAGE_DIR / "sq_battles.db"
SQUADRONS_DB_PATH: Path = STORAGE_DIR / "squadrons.db"
WL_DB_PATH: Path = STORAGE_DIR / "wl.db"
POINTS_DB_PATH: Path = STORAGE_DIR / "points.db"
COMMAND_DATA_DB_PATH: Path = STORAGE_DIR / "COMMAND_DATA.db"
META_DB_PATH: Path = STORAGE_DIR / "Meta.db"
REPORTS_DB_PATH: Path = STORAGE_DIR / "reports.db"
USAGE_DB_PATH: Path = STORAGE_DIR / "usage.db"


# The running bot instance, for modules that cannot import the bot directly.
_bot_instance: Optional["commands.Bot"] = None

def set_bot(bot: "commands.Bot") -> None:
    """Register the bot instance globally."""
    global _bot_instance
    _bot_instance = bot

def get_bot() -> "commands.Bot":
    """Retrieve the globally registered bot instance. Raises if not set."""
    if _bot_instance is None:
        raise RuntimeError("Bot instance not set. Call set_bot() first.")
    return _bot_instance
