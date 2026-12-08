"""A fake game API backend.

`FakeGameBackend.patch()` installs it in bot.services.game_backend, so the
bot code runs against made-up squadron and player data from tests/fixtures.
It answers in the shape the real backend returns (see game_backend).
`calls` records each call as (name, args).
"""
from __future__ import annotations

from contextlib import contextmanager

from fixtures import world

from bot.services.game_backend import ClanInfoError


class FakeGameBackend:
    def __init__(self):
        self.calls: list[tuple[str, tuple]] = []
        self.roster = world.members()

    # -- the made-up numbers --
    def _rating(self, clan_id) -> int:
        return 30000 - (clan_id % 100) * 500

    def _member_points(self, short) -> dict[str, int]:
        return {uid: 1000 + i * 41 for i, (uid, _) in enumerate(self.roster.get(short, []))}

    def _find(self, key, key_type):
        for sq in world.ALL_SQUADRONS:
            clan_id, long_name, short, tag, _ = sq
            if (key_type == "clanName" and key == long_name) or (key_type == "clanTag" and key in (tag, short)) \
                    or (key_type == "clanID" and str(key) == str(clan_id)):
                return sq
        return None

    def _row(self, position, clan_id, long_name, short, tag, region) -> dict:
        return {
            "position": position, "clan_id": clan_id, "tag": tag, "short_name": tag[1:-1],
            "long_name": long_name, "description": f"{long_name} plays squadron battles.",
            "slogan": "Fly together", "region": region, "members": len(self.roster.get(short, [])),
            "clanrating": self._rating(clan_id), "wins": 200, "battles": 380, "a_kills": 800,
            "g_kills": 1500, "deaths": 1100, "playtime": 1080000,
        }

    # -- the backend contract --
    async def leaderboard(self, start, count):
        self.calls.append(("leaderboard", (start, count)))
        rows = [self._row(i, *sq) for i, sq in enumerate(world.ALL_SQUADRONS)]
        return rows[start:start + count]

    async def clan_points(self, clan_name, max_retries, base_wait):
        self.calls.append(("clan_points", (clan_name,)))
        sq = self._find(clan_name, "clanName")
        if not sq:
            raise ClanInfoError(f"Squadron '{clan_name}' unavailable or deleted")
        clan_id, _, short, _, _ = sq
        points = self._member_points(short)
        ratings = {uid: {"nick": nick, "points": points[uid]} for uid, nick in self.roster.get(short, [])}
        return dict(sorted(ratings.items(), key=lambda kv: kv[1]["points"], reverse=True)), self._rating(clan_id)

    async def clan_info(self, key, key_type, max_retries, base_wait):
        self.calls.append(("clan_info", (key, key_type)))
        sq = self._find(key, key_type)
        if not sq:
            raise ClanInfoError(f"Clan '{key}' unavailable or deleted")
        clan_id, _, short, tag, _ = sq
        roster = self.roster.get(short, [])
        return {
            "tag": tag, "points": self._rating(clan_id), "ground_kills": 1500, "air_kills": 800,
            "deaths": 1100, "battles": 380, "wins": 200, "member_count": len(roster),
            "member_uids": [uid for uid, _ in roster], "member_points": self._member_points(short),
        }

    async def player_data(self, uid, raw):
        self.calls.append(("player_data", (uid, raw)))
        for clan_id, long_name, short, tag, _ in world.SQUADRONS:
            for i, (member_uid, nick) in enumerate(self.roster.get(short, [])):
                if member_uid == uid:
                    names = sorted(world.vehicle_names())
                    vehicles = [{"name": v, "mode": "historical", "flyouts": 5 + i, "was_in_session": 1, "kills": 2}
                                for v in names[i::7][:4]]
                    return {"nick": nick, "userID": uid, "clanTag": tag, "clanName": long_name,
                            "clanID": clan_id, "lastDay": 20000, "vehicles": vehicles}
        raise ClanInfoError(f"Squadron '{uid}' unavailable or deleted")

    @contextmanager
    def patch(self):
        from bot.services import game_backend

        game_backend.install(self)
        try:
            yield self
        finally:
            game_backend.reset()
