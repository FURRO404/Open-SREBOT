"""The game API backend: a separate package that talks to the game servers.

The backend is not part of this repository. Set ``SREBOT_PRIVATE_DIR`` to a
directory that holds the ``srebot_gameapi`` package. Without it the bot runs,
the scheduled game API tasks stay off, and the commands that need live game
data answer that the game API is not available.

The package must provide these coroutines:

    leaderboard(start, count) -> list[dict] | None
        The squadron leaderboard by rating. Each row has ``position``,
        ``clan_id``, ``tag``, ``short_name``, ``long_name``, ``description``,
        ``slogan``, ``region``, ``members``, ``clanrating``, ``wins``,
        ``battles``, ``a_kills``, ``g_kills``, ``deaths``, ``playtime``.
    clan_points(clan_name, max_retries, base_wait) -> (ratings, total)
        ``ratings`` is ``{uid: {"nick", "points"}}``, highest points first.
        ``({}, 0)`` means "try again later".
    clan_info(key, key_type, max_retries, base_wait) -> dict
        ``key_type`` is ``"clanName"``, ``"clanTag"`` or ``"clanID"``. The dict
        has ``tag``, ``points``, ``ground_kills``, ``air_kills``, ``deaths``,
        ``battles``, ``wins``, ``member_count``, ``member_uids`` and
        ``member_points`` (``{uid: points}``); ``{}`` means "try again later".
    player_data(uid, raw) -> dict
        A player's profile: ``nick``, ``userID``, ``clanTag``, ``clanName``,
        ``clanID``, ``lastDay`` and ``vehicles``; ``{}`` means "try again later".

Errors are raised as ``ClanInfoError`` (or ``aiohttp.ClientError``).
"""
from __future__ import annotations

import importlib
import logging
import sys
from pathlib import Path
from types import ModuleType

PRIVATE_DIR_ENV = "SREBOT_PRIVATE_DIR"
PACKAGE_NAME = "srebot_gameapi"
REQUIRED = ("leaderboard", "clan_points", "clan_info", "player_data")


class ClanInfoError(Exception):
    """Raised when we fail to fetch or parse clan info."""


class GameApiUnavailable(ClanInfoError):
    """The game API backend is not installed."""

    def __init__(self, message: str = "The game API is not available on this instance."):
        super().__init__(message)


_backend: ModuleType | None = None
_loaded = False


def _load() -> ModuleType | None:
    from bot.config import PRIVATE_DIR as raw

    if not raw:
        logging.info("[GAME-API] %s is not set; game API features are off", PRIVATE_DIR_ENV)
        return None
    path = Path(raw)
    if not (path / PACKAGE_NAME).is_dir():
        logging.error("[GAME-API] %s has no %s package; game API features are off", path, PACKAGE_NAME)
        return None
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
    try:
        module = importlib.import_module(PACKAGE_NAME)
    except Exception:
        logging.exception("[GAME-API] Failed to load the backend from %s; game API features are off", path)
        return None
    missing = [name for name in REQUIRED if not callable(getattr(module, name, None))]
    if missing:
        logging.error("[GAME-API] The backend lacks %s; game API features are off", ", ".join(missing))
        return None
    logging.info("[GAME-API] Backend loaded from %s", path)
    return module


def backend() -> ModuleType:
    """The loaded backend; GameApiUnavailable when there is none."""
    global _backend, _loaded
    if not _loaded:
        _backend = _load()
        _loaded = True
    if _backend is None:
        raise GameApiUnavailable()
    return _backend


def available() -> bool:
    try:
        backend()
    except GameApiUnavailable:
        return False
    return True


def install(module: ModuleType | None) -> None:
    """Use `module` as the backend (None: no backend). For tests."""
    global _backend, _loaded
    _backend, _loaded = module, True


def reset() -> None:
    """Forget the loaded backend; the next call loads it again."""
    global _backend, _loaded
    _backend, _loaded = None, False
