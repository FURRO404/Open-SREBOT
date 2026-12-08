#!/usr/bin/env python3
"""
Build a catalog of every War Thunder level/map with its localized names.

Usage: python scripts/build_level_catalog.py [-o OUT] [--datamine DIR]

OUT defaults to level_catalog.json in $SREBOT_GAMEDATA_DIR (else gamedata/).
The website reads it to find the map art for a match.

Replays identify a battle by three fields:

    level_path    "levels/avg_arctic.bin"
    mission_path  "gamedata/missions/cta/tanks/arctic/arctic_02_dom.blk"
    mission_name  "Arctic"

`mission_name` as Spectra reports it is really the *location* name - the
`location/<level_stem>` localization key - not the mission's own name. Those
are different strings: `avg_arctic` is "Arctic", while the mission running on
it (`arctic_02_dom`) is "Arctic. Polar Base". This catalog carries both, in
every language the game ships.

Display names live only in `names` - there is no separate English `name` field,
since it was always just `names["English"]`.

Output shape:
{
  "levels": {
    "<level_stem>": {
      "level_path": "levels/<stem>.bin",
      "names": {"English": "Arctic", "Russian": "Арктика", ...},
      "name_key": "location/<stem>",
      "name_exact": true,
      "level_def": {"present": true, "map_coords": {...}, "water_level": ...,
                    "custom_level_tank_map": ..., "custom_level_map": ...},
      "mission_counts": {"tanks": 12, "total": 12},
      "missions": {
        "<branch>": {
          "<mission_stem>": {
            "mission_path": "gamedata/missions/.../<file>.blk",
            "names": {"English": "[Domination] Arctic. Polar Base", ...},
            "loc_keys": [...],
            "type": "domination",
            "postfix": "_Dom",
            "environment": "Day",
            "allowed_unit_types": {...},
            "use_alternative_map_coord": false,
            "difficulties": ["realistic", "hardcore"],
            "capture_areas": [{"name", "type", "x", "z", "radius"}, ...],
            "battle_areas":  [{"name", "type", "x", "z", "radius"}, ...]
          }
        }
      }
    }
  },
  "by_mission_path": {"<mission_path>": "<level_stem>"},
  "by_name": {"<English location name>": ["<level_stem>", ...]},
  "by_localized_name": {"<name in any language>": ["<level_stem>", ...]}
}
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from pathlib import Path
from typing import Any

REPO_DIR = Path(__file__).resolve().parents[1]
GAMEDATA_DIR = Path(os.environ.get("SREBOT_GAMEDATA_DIR", "").strip() or REPO_DIR / "gamedata")

# A clone of War-Thunder-Datamine (--datamine, $WT_DATAMINE_DIR, or next to
# the repo or the game data directory).
DATAMINE_CANDIDATES = [
    *([Path(os.environ["WT_DATAMINE_DIR"])] if os.environ.get("WT_DATAMINE_DIR") else []),
    REPO_DIR / "War-Thunder-Datamine",
    REPO_DIR.parent / "War-Thunder-Datamine",
    GAMEDATA_DIR.parent / "War-Thunder-Datamine",
]

DEFAULT_OUT = GAMEDATA_DIR / "level_catalog.json"

# Columns in the lang CSVs that aren't languages.
NON_LANG_COLUMNS = {"<ID|readonly|noverify>", "<Comments>", "<max_chars>"}


def find_datamine() -> Path:
    for cand in DATAMINE_CANDIDATES:
        if (cand / "lang.vromfs.bin_u" / "lang").is_dir():
            return cand
    sys.exit(
        "War-Thunder-Datamine not found. Looked in:\n  "
        + "\n  ".join(str(c) for c in DATAMINE_CANDIDATES)
    )


def load_localization(lang_dir: Path) -> dict[str, dict[str, str]]:
    """Load every lang CSV into {loc_id: {language: text}}.

    Later files win on duplicate IDs, matching how the game merges them.
    """
    table: dict[str, dict[str, str]] = {}
    for csv_path in sorted(lang_dir.glob("*.csv")):
        try:
            with csv_path.open(newline="", encoding="utf-8") as f:
                reader = csv.reader(f, delimiter=";", quotechar='"')
                header = next(reader, None)
                if not header:
                    continue
                # Map column index -> language name, skipping ID/meta columns.
                langs = {
                    i: col.strip("<>")
                    for i, col in enumerate(header)
                    if i > 0 and col not in NON_LANG_COLUMNS
                }
                for row in reader:
                    if not row or not row[0]:
                        continue
                    entry = {
                        lang: row[i].strip()
                        for i, lang in langs.items()
                        if i < len(row) and row[i].strip()
                    }
                    if entry:
                        table[row[0]] = entry
        except (OSError, UnicodeDecodeError, csv.Error) as e:
            print(f"  ! skipped {csv_path.name}: {e}", file=sys.stderr)
    return table


def resolve_loc(loc_spec: str, table: dict[str, dict[str, str]]) -> dict[str, str]:
    """Resolve a locName spec into {language: text}.

    A spec is one or more localization IDs joined by `;` whose resolved values
    are concatenated (e.g. `missions/_Dom;missions/arctic_02`). IDs appear both
    fully qualified and bare, so a bare ID is retried under `missions/`.
    """
    parts = [p.strip() for p in str(loc_spec or "").split(";") if p.strip()]
    if not parts:
        return {}

    resolved: list[dict[str, str]] = []
    for part in parts:
        entry = table.get(part) or table.get(f"missions/{part}")
        # Unresolvable IDs are dropped rather than leaked as raw keys into names.
        if entry:
            resolved.append(entry)
    if not resolved:
        return {}

    # Union of languages across parts; fall back to English per part so a
    # partially-translated name still reads correctly instead of losing a word.
    languages: set[str] = set()
    for entry in resolved:
        languages.update(entry)

    out: dict[str, str] = {}
    for lang in languages:
        chunks = [e.get(lang) or e.get("English", "") for e in resolved]
        text = " ".join(c for c in chunks if c).strip()
        if text:
            out[lang] = text
    return out


def level_stem(level_path: str) -> str:
    return Path(str(level_path or "").replace("\\", "/")).stem


# Level file stems and localization keys don't line up one-to-one: the same map
# appears as `rheinland` and `avg_rheinland`, seasonal re-skins add a suffix
# (`avg_poland_snow`), and naval/heli maps are named under `<core>/name` instead
# of `location/<core>`. Normalizing both sides to a bare core lets a stem find
# its name whichever convention it happens to follow.
LEVEL_PREFIXES = ("avg_", "air_", "avn_", "hvg_", "avt_")
LEVEL_SUFFIXES = ("_snow", "_winter", "_night", "_ec", "_rework", "_strait", "_large")


def name_core(stem: str) -> str:
    for prefix in LEVEL_PREFIXES:
        if stem.startswith(prefix):
            stem = stem[len(prefix):]
            break
    for suffix in LEVEL_SUFFIXES:
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    return stem


def build_name_index(
    table: dict[str, dict[str, str]]
) -> dict[str, list[str]]:
    """Index every map-name localization key by its normalized core.

    `location/` keys are listed first so they win over the `<x>/name` form when
    a core has both.
    """
    index: dict[str, list[str]] = {}
    for key in table:
        if key.startswith("location/"):
            core = name_core(key[len("location/"):])
            index.setdefault(core, []).insert(0, key)
        elif key.endswith("/name") and "/" not in key[: -len("/name")]:
            core = name_core(key[: -len("/name")])
            index.setdefault(core, []).append(key)
    return index


def resolve_level_name(
    stem: str, table: dict[str, dict[str, str]], index: dict[str, list[str]]
) -> tuple[str, dict[str, str], bool]:
    """Find a level's localized names.

    Returns `(loc_key, {language: text}, exact)` where `exact` is False when the
    name came from a normalized-core fallback rather than the stem's own key -
    a seasonal variant borrowing the base map's name, for instance.
    """
    for key in (f"location/{stem}", f"{stem}/name"):
        if key in table:
            return key, table[key], True
    for key in index.get(name_core(stem), []):
        return key, table[key], False
    return "", {}, False


def read_level_def(path: Path) -> dict[str, Any]:
    """Pull the coordinate/water fields the viewer needs out of a level .blkx."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    coord_keys = (
        "mapCoord0", "mapCoord1",
        "tankMapCoord0", "tankMapCoord1",
        "aiTanksMapCoord0", "aiTanksMapCoord1",
    )
    return {
        "map_coords": {k: data[k] for k in coord_keys if k in data},
        "water_level": data.get("water_level"),
        "average_ground_level": data.get("average_ground_level"),
        "custom_level_tank_map": data.get("customLevelTankMap"),
        "custom_level_map": data.get("customLevelMap"),
    }


