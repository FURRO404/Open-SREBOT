"""Schema v2 mapping tests.

The v1 module beside this one stays as it is: v1 payloads keep their own path
and their own content. This one covers only what v2 changed — the two breaking
changes, the new sections, the display names and the new optional fields.
"""
import sys
import unittest
from pathlib import Path

import zstandard as zstd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot.gamedata.spectra_protobuf import (  # noqa: E402
    decode_envelope,
    decode_replay_protobuf,
    message_classes,
)
from bot.gamedata.spectra_replay_normalize import normalize_spectra_replay  # noqa: E402


def _zstd(payload: bytes) -> bytes:
    return zstd.ZstdCompressor().compress(payload)


def _wrap(body, kind: str = "full") -> bytes:
    envelope = message_classes(1)["Envelope"](
        schema_version=2, kind=kind, body=body.SerializeToString()
    )
    return _zstd(envelope.SerializeToString())


def _replay():
    """A small v2 Replay covering every section this schema changed or added."""
    classes = message_classes(2)
    replay = classes["Replay"]()
    light = replay.light
    light.id = "463391108263081012"
    light.type = "sqb"
    light.winner_team = 2
    light.loser_team = 1
    light.winner_tag = "ABC"
    light.loser_tag = "XYZ"
    light.status = "completed"

    replay.pos_quant = 16
    replay.ang_quant = 256

    replay.map.tank_coord0.extend([-1024.0, -1024.0])
    replay.map.tank_coord1.extend([1024.0, 1024.0])
    replay.map.coord0.extend([-8192.0, -8192.0])
    replay.map.coord1.extend([8192.0, 8192.0])
    replay.map.sea_level = 0.0

    kill = replay.kills.add()
    kill.offender_uid = "111"
    kill.offender_unit_id = "tankModels/us_m1_abrams"
    kill.offender_unit_name = "M1 Abrams"
    kill.offender_pos.extend([160, 32, -160])
    kill.used_weapon_id = "152mm_xm578e1"
    kill.used_weapon_name = "XM578E1"
    kill.offended_uid = "222"
    kill.offended_unit_id = "tankModels/ussr_t_80b"
    kill.offended_unit_name = "T-80B"
    kill.offended_pos.extend([320, 16, 0])
    kill.time = 6000
    kill.weapon_type = "bullet"
    kill.death_reason_idx = 3
    kill.death_reason_id = "crewDeath"
    kill.death_reason_name = "Crew knocked out"

    damage = replay.damage.add()
    damage.offender_uid = "111"
    damage.offender_unit_id = "tankModels/us_m1_abrams"
    damage.offender_unit_name = "M1 Abrams"
    damage.offended_uid = "222"
    damage.offended_unit_id = "tankModels/ussr_t_80b"
    damage.offended_unit_name = "T-80B"
    damage.type = "critical"
    damage.afire = True
    damage.time = 5500

    award = replay.awards.add()
    award.uid = "111"
    award.award_id = "tank_die_hard"
    award.award_name = "Adamant"
    award.time = 6000
    award.stage = 2

    interception = replay.interceptions.add()
    interception.offender_uid = "111"
    interception.offender_unit_id = "tankModels/us_m1_abrams"
    interception.offender_unit_name = "M1 Abrams"
    interception.offended_uid = "222"
    interception.used_weapon_id = "trophy"
    interception.used_weapon_name = "Trophy"
    interception.intercepted_weapon_id = "fr_ss_11"
    interception.intercepted_weapon_name = "SS.11"
    interception.time = 7000

    hit = replay.hits.add()
    hit.time = 5400
    hit.offender_uid = "111"
    hit.offender_unit_id = "tankModels/us_m1_abrams"
    hit.offender_unit_name = "M1 Abrams"
    hit.offended_uid = "222"
    hit.offended_unit_id = "tankModels/ussr_t_80b"
    hit.offended_unit_name = "T-80B"
    hit.ammo_id = "152mm_xm578e1"
    hit.ammo_name = "XM578E1"
    hit.speed = 1450.5
    hit.travel_distance = 812.25
    hit.damaging = True
    hit.crit = True
    hit.exploded = False
    hit.penetration = True
    hit.ricochet = False
    hit.killed = True
    part = hit.damaged_parts.add()
    part.part_idx = 21
    part.part_id = "ammo_body_21_dm"
    part.part_name = "Ammo"

    burst = replay.shots.add()
    burst.time = 5000
    burst.uid = "111"
    burst.unit_id = "tankModels/us_m1_abrams"
    burst.unit_name = "M1 Abrams"
    burst.type = "burst"
    burst.mount = "bone_mg_aa_v_01"
    burst.rounds = 5
    burst.round_t.extend([100, 100, 100])
    burst.rounds_left = 495
    burst.ammo_id = "50cal_universal"
    burst.ammo_name = "Universal"

    single = replay.shots.add()
    single.time = 5400
    single.uid = "111"
    single.unit_id = "tankModels/us_m1_abrams"
    single.type = "single"
    single.mount = "bone_gun_barrel"
    single.rounds = 1
    single.rounds_left = 0

    entity = replay.entities.add()
    entity.uid = "111"
    entity.unit_id = "tankModels/us_m1_abrams"
    entity.unit_name = "M1 Abrams"
    entity.t.extend([0, 100])
    entity.x.extend([160, 16])
    entity.y.extend([32, 0])
    entity.z.extend([-160, -16])

    projectile = replay.projectiles.add()
    projectile.uid = "111"
    projectile.unit_id = "airModels/f_16a"
    projectile.unit_name = "F-16A"
    projectile.type = "rocket"
    projectile.weapon_id = "fr_ss_11"
    projectile.weapon_name = "SS.11"
    projectile.t.extend([0, 100])
    projectile.x.extend([160, 16])

    team1 = replay.tickets.add()
    team1.team = 1
    team1.t.extend([0, 1000])
    team1.v.extend([300, -10])
    team2 = replay.tickets.add()
    team2.team = 2
    team2.t.extend([0, 1000])
    team2.v.extend([300, -20])
    return replay


