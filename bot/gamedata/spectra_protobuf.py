"""Decode Spectra's Protobuf replay format into the dict shape the bot reads.

Spectra replaced ``zstd(msgpack(...))`` with ``zstd(Envelope)``, where Envelope
wraps a serialized ``wt.v1.Replay`` (the full battle) or ``wt.v1.LightReplay``
(the header alone). This module does two jobs:

1. Load the schema. The compiled ``FileDescriptorSet`` in ``schemas/v{N}/`` is
   read at import time and turned into message classes in memory, so there is
   no generated ``*_pb2.py`` to regenerate on every schema version. A new
   version means dropping ``replay.desc`` into a new directory.
2. Map the message onto the legacy dict. Every consumer downstream — SREBOT's
   SQLite, the transforms, the renderers, the replay viewer — was
   built against the old msgpack shape, which differs from the proto in name
   more than in substance: ``_id`` for ``id``, ``winner`` for ``winner_team``,
   ``events.kills`` for a top-level ``kills``, ``unit`` for ``unit_id``, and
   players keyed by uid rather than a list. Renaming here keeps all of that
   untouched.

What this module deliberately does NOT do is expand the delta-encoded channels
or divide by ``pos_quant``. ``spectra_replay_normalize`` owns that step for
every payload, whatever encoded it, and doing it twice would corrupt every
trajectory. The two exceptions are zones and tickets, whose legacy shape is
absolute ``[[t, v], ...]`` pairs rather than columns; the capture history is
newly delta encoded in the proto, so it is summed here. v2's ``shots`` is a
third: ``spectra_replay_normalize`` has no rule for that section, so its one
time channel is expanded here as well.

One mapping serves every schema version. Each version carries its own
descriptor, so a message says which schema wrote it, and ``_has`` asks the
message rather than a version number. See ``_has``, ``_award`` and
``_tickets``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

import zstandard as zstd
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from google.protobuf.message import DecodeError

SCHEMA_DIR = Path(__file__).resolve().parent / "schemas"
DEFAULT_SCHEMA_VERSION = 1
_MAX_OUTPUT_SIZE = 64 * 1024 * 1024
_MESSAGE_NAMES = ("Envelope", "Replay", "LightReplay")

_ZSTD_DECOMPRESSOR = zstd.ZstdDecompressor()
_CLASS_CACHE: dict[int, dict[str, Any]] = {}


class SpectraSchemaError(ValueError):
    """Raised when a Spectra Protobuf payload cannot be decoded."""


# ---------------------------------------------------------------------------
# Schema loading
# ---------------------------------------------------------------------------

def message_classes(version: int = DEFAULT_SCHEMA_VERSION) -> dict[str, Any]:
    """Return the ``{name: class}`` map for one schema version.

    Each version gets its own descriptor pool. Sharing one pool would make the
    second version fail to register: both files declare ``Envelope``.

    ``replay.desc`` is built from the published ``replay.proto`` with::

        protoc --proto_path=schemas/vN --descriptor_set_out=schemas/vN/replay.desc replay.proto
    """
    cached = _CLASS_CACHE.get(version)
    if cached is not None:
        return cached

    desc_path = SCHEMA_DIR / f"v{version}" / "replay.desc"
    if not desc_path.is_file():
        raise SpectraSchemaError(
            f"No Spectra schema bundled for version {version} (looked in {desc_path})"
        )

    file_set = descriptor_pb2.FileDescriptorSet()
    try:
        file_set.ParseFromString(desc_path.read_bytes())
    except DecodeError as exc:
        raise SpectraSchemaError(f"Spectra schema v{version} is not a FileDescriptorSet") from exc

    pool = descriptor_pool.DescriptorPool()
    for file_proto in file_set.file:
        pool.Add(file_proto)

    package = file_set.file[0].package if file_set.file else "wt.v1"
    classes = {
        name: message_factory.GetMessageClass(pool.FindMessageTypeByName(f"{package}.{name}"))
        for name in _MESSAGE_NAMES
    }
    _CLASS_CACHE[version] = classes
    return classes


def looks_like_envelope(payload: bytes) -> bool:
    """True when the decompressed bytes start like a serialized Envelope.

    Envelope field 1 is a varint, so the first byte is always ``0x08``. That
    collides with neither JSON (``{``, ``[``) nor a msgpack map or array header,
    which is what lets one decoder accept the old and the new format at once.
    """
    return bool(payload) and payload[0] == 0x08


# ---------------------------------------------------------------------------
# Envelope
# ---------------------------------------------------------------------------

def _decompress(raw: bytes) -> bytes:
    try:
        return _ZSTD_DECOMPRESSOR.decompress(raw, max_output_size=_MAX_OUTPUT_SIZE)
    except zstd.ZstdError:
        return raw


def decode_envelope(raw: bytes) -> tuple[int, str, Any]:
    """Return ``(schema_version, kind, message)`` for one zstd(Envelope) blob.

    ``raw`` may be compressed or plain. The body is decoded with the schema
    version the envelope names, never with the default: an old blob replayed
    from disk must decode with the schema that wrote it.
    """
    payload = _decompress(bytes(raw))
    envelope = message_classes(DEFAULT_SCHEMA_VERSION)["Envelope"]()
    try:
        envelope.ParseFromString(payload)
    except DecodeError as exc:
        raise SpectraSchemaError("Spectra payload is not a valid Envelope") from exc

    version = envelope.schema_version or DEFAULT_SCHEMA_VERSION
    kind = envelope.kind or "full"
    if kind not in ("full", "light"):
        raise SpectraSchemaError(f"Unknown Spectra Envelope kind {kind!r}")

    classes = message_classes(version)
    body = classes["LightReplay" if kind == "light" else "Replay"]()
    try:
        body.ParseFromString(envelope.body)
    except DecodeError as exc:
        raise SpectraSchemaError(f"Spectra Envelope body ({kind}) is not valid Protobuf") from exc
    return version, kind, body


def decode_replay_protobuf(raw: bytes) -> dict[str, Any]:
    """Decode one zstd(Envelope) blob into the legacy replay dict."""
    _version, kind, body = decode_envelope(raw)
    return envelope_to_legacy(body, kind)


def envelope_to_legacy(body: Any, kind: str) -> dict[str, Any]:
    """Map a decoded Replay or LightReplay onto the legacy dict shape."""
    if kind == "light":
        return _light_to_legacy(body)
    return _replay_to_legacy(body)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _put(out: dict[str, Any], key: str, value: Any) -> None:
    """Write a string field, dropping the empty value proto3 uses for unset.

    proto3 cannot tell an unset string from an empty one, and the legacy
    payloads simply left the key out, so an empty value is dropped here.
    """
    if value:
        out[key] = value


def _channel(values: Iterable[int]) -> list[int]:
    return list(values)


def _cumulative(values: Iterable[int]) -> list[int]:
    total = 0
    out: list[int] = []
    for value in values:
        total += value
        out.append(total)
    return out


def _pairs(times: Iterable[int], values: Iterable[int]) -> list[list[int]]:
    """Absolute ``[[t, v], ...]`` rows from two delta-encoded columns."""
    ts = _cumulative(times)
    vs = _cumulative(values)
    return [[ts[i], vs[i]] for i in range(min(len(ts), len(vs)))]


def _optional(message: Any, field: str) -> Any:
    """Return an explicitly-set optional field, or None when it is unset.

    An absent optional means "not reported", which is not the same as ``false``
    or ``0``, so it is left out of the dict rather than written as one.
    """
    if field not in message.DESCRIPTOR.fields_by_name:
        return None
    return getattr(message, field) if message.HasField(field) else None


def _has(message: Any, field: str) -> bool:
    """True when the schema of this message declares ``field``.

    Every version keeps its own descriptor, so the message itself says which
    schema wrote it. One mapping function then serves v1 and v2: a field the
    older schema never had is simply absent from its descriptor. The two
    breaking changes of v2, ``tickets`` and ``Award.award``, are branched on
    the same way, in ``_tickets`` and ``_award``.
    """
    return field in message.DESCRIPTOR.fields_by_name


def _put_named(out: dict[str, Any], key: str, message: Any, field: str) -> None:
    """Write a display name, when this schema has one and the game gave one."""
    if _has(message, field):
        _put(out, key, getattr(message, field))


# ---------------------------------------------------------------------------
# Header
# ---------------------------------------------------------------------------

def _team_slot(team: int) -> str:
    """Team number as the slot string the bot keys on. Empty on a draw."""
    return str(team) if team in (1, 2) else ""


def _units(units: Iterable[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for unit in units:
        row: dict[str, Any] = {
            # Legacy name. The bot feeds this straight to strip_model_prefix.
            "unit": unit.unit_id,
            "used": unit.used,
        }
        _put(row, "unit_name", unit.unit_name)
        _put(row, "unit_type", unit.unit_type)
        _put(row, "unit_class", unit.unit_class)
        _put(row, "unit_country", unit.unit_country)
        free = _optional(unit, "free")
        if free is not None:
            row["free"] = free
        out.append(row)
    return out


def _players(players: Iterable[Any]) -> dict[str, dict[str, Any]]:
    """Players as a dict keyed by uid, which is what every consumer reads."""
    out: dict[str, dict[str, Any]] = {}
    for player in players:
        uid = str(player.uid)
        row: dict[str, Any] = {
            "uid": uid,
            "pid": player.pid,
            "name": player.name,
            "tag": player.tag,
            "team": player.team,
            "country": player.country,
            "air_kills": player.air_kills,
            "ground_kills": player.ground_kills,
            "assists": player.assists,
            "deaths": player.deaths,
            "captures": player.captures,
            "score": player.score,
            "missile_evades": player.missile_evades,
            "shell_interceptions": player.shell_interceptions,
            "team_kills": player.team_kills,
            "units": _units(player.units),
        }
        if player.HasField("elo"):
            row["elo"] = {"start": player.elo.start, "end": player.elo.end}
        out[uid] = row
    return out


def _light_to_legacy(light: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "_id": light.id,
        "type": light.type,
        "mission_mode": light.mission_mode,
        "mission_name": light.mission_name,
        "start_ts": light.start_ts,
        "end_ts": light.end_ts,
        "duration": light.duration,
        "level_path": light.level_path,
        "mission_path": light.mission_path,
        "difficulty": light.difficulty,
        "cluster": light.cluster,
        "draw": light.draw,
        "winner_team": light.winner_team,
        "loser_team": light.loser_team,
        "status": light.status,
        "ttp": light.ttp,
        "delay": light.delay,
        "players": _players(light.players),
    }
    winner_tag = _optional(light, "winner_tag")
    if winner_tag is not None:
        out["winner_tag"] = winner_tag
    loser_tag = _optional(light, "loser_tag")
    if loser_tag is not None:
        out["loser_tag"] = loser_tag

    # ``winner`` and ``loser`` are read as two different things, which is why
    # the proto splits them into a team number and a tag. A squadron battle has
    # one squadron per team, and SREBOT sorts players into the two teams by
    # matching each player's tag against these; other modes have no such tag and
    # are keyed on the slot string instead.
    if light.type == "sqb":
        out["winner"] = winner_tag or ""
        out["loser"] = loser_tag or ""
    else:
        out["winner"] = _team_slot(light.winner_team)
        out["loser"] = _team_slot(light.loser_team)
    _put(out, "detail", light.detail)
    if light.clan_elo:
        out["clan_elo"] = [
            {"tag": entry.tag, "start": entry.start, "end": entry.end}
            for entry in light.clan_elo
        ]
    return out


# ---------------------------------------------------------------------------
# Heavy sections
# ---------------------------------------------------------------------------

def _kill(kill: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "offender_uid": kill.offender_uid,
        # Legacy names: the proto's *_unit_id, the payloads' *_unit.
        "offender_unit": kill.offender_unit_id,
        "offended_uid": kill.offended_uid,
        "offended_unit": kill.offended_unit_id,
        "used_weapon": kill.used_weapon_id,
        "crashed": kill.crashed,
        "time": kill.time,
    }
    _put_named(row, "offender_unit_name", kill, "offender_unit_name")
    _put_named(row, "offended_unit_name", kill, "offended_unit_name")
    _put_named(row, "used_weapon_name", kill, "used_weapon_name")
    # New in v2: the munition class, and why the vehicle died.
    _put_named(row, "weapon_type", kill, "weapon_type")
    if _has(kill, "death_reason_idx") and kill.death_reason_idx:
        # A zero index is the "the report does not say" value, and the field is
        # written even where nothing died, so all three are dropped with it.
        row["death_reason_idx"] = kill.death_reason_idx
        _put(row, "death_reason_id", kill.death_reason_id)
        _put(row, "death_reason_name", kill.death_reason_name)
    # Kill positions are absolute, not delta encoded, but still quantized.
    # spectra_replay_normalize divides them by pos_quant.
    if kill.offender_pos:
        row["offender_pos"] = list(kill.offender_pos)
    if kill.offended_pos:
        row["offended_pos"] = list(kill.offended_pos)
    return row


def _damage(damage: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "offender_uid": damage.offender_uid,
        "offender_unit": damage.offender_unit_id,
        "offended_uid": damage.offended_uid,
        "offended_unit": damage.offended_unit_id,
        "type": damage.type,
        "time": damage.time,
    }
    _put_named(row, "offender_unit_name", damage, "offender_unit_name")
    _put_named(row, "offended_unit_name", damage, "offended_unit_name")
    afire = _optional(damage, "afire")
    if afire is not None:
        row["afire"] = afire
    return row


def _interception(row: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "offender_uid": row.offender_uid,
        "offender_unit": row.offender_unit_id,
        "offended_uid": row.offended_uid,
        "used_weapon": row.used_weapon_id,
        "intercepted_weapon": row.intercepted_weapon_id,
        "time": row.time,
    }
    _put_named(out, "offender_unit_name", row, "offender_unit_name")
    _put_named(out, "used_weapon_name", row, "used_weapon_name")
    _put_named(out, "intercepted_weapon_name", row, "intercepted_weapon_name")
    return out


def _award(award: Any) -> dict[str, Any]:
    """One award row, under the legacy key ``award`` in both schemas.

    v1 carried a single ``award`` string. v2 splits it into an id, a display
    name and a streak step; the id is what the old string held, so it keeps the
    old key and nothing downstream has to change to read it.
    """
    row: dict[str, Any] = {"uid": award.uid, "time": award.time}
    if _has(award, "award_id"):
        row["award"] = award.award_id
        _put(row, "award_name", award.award_name)
        if award.stage:
            row["stage"] = award.stage
    else:
        row["award"] = award.award
    return row


def _damage_part(part: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"part_idx": part.part_idx, "part_id": part.part_id}
    _put(row, "part_name", part.part_name)
    return row


#: Hit flags the game reports only sometimes. Absent means "not reported",
#: which is why each is written only when the message carries it.
_HIT_OPTIONAL = (
    "speed", "travel_distance", "crit",
    "penetration", "cumulative_jet", "ricochet", "fire",
)


def _hit(hit: Any) -> dict[str, Any]:
    """One projectile impact. New in v2; the unit keys match ``_kill``."""
    row: dict[str, Any] = {
        "time": hit.time,
        "offender_uid": hit.offender_uid,
        "offender_unit": hit.offender_unit_id,
        "offended_uid": hit.offended_uid,
        "offended_unit": hit.offended_unit_id,
        "damaging": hit.damaging,
        "exploded": hit.exploded,
        "killed": hit.killed,
    }
    _put(row, "offender_unit_name", hit.offender_unit_name)
    _put(row, "offended_unit_name", hit.offended_unit_name)
    _put(row, "ammo_id", hit.ammo_id)
    _put(row, "ammo_name", hit.ammo_name)
    for field in _HIT_OPTIONAL:
        value = _optional(hit, field)
        if value is not None:
            row[field] = value
    if hit.damaged_parts:
        row["damaged_parts"] = [_damage_part(part) for part in hit.damaged_parts]
    return row


def _shot(shot: Any) -> dict[str, Any]:
    """One shot or burst. New in v2.

    ``round_t`` is the one delta channel of this section, and it is expanded
    here rather than left encoded: ``spectra_replay_normalize`` knows nothing
    about shots, so an encoded channel would reach consumers as milliseconds it
    is not. The deltas run from ``time``, so the first report is
    ``time + round_t[0]``.
    """
    row: dict[str, Any] = {
        "time": shot.time,
        "uid": shot.uid,
        # Legacy name: entities and projectiles call the id ``unit`` too.
        "unit": shot.unit_id,
        "type": shot.type,
        "mount": shot.mount,
        "rounds": shot.rounds,
        "rounds_left": shot.rounds_left,
    }
    _put(row, "unit_name", shot.unit_name)
    _put(row, "ammo_id", shot.ammo_id)
    _put(row, "ammo_name", shot.ammo_name)
    if shot.round_t:
        total = shot.time
        times: list[int] = []
        for delta in shot.round_t:
            total += delta
            times.append(total)
        row["round_t"] = times
    return row


def _events(replay: Any) -> dict[str, Any]:
    """The event buckets, grouped under the legacy ``events`` key.

    v2 adds ``hits`` and ``shots`` beside the four v1 buckets. Every consumer
    names the buckets it reads, so the two extra ones reach nobody that is not
    asking for them.
    """
    events: dict[str, Any] = {}
    if replay.kills:
        events["kills"] = [_kill(row) for row in replay.kills]
    if replay.damage:
        events["damage"] = [_damage(row) for row in replay.damage]
    if replay.awards:
        events["awards"] = [_award(row) for row in replay.awards]
    if replay.interceptions:
        events["interceptions"] = [_interception(row) for row in replay.interceptions]
    if _has(replay, "hits") and replay.hits:
        events["hits"] = [_hit(row) for row in replay.hits]
    if _has(replay, "shots") and replay.shots:
        events["shots"] = [_shot(row) for row in replay.shots]
    return events


#: Delta-encoded entity channels, left encoded for spectra_replay_normalize.
_ENTITY_CHANNELS = (
    "t", "x", "y", "z",
    "hull_yaw", "hull_pitch", "hull_roll",
    "view_t", "cam_yaw", "cam_pitch", "cam_roll", "aim_yaw", "aim_pitch",
    "turret_t",
)
_WEAPON_CHANNELS = ("turret_yaw", "turret_pitch", "gun_pitch")
_PROJECTILE_CHANNELS = ("t", "x", "y", "z", "yaw", "pitch", "roll")


def _weapon(weapon: Any) -> dict[str, Any]:
    """One gun's aiming, on the owning entity's turret_t axis.

    New in this schema: the old format carried no per-barrel aiming at all.
    ``mount`` is what separates two barrels of the same model, e.g. a coaxial
    from an AA machine gun.
    """
    row: dict[str, Any] = {"mount": weapon.mount, "gun_id": weapon.gun_id}
    _put(row, "gun_name", weapon.gun_name)
    for name in _WEAPON_CHANNELS:
        channel = _channel(getattr(weapon, name))
        if channel:
            row[name] = channel
    return row


def _entity(entity: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"uid": entity.uid, "unit": entity.unit_id}
    _put_named(row, "unit_name", entity, "unit_name")
    for name in _ENTITY_CHANNELS:
        channel = _channel(getattr(entity, name))
        if channel:
            row[name] = channel
    if entity.weapons:
        row["weapons"] = [_weapon(weapon) for weapon in entity.weapons]
    return row


def _projectile(projectile: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"uid": projectile.uid, "unit": projectile.unit_id}
    _put_named(row, "unit_name", projectile, "unit_name")
    _put(row, "type", projectile.type)
    # Both new: the old format left the munition of a bomb or rocket blank.
    _put(row, "weapon_id", projectile.weapon_id)
    _put(row, "weapon_name", projectile.weapon_name)
    for name in _PROJECTILE_CHANNELS:
        channel = _channel(getattr(projectile, name))
        if channel:
            row[name] = channel
    return row


def _zones(zones: Iterable[Any]) -> dict[str, dict[str, Any]]:
    """Zones keyed by letter, with the capture history as absolute pairs.

    cap_t/cap_v used to be absolute pairs and are now delta encoded like every
    other channel, so they are summed here into the ``cap`` rows the renderers
    and the replay viewer read.
    """
    out: dict[str, dict[str, Any]] = {}
    for zone in zones:
        label = zone.label or str(zone.icon_idx)
        out[label] = {
            "center": list(zone.center),
            "radius": zone.radius,
            "cap": _pairs(zone.cap_t, zone.cap_v),
        }
    return out


def _tickets(replay: Any) -> dict[str, list[list[int]]]:
    """Ticket history keyed by team slot, the shape every consumer reads.

    v1 held one ``Tickets`` message with a pair of columns per team. v2 holds a
    repeated ``TeamTickets``, one entry per team that has a history, so the
    team number comes from the entry rather than from the field name. Both are
    mapped onto the same ``{"1": [[t, v], ...]}`` dict.
    """
    out: dict[str, list[list[int]]] = {}
    tickets = replay.tickets
    if replay.DESCRIPTOR.fields_by_name["tickets"].is_repeated:
        for team in tickets:
            rows = _pairs(team.t, team.v)
            if rows:
                out[str(team.team)] = rows
        return out
    team1 = _pairs(tickets.team1_t, tickets.team1_v)
    if team1:
        out["1"] = team1
    team2 = _pairs(tickets.team2_t, tickets.team2_v)
    if team2:
        out["2"] = team2
    return out


def _map_info(map_info: Any) -> dict[str, Any]:
    """Map frame and sea level. New in v2.

    Kept under ``map_info`` and not ``map``: the bot already puts the map name
    under ``map`` in the models they build from a replay.
    """
    out: dict[str, Any] = {}
    for field in ("tank_coord0", "tank_coord1", "coord0", "coord1"):
        corner = list(getattr(map_info, field))
        if corner:
            out[field] = corner
    sea_level = _optional(map_info, "sea_level")
    if sea_level is not None:
        # Zero is a real sea level. Only an unset field means the level states none.
        out["sea_level"] = sea_level
    return out


def _replay_to_legacy(replay: Any) -> dict[str, Any]:
    out = _light_to_legacy(replay.light)
    # Divisors for the channels above: value / pos_quant = metres,
    # value / ang_quant = radians. spectra_replay_normalize applies them.
    out["pos_quant"] = replay.pos_quant
    out["ang_quant"] = replay.ang_quant

    if replay.chat:
        out["chat"] = [
            {"uid": line.uid, "type": line.type, "message": line.message, "time": line.time}
            for line in replay.chat
        ]
    events = _events(replay)
    if events:
        out["events"] = events
    if replay.entities:
        out["entities"] = [_entity(entity) for entity in replay.entities]
    if replay.projectiles:
        out["projectiles"] = [_projectile(row) for row in replay.projectiles]
    if replay.zones:
        out["zones"] = _zones(replay.zones)
    tickets = _tickets(replay)
    if tickets:
        out["tickets"] = tickets
    if _has(replay, "map"):
        map_info = _map_info(replay.map)
        if map_info:
            out["map_info"] = map_info
    return out


def _main() -> int:
    """Decode a raw zstd(Envelope) file and print the legacy dict as JSON.

    Use it to check a blob captured from Spectra against this adapter:

        python -m spectra_protobuf frame.bin
        python -m spectra_protobuf frame.bin --keys
    """
    import argparse
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", help="File holding one zstd(Envelope) blob.")
    parser.add_argument("--keys", action="store_true",
                        help="Print the top-level keys and section sizes only.")
    args = parser.parse_args()

    raw = Path(args.path).read_bytes()
    version, kind, body = decode_envelope(raw)
    game = envelope_to_legacy(body, kind)
    if args.keys:
        print(f"schema_version={version} kind={kind}")
        for key, value in sorted(game.items()):
            size = len(value) if isinstance(value, (list, dict)) else value
            print(f"  {key}: {size}")
    else:
        print(json.dumps(game, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
