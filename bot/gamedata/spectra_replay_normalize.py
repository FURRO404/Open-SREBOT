"""Compatibility normalizers for Spectra replay payload schema changes."""
from __future__ import annotations

from copy import deepcopy
from typing import Any

#: Divisor for quantized positions in payloads written before Spectra sent one
#: of its own. The Protobuf format states it per replay, in ``pos_quant``.
POSITION_SCALE = 16.0
MODEL_PREFIXES = ("tankModels/", "airModels/", "aircrafts/")

# Spectra's "sqb" export renames the hull attitude streams. Legacy consumers
# read the unprefixed names, so alias them across (non-destructively - the
# ``hull_*`` originals are left in place).
HULL_ANGLE_ALIASES = {"hull_yaw": "yaw", "hull_pitch": "pitch", "hull_roll": "roll"}
# Camera and gun-aim streams. These ride ``view_t``, a *separate* time axis from
# the position axis ``t`` - denser than it on aircraft, sparser on ground
# vehicles - so they cannot be resampled onto ``t`` without either dropping
# samples or fabricating positions. They are grouped under ``view`` and left on
# their own axis for consumers to merge at sample time.
VIEW_ANGLE_STREAMS = ("cam_yaw", "cam_pitch", "cam_roll", "aim_yaw", "aim_pitch")


def strip_model_prefix(unit: Any) -> str:
    """Return a bare, lowercased unit CDK from either ``foo`` or ``tankModels/foo``.

    Spectra is inconsistent about prefix casing across replays (observed both
    ``tankModels/`` and ``tankmodels/`` on the wire), so the match is
    case-insensitive.

    The result is casefolded because Spectra is dropping the lowercasing it used
    to do on internal unit names, leaving it to consumers. Every store
    downstream was built against names that had already been lowered and is
    case-sensitive: the ``UNIQUE (UID, session_id, vehicle_internal)`` keys and
    ``GROUP BY vehicle_internal`` aggregates in SREBOT's SQLite,
    and the lowercase ``ICONS/VEHICLES/*.png`` files. A mixed-case name would
    not error anywhere — it would quietly split one vehicle into two, forever.

    This is the single choke point every unit name in a replay passes through,
    so casefolding here keeps that promise for all of them at once.
    """
    value = str(unit or "").strip().lower()
    for prefix in MODEL_PREFIXES:
        if value.startswith(prefix.lower()):
            return value[len(prefix):]
    return value


def _model_path(unit: Any) -> str:
    """Return the full ``tankModels/foo`` path, or "" when there is no prefix.

    The prefix is echoed back exactly as Spectra sent it — its casing has always
    varied and every consumer already matches it case-insensitively — but the
    name after it is casefolded for the same reason as in
    :func:`strip_model_prefix`.
    """
    value = str(unit or "").strip()
    lowered = value.lower()
    for prefix in MODEL_PREFIXES:
        if lowered.startswith(prefix.lower()):
            return value[:len(prefix)] + lowered[len(prefix):]
    return ""


def _as_number(value: Any) -> float | int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _cumulative(values: Any, *, scale: float = 1.0) -> list[float | int]:
    if not isinstance(values, list):
        return []
    total: float | int = 0
    out: list[float | int] = []
    for value in values:
        num = _as_number(value)
        if num is None:
            continue
        total += num
        out.append(total / scale if scale != 1.0 else total)
    return out


def _position_scale(replay: dict[str, Any]) -> float:
    """Return the payload's own position divisor, or the historical 16."""
    quant = _as_number(replay.get("pos_quant"))
    return float(quant) if quant and quant > 0 else POSITION_SCALE


def _entity_path_from_columns(
    entity: dict[str, Any], scale: float = POSITION_SCALE
) -> list[list[float | int]]:
    ts = _cumulative(entity.get("t"))
    xs = _cumulative(entity.get("x"), scale=scale)
    ys = _cumulative(entity.get("y"), scale=scale)
    zs = _cumulative(entity.get("z"), scale=scale)
    count = min(len(ts), len(xs), len(ys), len(zs))
    return [[ts[i], xs[i], ys[i], zs[i]] for i in range(count)]


def _alias_hull_angles(entity: dict[str, Any]) -> None:
    """Expose sqb's ``hull_yaw``/``hull_pitch``/``hull_roll`` under legacy names.

    The values are left delta-encoded, matching what consumers already expect
    from ``yaw``/``pitch``/``roll`` (fixed-point radians * 256, accumulated at
    read time). An existing unprefixed key always wins, so a payload carrying
    both is never clobbered.
    """
    for source, dest in HULL_ANGLE_ALIASES.items():
        stream = entity.get(source)
        if isinstance(stream, list) and stream and not entity.get(dest):
            entity[dest] = stream


