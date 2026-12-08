"""A synthetic storage volume for the tests.

`build_storage(root, now)` fills `root` the way the bot's storage volume looks
in production: the databases, the guild files and a set of replays. Every
name, id and number here is made up. The battles go in through the real
ingest code (`bot.autolog.ingest.process_ws_replays`), so sq_battles.db,
wl.db, COMPS and the replay files have the shape the bot writes.

The one recorded replay, `replay_sqb.json.gz`, is a real Spectra frame with
every player id, nick, squadron tag and chat line replaced.
"""
from __future__ import annotations

import copy
import gzip
import json
import random
import sqlite3
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent
REPLAY_TEMPLATE = FIXTURES / "replay_sqb.json.gz"

DAY = 86400

# Discord ids: 18 digits, all made up.
GUILD_ID = 100000000000000001
OTHER_GUILD_ID = 100000000000000002
LOGS_CHANNEL_ID = 200000000000000001
POINTS_CHANNEL_ID = 200000000000000002
REPORTS_CHANNEL_ID = 200000000000000003
ADMIN_USER_ID = 300000000000000001
MEMBER_USER_ID = 300000000000000002
OWNER_USER_ID = 300000000000000099
BLACKLISTED_USER_ID = 300000000000000666
LINKED_UID = "900009"

# (clan_id, long_name, short_name, tag_name, region)
SQUADRONS = [
    (5000001, "Alpha Wolves", "ALPHA", "-ALPHA-", "EU"),
    (5000002, "Bravo Company", "BRAVO", "=BRAVO=", "NA"),
    (5000003, "Charlie Wing", "CHRLY", "[CHRLY]", "EU"),
    (5000004, "Delta Force Six", "DELTA", "-DELTA-", "NA"),
]
# Squadrons that only show up on the leaderboard.
EXTRA_SQUADRONS = [
    (5000100 + i, f"Reserve Squad {i:02d}", f"RSV{i:02d}", f"-RSV{i:02d}-", "EU" if i % 2 else "NA")
    for i in range(1, 17)
]
ALL_SQUADRONS = SQUADRONS + EXTRA_SQUADRONS

MAPS = [
    ("Stalingrad", "levels/avg_stalingrad_factory.bin", "Conquest #3"),
    ("Red Desert", "levels/avg_red_desert.bin", "Domination"),
    ("Sinai", "levels/avg_sinai_sector.bin", "Conquest #1"),
    ("Abandoned Factory", "levels/avg_abandoned_factory.bin", "Battle"),
]

TEMPLATE_SESSION = format(1234567890123456789, "x")


def load_template() -> dict:
    with gzip.open(REPLAY_TEMPLATE, "rt", encoding="utf-8") as f:
        return json.load(f)


def _units(template: dict) -> list[dict]:
    seen, units = set(), []
    for p in template["players"].values():
        for u in p["units"]:
            if u["unit"] not in seen:
                seen.add(u["unit"])
                units.append({k: u[k] for k in ("unit", "unit_name", "unit_type", "unit_class", "unit_country")
                              if k in u})
    return units


def vehicle_names() -> dict[str, str]:
    """Internal vehicle name -> display name, for every vehicle in the fixtures."""
    return {u["unit"]: u["unit_name"] for u in _units(load_template())}


def members(template: dict | None = None) -> dict[str, list[tuple[str, str]]]:
    """Squadron short name -> [(uid, nick)]. ALPHA and BRAVO hold the recorded replay's players."""
    template = template or load_template()
    out: dict[str, list[tuple[str, str]]] = {}
    tag_to_short = {tag: short for _, _, short, tag, _ in SQUADRONS}
    for uid, p in sorted(template["players"].items()):
        out.setdefault(tag_to_short[p["tag"]], []).append((uid, p["name"]))
    for n, (_, _, short, _, _) in enumerate(SQUADRONS):
        roster = out.setdefault(short, [])
        while len(roster) < 12:
            uid = str(910000 + n * 100 + len(roster))
            roster.append((uid, f"{short.title()}_{len(roster) + 1:02d}"))
    return out


