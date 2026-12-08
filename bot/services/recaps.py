"""Season recap cards, rendered by bot/render/recap.py and cached on disk."""
import asyncio
import logging
import sys
import time
from pathlib import Path
from typing import List, Literal, Optional

from bot.config import PLAYER_RECAP_CACHE_DIR, REPO_ROOT, SQUADRON_RECAP_CACHE_DIR
from bot.schedule import get_season_range, get_week_boundaries

# ============================================================================
# SEASON RECAP CARDS (shared cache with web/server.js)
# ============================================================================


_RECAP_PYTHON_BIN = sys.executable

_RECAP_SCRIPT = REPO_ROOT / "bot" / "render" / "recap.py"

RECAP_TTL_SECONDS = 24 * 60 * 60  # in-progress season TTL (matches web)

RECAP_RENDER_TIMEOUT_SECONDS = 30

RECAP_THEMES = {"light", "dark"}

RECAP_DEFAULT_THEME = "dark"

# Languages the recap renderer supports (must match web/server.js RECAP_LANGS).
RECAP_LANGS = {"cs", "de", "en", "es", "fr", "it", "pl", "ru", "uk", "zh-CN"}

RECAP_DEFAULT_LANG = "en"

class RecapError(Exception):
    """Raised when a recap card cannot be produced."""

def normalize_recap_theme(theme: str) -> str:
    return theme if theme in RECAP_THEMES else RECAP_DEFAULT_THEME

def normalize_recap_lang(lang: str) -> str:
    return lang if lang in RECAP_LANGS else RECAP_DEFAULT_LANG

def _recap_cleanup_tmp(out_path: Path) -> None:
    try:
        (out_path.with_suffix(out_path.suffix + ".tmp")).unlink(missing_ok=True)
    except OSError:
        pass

async def _spawn_recap_render(
    mode: Literal["squadron", "player"],
    *,
    clan_id: Optional[int],
    uid: Optional[int],
    season: str,
    season_start: int,
    season_end: int,
    week_boundaries: List[int],
    out_path: Path,
    theme: str,
    lang: str,
) -> None:
    args: List[str] = [
        str(_RECAP_SCRIPT),
        "--mode", mode,
        "--season", season,
        "--season-start", str(season_start),
        "--season-end", str(season_end),
        "--week-boundaries", ",".join(str(ts) for ts in week_boundaries),
        "--theme", theme,
        "--lang", lang,
        "--out", str(out_path),
    ]
    if mode == "squadron":
        if clan_id is None:
            raise RecapError("clan_id required for squadron recap")
        args += ["--clan-id", str(clan_id)]
    else:
        if uid is None:
            raise RecapError("uid required for player recap")
        args += ["--uid", str(uid)]

    proc = await asyncio.create_subprocess_exec(
        str(_RECAP_PYTHON_BIN),
        *args,
        cwd=str(REPO_ROOT),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=RECAP_RENDER_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        _recap_cleanup_tmp(out_path)
        raise RecapError(f"recap render timed out after {RECAP_RENDER_TIMEOUT_SECONDS}s")

    if proc.returncode != 0:
        err = (stderr or b"").decode("utf-8", errors="replace")[:2000]
        _recap_cleanup_tmp(out_path)
        logging.error(
            "(RECAP) render failed mode=%s season=%s theme=%s lang=%s rc=%s stderr=%s",
            mode, season, theme, lang, proc.returncode, err,
        )
        raise RecapError("recap render failed")

async def _get_recap(
    mode: Literal["squadron", "player"],
    *,
    clan_id: Optional[int],
    uid: Optional[int],
    season: str,
    theme: str,
    lang: str,
) -> Path:
    theme = normalize_recap_theme(theme)
    lang = normalize_recap_lang(lang)

    season_range = get_season_range(season)
    if not season_range:
        raise RecapError(f"unknown season: {season}")

    if mode == "squadron":
        assert clan_id is not None
        cache_dir = SQUADRON_RECAP_CACHE_DIR / season
        cache_path = cache_dir / f"{clan_id}-{theme}-{lang}.png"
    else:
        assert uid is not None
        cache_dir = PLAYER_RECAP_CACHE_DIR / season
        cache_path = cache_dir / f"{uid}-{theme}-{lang}.png"

    serve_from_cache = False
    try:
        stat = cache_path.stat()
        if season_range["status"] == "completed":
            # A completed season's card is only final if it was rendered AFTER
            # the season ended. Files rendered mid-season are stale snapshots
            # frozen at whatever point they were last viewed — re-render those.
            serve_from_cache = stat.st_mtime > season_range["end"]
        elif (time.time() - stat.st_mtime) < RECAP_TTL_SECONDS:
            serve_from_cache = True
    except FileNotFoundError:
        pass

    ident = clan_id if mode == "squadron" else uid
    if not serve_from_cache:
        cache_dir.mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()
        await _spawn_recap_render(
            mode,
            clan_id=clan_id,
            uid=uid,
            season=season,
            season_start=season_range["start"],
            season_end=season_range["end"],
            week_boundaries=get_week_boundaries(season),
            out_path=cache_path,
            theme=theme,
            lang=lang,
        )
        logging.info(
            "(RECAP) %s id=%s season=%s theme=%s lang=%s result=fresh ms=%d",
            mode, ident, season, theme, lang, (time.monotonic() - t0) * 1000,
        )
    else:
        logging.info(
            "(RECAP) %s id=%s season=%s theme=%s lang=%s result=cache",
            mode, ident, season, theme, lang,
        )

    if not cache_path.exists():
        raise RecapError("recap file missing after render")

    return cache_path

async def get_squadron_recap(
    clan_id: int, season: str, theme: str, lang: str
) -> Path:
    return await _get_recap(
        "squadron", clan_id=clan_id, uid=None,
        season=season, theme=theme, lang=lang,
    )

async def get_player_recap(
    uid: int, season: str, theme: str, lang: str
) -> Path:
    return await _get_recap(
        "player", clan_id=None, uid=uid,
        season=season, theme=theme, lang=lang,
    )
