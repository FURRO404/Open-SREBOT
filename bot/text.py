"""Locale strings (bot/locales/*.json), Discord command translation and text helpers:
escaping, display width and the match line.
"""
import json
import re
import unicodedata
from typing import Any, Dict, Optional

import discord
from discord import app_commands
from discord.utils import escape_markdown, escape_mentions
from wcwidth import wcswidth

from bot.config import LOCALES_DIR, SITE_BASE_URL
from bot.storage.preferences import load_features

# ---------------------------------------------------------------------------
# Locale strings (bot/locales/*.json) and Discord command translation.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# i18n — locale lookups backed by bot/locales/*.json
# ---------------------------------------------------------------------------


_LANG_MAP = {
    "<English>": "en",
    "<French>": "fr",
    "<Italian>": "it",
    "<German>": "de",
    "<Spanish>": "es",
    "<Russian>": "ru",
    "<Polish>": "pl",
    "<Czech>": "cs",
    "<Chinese>": "zh-CN",
    "<Portuguese>": "pt",
    "<Ukrainian>": "uk",
}

_locales: Dict[str, dict] = {}

def _load_locales() -> None:
    _locales.clear()
    for f in LOCALES_DIR.glob("*.json"):
        with open(f, "r", encoding="utf-8") as fh:
            _locales[f.stem] = json.load(fh)

def t(lang: str, key: str, **kwargs) -> str:
    """Look up a translation by dotted key, with English fallback."""
    code = _LANG_MAP.get(lang, lang) if lang.startswith("<") else lang
    if code not in _locales:
        code = "en"

    val: Any = _locales.get(code)
    for part in key.split("."):
        if isinstance(val, dict):
            val = val.get(part)
        else:
            val = None
            break

    if val is None and code != "en":
        val = _locales.get("en")
        for part in key.split("."):
            if isinstance(val, dict):
                val = val.get(part)
            else:
                val = None
                break

    if val is None:
        return key

    if kwargs:
        try:
            return str(val).format(**kwargs)
        except (KeyError, IndexError):
            return str(val)
    return str(val)

_DISCORD_LOCALE_TO_LANG = {
    "cs": "cs",
    "de": "de",
    "es-ES": "es",
    "fr": "fr",
    "it": "it",
    "pl": "pl",
    "pt-BR": "pt",
    "ru": "ru",
    "uk": "uk",
    "zh-CN": "zh-CN",
}

def command_locale(default: str, key: str) -> app_commands.locale_str:
    """Mark command metadata for Discord app-command localization."""
    return app_commands.locale_str(default, key=key)

class LocaleJsonTranslator(app_commands.Translator):
    """Discord app-command translator backed by bot/locales/*.json."""

    async def translate(
        self,
        string: app_commands.locale_str,
        locale: discord.Locale,
        context: app_commands.TranslationContext,
    ) -> Optional[str]:
        key = string.extras.get("key")
        if not key:
            return None
        lang = _DISCORD_LOCALE_TO_LANG.get(str(locale))
        if not lang:
            return None
        translated = t(lang, key)
        if translated == key or translated == string.message:
            return None
        return translated[:100]

def lang_from_features(features: dict) -> str:
    """Extract locale code from a guild's features dict."""
    stored = features.get("Language", "<English>")
    return _LANG_MAP.get(stored, "en")

async def guild_lang(guild_id: int) -> str:
    """Get the locale code for a guild by reading its features file."""
    features = await load_features(guild_id)
    return lang_from_features(features)

_load_locales()


# ---------------------------------------------------------------------------
# Text helpers: Discord escaping, display width, and the match line.
# ---------------------------------------------------------------------------

def esc(text: str) -> str:
    """Escape both markdown and mentions for safe embed/message display."""
    return escape_mentions(escape_markdown(str(text)))

# Default Strings
DEFAULT_FOOTER_CAT: str = "ᓚᘏᗢ"

# ============================================================================
# STRING UTILITIES
# ============================================================================

def norm(s: str) -> str:
    """Normalize a string for comparison (lowercase, strip whitespace)."""
    return (s or "").strip().lower()

def discord_len(s: str) -> int:
    """
    Discord counts wide/fullwidth CJK characters as 2.
    We mirror that so chunks never exceed the 1024 embed-field limit.
    """
    total = 0
    for ch in s:
        if unicodedata.east_asian_width(ch) in ("W", "F"):  # wide/fullwidth
            total += 2
        else:
            total += 1
    return total

def pad_display_width(text: str, target_width: int) -> str:
    """
    Pad string so its DISPLAY width matches target_width.
    If it's longer, truncate safely.
    """
    display_width = wcswidth(text)
    if display_width < 0:
        display_width = len(text)

    # If string fits, pad
    if display_width < target_width:
        return text + " " * (target_width - display_width)

    # If it's too long, truncate and pad to target width
    out = ""
    cur_width = 0
    for ch in text:
        w = wcswidth(ch)
        if w < 0:  # fallback
            w = 1
        if cur_width + w > target_width:
            break
        out += ch
        cur_width += w
    return out + " " * (target_width - cur_width)

def parse_channel_id(channel_str: str) -> Optional[int]:
    """Parse a channel ID from '<#123456>' or '123456'. A switched-off route
    ('<#DISABLED-123456>') has no channel to post to: None."""
    if not channel_str:
        return None

    # Remove <# and > if present
    cleaned = channel_str.strip()
    if cleaned.startswith("<#") and cleaned.endswith(">"):
        cleaned = cleaned[2:-1]

    if "DISABLED" in cleaned.upper():
        return None

    try:
        return int(cleaned)
    except ValueError:
        return None

# ============================================================================
# MATCH LINE FORMATTING
# ============================================================================


# match_summary rows normally hold a bare map name, but older rows can carry
# a leading mode tag such as "[Domination] Poland". /view strips it too.
_MODE_TAG_RE = re.compile(r"\[.*?\]")

def format_game_line(lang: str, session_id: Optional[str], map_name: Optional[str],
                     endtime_unix: Optional[int]) -> str:
    """Build the '**Game:** [Map](link) | <time>' line for a match list.

    Shared by /recent and /vs, which read the same match_summary columns.
    The map name links to the game page on the website.

    Args:
        lang: Locale code for the labels.
        session_id: Hex session ID. When it is missing, the map name stays
            plain text instead of a broken link.
        map_name: Raw map name from match_summary, with or without a mode tag.
        endtime_unix: Match end time as a Unix timestamp.

    Returns:
        str: One line of Discord markdown.
    """
    clean_map = _MODE_TAG_RE.sub("", map_name or "").strip()
    label = esc(clean_map) if clean_map else t(lang, "match.unknown_map")
    if session_id:
        label = f"[{label}]({SITE_BASE_URL}/games/{session_id})"
    ts = f"<t:{endtime_unix}:R>" if endtime_unix else t(lang, "match.unknown_time")
    return f"**{t(lang, 'match.game_label')}** {label} | {ts}"
