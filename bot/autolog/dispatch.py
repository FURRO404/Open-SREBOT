"""Autolog dispatch: the queue and worker that hand saved games to Discord,
the guild/channel mapping for each game, and the pruning of channels the bot
can no longer post to."""
import asyncio
import json
import logging
import time as time_module
import traceback
from typing import Any, Dict, List, Optional, Tuple

import aiofiles
import aiosqlite
import discord

from bot.autolog.post import _can_post_scoreboard, _is_recently_forbidden, process_session
from bot.autolog.store import load_scoreboard_data, parse_channel_id
from bot.config import (
    PREFERENCES_DIR,
    SQUADRONS_DB_PATH,
    get_bot,
)
from bot.services.health import record_autolog_backlog
from bot.storage.clans import resolve_clans, resolve_pref_key
from bot.storage.preferences import (
    WILDCARD_KEYS,
    blacklisted_guilds,
    blacklisted_squadrons,
    enabled_pref_keys_for,
    is_foreign_pref_entry,
    remove_guild_pref_notification,
    save_guild_preferences,
)
from bot.text import norm

# ============================================================================
# MODULE STATE
# ============================================================================

# Concurrent scoreboard sends. Discord's per-channel rate limit is the real
# ceiling, and most targets are different channels, so this mainly bounds how
# much work the dispatch stage keeps in flight.
_process_amount = 20
_is_running = False
_process_semaphore: Optional[asyncio.Semaphore] = None  # Initialized lazily


def _get_semaphore() -> asyncio.Semaphore:
    """Get or create the process semaphore."""
    global _process_semaphore
    if _process_semaphore is None:
        _process_semaphore = asyncio.Semaphore(_process_amount)
    return _process_semaphore


# ============================================================================
# DISPATCH WORKER
# ============================================================================

# Discord fan-out runs on its own task so that ingest never waits for it. One
# worker consumes this queue, so scoreboards still go out one batch at a time
# and the Discord rate limits see the same load as before. What changed is that
# the websocket keeps draining while that happens.
# Batches waiting to be sent, as (queued_at, games, squadrons_json).
_pending_batches: List[tuple] = []
_dispatch_wakeup: Optional[asyncio.Event] = None
_dispatch_worker_task: Optional[asyncio.Task] = None


def _get_dispatch_wakeup() -> asyncio.Event:
    """Get or create the event that wakes the dispatch worker."""
    global _dispatch_wakeup
    if _dispatch_wakeup is None:
        _dispatch_wakeup = asyncio.Event()
    return _dispatch_wakeup


def queue_batch_for_dispatch(games: List[Dict[str, Any]], squadrons_json: dict) -> None:
    """Hand a validated batch to the dispatch worker and return at once.

    Args:
        games: Validated game dicts, as built by ``process_ws_replays``.
        squadrons_json: Guild-to-squadron mapping loaded for this batch.
    """
    if not games:
        return
    _pending_batches.append((time_module.monotonic(), games, squadrons_json))
    _ensure_dispatch_worker()
    _get_dispatch_wakeup().set()
    _report_dispatch_backlog()
    logging.info(
        "[AUTOLOG] queued for dispatch games=%d pending_batches=%d pending_games=%d",
        len(games),
        len(_pending_batches),
        sum(len(entry[1]) for entry in _pending_batches),
    )


def _report_dispatch_backlog() -> None:
    """Publish the dispatch backlog to the health snapshot.

    Ingest no longer waits for scoreboard sends, so a dispatch that falls behind
    would otherwise be invisible on the dashboard.
    """
    now = time_module.monotonic()
    oldest = min((entry[0] for entry in _pending_batches), default=now)
    try:
        record_autolog_backlog(
            len(_pending_batches),
            sum(len(entry[1]) for entry in _pending_batches),
            now - oldest,
        )
    except Exception as e:
        logging.debug(f"[AUTOLOG] backlog metric failed: {e}")


def _ensure_dispatch_worker() -> None:
    """Start the dispatch worker, or restart it if it died."""
    global _dispatch_worker_task
    if _dispatch_worker_task is None or _dispatch_worker_task.done():
        _dispatch_worker_task = asyncio.create_task(_dispatch_worker())


