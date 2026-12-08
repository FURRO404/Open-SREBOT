"""Autolog ingest: take replay batches from the websocket, save them, build each
game's scoreboard context, update the stats tables and queue the batch for
dispatch."""
import asyncio
import gzip
import json
import logging
import time as time_module
import traceback
from typing import Any, Dict, List, Optional

import aiofiles

from bot.autolog.dispatch import queue_batch_for_dispatch
from bot.autolog.post import get_points_diffs
from bot.autolog.store import (
    _replay_duration,
    ensure_squadrons_path,
    load_or_init_json,
    process_comps,
    process_match_summaries,
    process_stats,
    write_scoreboard_data_sync,
)
from bot.autolog.teams import record_session_wl, resolve_team_names, winner_squadron
from bot.config import STORE_RAW_REPLAY
from bot.services.health import record_game_processed, record_ws_message
from bot.services.stream import publish_replay_batch, transform_to_local_format
from bot.storage.files import (
    REPLAY_GZIP_LEVEL,
    raw_replay_data_path,
    replay_data_path,
    replay_session_dir,
)

# ============================================================================
# WEBSOCKET HANDLERS
# ============================================================================

async def handle_ws_replays(replays: list[dict]):
    """
    Process incoming WebSocket replay data.
    Called sequentially by ws_replay_listener's queue processor.
    No _is_running guard needed - queue ensures sequential processing.
    """
    try:
        await process_ws_replays(replays)
        await record_ws_message("sqb_autolog")
    except Exception as e:
        logging.error(f"Error in process_ws_replays: {e}")
        logging.error(traceback.format_exc())


