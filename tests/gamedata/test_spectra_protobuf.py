import sys
import unittest
from pathlib import Path

import zstandard as zstd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot.gamedata.spectra_protobuf import (  # noqa: E402
    SpectraSchemaError,
    decode_replay_protobuf,
    looks_like_envelope,
    message_classes,
)


def _zstd(payload: bytes) -> bytes:
    return zstd.ZstdCompressor().compress(payload)


def _wrap(body, kind: str, version: int = 1) -> bytes:
    envelope = message_classes(version)["Envelope"](
        schema_version=version, kind=kind, body=body.SerializeToString()
    )
    return _zstd(envelope.SerializeToString())


def _replay():
    """A small but complete full Replay covering every mapped section."""
    classes = message_classes(1)
    replay = classes["Replay"]()
    light = replay.light
    light.id = "4200000000000000002"
    light.type = "sqb"
    light.mission_mode = "Domination"
    light.mission_name = "Vietnam"
    light.start_ts = 1700000000
    light.end_ts = 1700000900
    light.duration = 900
    light.level_path = "levels/air_vietnam.bin"
    light.mission_path = "gamedata/missions/x.blk"
    light.difficulty = "realistic"
    light.cluster = "EU"
    light.draw = False
    light.winner_team = 2
    light.loser_team = 1
    light.winner_tag = "ABC"
    light.loser_tag = "XYZ"
    light.status = "completed"

    clan = light.clan_elo.add()
    clan.start = -20
    player = light.players.add()
    player.pid = 0
    player.uid = "111"
    player.name = "Alice"
    player.tag = "ABC"
    player.team = 2
    player.country = "usa"
    player.air_kills = 1
    player.ground_kills = 2
    player.assists = 3
    player.deaths = 1
    player.captures = 1
    player.score = 1234
    player.elo.start = 900
    player.elo.end = 915
    unit = player.units.add()
    unit.used = True
    unit.unit_id = "us_m1_abrams"
    unit.unit_name = "M1 Abrams"
    unit.unit_type = "tank"
    unit.unit_class = "medium tank"
    unit.unit_country = "usa"

    replay.pos_quant = 16
    replay.ang_quant = 256

    line = replay.chat.add()
    line.uid = "111"
    line.type = "all"
    line.message = "gg"
    line.time = 5000

    kill = replay.kills.add()
    kill.offender_uid = "111"
    kill.offender_unit_id = "tankModels/us_m1_abrams"
    kill.offender_pos.extend([160, 32, -160])
    kill.used_weapon_id = "152mm_xm578e1"
    kill.offended_uid = "222"
    kill.offended_unit_id = "tankModels/ussr_t_80b"
    kill.offended_pos.extend([320, 16, 0])
    kill.crashed = False
    kill.time = 6000

    damage = replay.damage.add()
    damage.offender_uid = "111"
    damage.offender_unit_id = "tankModels/us_m1_abrams"
    damage.offended_uid = "222"
    damage.offended_unit_id = "tankModels/ussr_t_80b"
    damage.type = "critical"
    damage.afire = True
    damage.time = 5500

    award = replay.awards.add()
    award.uid = "111"
    award.award = "first_blood"
    award.time = 6000

    interception = replay.interceptions.add()
    interception.offender_uid = "111"
    interception.offender_unit_id = "tankModels/us_m1_abrams"
    interception.offended_uid = "222"
    interception.used_weapon_id = "trophy"
    interception.intercepted_weapon_id = "fr_ss_11"
    interception.time = 7000

    entity = replay.entities.add()
    entity.uid = "111"
    entity.unit_id = "tankModels/us_m1_abrams"
    entity.t.extend([0, 100, 100])
    entity.x.extend([160, 16, 16])
    entity.y.extend([32, 0, 0])
    entity.z.extend([-160, -16, -16])
    entity.hull_yaw.extend([10, 1, 1])
    entity.view_t.extend([0, 50])
    entity.cam_yaw.extend([5, 1])
    entity.turret_t.extend([0, 200])
    weapon = entity.weapons.add()
    weapon.mount = "bone_gun_barrel"
    weapon.gun_id = "us_120mm_m256"
    weapon.gun_name = "120 mm M256"
    weapon.turret_yaw.extend([4, 2])
    weapon.turret_pitch.extend([0, 1])
    weapon.gun_pitch.extend([0, 2])

    projectile = replay.projectiles.add()
    projectile.uid = "111"
    projectile.unit_id = "airModels/us_f_4e"
    projectile.type = "rocket"
    projectile.weapon_id = "fr_ss_11"
    projectile.weapon_name = "SS.11"
    projectile.t.extend([0, 50])
    projectile.x.extend([160, 16])
    projectile.y.extend([320, 16])
    projectile.z.extend([0, 16])

    zone = replay.zones.add()
    zone.label = "A"
    zone.icon_idx = 1
    zone.center.extend([10.0, 2.0, -10.0])
    zone.radius = 40.0
    zone.cap_t.extend([1000, 1000])
    zone.cap_v.extend([-100, 200])

    replay.tickets.team1_t.extend([0, 1000])
    replay.tickets.team1_v.extend([300, -10])
    replay.tickets.team2_t.extend([0, 1000])
    replay.tickets.team2_v.extend([300, -20])
    return replay