async def _dispatch_worker() -> None:
    """Send pending batches to Discord, one merged batch at a time."""
    wakeup = _get_dispatch_wakeup()
    while True:
        try:
            await wakeup.wait()
            wakeup.clear()

            # Take everything waiting. build_hex_plus_guild walks every guild,
            # so merging pays that cost once instead of once per batch. Sessions
            # are deduped at save time, so none can appear in two batches.
            taken, _pending_batches[:] = list(_pending_batches), []
            if not taken:
                continue
            batch = [game for _at, games, _sq in taken for game in games]
            squadrons_json = taken[-1][2]

            _report_dispatch_backlog()
            try:
                await dispatch_batch(batch, squadrons_json)
            except Exception as e:
                logging.error(f"[AUTOLOG] dispatch batch failed: {e}")
                logging.error(traceback.format_exc())

        except asyncio.CancelledError:
            logging.info("[AUTOLOG] dispatch worker cancelled")
            break
        except Exception as e:
            logging.error(f"[AUTOLOG] dispatch worker error: {e}")


async def dispatch_batch(games: List[Dict[str, Any]], squadrons_json: dict) -> None:
    """Build the guild mapping for a batch and send its scoreboards to Discord.

    Args:
        games: Validated game dicts.
        squadrons_json: Guild-to-squadron mapping.
    """
    if not games:
        return
    bot = get_bot()

    hex_plus = await build_hex_plus_guild(games, True)
    targets_before_prune = sum(len(targets) for _game, targets in hex_plus.values())
    logging.info(
        "[AUTOLOG] built mapping games=%d sessions=%d targets=%d",
        len(games),
        len(hex_plus),
        targets_before_prune,
    )
    prune_stats = await prune_invalid_channels(bot, hex_plus)
    targets_after_prune = sum(len(targets) for _game, targets in hex_plus.values())
    logging.info(
        "[AUTOLOG] pruned mapping sessions=%d targets=%d stats=%s",
        len(hex_plus),
        targets_after_prune,
        prune_stats,
    )
    await dispatch_processing(hex_plus, squadrons_json)


# ============================================================================
# GUILD MAPPING AND DISPATCH
# ============================================================================

# A target is (guild, raw channel, prefs key).
Target = Tuple[Any, Any, str]


class _SquadronNames:
    """Clan id and long name to short name, and clan id to long name, from
    squadrons_data: used to refresh the "Short" and "Long" fields of prefs."""

    def __init__(self) -> None:
        self.long2short: Dict[str, str] = {}
        self.clanid2short: Dict[str, str] = {}
        self.clanid2long: Dict[str, str] = {}

    @classmethod
    async def load(cls) -> "_SquadronNames":
        names = cls()
        try:
            async with aiosqlite.connect(SQUADRONS_DB_PATH) as db:
                async with db.execute(
                    "SELECT clan_id, long_name, short_name FROM squadrons_data "
                    "WHERE long_name IS NOT NULL AND short_name IS NOT NULL"
                ) as cursor:
                    async for cid, long_name, short_name in cursor:
                        if long_name and short_name:
                            names.long2short[long_name.strip().lower()] = short_name
                        if cid is not None and short_name:
                            names.clanid2short[str(cid)] = short_name
                        if cid is not None and long_name:
                            names.clanid2long[str(cid)] = long_name
        except Exception as e:
            logging.warning(f"[AUTOLOG] squadron names unavailable, prefs not refreshed: {e}")
        return names

    def refresh(self, prefs: dict) -> bool:
        """Bring each entry's Short and Long up to date; True if any changed.
        A key is a clan id or, in older files, the long name itself."""
        updated = False
        for key, entry in prefs.items():
            if not isinstance(entry, dict):
                continue
            key = str(key)
            short_val: Optional[str] = None
            long_val: Optional[str] = None
            if key.isdigit() and key in self.clanid2short:
                short_val, long_val = self.clanid2short[key], self.clanid2long.get(key)
            elif key.strip().lower() in self.long2short:
                short_val, long_val = self.long2short[key.strip().lower()], key
            for field, value in (("Short", short_val), ("Long", long_val)):
                if value and entry.get(field) != value:
                    entry[field] = value
                    updated = True
        return updated


async def _read_prefs(guild_id: int) -> Optional[dict]:
    try:
        async with aiofiles.open(PREFERENCES_DIR / f"{guild_id}-preferences.json", "r", encoding="utf-8") as fp:
            return json.loads(await fp.read())
    except FileNotFoundError:
        return None
    except Exception as e:
        logging.warning(f"[AUTOLOG] unreadable preferences for guild {guild_id}: {e}")
        return None


def _logs_channel(cfg: dict) -> Any:
    chan = cfg.get("Logs")
    return chan if chan and "DISABLED" not in str(chan).upper() else None