def _player(rng: random.Random, uid: str, nick: str, tag: str, team: int, units: list[dict], won: bool) -> dict:
    picks = rng.sample(units, 3)
    used = rng.randrange(3)
    start = rng.randrange(400, 2200)
    delta = rng.randrange(5, 25) * (1 if won else -1)
    return {
        "uid": uid, "pid": 0, "name": nick, "tag": tag, "team": team, "country": "usa",
        "air_kills": rng.choice([0, 0, 0, 1, 2]), "ground_kills": rng.choice([0, 0, 1, 1, 2, 3]),
        "assists": rng.choice([0, 1, 1, 2]), "deaths": rng.choice([0, 1, 1, 1, 2]),
        "captures": rng.choice([0, 0, 1]), "score": rng.randrange(0, 1500, 7),
        "missile_evades": 0, "shell_interceptions": 0, "team_kills": 0,
        "units": [dict(u, used=(i == used)) for i, u in enumerate(picks)],
        "elo": {"start": start, "end": max(0, start + delta)},
    }


def synthetic_frames(now: int, count: int = 48, seed: int = 7) -> list[dict]:
    """Spectra frames for `count` battles over the last 40 days, oldest first.

    The last frame is the recorded replay (with its movement tracks), moved to
    two hours before `now`. The others have no tracks.
    """
    rng = random.Random(seed)
    template = load_template()
    units = _units(template)
    roster = members(template)
    pairs = [("ALPHA", "BRAVO"), ("ALPHA", "CHRLY"), ("BRAVO", "DELTA"), ("CHRLY", "DELTA"), ("ALPHA", "DELTA")]
    tags = {short: tag for _, _, short, tag, _ in SQUADRONS}
    frames = []
    for k in range(count):
        a, b = pairs[k % len(pairs)]
        end = now - (40 * DAY) + (k * 40 * DAY) // count + rng.randrange(0, 3600)
        duration = rng.randrange(300, 1500)
        name, level, mode = MAPS[k % len(MAPS)]
        a_wins = rng.random() < 0.6
        winner, loser = (a, b) if a_wins else (b, a)
        players = {}
        for team, short in ((1, a), (2, b)):
            for uid, nick in rng.sample(roster[short], 8):
                players[uid] = _player(rng, uid, nick, tags[short], team, units, short == winner)
        frame = {
            "_id": str(4000000000000000000 + k * 7919),
            "type": "sqb", "status": "completed",
            "mission_mode": mode, "mission_name": name, "level_path": level,
            "start_ts": end - duration, "end_ts": end, "duration": duration,
            "difficulty": "realistic", "cluster": "EU" if k % 2 else "NA", "draw": False,
            "winner_team": 1 if a_wins else 2, "loser_team": 2 if a_wins else 1,
            "winner": tags[winner], "loser": tags[loser],
            "winner_tag": tags[winner], "loser_tag": tags[loser],
            "clan_elo": [{"tag": tags[winner], "start": 20000, "end": 20012},
                         {"tag": tags[loser], "start": 18000, "end": 17990}],
            "players": players,
            "chat": [], "events": {}, "entities": [], "projectiles": [], "zones": {}, "tickets": {},
            "map_info": template.get("map_info", {}),
        }
        frames.append(frame)
    recorded = copy.deepcopy(template)
    shift = (now - 2 * 3600) - int(recorded["end_ts"])
    recorded["start_ts"] += shift
    recorded["end_ts"] += shift
    frames.append(recorded)
    return frames


# ---------------------------------------------------------------------------
# Databases and files written directly (the bot fills them from the game API).
# ---------------------------------------------------------------------------

def _compress(obj) -> bytes:
    return gzip.compress(json.dumps(obj, ensure_ascii=False).encode("utf-8"), compresslevel=3)