class TestEnvelopeSniff(unittest.TestCase):
    def test_envelope_bytes_are_recognized(self):
        classes = message_classes(1)
        envelope = classes["Envelope"](schema_version=1, kind="light", body=b"")
        self.assertTrue(looks_like_envelope(envelope.SerializeToString()))

    def test_json_and_msgpack_bytes_are_not_envelopes(self):
        self.assertFalse(looks_like_envelope(b'{"_id": 1}'))
        self.assertFalse(looks_like_envelope(b"\x82\xa3_id\x01"))
        self.assertFalse(looks_like_envelope(b""))


class TestUnknownSchemaVersion(unittest.TestCase):
    def test_unknown_version_raises(self):
        classes = message_classes(1)
        envelope = classes["Envelope"](schema_version=99, kind="full", body=b"")
        with self.assertRaises(SpectraSchemaError):
            decode_replay_protobuf(_zstd(envelope.SerializeToString()))


class TestHeader(unittest.TestCase):
    def setUp(self):
        self.game = decode_replay_protobuf(_wrap(_replay(), "full"))

    def test_id_is_exposed_under_the_legacy_key(self):
        self.assertEqual(self.game["_id"], "4200000000000000002")

    def test_squadron_battles_expose_the_result_as_tags(self):
        # SREBOT sorts players into teams by matching player.tag against these.
        self.assertEqual(self.game["winner"], "ABC")
        self.assertEqual(self.game["loser"], "XYZ")
        self.assertEqual(self.game["winner_team"], 2)
        self.assertEqual(self.game["winner_tag"], "ABC")
        self.assertEqual(self.game["loser_tag"], "XYZ")
        self.assertIs(self.game["draw"], False)

    def test_the_other_modes_expose_the_result_as_team_slots(self):
        # Modes without a squadron tag key their two teams on "1" and "2".
        for battle_type in ("tss", "random"):
            replay = _replay()
            replay.light.type = battle_type
            game = decode_replay_protobuf(_wrap(replay, "full"))
            self.assertEqual(game["winner"], "2", battle_type)
            self.assertEqual(game["loser"], "1", battle_type)

    def test_a_squadron_player_tag_matches_the_winner(self):
        # The two must be in the same form, wings and all, or the split is empty.
        self.assertEqual(self.game["players"]["111"]["tag"], self.game["winner"])

    def test_metadata_passes_through(self):
        self.assertEqual(self.game["type"], "sqb")
        self.assertEqual(self.game["mission_mode"], "Domination")
        self.assertEqual(self.game["mission_name"], "Vietnam")
        self.assertEqual(self.game["level_path"], "levels/air_vietnam.bin")
        self.assertEqual(self.game["difficulty"], "realistic")
        self.assertEqual(self.game["cluster"], "EU")
        self.assertEqual(self.game["status"], "completed")
        self.assertEqual(self.game["duration"], 900)

    def test_quantization_divisors_are_carried(self):
        self.assertEqual(self.game["pos_quant"], 16)
        self.assertEqual(self.game["ang_quant"], 256)

    def test_a_drawn_squadron_battle_keeps_both_tags(self):
        # On a draw team 1's tag is in winner_tag and team 2's in loser_tag, so
        # the players still sort into two teams.
        replay = _replay()
        replay.light.draw = True
        replay.light.winner_team = 0
        replay.light.loser_team = 0
        game = decode_replay_protobuf(_wrap(replay, "full"))
        self.assertEqual(game["winner"], "ABC")
        self.assertEqual(game["loser"], "XYZ")
        self.assertIs(game["draw"], True)

    def test_a_drawn_battle_has_no_winner_slot(self):
        replay = _replay()
        replay.light.type = "random"
        replay.light.draw = True
        replay.light.winner_team = 0
        replay.light.loser_team = 0
        game = decode_replay_protobuf(_wrap(replay, "full"))
        self.assertEqual(game["winner"], "")
        self.assertEqual(game["loser"], "")
        self.assertIs(game["draw"], True)