async def process_ws_replays(replays: list[dict]):
    """
    Process replays received via WebSocket.
    Validates in-memory before writing to disk, uses file existence for dedup.
    """
    now_ts = int(time_module.time())

    # Load squadrons data
    squadrons_path = ensure_squadrons_path()
    squadrons_json = await load_or_init_json(squadrons_path, {})
    if not isinstance(squadrons_json, dict):
        squadrons_json = {}

    # Transform, validate in-memory, and save only valid replays
    validated_games = []
    forwarded_replays: list[dict[str, Any]] = []
    ingest_stats = {
        "input": len(replays),
        "non_sqb": 0,
        "transform_failed": 0,
        "missing_hex": 0,
        "duplicate": 0,
        "invalid_missing_teams": 0,
        "invalid_empty_players": 0,
        "invalid_empty_squadrons": 0,
        "invalid_missing_winner_loser": 0,
        "saved": 0,
    }
    for replay in replays:
        # Only process squadron battle games (new format may omit type since WS is SQB-specific)
        replay_type = replay.get("type")
        if replay_type is not None and replay_type != "sqb":
            ingest_stats["non_sqb"] += 1
            continue

        # Store the unmodified Spectra payload before transforming, so the raw
        # data can be pulled and re-processed later. Keyed off the raw _id (the
        # same value transform_to_local_format converts to the hex session id),
        # so it lands in the canonical replay dir even if the transform fails.
        if STORE_RAW_REPLAY:
            try:
                raw_id = replay.get("_id") if replay.get("_id") is not None else replay.get("id")
                raw_hex_id = hex(int(raw_id)).replace("0x", "") if raw_id is not None else ""
            except (ValueError, TypeError):
                raw_hex_id = ""
            if raw_hex_id:
                raw_path = raw_replay_data_path(raw_hex_id)
                if not raw_path.exists():
                    try:
                        raw_path.parent.mkdir(parents=True, exist_ok=True)
                        raw_bytes = json.dumps(replay, ensure_ascii=False).encode("utf-8")
                        compressed_raw = await asyncio.to_thread(gzip.compress, raw_bytes, REPLAY_GZIP_LEVEL)
                        async with aiofiles.open(raw_path, "wb") as f:
                            await f.write(compressed_raw)
                        logging.info(f"[WSS] Saved RAW {raw_hex_id} ({len(compressed_raw)} bytes compressed)")
                    except Exception as e:
                        logging.error(f"[WSS] Failed to save RAW replay {raw_hex_id}: {e}")

        # Transform to local format first - it handles _id -> hex conversion
        wrapped = {'completed': [replay]}
        local_data = transform_to_local_format(wrapped)
        if not local_data:
            ingest_stats["transform_failed"] += 1
            logging.warning("[WS] Failed to transform replay")
            continue

        hex_id = local_data.get("session_id_hex", "")
        if not hex_id:
            ingest_stats["missing_hex"] += 1
            continue

        # Skip if already processed
        replay_dir = replay_session_dir(hex_id)
        if replay_data_path(hex_id).exists():
            ingest_stats["duplicate"] += 1
            continue

        # Validate in-memory (fail fast - don't write invalid data to disk)
        teams = local_data.get("teams", [])
        squadrons = local_data.get("squadrons", [])
        winning_sq = local_data.get("winning_team_squadron", "")
        losing_sq = local_data.get("losing_team_squadron", "")

        if not teams or len(teams) < 2:
            ingest_stats["invalid_missing_teams"] += 1
            logging.warning(f"[WS] Invalid replay {hex_id}: Missing teams")
            continue
        if not all(team.get("players") for team in teams):
            ingest_stats["invalid_empty_players"] += 1
            logging.warning(f"[WS] Invalid replay {hex_id}: Teams have no players")
            continue
        if not squadrons or all(sq == "" for sq in squadrons):
            ingest_stats["invalid_empty_squadrons"] += 1
            logging.warning(f"[WS] Invalid replay {hex_id}: Empty squadron names")
            continue
        if not winning_sq or not losing_sq:
            ingest_stats["invalid_missing_winner_loser"] += 1
            logging.warning(f"[WS] Invalid replay {hex_id}: Missing winner/loser")
            continue

        # Replay is valid - save to disk
        replay_dir = replay_session_dir(hex_id)
        replay_dir.mkdir(parents=True, exist_ok=True)
        replay_file = replay_dir / "replay_data.json.gz"

        try:
            raw = json.dumps(local_data, ensure_ascii=False).encode("utf-8")
            compressed = await asyncio.to_thread(gzip.compress, raw, REPLAY_GZIP_LEVEL)
            async with aiofiles.open(replay_file, "wb") as f:
                await f.write(compressed)
            # The track-free copy every later stage reads. Written from the
            # dict already in memory, so it costs no extra parse.
            await asyncio.to_thread(write_scoreboard_data_sync, hex_id, local_data)
            ingest_stats["saved"] += 1
            logging.info(f"[WSS] Saved {hex_id} ({len(compressed)} bytes compressed)")
        except Exception as e:
            logging.error(f"[WSS] Failed to save replay {hex_id}: {e}")
            continue

        scoreboard_context = await build_scoreboard_context(
            hex_id,
            local_data,
            received_time=now_ts,
            end_time=int(replay.get("end_ts") or now_ts),
        )
        local_data["scoreboard_context"] = scoreboard_context

        forwarded_replays.append(local_data)
        validated_games.append({
            "sessionIdHex": hex_id,
            "endTime": int(replay.get("end_ts") or now_ts),
            "missionName": local_data.get("map", ""),
            "receivedTime": now_ts,
            "scoreboard_context": scoreboard_context,
        })

    logging.info("[WS] replay batch summary stats=%s", ingest_stats)

    if not validated_games:
        return

    # Record game count for health dashboard
    for _ in validated_games:
        record_game_processed()

    # Update comps/stats first so /comp and stats queries see new data immediately
    await process_comps(validated_games)
    await process_stats(validated_games)
    await process_match_summaries(validated_games)

    try:
        await publish_replay_batch(forwarded_replays)
    except Exception as e:
        logging.warning(f"[BRIDGE] Failed to forward replay batch: {e}")

    # Hand the Discord fan-out to the dispatch worker and return. The websocket
    # queue processor awaits this function, so anything left inline here stops
    # the bot from reading new replays off the socket. Sending scoreboards is by
    # far the slowest stage (measured 2026-09-01: 12m47s for 1733 targets), and
    # it needs nothing that later replays depend on.
    queue_batch_for_dispatch(validated_games, squadrons_json)


async def build_scoreboard_context(
    session_id: str,
    replay_data: dict[str, Any],
    *,
    received_time: Optional[int] = None,
    end_time: Optional[int] = None,
) -> dict[str, Any]:
    """Build the scoreboard payload once per session.

    The result is reused by the Discord renderer and queued into the external
    websocket bridge so client bots can render without reconstructing WL or point
    diff state from scratch.
    """
    teams: List[Dict[str, Any]] = list((replay_data.get("teams") or [])[:2])
    await resolve_team_names(teams)
    winner_tag = winner_squadron(replay_data, teams, replay_data.get("winning_team_squadron"))
    is_draw = bool(replay_data.get("draw", False))
    wl = await record_session_wl(teams, winner_tag, is_draw, session_id)

    points_diffs = await get_points_diffs(session_id, 0, "", {}, replay_data)

    match_details: Dict[str, Any] = {
        "utc_timestamp": int(end_time or replay_data.get("end_ts") or 0),
        "session_id": session_id,
        "duration": _replay_duration(replay_data),
        "cluster": str(replay_data.get("cluster") or ""),
    }
    if received_time is not None:
        match_details["received_unix"] = int(received_time)

    return {
        "match_details": match_details,
        "winner": winner_tag,
        "is_draw": is_draw,
        "wl": wl,
        "points_diffs": points_diffs,
    }
