"""Stand-in game tables for test runs without the game files.

`install()` fills the lazy caches in bot.gamedata.data_parser (unit tags from
char.vromfs.bin, the units and weapons name tables from lang.vromfs.bin) with
the vehicles of the fixture replay, so the bot runs end to end on a fresh
clone. `uninstall()` empties them again. With the game files present the
tests use the real tables and never call these.
"""
from __future__ import annotations

from fixtures import world

from bot.gamedata import data_parser as dp

LANGUAGES = ["<English>", "<French>", "<Italian>", "<German>", "<Spanish>", "<Russian>", "<Polish>",
             "<Czech>", "<Turkish>", "<Chinese>", "<Japanese>", "<Portuguese>", "<Ukrainian>", "<Korean>"]

_CLASS_TAGS = {
    "light tank": ["type_light_tank"], "medium tank": ["type_medium_tank"], "heavy tank": ["type_heavy_tank"],
    "tank destroyer": ["type_tank_destroyer"], "spaa": ["type_spaa"], "fighter": ["type_fighter"],
    "bomber": ["type_bomber"], "strike aircraft": ["type_strike_aircraft"], "attacker": ["type_strike_aircraft"],
    "helicopter": ["type_helicopter"],
}


def _units() -> list[dict]:
    template = world.load_template()
    seen = {}
    for p in template["players"].values():
        for u in p["units"]:
            seen.setdefault(u["unit"], u)
    return list(seen.values())


def unit_tags() -> dict:
    tags = {}
    for u in _units():
        unit_class = (u.get("unit_class") or "").lower()
        names = _CLASS_TAGS.get(unit_class) or (["type_fighter"] if u.get("unit_type") == "aircraft"
                                                else ["type_medium_tank"])
        kind = "aircraft" if u.get("unit_type") == "aircraft" else "tank"
        tags[u["unit"]] = {"tags": {n: True for n in names} | {kind: True}, "type": kind}
    return tags


def _table(rows: dict[str, str]) -> dict:
    data = {key: [name] * len(LANGUAGES) for key, name in rows.items()}
    return {"header_info": list(LANGUAGES), "global_data": data,
            "lowercase_key_map": {k.lower(): k for k in data}}


def install() -> None:
    tags = dp.UnitTags.get()
    tags._data = unit_tags()
    tags._lowercase_map = {k.lower(): k for k in tags._data}
    dp.LangTableReader._loaded = _table({f"{u['unit']}_shop": u["unit_name"] for u in _units()})
    dp.WeaponTableReader._loaded = _table({})


def uninstall() -> None:
    dp.UnitTags._instance = None
    for cls in (dp.LangTableReader, dp.WeaponTableReader):
        if "_loaded" in cls.__dict__:
            del cls._loaded
