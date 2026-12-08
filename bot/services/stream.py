"""Spectra API client, the replay transform to the local format, and the
replay batch outbox.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

import aiofiles
import aiohttp
import msgpack
import zstandard
from websockets.asyncio.client import connect as wsconnect

from bot.config import (
    EXTERNAL_OUTBOX_PATH,
    SPECTRA_API_KEY,
    SPECTRA_API_URL,
    SPECTRA_WS_SQB_URL,
    SQ_BATTLES_DB_PATH,
    SQB_WS_API_KEY,
)
from bot.gamedata.data_parser import LangTableReader, apply_vehicle_name_filters
from bot.gamedata.spectra_protobuf import SpectraSchemaError, decode_replay_protobuf
from bot.gamedata.spectra_replay_normalize import normalize_spectra_replay
from bot.gamedata.spectra_ws_payload import SpectraPayloadError, decode_spectra_ws_payload
from bot.storage.battles import upsert_match_logs_sync

# ---------------------------------------------------------------------------
# Async client for the Spectra gaming API. Provides a WebSocket listener for real-time
# replay streaming with auto-reconnect, HTTP functions for fetching squadron leaderboards,
# and data transformation utilities to convert API responses into the local format.
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)

# Global replay queue for WebSocket messages
_replay_queue: asyncio.Queue = asyncio.Queue()
_ws_frame_count = 0
_ws_replay_count = 0

WS_URL = SPECTRA_WS_SQB_URL
API_KEY = SPECTRA_API_KEY
WS_API_KEY = SQB_WS_API_KEY
REPLAY_SORT_PATH = "/v1/replays/sort"

def normalize_ws_message(data: Any) -> Optional[List[Dict[str, Any]]]:
    """
    Normalize WebSocket message to list of replay dicts.
    Handles: full replay data, array of replays, or wrapped containers.

    Returns:
        List of replay dicts, or None if format is unknown
    """
    # Case 1: Already a list of full replay objects
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data

    # Case 2: Single replay object (WS sends '_id', not 'id')
    if isinstance(data, dict) and ('_id' in data or 'id' in data) and ('teams' in data or 'players' in data):
        return [data]

    # Envelope from an upstream forwarder: {"v", "type": "replay", "replay_id", "replay": {...}}
    if isinstance(data, dict) and isinstance(data.get('replay'), dict):
        return [data['replay']]

    # Case 3: Wrapped in container (like fetch_replays response)
    if isinstance(data, dict) and 'completed' in data:
        return data['completed']

    if isinstance(data, dict) and isinstance(data.get('data'), dict):
        return [data['data']]

    if isinstance(data, dict) and isinstance(data.get('data'), list):
        return data['data']

    logger.warning(f"Unknown WS message format: {type(data)}")
    return None


def get_replay_queue() -> asyncio.Queue:
    """Get the global replay queue for external access."""
    return _replay_queue


async def ws_replay_listener(callback: Callable[[List[Dict[str, Any]]], Awaitable[None]]) -> None:
    """
    Maintain persistent WebSocket connection to Spectra replay endpoint.
    Queues incoming replays for sequential processing by the callback.
    Auto-reconnects on disconnect with exponential backoff.

    Args:
        callback: Async function to call with normalized replay data
    """
    ws_key = WS_API_KEY or API_KEY
    auth_value = ws_key if ws_key.startswith("Bearer ") else f"Bearer {ws_key}"
    headers = {"Authorization": auth_value}
    reconnect_delay = 1

    # Start queue processor as background task
    processor_task = asyncio.create_task(_process_replay_queue(callback))

    async def _connect_and_listen(url: str, label: str):
        global _ws_frame_count, _ws_replay_count
        logger.info(f"WS attempting connect → {url}")
        async with wsconnect(url, additional_headers=headers, max_size=32 * 1024 * 1024) as ws:
            logger.info(f"WebSocket connected to {label}")
            async for message in ws:
                _ws_frame_count += 1
                try:
                    data = decode_spectra_ws_payload(message)
                    replays = normalize_ws_message(data)
                    if replays:
                        _ws_replay_count += len(replays)
                        await _replay_queue.put(replays)
                        first = replays[0] if isinstance(replays[0], dict) else {}
                        first_id = first.get("_id") or first.get("id") or first.get("session_id_hex") or "unknown"
                        logger.info(
                            "[SPECTRA] frame=%d accepted replays=%d total_replays=%d queue=%d first_id=%s",
                            _ws_frame_count,
                            len(replays),
                            _ws_replay_count,
                            _replay_queue.qsize(),
                            first_id,
                        )
                    else:
                        logger.info(
                            "[SPECTRA] frame=%d decoded but contained no normalized replays payload_type=%s",
                            _ws_frame_count,
                            type(data).__name__,
                        )
                except SpectraPayloadError as e:
                    logger.warning(f"Invalid Spectra WS frame: {e}")
                except Exception as e:
                    logger.error(f"Error processing WS message: {e}")

    try:
        while True:
            primary_url = WS_URL
            primary_label = "Spectra"
            try:
                await _connect_and_listen(primary_url, primary_label)
            except Exception as e:
                logger.error(f"WebSocket error ({primary_label}): {e}")

            # Reconnect with exponential backoff
            logger.info(f"Reconnecting in {reconnect_delay}s...")
            await asyncio.sleep(reconnect_delay)
            reconnect_delay = min(reconnect_delay * 2, 30)  # Cap at 30s
    finally:
        processor_task.cancel()


async def _process_replay_queue(callback: Callable[[List[Dict[str, Any]]], Awaitable[None]]) -> None:
    """
    Process queued replays in batches.
    Waits for at least one message, then drains queue and processes all at once.
    """
    while True:
        try:
            # Wait for at least one message
            replays = await _replay_queue.get()
            batch = list(replays)
            _replay_queue.task_done()

            # Drain any others that accumulated while processing
            while not _replay_queue.empty():
                try:
                    more = _replay_queue.get_nowait()
                    batch.extend(more)
                    _replay_queue.task_done()
                except asyncio.QueueEmpty:
                    break

            if batch:
                try:
                    logger.info("[SPECTRA] processing queued batch replays=%d", len(batch))
                    await callback(batch)
                except Exception as e:
                    logger.error(f"Error in replay callback: {e}")

        except asyncio.CancelledError:
            logger.info("Replay queue processor cancelled")
            break
        except Exception as e:
            logger.error(f"Error in queue processor: {e}")


def replay_from_sort_body(body: bytes, replay_id: str) -> Optional[Dict[str, Any]]:
    """Pull one replay out of a /v1/replays/sort response body.

    The body is msgpack: a map of ``{id: zstd(Envelope)}``. The id we asked for
    is normally the key, but Spectra echoes the id as it stores it, so a single
    entry under any key answers the question too.

    Returns the replay in the same dict shape the websocket ingest produces, or
    None when the body holds nothing decodable.
    """
    try:
        replays = msgpack.unpackb(body, raw=False)
    except Exception as exc:  # msgpack raises several unrelated types
        logger.error(f"replays/sort body was not msgpack: {exc}")
        return None

    if not isinstance(replays, dict) or not replays:
        logger.warning(f"replays/sort returned no replay for {replay_id}")
        return None

    blob = replays.get(str(replay_id))
    if blob is None:
        blob = next(iter(replays.values()))

    # A future server that answers with the decoded document needs no work here.
    if isinstance(blob, dict):
        return blob

    try:
        return decode_replay_protobuf(blob)
    except SpectraSchemaError as exc:
        logger.error(f"replays/sort blob for {replay_id} did not decode: {exc}")
        return None
    except Exception as exc:
        # A shape the decoder does not know raises something else. The caller
        # handles None, so one such replay is lost rather than the command that
        # asked for it.
        logger.error(f"replays/sort blob for {replay_id} failed to map: {exc}")
        return None


async def fetch_replay_by_id(
    replay_id: str,
    sort_field: str = "sqb",
    full_data: bool = True,
) -> Optional[Dict[str, Any]]:
    """
    Fetch a single replay by ID from Spectra API.

    The endpoint answers msgpack, not JSON: a map of ``{id: zstd(Envelope)}``,
    where each value wraps a Protobuf ``Replay`` (``full_data``) or the
    ``LightReplay`` header alone. Only completed replays are stored, so a
    pending or failed one is a 404 rather than an empty result.

    ``full_data`` is on by default because the caller stores what it gets as the
    session's replay file, which the Chat Log and Battle Log buttons read back.
    The header alone carries no chat and no events.

    Args:
        replay_id: The replay ID to fetch, in decimal
        sort_field: Game type sort field (default "sqb")
        full_data: Ask for the whole battle rather than the header (default True)

    Returns:
        The replay dict, or None on failure
    """
    url = f"{SPECTRA_API_URL}{REPLAY_SORT_PATH}"
    auth_value = API_KEY if API_KEY.startswith("Bearer ") else f"Bearer {API_KEY}"
    headers = {
        "accept": "application/msgpack",
        "Authorization": auth_value,
        "sortField": sort_field,
        "id": replay_id,
        "fullData": str(full_data).lower(),
    }

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers) as response:
                if response.status == 200:
                    return replay_from_sort_body(await response.read(), replay_id)
                if response.status == 404:
                    logger.info(f"No completed replay {replay_id} at Spectra")
                else:
                    logger.error(f"fetch_replay_by_id error: {response.status} - {await response.text()}")
    except Exception as e:
        logger.error(f"Failed to fetch replay {replay_id}: {e}")

    return None


# ---------------------------------------------------------------------------
# Turn a Spectra replay into the local replay format.
# ---------------------------------------------------------------------------

# ============================================================================
# REPLAY / LOCAL FORMAT
# ============================================================================

def _team_points(replay: Dict[str, Any], team_tag: str) -> Dict[str, int]:
    """Return a team's squadron points before and after the match.

    Spectra reports these on ``clan_elo``. They are point-in-time, so unlike a
    live lookup they stay correct however late the replay is processed. Some
    replays carry no usable entry, so the result can be empty and the caller
    falls back to the game API.

    Args:
        replay: The normalized Spectra replay.
        team_tag: The team's winged squadron tag, as it appears in clan_elo.

    Returns:
        dict: ``{"points_start": int, "points_end": int}``, or empty.
    """
    for entry in replay.get("clan_elo") or []:
        if not isinstance(entry, dict) or entry.get("tag") != team_tag:
            continue
        start, end = entry.get("start"), entry.get("end")
        if isinstance(start, int) and isinstance(end, int):
            return {"points_start": start, "points_end": end}
    return {}

def _strip_wings(raw: str) -> str:
    """'-ALPHA-' -> 'ALPHA': drop the decoration around a squadron tag."""
    s = (raw or "").strip()
    if len(s) >= 3 and not s[0].isalnum() and not s[-1].isalnum():
        s = s[1:-1]
    return s or raw or ""


def _fmt_time(ms: int) -> str:
    """Milliseconds as MM:SS."""
    total_s = ms // 1000
    return f"{total_s // 60:02d}:{total_s % 60:02d}"


def _player_entry(uid_str: str, pdata: Dict[str, Any]) -> Dict[str, Any]:
    """One scoreboard row; raises ValueError for a uid that is not a number."""
    vehicle = next((u.get("unit", "DISCONNECTED") for u in pdata.get("units", []) if u.get("used")),
                   "DISCONNECTED")
    entry = {
        "uid":                int(uid_str),
        "nick":               pdata.get("name", ""),
        "fake_nick":          None,
        "index":              int(uid_str),
        "vehicle":            vehicle,
        "vehicle_new":        "",
        "air_kills":          pdata.get("air_kills", 0),
        "ground_kills":       pdata.get("ground_kills", 0),
        "assists":            pdata.get("assists", 0),
        "deaths":             pdata.get("deaths", 0),
        "captures":           pdata.get("captures", 0),
        "score":              pdata.get("score", 0),
    }
    # Each player's own squadron points before and after the match. Unlike a
    # live lookup they stay right however late the replay is processed. Some
    # replays lack them; the caller then falls back to the game API.
    elo = pdata.get("elo")
    if isinstance(elo, dict) and "start" in elo and "end" in elo:
        entry["points_start"] = elo["start"]
        entry["points_end"] = elo["end"]
    return entry


class _Teams:
    """The players split into winner and loser by squadron tag, with each
    team's Spectra slot ("1"/"2") and a uid -> (name, bare tag) lookup."""

    def __init__(self, players: Dict[str, Any], winner_winged: str, loser_winged: str):
        self.names: Dict[str, Dict[str, str]] = {}
        self.winner: List[Dict[str, Any]] = []
        self.loser: List[Dict[str, Any]] = []
        self.winner_slot: Optional[str] = None
        self.loser_slot: Optional[str] = None
        for uid_str, pdata in players.items():
            try:
                tag = pdata.get("tag", "")
                self.names[uid_str] = {"name": pdata.get("name", ""), "tag_stripped": tag[1:-1] if tag else ""}
                entry = _player_entry(uid_str, pdata)
                if tag == winner_winged:
                    self.winner.append(entry)
                    if self.winner_slot is None:
                        self.winner_slot = str(pdata.get("team"))
                elif tag == loser_winged:
                    self.loser.append(entry)
                    if self.loser_slot is None:
                        self.loser_slot = str(pdata.get("team"))
            except (ValueError, TypeError) as e:
                logging.warning(f"Skipping bad player UID {uid_str}: {e}")

    def player(self, uid) -> tuple[str, str]:
        """(name, bare squadron tag) for a uid."""
        if uid is None:
            return "Unknown", ""
        info = self.names.get(str(uid))
        if info:
            return info["name"], info["tag_stripped"]
        return f"Player#{uid}", ""


