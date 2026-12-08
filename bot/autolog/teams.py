"""The two teams of a stored replay: vehicle names, squadron names, the winner
and the session win/loss record. Shared by the ingest and the posting step."""
import asyncio
import logging
from typing import Any, Dict, List, Optional

from bot.services.stats import get_standings, record_draw, record_result
from bot.storage.clans import resolve_clans


def translate_vehicles(teams: List[dict], translate, *, internal_fallback: bool) -> None:
    """Set each player's display vehicle name (``vehicle_new``) in place.

    A player with no vehicle gets "DISCONNECTED" for both names. When the
    table has no name for a vehicle, `internal_fallback` keeps the internal
    name; otherwise the lookup's result (None) is stored as is.
    """
    for team in teams:
        for player in team.get("players", []):
            vehicle = player.get("vehicle")
            if not vehicle:
                player["vehicle"] = "DISCONNECTED"
                player["vehicle_new"] = "DISCONNECTED"
                continue
            name = translate.get_translate(f"{vehicle}")
            player["vehicle_new"] = name if (name or not internal_fallback) else vehicle


async def _resolve_team(team: dict) -> Optional[dict]:
    squadron = str(team.get("squadron") or "")
    tag = str(team.get("squadron_tagged") or "")
    if not squadron and not tag:
        return None
    found = await resolve_clans(shorts=[squadron] if squadron else [], tags=[tag] if tag else [])
    return found[0] if found else None


async def resolve_team_names(teams: List[dict]) -> None:
    """Add ``squadron_long`` and ``squadron_short`` to each team that resolves.

    Each team is resolved on its own: resolving both in one call can swap
    them when one matches on its short name and the other on its tag.
    """
    teams = [team for team in teams if team]
    for team, found in zip(teams, await asyncio.gather(*[_resolve_team(team) for team in teams])):
        if not found:
            continue
        if found.get("long_name") and found["long_name"] != "<unresolved>":
            team["squadron_long"] = found["long_name"]
        if found.get("short_name"):
            team["squadron_short"] = found["short_name"]


def team_squadrons(teams: List[dict]) -> List[str]:
    """The squadron names of the first two teams, without blanks and "UNKNOWN"."""
    names = [(team or {}).get("squadron") for team in teams[:2]]
    return [name for name in names if name and name.strip() and name.upper() != "UNKNOWN"]


def winner_squadron(replay_data: Dict[str, Any], teams: List[dict], winner: Optional[str]) -> Optional[str]:
    """`winner` when set, else the squadron of the team at the replay's winner index."""
    if winner:
        return winner
    index = replay_data.get("winner")
    if index in (0, 1) and len(teams) > index:
        return (teams[index] or {}).get("squadron")
    return None


async def record_session_wl(teams: List[dict], winner: Optional[str], is_draw: bool,
                            session_id: str) -> Dict[str, Dict[str, int]]:
    """Record the game in wl.db (once per session) and return both squadrons' standings."""
    squadrons = team_squadrons(teams)
    try:
        if is_draw and len(squadrons) >= 2:
            return await record_draw(squadrons, session_id)
        if winner and winner in squadrons and len(squadrons) >= 2:
            return await record_result(winner, squadrons, session_id)
    except Exception as e:
        logging.error(f"[W/L] recording {'draw' if is_draw else 'result'} failed ({session_id}): {e}")
    return get_standings(squadrons)