async def _match_names(key: str, cfg: dict) -> set[str]:
    """Every normalised name a prefs entry answers to: the long, short and tag
    names of its squadron, or the raw key when it does not resolve (an old
    entry for a squadron that is no longer in squadrons_data)."""
    resolved = await resolve_pref_key(key, cfg) or {}
    names = {norm(resolved[field]) for field in ("long_name", "short_name", "tag_name") if resolved.get(field)}
    return {name for name in (names or {norm(key)}) if name}


class _LogsIndex:
    """Which guild channels want the logs of which squadron."""

    def __init__(self) -> None:
        self.by_squadron: Dict[str, List[Target]] = {}
        self.wildcards: List[Target] = []

    async def add_guild(self, guild, prefs: dict, wildcard: bool) -> None:
        enabled = set(enabled_pref_keys_for(prefs, "Logs"))
        if wildcard:
            key = next((k for k in prefs if k.lower() in WILDCARD_KEYS), None)
            if key and key in enabled:
                chan = _logs_channel(prefs[key])
                if chan:
                    self.wildcards.append((guild, chan, key))

        for key, cfg in prefs.items():
            if not isinstance(cfg, dict) or is_foreign_pref_entry(cfg):
                continue
            chan = _logs_channel(cfg)
            key_norm = norm(key)
            if not chan or not key_norm or key_norm in {"*", "all", "everything", "global"}:
                continue
            names = await _match_names(key, cfg)
            if key in enabled:
                for name in names:
                    self.by_squadron.setdefault(name, []).append((guild, chan, key))

    async def targets_for(self, replay_data: dict, blacklisted: set[str]) -> List[Target]:
        """The channels for one game, one per (guild, channel); the first
        matching key wins and wildcards come first."""
        squads = replay_data.get("squadrons", [])
        resolved = await resolve_clans(shorts=squads, tags=replay_data.get("squadrons_tagged", []))
        names = {norm(s) for s in squads} | {norm(c["long_name"]) for c in resolved
                                              if c["long_name"] != "<unresolved>"}
        candidates = list(self.wildcards)
        for name in names:
            if name not in blacklisted:
                candidates.extend(self.by_squadron.get(name, []))

        targets: Dict[Tuple[int, int], Target] = {}
        for guild, chan, key in candidates:
            chan_id = parse_channel_id(str(chan))
            if chan_id:
                targets.setdefault((guild.id, chan_id), (guild, chan, key))
        return list(targets.values())


async def build_hex_plus_guild(
    games: List[Dict[str, Any]],
    WILDCARD_BOOL: bool
) -> Dict[str, Tuple[Dict[str, Any], List[Target]]]:
    """Map each game's session id to (game, the guild channels that log it).

    Indexes every guild's prefs once, then looks each game's squadrons up in
    the index. Prefs whose Short/Long fields are stale are rewritten on the way.

    Args:
        games: Validated game dicts.
        WILDCARD_BOOL: Whether guilds subscribed to every game are included.
    """
    bot = get_bot()
    names = await _SquadronNames.load()
    index = _LogsIndex()
    for i, guild in enumerate(bot.guilds):
        if i > 0 and i % 50 == 0:
            await asyncio.sleep(0)  # keep the event loop responsive
        prefs = await _read_prefs(guild.id)
        if not prefs:
            continue
        if names.refresh(prefs):
            await save_guild_preferences(guild.id, prefs)
        await index.add_guild(guild, prefs, WILDCARD_BOOL)

    blacklisted = {norm(bl) for bl in blacklisted_squadrons()}
    mapping: Dict[str, Tuple[Dict[str, Any], List[Target]]] = {}
    for game in games:
        sid = game.get("sessionIdHex", "")
        try:
            replay_data = await load_scoreboard_data(sid)
        except Exception as e:
            logging.warning(f"[AUTOLOG] replay for {sid} unreadable: {e}")
            replay_data = None
        if replay_data is None:
            logging.error(f"SESSION HEX {sid} FAILED TO GET REPLAY DATA")
            mapping[sid] = (game, [])
        elif not replay_data.get("squadrons", []):
            logging.error(f"SESSION HEX {sid} HAS NO SQUADRONS")
            mapping[sid] = (game, [])
        else:
            mapping[sid] = (game, await index.targets_for(replay_data, blacklisted))
    return mapping