def _chat_log(chat: List[Dict[str, Any]], teams: _Teams) -> List[str]:
    """Chat lines as '[MM:SS] [scope] [TAG] `nick`: message'."""
    lines = []
    for entry in chat:
        info = teams.names.get(str(entry.get("uid", "")), {"name": "Unknown", "tag_stripped": "???"})
        lines.append(f"[{_fmt_time(entry.get('time', 0))}] [{entry.get('type', 'ALL')}] "
                     f"[{info['tag_stripped']}] `{info['name']}`: {entry.get('message', '')}")
    return lines


def _decode_events(raw_events: Any) -> Any:
    """The events block; some payloads send it as base85 + zstd JSON."""
    if not isinstance(raw_events, str):
        return raw_events
    try:
        return json.loads(zstandard.decompress(base64.b85decode(raw_events)).decode("utf-8"))
    except Exception as e:
        logging.error(f"Failed to decompress events: {e}")
        return {}


def _uid_or_none(value) -> Optional[str]:
    return str(value) if value is not None else None


def _merged_events(raw_events: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Kills and damage in one list by time (awards are left out)."""
    merged = [{
        "kind": "kill", "time": kill.get("time", 0),
        "offender_uid": _uid_or_none(kill.get("offender_uid")), "offender_unit": kill.get("offender_unit"),
        "offended_uid": _uid_or_none(kill.get("offended_uid")), "offended_unit": kill.get("offended_unit"),
        "crashed": kill.get("crashed", False), "afire": False,
    } for kill in raw_events.get("kills", [])]
    merged += [{
        "kind": "damage", "time": dmg.get("time", 0),
        "offender_uid": _uid_or_none(dmg.get("offender_uid")), "offender_unit": dmg.get("offender_unit"),
        "offended_uid": _uid_or_none(dmg.get("offended_uid")), "offended_unit": dmg.get("offended_unit"),
        "crashed": False, "afire": dmg.get("afire", False),
    } for dmg in raw_events.get("damage", [])]
    merged.sort(key=lambda e: e.get("time", 0))
    return merged


def _vehicle_namer():
    """Internal vehicle name -> display name (the name itself without the
    language files)."""
    try:
        translate = LangTableReader("English")
    except Exception:
        translate = None

    def name(unit_cdk) -> str:
        if not unit_cdk:
            return "Unknown"
        if translate:
            translated = translate.get_translate(unit_cdk)
            if translated:
                return apply_vehicle_name_filters(translated)
        return unit_cdk
    return name


def _battle_log(events: List[Dict[str, Any]], teams: _Teams, winner: str, loser: str) -> List[str]:
    """Kill and damage lines, each prefixed '+' (winner), '-' (loser) or ' '."""
    vehicle = _vehicle_namer()

    def line(sq: str, text: str, time_ms: int) -> str:
        prefix = "+" if sq == winner else "-" if sq == loser else " "
        return f"{prefix}[{_fmt_time(time_ms)}] {f'[{sq}]':<7} {text}"

    lines = []
    for ev in events:
        attacker = ev["offender_uid"]
        victim_name, victim_sq = teams.player(ev["offended_uid"])
        victim = f"{victim_name} ({vehicle(ev['offended_unit'])})"
        if ev["kind"] == "kill" and (attacker is None or ev["crashed"]):
            lines.append(line(victim_sq, f"{victim} crashed", ev["time"]))
            continue
        if attacker is None:
            continue
        name, sq = teams.player(attacker)
        verb = "destroyed" if ev["kind"] == "kill" else "damaged (FIRE)" if ev["afire"] else "damaged"
        lines.append(line(sq, f"{name} ({vehicle(ev['offender_unit'])}) {verb} {victim}", ev["time"]))
    return lines


def _session_ids(raw_id) -> tuple[str, str]:
    """(decimal, hex) session id strings; empty when missing or not a number."""
    if raw_id is None:
        return "", ""
    try:
        return str(raw_id), hex(int(raw_id)).replace("0x", "")
    except (ValueError, TypeError):
        return str(raw_id), ""


def _zones(raw_zones: Any) -> Dict[str, Any]:
    """Capture zones with their whole record. Cap ownership stays in Spectra
    slot space (positive = slot "2", negative = slot "1"); readers compare the
    owning slot with `winner_team_slot`. The 3D viewer takes `center` and
    `radius` from here, having no mission file."""
    if not isinstance(raw_zones, dict):
        return {}
    return {
        letter: {"center": z.get("center"), "radius": z.get("radius"), "cap": z.get("cap", [])}
        for letter, z in raw_zones.items() if isinstance(z, dict)
    }


def _first_text(replay: Dict[str, Any], *keys: str) -> str:
    """The first of `keys` with a non-blank value, stripped."""
    for key in keys:
        value = str(replay.get(key) or "").strip()
        if value:
            return value
    return ""


def _team(index: int, squadron: str, winged: str, players: list, replay: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "team_index":      index,
        "clan_id":         "",
        "squadron":        squadron,
        "squadron_tagged": winged,
        "squadron_long":   "",
        "players":         players,
        **_team_points(replay, winged),
    }


def _store_match_logs(session_id_hex: str, chat_log: List[str], battle_log: List[str]) -> None:
    try:
        if session_id_hex:
            upsert_match_logs_sync(SQ_BATTLES_DB_PATH, session_id_hex, chat_log, battle_log)
    except Exception as e:
        logging.error(f"match_logs upsert failed for {session_id_hex}: {e}")


def _local_format(replay: Dict[str, Any]) -> Dict[str, Any]:
    winner_winged = str(replay.get("winner") or "")
    loser_winged = str(replay.get("loser") or "")
    winner, loser = _strip_wings(winner_winged), _strip_wings(loser_winged)
    teams = _Teams(replay.get("players", {}), winner_winged, loser_winged)

    chat_log = _chat_log(replay.get("chat", []), teams)
    raw_events = _decode_events(replay.get("events", {}))
    battle_log = _battle_log(_merged_events(raw_events), teams, winner, loser)

    raw_id = replay.get("_id")
    if raw_id is None:
        raw_id = replay.get("id")
    session_id_dec, session_id_hex = _session_ids(raw_id)
    start_ts = int(replay.get("start_ts") or 0)
    end_ts = int(replay.get("end_ts") or 0)
    duration = replay.get("duration")
    if duration is None:
        duration = max(0, end_ts - start_ts)
    raw_tickets = replay.get("tickets") or {}
    team_slot_names = {}
    if teams.winner_slot:
        team_slot_names[teams.winner_slot] = winner
    if teams.loser_slot:
        team_slot_names[teams.loser_slot] = loser

    _store_match_logs(session_id_hex, chat_log, battle_log)

    return {
        "winning_team_squadron": winner,
        "losing_team_squadron":  loser,
        "squadrons":        [loser, winner],
        "squadrons_tagged": [loser_winged, winner_winged],
        "session_id_dec":   session_id_dec,
        "session_id_hex":   session_id_hex,
        "timestamp":        end_ts,
        "start_ts":         start_ts,
        "end_ts":           end_ts,
        "map":              _first_text(replay, "mission_name", "level_path"),
        "mode":             _first_text(replay, "mission_mode", "difficulty"),
        "duration":         duration,
        # Gaijin's server region ("NA", "EU", "CIS", "SA"); "" on older replays.
        "cluster":          str(replay.get("cluster") or ""),
        "draw":             replay.get("draw", False),
        "teams": [
            _team(0, winner, winner_winged, teams.winner, replay),
            _team(1, loser, loser_winged, teams.loser, replay),
        ],
        "chat_log":    chat_log,
        "battle_log":  battle_log,
        "events":      raw_events,
        "entities":    replay.get("entities", []),
        "level_path":  replay.get("level_path"),
        "mission_path": replay.get("mission_path"),
        "difficulty":  replay.get("difficulty"),
        "type":        replay.get("type", ""),
        "zones":       _zones(replay.get("zones") or {}),
        "tickets":     raw_tickets if isinstance(raw_tickets, dict) else {},
        "winner_team_slot": teams.winner_slot,
        "team_slot_names":  team_slot_names,
    }


def transform_to_local_format(api_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Transform Spectra API response format to the local replay format used throughout the bot.

    Expects: {"completed": [<replay_dict>]}
    For WebSocket messages shaped as {"data": {...}, "type": "..."}, wrap first:
        transform_to_local_format({"completed": [msg["data"]]})
    """
    if not api_data or "completed" not in api_data or not api_data["completed"]:
        logging.error("Invalid API data structure")
        return None
    try:
        return _local_format(normalize_spectra_replay(api_data["completed"][0]))
    except Exception as e:
        logging.error(f"Failed to transform data: {e}")
        return None


# ---------------------------------------------------------------------------
# Outbox for replay batches.
#
# Each batch is appended as one JSON line to EXTERNAL_OUTBOX_PATH. The relay
# gateway tails that file and fans the envelopes out over its websocket.
# ---------------------------------------------------------------------------


EXTERNAL_OUTBOX_PATH.parent.mkdir(parents=True, exist_ok=True)

_outbox_lock: asyncio.Lock | None = None


def _get_outbox_lock() -> asyncio.Lock:
    global _outbox_lock
    if _outbox_lock is None:
        _outbox_lock = asyncio.Lock()
    return _outbox_lock


async def _append_envelope(envelope: dict[str, Any]) -> None:
    line = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
    async with _get_outbox_lock():
        async with aiofiles.open(EXTERNAL_OUTBOX_PATH, "a", encoding="utf-8") as handle:
            await handle.write(line + "\n")
    logger.info(
        "Bridge envelope queued",
        extra={"event_type": envelope.get("type"), "outbox_path": str(EXTERNAL_OUTBOX_PATH)},
    )


async def publish_replay_batch(replays: list[dict[str, Any]]) -> None:
    """Queue a replay batch for websocket delivery by the relay gateway."""
    if not replays:
        return
    await _append_envelope({
        "type": "spectra.replay_batch",
        "version": 1,
        "source": "srebot",
        "sent_at": time.time(),
        "payload": {"replays": replays},
    })