class TestPlayers(unittest.TestCase):
    def setUp(self):
        self.game = decode_replay_protobuf(_wrap(_replay(), "full"))

    def test_players_are_keyed_by_uid(self):
        self.assertEqual(list(self.game["players"]), ["111"])

    def test_player_fields(self):
        player = self.game["players"]["111"]
        self.assertEqual(player["name"], "Alice")
        self.assertEqual(player["tag"], "ABC")
        self.assertEqual(player["team"], 2)
        self.assertEqual(player["country"], "usa")
        self.assertEqual(player["ground_kills"], 2)
        self.assertEqual(player["score"], 1234)
        self.assertEqual(player["uid"], "111")

    def test_units_use_the_legacy_unit_key(self):
        unit = self.game["players"]["111"]["units"][0]
        self.assertEqual(unit["unit"], "us_m1_abrams")
        self.assertEqual(unit["unit_name"], "M1 Abrams")
        self.assertEqual(unit["unit_type"], "tank")
        self.assertEqual(unit["unit_class"], "medium tank")
        self.assertIs(unit["used"], True)

    def test_absent_optional_fields_are_left_out(self):
        replay = _replay()
        replay.light.players[0].ClearField("elo")
        game = decode_replay_protobuf(_wrap(replay, "full"))
        self.assertNotIn("elo", game["players"]["111"])
        self.assertNotIn("free", game["players"]["111"]["units"][0])

    def test_elo_passes_through_when_present(self):
        self.assertEqual(self.game["players"]["111"]["elo"], {"start": 900, "end": 915})

    def test_clan_elo_keeps_its_sign(self):
        self.assertEqual(self.game["clan_elo"][0]["start"], -20)