def write_squadrons_db(path: Path, now: int) -> None:
    rng = random.Random(11)
    roster = members()
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE squadrons_points (
            id INTEGER PRIMARY KEY AUTOINCREMENT, clan_id INTEGER NOT NULL, long_name TEXT NOT NULL,
            unix_time INTEGER NOT NULL, clan_pts TEXT NOT NULL, total_score INTEGER NOT NULL);
        CREATE TABLE squadrons_data (
            clan_id INTEGER PRIMARY KEY, long_name TEXT UNIQUE, short_name TEXT UNIQUE, tag_name TEXT,
            position INTEGER, description TEXT, slogan TEXT, region TEXT, members INTEGER, wins INTEGER,
            battles INTEGER, a_kills INTEGER, g_kills INTEGER, deaths INTEGER, playtime INTEGER,
            clanrating INTEGER, members_json TEXT, banned_members_json TEXT);
        CREATE TABLE squadron_members (
            clan_id INTEGER, uid TEXT, nick TEXT, points INTEGER DEFAULT 0, updated_at INTEGER,
            PRIMARY KEY (clan_id, uid));
        CREATE TABLE squadron_name_history (
            clan_id INTEGER NOT NULL, long_name TEXT NOT NULL, first_seen INTEGER NOT NULL,
            last_seen INTEGER NOT NULL, PRIMARY KEY (clan_id, long_name));
        CREATE TABLE squadron_name_aliases (
            clan_id INTEGER NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, first_seen INTEGER NOT NULL,
            last_seen INTEGER NOT NULL, PRIMARY KEY (clan_id, kind, name));
        CREATE INDEX idx_squadrons_points_longname_time ON squadrons_points(long_name, unix_time);
        CREATE INDEX idx_squadrons_points_clanid_time ON squadrons_points(clan_id, unix_time);
        CREATE INDEX idx_squadron_members_clan ON squadron_members(clan_id);
    """)
    for pos, (clan_id, long_name, short, tag, region) in enumerate(ALL_SQUADRONS, start=1):
        rating = 40000 - pos * 1500
        battles = 400 - pos * 10
        con.execute(
            "INSERT INTO squadrons_data VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (clan_id, long_name, short, tag, pos, f"{long_name} plays squadron battles.", "Fly together",
             region, 12, battles // 2 + 20, battles, 900 - pos, 1500 - pos * 3, 1100, 3600 * 300,
             rating, "[]", "[]"),
        )
        con.execute("INSERT INTO squadron_name_history VALUES (?,?,?,?)", (clan_id, long_name, now - 90 * DAY, now))
        for kind, name in (("short", short), ("tag", tag)):
            con.execute("INSERT INTO squadron_name_aliases VALUES (?,?,?,?,?)",
                        (clan_id, kind, name, now - 90 * DAY, now))
        squad = roster.get(short, [])
        points = {uid: 900 + rng.randrange(0, 1300) for uid, _ in squad}
        for uid, nick in squad:
            con.execute("INSERT INTO squadron_members VALUES (?,?,?,?,?)", (clan_id, uid, nick, points[uid], now))
        # A sample every 12 hours for the last 45 days.
        for step in range(90, -1, -1):
            t = now - step * 43200
            drift = {uid: max(0, p - step * rng.randrange(0, 4)) for uid, p in points.items()}
            total = rating - step * 20
            members_dict = {uid: {"nick": nick, "points": drift[uid]} for uid, nick in squad}
            con.execute(
                "INSERT INTO squadrons_points (clan_id, long_name, unix_time, clan_pts, total_score) VALUES (?,?,?,?,?)",
                (clan_id, long_name, t, _compress([members_dict, total]), total),
            )
    con.commit()
    con.close()


def write_meta_db(path: Path, now: int) -> None:
    roster = members()
    names = vehicle_names()
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE Players_Global (
            userID TEXT PRIMARY KEY, nick TEXT NOT NULL, clanTag TEXT, clanName TEXT, clanID TEXT,
            lastDay INTEGER, vehicles TEXT NOT NULL, updated_unix INTEGER NOT NULL);
        CREATE INDEX idx_players_global_updated ON Players_Global(updated_unix);
    """)
    internal = sorted(names)
    for clan_id, long_name, short, tag, _ in SQUADRONS:
        for i, (uid, nick) in enumerate(roster[short]):
            vehicles = [
                {"vehicle_name": v, "vehicle_human": names[v], "mode": "realistic", "flyouts": 10 + i,
                 "was_in_session": 1, "stats": {"kills": 3 + i, "deaths": 2}}
                for v in internal[i % 5::5][:6]
            ]
            con.execute("INSERT INTO Players_Global VALUES (?,?,?,?,?,?,?,?)",
                        (uid, nick, tag, long_name, str(clan_id), now // DAY, _compress(vehicles), now))
    con.commit()
    con.close()


def write_points_db(path: Path) -> None:
    """profile_* tables; game_cache is created and filled by the ingest."""
    roster = members()
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS profile_member_points (
            clan_id INTEGER NOT NULL, squadron TEXT NOT NULL, uid TEXT NOT NULL, points INTEGER NOT NULL,
            PRIMARY KEY (clan_id, uid));
        CREATE INDEX IF NOT EXISTS idx_pmp_squadron ON profile_member_points(squadron);
        CREATE TABLE IF NOT EXISTS profile_totals (
            clan_id INTEGER PRIMARY KEY, squadron TEXT NOT NULL, total INTEGER NOT NULL);
    """)
    for clan_id, long_name, short, _, _ in SQUADRONS:
        for i, (uid, _) in enumerate(roster[short]):
            con.execute("INSERT OR REPLACE INTO profile_member_points VALUES (?,?,?,?)",
                        (clan_id, long_name, uid, 1000 + i * 37))
        con.execute("INSERT OR REPLACE INTO profile_totals VALUES (?,?,?)", (clan_id, long_name, 30000))
    con.commit()
    con.close()


def write_files(root: Path, now: int) -> None:
    def dump(rel: str, data) -> None:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    dump("SQUADRONS.json", {str(GUILD_ID): {"SQ_ShortHand_Name": "ALPHA", "SQ_LongHandName": "Alpha Wolves"}})
    dump(f"PREFERENCES/{GUILD_ID}-preferences.json", {
        "5000001": {"Short": "ALPHA", "Long": "Alpha Wolves",
                    "Logs": str(LOGS_CHANNEL_ID), "Points": str(POINTS_CHANNEL_ID)},
        "5000002": {"Short": "BRAVO", "Long": "Bravo Company", "Logs": str(LOGS_CHANNEL_ID)},
        "Global": {"Leaderboard": str(REPORTS_CHANNEL_ID), "WeeklyBR": str(REPORTS_CHANNEL_ID)},
        "other-bot": {"Type": "tss-team", "Logs": str(LOGS_CHANNEL_ID)},
    })
    dump(f"FEATURES/{GUILD_ID}-features.json", {"Translate": "False", "Language": "<English>"})
    dump(f"FEATURES/{OTHER_GUILD_ID}-features.json", {"Translate": "False", "Language": "<German>"})
    dump("PLAYERS.json", {str(MEMBER_USER_ID): {"uid": LINKED_UID, "linked_unix": now - 10 * DAY}})
    dump("BLACKLIST.json", {"discord_users": [{"id": BLACKLISTED_USER_ID, "reason": "test entry"}],
                            "guilds": [], "squadrons": []})
    for clan_id, long_name, short, tag, region in ALL_SQUADRONS[:8]:
        dump(f"LEADERBOARDS/{clan_id}.json", {"position": clan_id % 100, "short_name": short, "tag_name": tag,
                                              "wins": 100, "battles": 180, "a_kills": 300, "g_kills": 700,
                                              "deaths": 500})


def build_storage(root: Path, now: int, *, games: int = 48) -> list[dict]:
    """Fill `root` with the synthetic volume. Returns the frames that went in.

    The caller must have pointed STORAGE_VOL_PATH at `root` before importing
    bot, and must run this inside an event loop-free context (it runs its own).
    """
    import asyncio

    root.mkdir(parents=True, exist_ok=True)
    write_squadrons_db(root / "squadrons.db", now)
    write_meta_db(root / "Meta.db", now)
    write_points_db(root / "points.db")
    write_files(root, now)

    frames = synthetic_frames(now, games)
    asyncio.run(ingest_frames(frames, now))
    with sqlite3.connect(root / "sq_battles.db") as con:
        con.execute("INSERT OR REPLACE INTO rollup_state(key, value) VALUES ('pgh_day_built_to', ?)", (now // DAY,))
    return frames


class FakeLangTable:
    """Stands in for gamedata's LangTableReader: names from the fixture replay."""

    _names: dict[str, str] | None = None

    def __init__(self, *_args, **_kwargs):
        if FakeLangTable._names is None:
            FakeLangTable._names = vehicle_names()

    def get_translate(self, name: str) -> str:
        return self._names.get(str(name).replace("tankModels/", ""), str(name))


async def ingest_frames(frames: list[dict], now: int) -> None:
    """Push frames through the real ingest, one batch per frame, with no Discord."""
    from unittest import mock

    from bot.autolog import ingest, store

    with mock.patch.object(store, "LangTableReader", FakeLangTable), \
            mock.patch.object(store, "_TRANSLATE", FakeLangTable()), \
            mock.patch.object(ingest, "queue_batch_for_dispatch", lambda *a, **k: None), \
            mock.patch.object(ingest, "publish_replay_batch", mock.AsyncMock()):
        for frame in frames:
            with mock.patch.object(ingest.time_module, "time", return_value=int(frame["end_ts"]) + 30):
                await ingest.process_ws_replays([frame])