def _view_track(entity: dict[str, Any]) -> dict[str, Any] | None:
    """Group the camera/aim streams under ``view``, on their own expanded axis.

    ``view_t`` is expanded to absolute milliseconds (like ``t``); the angle
    streams stay delta-encoded (like ``yaw``). Returns None when the payload
    carries no view axis, i.e. every source other than sqb.
    """
    view_t = _cumulative(entity.get("view_t"))
    if not view_t:
        return None
    view: dict[str, Any] = {"t": view_t}
    for key in VIEW_ANGLE_STREAMS:
        stream = entity.get(key)
        if isinstance(stream, list) and stream:
            view[key] = stream
    # A bare time axis with no angles on it is not worth emitting.
    return view if len(view) > 1 else None


def _normalize_entities(entities: Any, scale: float = POSITION_SCALE) -> Any:
    if not isinstance(entities, list):
        return entities

    out: list[Any] = []
    for entity in entities:
        if not isinstance(entity, dict):
            out.append(entity)
            continue
        normalized = dict(entity)
        model = _model_path(normalized.get("unit"))
        if model:
            normalized["model_path"] = model
        # Unconditional, not just when a prefix was found: an already-bare name
        # still has to be casefolded now that Spectra no longer lowers it.
        if normalized.get("unit"):
            normalized["unit"] = strip_model_prefix(normalized["unit"])
        if not isinstance(normalized.get("path"), list):
            path = _entity_path_from_columns(normalized, scale)
            if path:
                normalized["path"] = path
        _alias_hull_angles(normalized)
        view = _view_track(normalized)
        if view:
            normalized["view"] = view
        out.append(normalized)
    return out


def _normalize_projectiles(projectiles: Any, scale: float = POSITION_SCALE) -> Any:
    """Expand projectile delta columns the same way entities' are.

    sqb moved projectiles out of ``entities`` into their own top-level list,
    using the identical compact encoding. Expanding them here keeps a field
    named ``x`` from meaning "deltas" in one place and "metres" in another.
    """
    if not isinstance(projectiles, list):
        return projectiles

    out: list[Any] = []
    for projectile in projectiles:
        if not isinstance(projectile, dict):
            out.append(projectile)
            continue
        normalized = dict(projectile)
        model = _model_path(normalized.get("unit"))
        if model:
            normalized["model_path"] = model
        if normalized.get("unit"):
            normalized["unit"] = strip_model_prefix(normalized["unit"])
        if not isinstance(normalized.get("path"), list):
            path = _entity_path_from_columns(normalized, scale)
            if path:
                normalized["path"] = path
        out.append(normalized)
    return out


#: The values a consumer accepts in an entity's ``weapon`` field. A projectile
#: whose ``type`` is anything else is left out rather than guessed at.
WEAPON_KINDS = ("rocket", "bomb", "torpedo")


def _projectiles_as_weapon_entities(projectiles: Any) -> list[dict[str, Any]]:
    """Reshape already-expanded projectiles back into legacy weapon entities.

    Before sqb, a missile/bomb/torpedo track lived in ``entities`` with a
    ``weapon`` field set, and consumers still read that shape. A projectile's
    own ``uid`` is the *launching* vehicle's uid, repeated for every shot that
    vehicle fires, so it cannot serve as the weapon's uid: a synthetic one is
    made here per shot, and the launcher's uid moves to ``owner``.

    The missile's identity is in ``weapon_id`` (``us_aim7p_sparrow``), while
    ``unit`` holds the aircraft that fired it, so ``weapon_id`` becomes the
    entity's ``unit`` - that is the name a model and a display name resolve
    against. ``yaw``/``pitch``/``roll`` stay delta-encoded, as they are on a
    vehicle entity.
    """
    if not isinstance(projectiles, list):
        return []
    out: list[dict[str, Any]] = []
    for index, projectile in enumerate(projectiles):
        if not isinstance(projectile, dict):
            continue
        kind = projectile.get("type")
        if kind not in WEAPON_KINDS:
            continue
        path = projectile.get("path")
        if not isinstance(path, list) or not path:
            continue
        shooter_uid = projectile.get("uid")
        weapon_unit = projectile.get("weapon_id") or projectile.get("unit")
        out.append(
            {
                "uid": f"weapon-{shooter_uid}-{index}",
                "unit": strip_model_prefix(weapon_unit) if weapon_unit else weapon_unit,
                "path": path,
                "yaw": projectile.get("yaw"),
                "pitch": projectile.get("pitch"),
                "roll": projectile.get("roll"),
                "weapon": kind,
                "owner": str(shooter_uid) if shooter_uid is not None else None,
            }
        )
    return out