def mission_game_path(blkx_path: Path, missions_root: Path) -> str:
    """Convert an on-disk .blkx path to the `gamedata/...blk` form replays use."""
    # The path under mis.vromfs.bin_u already starts with `gamedata/`, which is
    # exactly the prefix replays use - only the extension differs.
    rel = blkx_path.relative_to(missions_root).as_posix()
    if rel.endswith(".blkx"):
        rel = rel[:-1]  # .blkx -> .blk
    return rel


def mission_branch(mission_path: str) -> str:
    """The `cta/<branch>` segment a mission lives under (tanks, planes, ...)."""
    parts = mission_path.split("/")
    if "cta" in parts:
        i = parts.index("cta")
        if i + 1 < len(parts) - 1:  # must still leave a filename after it
            return parts[i + 1]
    return "other"


# --- capture / battle areas -------------------------------------------------
#
# A mission rarely declares its areas inline: it pulls them in through
# `imports.import_record[].file`, which chain several levels deep (a mission
# imports its mainareas, which import battleareas, ...). Areas therefore have
# to be gathered by walking that import graph, and each one stores its position
# as a 4-row `tm` matrix - row 3 is the translation (center), rows 0 and 2 the
# basis vectors whose length gives the radius.


def import_paths(mission_def: dict) -> list[str]:
    imports = mission_def.get("imports")
    if not isinstance(imports, dict):
        return []
    record = imports.get("import_record")
    records = record if isinstance(record, list) else [record]
    return [
        r["file"]
        for r in records
        if isinstance(r, dict) and isinstance(r.get("file"), str) and r["file"].strip()
    ]