class TestEnvelope(unittest.TestCase):
    def test_the_body_decodes_with_the_version_it_names(self):
        version, kind, _body = decode_envelope(_wrap(_replay()))
        self.assertEqual((version, kind), (2, "full"))


class TestLightHeader(unittest.TestCase):
    def test_the_header_alone_still_maps(self):
        light = _replay().light
        game = decode_replay_protobuf(_wrap(light, "light"))
        self.assertEqual(game["_id"], "463391108263081012")
        # A squadron battle names its teams by tag, as in v1.
        self.assertEqual(game["winner"], "ABC")
        self.assertEqual(game["loser"], "XYZ")
        for key in ("events", "entities", "tickets", "map_info"):
            self.assertNotIn(key, game)


class TestBreakingChanges(unittest.TestCase):
    def setUp(self):
        self.game = decode_replay_protobuf(_wrap(_replay()))

    def test_tickets_stay_keyed_by_team_slot(self):
        self.assertEqual(self.game["tickets"]["1"], [[0, 300], [1000, 290]])
        self.assertEqual(self.game["tickets"]["2"], [[0, 300], [1000, 280]])

    def test_a_team_with_no_history_is_simply_absent(self):
        replay = _replay()
        del replay.tickets[1]
        game = decode_replay_protobuf(_wrap(replay))
        self.assertEqual(list(game["tickets"]), ["1"])

    def test_no_tickets_at_all_leaves_the_key_out(self):
        replay = _replay()
        del replay.tickets[:]
        self.assertNotIn("tickets", decode_replay_protobuf(_wrap(replay)))

    def test_the_award_id_keeps_the_legacy_award_key(self):
        self.assertEqual(
            self.game["events"]["awards"][0],
            {
                "uid": "111",
                "time": 6000,
                "award": "tank_die_hard",
                "award_name": "Adamant",
                "stage": 2,
            },
        )

    def test_a_one_off_award_carries_no_stage(self):
        replay = _replay()
        replay.awards[0].stage = 0
        game = decode_replay_protobuf(_wrap(replay))
        self.assertNotIn("stage", game["events"]["awards"][0])


class TestMapInfo(unittest.TestCase):
    def test_the_map_frame_is_kept_away_from_the_map_name_key(self):
        game = decode_replay_protobuf(_wrap(_replay()))
        self.assertNotIn("map", game)
        self.assertEqual(game["map_info"]["tank_coord0"], [-1024.0, -1024.0])
        self.assertEqual(game["map_info"]["coord1"], [8192.0, 8192.0])

    def test_a_sea_level_of_zero_is_a_value_and_is_kept(self):
        game = decode_replay_protobuf(_wrap(_replay()))
        self.assertEqual(game["map_info"]["sea_level"], 0.0)

    def test_an_unset_sea_level_is_left_out(self):
        replay = _replay()
        replay.map.ClearField("sea_level")
        game = decode_replay_protobuf(_wrap(replay))
        self.assertNotIn("sea_level", game["map_info"])

    def test_a_level_that_states_nothing_leaves_the_section_out(self):
        replay = _replay()
        replay.ClearField("map")
        self.assertNotIn("map_info", decode_replay_protobuf(_wrap(replay)))