async def prune_invalid_channels(bot, mapping: dict[str, tuple[dict, list[tuple]]]):
    """
    Drop any guild-target whose prefs string doesn't parse to a valid channel ID, or whose channel no longer exists.
    Drop any guild-target whose prefs string parse to a channel ID inside a blacklisted server.
    Drop any guild-target the bot cannot actually post a scoreboard in.
    Remove whole sessions that lose all targets.

    Targets are (guild, raw_chan, squadron_key).
    """
    blacklist = blacklisted_guilds()
    stats = {
        "input": 0,
        "valid": 0,
        "invalid_channel_id": 0,
        "blacklisted_guild": 0,
        "channel_not_found": 0,
        "channel_forbidden": 0,
        "missing_permissions": 0,
        "recently_forbidden": 0,
    }
    missing_permission_samples: list[int] = []

    for sid in list(mapping):
        game, targets = mapping[sid]
        valid_targets: list[tuple] = []

        for entry in targets:
            stats["input"] += 1
            guild, raw_chan, squadron_key = entry

            chan_id = parse_channel_id(raw_chan)
            if chan_id is None:
                stats["invalid_channel_id"] += 1
                if squadron_key:
                    await remove_guild_pref_notification(guild.id, squadron_key, "Logs")
                continue

            # Drop any target from a blacklisted server
            if guild.id in blacklist:
                stats["blacklisted_guild"] += 1
                continue

            # Check channel exists in Discord
            channel = bot.get_channel(chan_id)
            if channel is None:
                try:
                    channel = await bot.fetch_channel(chan_id)
                except discord.NotFound:
                    stats["channel_not_found"] += 1
                    if squadron_key:
                        await remove_guild_pref_notification(guild.id, squadron_key, "Logs")
                    continue
                except discord.Forbidden:
                    stats["channel_forbidden"] += 1
                    continue

            # A channel the bot cannot post in. bot.get_channel serves a cached
            # object, and discord.py keeps that cache entry after the bot loses
            # View Channel, so an existence check alone passes a channel that
            # then answers every send with "403 Missing Access". Measured on
            # 2026-09-01: 18 such channels burned 913 sends in 90 minutes, one
            # of them 562 times because it subscribes with a wildcard.
            # permissions_for is a local computation, so this costs no API call.
            # It is deliberately not a prefs deletion: unlike a deleted channel,
            # a permission change is often temporary, and the target comes back
            # on its own once the server restores access.
            if not _can_post_scoreboard(channel):
                stats["missing_permissions"] += 1
                if len(missing_permission_samples) < 8:
                    missing_permission_samples.append(chan_id)
                continue

            # A channel that answered a recent send with 403 anyway. Skip it for
            # the rest of the cooldown instead of retrying it on every game.
            if _is_recently_forbidden(chan_id):
                stats["recently_forbidden"] += 1
                continue

            stats["valid"] += 1
            valid_targets.append((guild, chan_id, squadron_key))

        if valid_targets:
            mapping[sid] = (game, valid_targets)
        else:
            mapping.pop(sid)
    if missing_permission_samples:
        stats["missing_permissions_samples"] = missing_permission_samples
    return stats


async def dispatch_processing(
    mapping: dict[str, tuple[dict, list[tuple]]],
    squadrons_json: dict
):
    """
    Process each (game, guild) session concurrently.
    Concurrency is governed by the process semaphore.
    """
    bot = get_bot()
    semaphore = _get_semaphore()

    # Flatten out all (game, guild, channel_id) tuples
    sessions = []
    for _, (game, targets) in mapping.items():
        for entry in targets:
            guild, channel_id = entry[0], entry[1]
            sessions.append((game, guild, channel_id))

    total = len(sessions)
    if total == 0:
        logging.info("[AUTOLOG] dispatch skipped: no sessions")
        return
    logging.info("[AUTOLOG] dispatch queued total=%d", total)

    async def _worker(game, guild, channel_id):
        sid = game.get("sessionIdHex", "")
        mission_name = game.get("missionName", "")
        end_time = game.get("endTime", "")
        received_time = game.get("receivedTime")

        guild_prefs = await _read_prefs(guild.id) or {}
        async with semaphore:
            try:
                await process_session(
                    bot,
                    guild.id,
                    guild.name,
                    channel_id,
                    sid,
                    mission_name,
                    end_time,
                    squadrons_json,
                    guild_prefs,
                    received_time=received_time,
                    session_context=game.get("scoreboard_context"),
                )
            except asyncio.CancelledError:
                raise
            except Exception as err:
                logging.error(f"Error processing {sid} for {guild.id}: {err}", exc_info=True)

    tasks = [
        asyncio.create_task(_worker(game, guild, channel_id))
        for game, guild, channel_id in sessions
    ]
    await asyncio.gather(*tasks, return_exceptions=True)