def _looks_like_ticket_delta_columns(series: Any) -> bool:
    if not (
        isinstance(series, list)
        and len(series) == 2
        and isinstance(series[0], list)
        and isinstance(series[1], list)
        and len(series[0]) == len(series[1])
    ):
        return False
    # Avoid transposing an ambiguous two-row legacy timeline.
    return len(series[0]) > 2


def _normalize_ticket_series(series: Any) -> Any:
    if not _looks_like_ticket_delta_columns(series):
        return series
    ts = _cumulative(series[0])
    vs = _cumulative(series[1])
    return [[ts[i], vs[i]] for i in range(min(len(ts), len(vs)))]


def _normalize_tickets(tickets: Any) -> Any:
    if not isinstance(tickets, dict):
        return tickets
    return {str(slot): _normalize_ticket_series(series) for slot, series in tickets.items()}


def _normalize_event_units(events: Any, scale: float = POSITION_SCALE) -> Any:
    """Strip the model prefix off every unit name an event names, scale positions.

    ``hits`` (schema v2) names the two vehicles with the same keys as ``kills``
    and carries no position, so it joins the same loop. ``shots`` names one
    vehicle under ``unit``, as entities do, and is handled after it.
    """
    if not isinstance(events, dict):
        return events
    normalized = dict(events)
    for bucket in ("kills", "damage", "hits"):
        rows = normalized.get(bucket)
        if not isinstance(rows, list):
            continue
        out_rows: list[Any] = []
        for event in rows:
            if not isinstance(event, dict):
                out_rows.append(event)
                continue
            item = dict(event)
            for field in ("offender_unit", "offended_unit"):
                model = _model_path(item.get(field))
                if model:
                    item[f"{field}_model_path"] = model
                if item.get(field):
                    item[field] = strip_model_prefix(item[field])
            for field in ("offender_pos", "offended_pos"):
                pos = item.get(field)
                if isinstance(pos, list) and len(pos) >= 3:
                    nums = [_as_number(v) for v in pos[:3]]
                    if all(v is not None for v in nums):
                        item[field] = [v / scale for v in nums]  # type: ignore[operator]
            out_rows.append(item)
        normalized[bucket] = out_rows

    shots = normalized.get("shots")
    if isinstance(shots, list):
        out_shots: list[Any] = []
        for shot in shots:
            if not isinstance(shot, dict):
                out_shots.append(shot)
                continue
            item = dict(shot)
            model = _model_path(item.get("unit"))
            if model:
                item["model_path"] = model
            if item.get("unit"):
                item["unit"] = strip_model_prefix(item["unit"])
            out_shots.append(item)
        normalized["shots"] = out_shots
    return normalized


def normalize_spectra_replay(replay: dict[str, Any]) -> dict[str, Any]:
    """Return a replay compatible with legacy bot consumers.

    Spectra v3 sends entity paths and tickets as delta columns. The bot still
    consumes absolute row timelines, so this expands the compact representation
    while leaving already-legacy payloads unchanged.

    The ``sqb`` export additionally renames hull attitude to ``hull_*``, adds
    camera/gun-aim streams on a second time axis (``view_t``), and splits
    projectiles into their own top-level list; all three are handled here so
    consumers see one shape regardless of which export produced the payload.
    A projectile is also copied back into ``entities`` as a weapon entity, the
    shape it had before sqb moved it out. The top-level list stays as well, so
    a consumer that reads either one gets the same shots.
    """
    normalized = dict(replay)
    scale = _position_scale(normalized)
    if "entities" in normalized:
        normalized["entities"] = _normalize_entities(normalized.get("entities"), scale)
    if "projectiles" in normalized:
        normalized["projectiles"] = _normalize_projectiles(normalized.get("projectiles"), scale)
        weapons = _projectiles_as_weapon_entities(normalized["projectiles"])
        if weapons:
            normalized["entities"] = [*(normalized.get("entities") or []), *weapons]
    if "tickets" in normalized:
        normalized["tickets"] = _normalize_tickets(normalized.get("tickets"))
    if isinstance(normalized.get("events"), dict):
        normalized["events"] = _normalize_event_units(normalized.get("events"), scale)
    if isinstance(normalized.get("players"), dict):
        players = deepcopy(normalized["players"])
        for player in players.values():
            if not isinstance(player, dict):
                continue
            for unit in player.get("units") or []:
                if isinstance(unit, dict) and unit.get("unit"):
                    unit["unit"] = strip_model_prefix(unit.get("unit"))
        normalized["players"] = players
    return normalized