def resolve_import(rel: str, missions_root: Path) -> Path | None:
    """Map an import's `gamedata/...blk` reference onto a file on disk."""
    # Imports are written `gameData/...` but the tree on disk is `gamedata/`,
    # and the datamine is all-lowercase, so fold case to match on a
    # case-sensitive filesystem.
    norm = str(rel or "").strip().replace("\\", "/").lstrip("/").lower()
    if not norm:
        return None
    raw = missions_root / norm
    # The datamine ships .blkx (JSON) alongside the .blk the mission names.
    for cand in (raw.with_suffix(".blkx"), raw):
        if cand.exists():
            return cand
    return None


def collect_areas(
    root: Path, missions_root: Path, cache: dict[Path, Any]
) -> dict[str, dict]:
    """Gather every named area reachable from a mission via its import graph."""
    areas: dict[str, dict] = {}
    queue = [root]
    seen: set[Path] = set()

    while queue:
        cur = queue.pop(0).resolve()
        if cur in seen:
            continue
        seen.add(cur)

        if cur not in cache:
            try:
                cache[cur] = json.loads(cur.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                cache[cur] = None
        node = cache[cur]
        if not isinstance(node, dict):
            continue

        found = node.get("areas")
        if isinstance(found, dict):
            for name, area in found.items():
                # First definition wins: the importing file overrides its imports.
                if isinstance(name, str) and isinstance(area, dict) and name not in areas:
                    areas[name] = area

        for rel in import_paths(node):
            p = resolve_import(rel, missions_root)
            if p is not None:
                queue.append(p)

    return areas


def radius_from_tm(tm: list) -> float:
    try:
        ax, az = float(tm[0][0]), float(tm[0][2])
        bx, bz = float(tm[2][0]), float(tm[2][2])
        return max((ax * ax + az * az) ** 0.5, (bx * bx + bz * bz) ** 0.5)
    except (TypeError, ValueError, IndexError):
        return 0.0


def area_shape(name: str, area: dict) -> dict | None:
    tm = area.get("tm")
    if not isinstance(tm, list) or len(tm) < 4 or not isinstance(tm[3], list):
        return None
    try:
        cx, cz = float(tm[3][0]), float(tm[3][2])
    except (TypeError, ValueError, IndexError):
        return None
    return {
        "name": name,
        "type": str(area.get("type", "")),
        "x": cx,
        "z": cz,
        "radius": radius_from_tm(tm),
    }


def capture_prefixes(mission_type: str, postfix: str) -> list[str]:
    """Zone-name prefixes for a mission's mode.

    `type` alone is not enough: every Rheinland Conquest is `type: domination`
    with `postfix: _Conq1`, so the postfix has to be consulted first or those
    missions pick up the wrong zone family.
    """
    m = f"{postfix or ''} {mission_type or ''}".lower()
    if "conq" in m:
        return ["conq_capture_area_"]
    if "dom" in m:
        return ["dom_capture_area_"]
    if "bttl" in m or "battle" in m:
        return ["bttl_t1_capture_area_", "bttl_t2_capture_area_"]
    return ["capture_area_"]


def capture_sort(name: str) -> tuple[int, str]:
    digits = "".join(c for c in name if c.isdigit())
    return (int(digits) if digits else 999, name)


# Zones are authored once per difficulty; the game picks one. Arcade geometry is
# what the replay's `zones` block reports even for realistic battles, so it wins.
DIFFICULTY_SUFFIXES = ["_arcade", "_realistic", "_hardcore", "_simulator", ""]


def pick_capture_areas(
    areas: dict[str, dict], mission_type: str, postfix: str
) -> list[dict]:
    prefixes = capture_prefixes(mission_type, postfix)
    names = [
        n
        for n, a in areas.items()
        if isinstance(a, dict)
        and "capture_area" in n.lower()
        and not n.lower().startswith("briefing_")
        and any(n.lower().startswith(p) for p in prefixes)
    ]
    if not names:
        # Modes outside the tank Dom/Conq/Battle set name their zones freely -
        # take anything that is a capture area rather than reporting none.
        names = [
            n
            for n, a in areas.items()
            if isinstance(a, dict)
            and "capture_area" in n.lower()
            and not n.lower().startswith("briefing_")
        ]

    # Collapse the per-difficulty variants of each zone down to one.
    groups: dict[str, dict[str, str]] = {}
    for name in names:
        lname = name.lower()
        base, suffix = lname, ""
        for sfx in DIFFICULTY_SUFFIXES[:-1]:
            if lname.endswith(sfx):
                base, suffix = lname[: -len(sfx)], sfx
                break
        groups.setdefault(base, {})[suffix] = name

    out: list[dict] = []
    for base in sorted(groups, key=capture_sort):
        for sfx in DIFFICULTY_SUFFIXES:
            if sfx in groups[base]:
                shape = area_shape(groups[base][sfx], areas[groups[base][sfx]])
                if shape:
                    out.append(shape)
                break
    return out


def pick_battle_areas(areas: dict[str, dict]) -> list[dict]:
    out = [
        shape
        for n, a in areas.items()
        if isinstance(a, dict)
        and "battle_area" in n.lower()
        and not n.lower().startswith("briefing_")
        and (shape := area_shape(n, a))
    ]
    out.sort(key=lambda x: x["name"])
    return out


def is_fragment(stem: str) -> bool:
    """True for mission fragments - reusable chunks, not playable missions.

    These carry a boilerplate `level:` that is frequently wrong: every
    `*_part.blk` under `planes/arcade/aconq/air_israel/` claims
    `levels/air_afghan.bin`, and the `template_carriers_*.blk` under
    `bfd/malta/` and `bfd/midway/` all claim `guadalcanal` *and* copy its
    locName. So a fragment can't be identified by a missing name - the
    filename is the reliable signal, and excluding them is what makes the
    declared `level:` trustworthy for everything that remains.
    """
    return stem.startswith("template_") or stem.endswith("_part")


def collect_missions(
    missions_root: Path, loc: dict[str, dict[str, str]]
) -> tuple[dict[str, list[dict]], int]:
    """Scan every mission .blkx and group them by the level stem they run on."""
    by_level: dict[str, list[dict]] = {}
    scanned = 0
    area_cache: dict[Path, Any] = {}  # import graphs overlap heavily between missions

    for blkx in sorted((missions_root / "gamedata" / "missions").rglob("*.blkx")):
        if is_fragment(blkx.stem):
            continue
        try:
            data = json.loads(blkx.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue

        mission = data.get("mission_settings", {}).get("mission")
        if not isinstance(mission, dict):
            continue  # templates, area defs, spawn tables - no mission block
        lvl = mission.get("level")
        if not isinstance(lvl, str) or not lvl.strip():
            continue

        loc_spec = str(mission.get("locName") or "")
        names = resolve_loc(loc_spec, loc)
        if not names:
            continue  # nothing to name it by - not a playable mission
        scanned += 1

        # `mission` nests per-difficulty overrides under the same key name.
        variants = mission.get("mission")
        difficulties = []
        if isinstance(variants, list):
            difficulties = [
                v.get("difficulty") for v in variants
                if isinstance(v, dict) and v.get("difficulty")
            ]

        path = mission_game_path(blkx, missions_root)
        areas = collect_areas(blkx, missions_root, area_cache)
        entry = {
            "key": blkx.stem,
            "branch": mission_branch(path),
            "mission_path": path,
            "names": names,
            "loc_keys": [p.strip() for p in loc_spec.split(";") if p.strip()],
            "type": mission.get("type"),
            "postfix": mission.get("postfix"),
            "environment": mission.get("environment"),
            "weather": mission.get("weather"),
            "allowed_unit_types": mission.get("allowedUnitTypes"),
            "use_alternative_map_coord": mission.get("useAlternativeMapCoord"),
            "difficulties": difficulties,
            "capture_areas": pick_capture_areas(
                areas, str(mission.get("type") or ""), str(mission.get("postfix") or "")
            ),
            "battle_areas": pick_battle_areas(areas),
        }
        by_level.setdefault(level_stem(lvl), []).append(entry)

    return by_level, scanned


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("-o", "--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument(
        "--datamine", type=Path, default=None, help="override datamine root"
    )
    args = ap.parse_args()

    datamine = args.datamine.resolve() if args.datamine else find_datamine()
    print(f"datamine:  {datamine}")

    levels_dir = datamine / "aces.vromfs.bin_u" / "levels"
    missions_root = datamine / "mis.vromfs.bin_u"
    lang_dir = datamine / "lang.vromfs.bin_u" / "lang"

    print("loading localization ...")
    loc = load_localization(lang_dir)
    print(f"  {len(loc)} localization ids")

    known_stems = {p.stem for p in levels_dir.glob("*.blkx")}

    print("scanning missions ...")
    missions_by_level, mission_count = collect_missions(missions_root, loc)
    print(f"  {mission_count} missions across {len(missions_by_level)} levels")

    print("building levels ...")
    levels: dict[str, dict[str, Any]] = {}
    # Every level with a .blkx def, plus any level only referenced by missions.
    stems = known_stems | set(missions_by_level)

    name_index = build_name_index(loc)
    for stem in sorted(stems):
        loc_key, names, exact = resolve_level_name(stem, loc, name_index)
        found = read_level_def(levels_dir / f"{stem}.blkx")

        # Missions nest by branch (tanks/planes/helicopters/...) then by file
        # stem, so a level's entry reads as a shallow tree instead of one long
        # flat list.
        grouped: dict[str, dict[str, dict]] = {}
        for m in sorted(missions_by_level.get(stem, []), key=lambda x: x["mission_path"]):
            branch = grouped.setdefault(m["branch"], {})
            key = m["key"]
            if key in branch:  # same stem under two subdirs of one branch
                key = m["mission_path"]
            branch[key] = {
                k: v
                for k, v in m.items()
                if k not in ("key", "branch")
            }

        levels[stem] = {
            "level_path": f"levels/{stem}.bin",
            "names": names,
            "name_key": loc_key,
            "name_exact": exact,
            "level_def": {
                "present": (levels_dir / f"{stem}.blkx").is_file(),
                **found,
            },
            "mission_counts": {
                **{b: len(v) for b, v in sorted(grouped.items())},
                "total": sum(len(v) for v in grouped.values()),
            },
            "missions": {b: grouped[b] for b in sorted(grouped)},
        }

    by_mission_path = {
        m["mission_path"]: stem
        for stem, lv in levels.items()
        for branch in lv["missions"].values()
        for m in branch.values()
    }
    # Names are not unique - seasonal variants and the tank/air versions of a
    # map share one display name (16 English collisions at time of writing), so
    # both indices map to a *list* of stems. `level_path` is the only
    # unambiguous join key; these are for when a name is all you have.
    by_name: dict[str, set[str]] = {}
    by_localized_name: dict[str, set[str]] = {}
    for stem, lv in levels.items():
        english = lv["names"].get("English")
        if english:
            by_name.setdefault(english, set()).add(stem)
        for text in lv["names"].values():
            by_localized_name.setdefault(text, set()).add(stem)

    catalog = {
        "levels": levels,
        "by_mission_path": by_mission_path,
        "by_name": {k: sorted(v) for k, v in sorted(by_name.items())},
        "by_localized_name": {
            k: sorted(v) for k, v in sorted(by_localized_name.items())
        },
    }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(catalog, indent=1, ensure_ascii=False), encoding="utf-8"
    )

    named = sum(1 for lv in levels.values() if lv["names"])
    print(
        f"wrote {args.out}\n"
        f"  {len(levels)} levels ({named} with localized names), "
        f"{len(by_mission_path)} missions"
    )


if __name__ == "__main__":
    main()