class TestHits(unittest.TestCase):
    def setUp(self):
        self.hit = decode_replay_protobuf(_wrap(_replay()))["events"]["hits"][0]

    def test_the_row_names_both_vehicles_the_way_a_kill_does(self):
        self.assertEqual(self.hit["offender_unit"], "tankModels/us_m1_abrams")
        self.assertEqual(self.hit["offended_unit_name"], "T-80B")

    def test_a_reported_false_stays_false(self):
        self.assertIs(self.hit["ricochet"], False)
        self.assertIs(self.hit["exploded"], False)

    def test_the_round_carries_its_speed_and_distance(self):
        self.assertAlmostEqual(self.hit["speed"], 1450.5, places=3)
        self.assertAlmostEqual(self.hit["travel_distance"], 812.25, places=3)

    def test_damaged_parts_are_named(self):
        self.assertEqual(
            self.hit["damaged_parts"],
            [{"part_idx": 21, "part_id": "ammo_body_21_dm", "part_name": "Ammo"}],
        )

    def test_an_unreported_flag_is_absent_rather_than_false(self):
        replay = _replay()
        for field in ("speed", "travel_distance", "crit", "penetration", "ricochet"):
            replay.hits[0].ClearField(field)
        hit = decode_replay_protobuf(_wrap(replay))["events"]["hits"][0]
        for field in ("speed", "travel_distance", "crit", "penetration", "ricochet"):
            self.assertNotIn(field, hit)
        # The two plain booleans are always reported and stay.
        self.assertIn("damaging", hit)
        self.assertIn("killed", hit)

    def test_no_hits_leaves_the_bucket_out(self):
        replay = _replay()
        del replay.hits[:]
        self.assertNotIn("hits", decode_replay_protobuf(_wrap(replay))["events"])


class TestShots(unittest.TestCase):
    def setUp(self):
        self.shots = decode_replay_protobuf(_wrap(_replay()))["events"]["shots"]

    def test_burst_report_times_are_absolute_milliseconds(self):
        self.assertEqual(self.shots[0]["round_t"], [5100, 5200, 5300])

    def test_the_burst_names_its_barrel_and_its_belt(self):
        self.assertEqual(self.shots[0]["mount"], "bone_mg_aa_v_01")
        self.assertEqual(self.shots[0]["ammo_id"], "50cal_universal")
        self.assertEqual(self.shots[0]["rounds"], 5)
        self.assertEqual(self.shots[0]["rounds_left"], 495)

    def test_a_single_shot_carries_no_report_times(self):
        self.assertNotIn("round_t", self.shots[1])

    def test_a_dry_barrel_keeps_its_zero(self):
        self.assertEqual(self.shots[1]["rounds_left"], 0)


class TestDisplayNames(unittest.TestCase):
    def setUp(self):
        self.game = decode_replay_protobuf(_wrap(_replay()))

    def test_every_id_carries_its_name(self):
        kill = self.game["events"]["kills"][0]
        self.assertEqual(kill["offender_unit_name"], "M1 Abrams")
        self.assertEqual(kill["used_weapon_name"], "XM578E1")
        self.assertEqual(self.game["entities"][0]["unit_name"], "M1 Abrams")
        self.assertEqual(self.game["projectiles"][0]["unit_name"], "F-16A")
        self.assertEqual(self.game["events"]["damage"][0]["offended_unit_name"], "T-80B")
        row = self.game["events"]["interceptions"][0]
        self.assertEqual(row["used_weapon_name"], "Trophy")
        self.assertEqual(row["intercepted_weapon_name"], "SS.11")

    def test_a_name_the_game_never_gives_is_left_out(self):
        replay = _replay()
        replay.entities[0].unit_name = ""
        game = decode_replay_protobuf(_wrap(replay))
        self.assertNotIn("unit_name", game["entities"][0])


class TestKillDeathReason(unittest.TestCase):
    def test_the_reason_is_mapped_whole(self):
        kill = decode_replay_protobuf(_wrap(_replay()))["events"]["kills"][0]
        self.assertEqual(kill["death_reason_idx"], 3)
        self.assertEqual(kill["death_reason_id"], "crewDeath")
        self.assertEqual(kill["death_reason_name"], "Crew knocked out")
        self.assertEqual(kill["weapon_type"], "bullet")

    def test_a_zero_index_says_nothing_and_is_dropped(self):
        replay = _replay()
        replay.kills[0].death_reason_idx = 0
        kill = decode_replay_protobuf(_wrap(replay))["events"]["kills"][0]
        for field in ("death_reason_idx", "death_reason_id", "death_reason_name"):
            self.assertNotIn(field, kill)


class TestEndToEndWithTheNormalizer(unittest.TestCase):
    def setUp(self):
        self.game = normalize_spectra_replay(decode_replay_protobuf(_wrap(_replay())))

    def test_hit_unit_names_lose_their_model_prefix(self):
        hit = self.game["events"]["hits"][0]
        self.assertEqual(hit["offender_unit"], "us_m1_abrams")
        self.assertEqual(hit["offender_unit_model_path"], "tankModels/us_m1_abrams")

    def test_shot_unit_names_lose_their_model_prefix(self):
        shot = self.game["events"]["shots"][0]
        self.assertEqual(shot["unit"], "us_m1_abrams")
        self.assertEqual(shot["model_path"], "tankModels/us_m1_abrams")

    def test_tickets_are_not_summed_twice(self):
        self.assertEqual(self.game["tickets"]["1"], [[0, 300], [1000, 290]])

    def test_kill_positions_become_metres(self):
        kill = self.game["events"]["kills"][0]
        self.assertEqual(kill["offender_pos"], [10.0, 2.0, -10.0])


if __name__ == "__main__":
    unittest.main()