class TestEvents(unittest.TestCase):
    def setUp(self):
        self.game = decode_replay_protobuf(_wrap(_replay(), "full"))

    def test_events_are_grouped_under_the_legacy_key(self):
        self.assertEqual(
            sorted(self.game["events"]),
            ["awards", "damage", "interceptions", "kills"],
        )

    def test_kill_uses_legacy_unit_and_weapon_names(self):
        kill = self.game["events"]["kills"][0]
        self.assertEqual(kill["offender_unit"], "tankModels/us_m1_abrams")
        self.assertEqual(kill["offended_unit"], "tankModels/ussr_t_80b")
        self.assertEqual(kill["used_weapon"], "152mm_xm578e1")
        self.assertEqual(kill["offender_uid"], "111")
        self.assertEqual(kill["time"], 6000)

    def test_kill_positions_stay_absolute_and_quantized(self):
        # The normalizer divides by pos_quant, so the adapter must not.
        kill = self.game["events"]["kills"][0]
        self.assertEqual(kill["offender_pos"], [160, 32, -160])
        self.assertEqual(kill["offended_pos"], [320, 16, 0])

    def test_damage_row(self):
        damage = self.game["events"]["damage"][0]
        self.assertEqual(damage["offended_unit"], "tankModels/ussr_t_80b")
        self.assertEqual(damage["type"], "critical")
        self.assertIs(damage["afire"], True)

    def test_afire_is_absent_when_unset(self):
        replay = _replay()
        replay.damage[0].ClearField("afire")
        game = decode_replay_protobuf(_wrap(replay, "full"))
        self.assertNotIn("afire", game["events"]["damage"][0])

    def test_interception_row(self):
        row = self.game["events"]["interceptions"][0]
        self.assertEqual(row["offender_unit"], "tankModels/us_m1_abrams")
        self.assertEqual(row["used_weapon"], "trophy")
        self.assertEqual(row["intercepted_weapon"], "fr_ss_11")

    def test_award_row(self):
        self.assertEqual(
            self.game["events"]["awards"][0],
            {"uid": "111", "award": "first_blood", "time": 6000},
        )

    def test_chat_is_a_top_level_list(self):
        self.assertEqual(
            self.game["chat"][0],
            {"uid": "111", "type": "all", "message": "gg", "time": 5000},
        )


class TestEntities(unittest.TestCase):
    def setUp(self):
        self.game = decode_replay_protobuf(_wrap(_replay(), "full"))

    def test_entity_uses_the_legacy_unit_key(self):
        entity = self.game["entities"][0]
        self.assertEqual(entity["unit"], "tankModels/us_m1_abrams")
        self.assertEqual(entity["uid"], "111")

    def test_channels_stay_delta_encoded(self):
        # normalize_spectra_replay owns the cumulative sum; do it twice and
        # every path in the viewer is wrong.
        entity = self.game["entities"][0]
        self.assertEqual(entity["t"], [0, 100, 100])
        self.assertEqual(entity["x"], [160, 16, 16])
        self.assertEqual(entity["hull_yaw"], [10, 1, 1])
        self.assertEqual(entity["view_t"], [0, 50])

    def test_weapons_carry_the_new_gun_aiming(self):
        weapon = self.game["entities"][0]["weapons"][0]
        self.assertEqual(weapon["mount"], "bone_gun_barrel")
        self.assertEqual(weapon["gun_id"], "us_120mm_m256")
        self.assertEqual(weapon["gun_name"], "120 mm M256")
        self.assertEqual(weapon["turret_yaw"], [4, 2])
        self.assertEqual(weapon["turret_pitch"], [0, 1])
        self.assertEqual(weapon["gun_pitch"], [0, 2])
        self.assertEqual(self.game["entities"][0]["turret_t"], [0, 200])

    def test_empty_channels_are_left_out(self):
        replay = _replay()
        del replay.entities[0].weapons[:]
        replay.entities[0].ClearField("turret_t")
        replay.entities[0].ClearField("view_t")
        game = decode_replay_protobuf(_wrap(replay, "full"))
        entity = game["entities"][0]
        self.assertNotIn("weapons", entity)
        self.assertNotIn("turret_t", entity)
        self.assertNotIn("view_t", entity)

    def test_projectile_names_its_munition(self):
        projectile = self.game["projectiles"][0]
        self.assertEqual(projectile["unit"], "airModels/us_f_4e")
        self.assertEqual(projectile["type"], "rocket")
        self.assertEqual(projectile["weapon_id"], "fr_ss_11")
        self.assertEqual(projectile["weapon_name"], "SS.11")
        self.assertEqual(projectile["t"], [0, 50])


class TestZonesAndTickets(unittest.TestCase):
    def setUp(self):
        self.game = decode_replay_protobuf(_wrap(_replay(), "full"))

    def test_zones_are_keyed_by_label(self):
        self.assertEqual(list(self.game["zones"]), ["A"])
        zone = self.game["zones"]["A"]
        self.assertEqual(zone["center"], [10.0, 2.0, -10.0])
        self.assertEqual(zone["radius"], 40.0)

    def test_capture_history_is_cumulative_summed(self):
        # cap_t/cap_v became delta encoded; absolute pairs are what consumers read.
        self.assertEqual(self.game["zones"]["A"]["cap"], [[1000, -100], [2000, 100]])

    def test_zone_without_a_label_falls_back_to_its_icon_index(self):
        replay = _replay()
        replay.zones[0].label = ""
        replay.zones[0].icon_idx = 3
        game = decode_replay_protobuf(_wrap(replay, "full"))
        self.assertEqual(list(game["zones"]), ["3"])

    def test_tickets_are_keyed_by_slot_and_summed(self):
        self.assertEqual(self.game["tickets"]["1"], [[0, 300], [1000, 290]])
        self.assertEqual(self.game["tickets"]["2"], [[0, 300], [1000, 280]])

    def test_empty_sections_are_left_out(self):
        replay = _replay()
        del replay.zones[:]
        replay.ClearField("tickets")
        del replay.chat[:]
        game = decode_replay_protobuf(_wrap(replay, "full"))
        self.assertNotIn("zones", game)
        self.assertNotIn("tickets", game)
        self.assertNotIn("chat", game)


class TestEndToEndWithTheNormalizer(unittest.TestCase):
    """The adapter feeds spectra_replay_normalize, which owns the expansion."""

    def setUp(self):
        from bot.gamedata.spectra_replay_normalize import normalize_spectra_replay

        self.game = normalize_spectra_replay(decode_replay_protobuf(_wrap(_replay(), "full")))

    def test_entity_path_becomes_absolute_metres(self):
        # x deltas 160, 16, 16 over pos_quant 16 = 10, 11, 12 metres.
        self.assertEqual(
            self.game["entities"][0]["path"],
            [[0, 10.0, 2.0, -10.0], [100, 11.0, 2.0, -11.0], [200, 12.0, 2.0, -12.0]],
        )

    def test_kill_positions_become_metres(self):
        self.assertEqual(self.game["events"]["kills"][0]["offender_pos"], [10.0, 2.0, -10.0])

    def test_unit_names_lose_their_model_prefix(self):
        self.assertEqual(self.game["entities"][0]["unit"], "us_m1_abrams")
        self.assertEqual(self.game["entities"][0]["model_path"], "tankModels/us_m1_abrams")
        self.assertEqual(self.game["events"]["kills"][0]["offended_unit"], "ussr_t_80b")

    def test_the_view_axis_is_grouped(self):
        self.assertEqual(self.game["entities"][0]["view"]["t"], [0, 50])
        self.assertEqual(self.game["entities"][0]["view"]["cam_yaw"], [5, 1])

    def test_capture_history_is_not_summed_twice(self):
        self.assertEqual(self.game["zones"]["A"]["cap"], [[1000, -100], [2000, 100]])
        self.assertEqual(self.game["tickets"]["1"], [[0, 300], [1000, 290]])


class TestLightReplay(unittest.TestCase):
    def test_light_body_decodes_to_the_header_alone(self):
        light = _replay().light
        game = decode_replay_protobuf(_wrap(light, "light"))
        self.assertEqual(game["_id"], "4200000000000000002")
        self.assertEqual(game["players"]["111"]["name"], "Alice")
        self.assertNotIn("entities", game)
        self.assertNotIn("chat", game)
        self.assertNotIn("events", game)


if __name__ == "__main__":
    unittest.main()
