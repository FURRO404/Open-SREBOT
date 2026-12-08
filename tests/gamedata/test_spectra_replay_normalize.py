from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot.gamedata.spectra_replay_normalize import normalize_spectra_replay, strip_model_prefix


def test_expands_v3_entity_delta_columns_to_legacy_path() -> None:
    replay = {
        "entities": [
            {
                "uid": "1",
                "unit": "tankModels/ussr_kv_220",
                "t": [1000, 250, 250],
                "x": [1600, 16, -32],
                "y": [64, 0, 16],
                "z": [-3200, 160, 0],
            }
        ]
    }

    normalized = normalize_spectra_replay(replay)

    entity = normalized["entities"][0]
    assert entity["unit"] == "ussr_kv_220"
    assert entity["model_path"] == "tankModels/ussr_kv_220"
    assert entity["path"] == [
        [1000, 100.0, 4.0, -200.0],
        [1250, 101.0, 4.0, -190.0],
        [1500, 99.0, 5.0, -190.0],
    ]


def test_expands_v3_ticket_delta_columns_to_legacy_rows() -> None:
    replay = {"tickets": {"1": [[0, 1000, 500], [16000, -20, -30]]}}

    normalized = normalize_spectra_replay(replay)

    assert normalized["tickets"]["1"] == [
        [0, 16000],
        [1000, 15980],
        [1500, 15950],
    ]


def test_strips_event_unit_model_prefixes_but_preserves_model_path() -> None:
    replay = {
        "events": {
            "kills": [
                {
                    "offender_unit": "airModels/spitfire_ix_usa",
                    "offended_unit": "tankModels/ussr_kv_220",
                    "offender_pos": [1600, 320, -800],
                    "offended_pos": [3200, 64, -1600],
                }
            ]
        },
        "players": {
            "1": {"units": [{"unit": "tankModels/ussr_kv_220"}]},
        },
    }

    normalized = normalize_spectra_replay(replay)
    kill = normalized["events"]["kills"][0]

    assert strip_model_prefix("tankModels/ussr_kv_220") == "ussr_kv_220"
    assert kill["offender_unit"] == "spitfire_ix_usa"
    assert kill["offender_unit_model_path"] == "airModels/spitfire_ix_usa"
    assert kill["offended_unit"] == "ussr_kv_220"
    assert kill["offended_unit_model_path"] == "tankModels/ussr_kv_220"
    assert kill["offender_pos"] == [100.0, 20.0, -50.0]
    assert kill["offended_pos"] == [200.0, 4.0, -100.0]
    assert normalized["players"]["1"]["units"][0]["unit"] == "ussr_kv_220"


def test_casefolds_unit_names_spectra_no_longer_lowercases() -> None:
    """Spectra stopped lowercasing internal unit names; we do it instead.

    Everything downstream is case-sensitive and was built against already-lowered
    names — SQLite's ``UNIQUE``/``GROUP BY`` on ``vehicle_internal``, the
    lowercase icon files — so a mixed-case name would silently split one vehicle
    into two rather than fail anywhere visible.
    """
    replay = {
        "entities": [{"uid": "1", "unit": "tankModels/USSR_KV_220",
                      "t": [1000], "x": [1600], "y": [64], "z": [-3200]}],
        "projectiles": [{"uid": "2", "unit": "tankModels/USSR_ZPRK_2S6",
                         "t": [1000], "x": [1600], "y": [64], "z": [-3200]}],
        "events": {"kills": [{"offender_unit": "airModels/Spitfire_Mk_IX_USA",
                              "offended_unit": "USSR_KV_220"}]},
        "players": {"1": {"units": [{"unit": "tankModels/US_M1_Abrams"}]}},
    }

    normalized = normalize_spectra_replay(replay)
    kill = normalized["events"]["kills"][0]

    assert strip_model_prefix("tankModels/USSR_KV_220") == "ussr_kv_220"
    # A bare name with no prefix is casefolded too.
    assert strip_model_prefix("USSR_KV_220") == "ussr_kv_220"
    assert normalized["entities"][0]["unit"] == "ussr_kv_220"
    assert normalized["projectiles"][0]["unit"] == "ussr_zprk_2s6"
    assert kill["offender_unit"] == "spitfire_mk_ix_usa"
    assert kill["offended_unit"] == "ussr_kv_220"
    assert normalized["players"]["1"]["units"][0]["unit"] == "us_m1_abrams"
    # The prefix is echoed back as sent; only the name after it is lowered.
    assert normalized["entities"][0]["model_path"] == "tankModels/ussr_kv_220"
    assert kill["offender_unit_model_path"] == "airModels/spitfire_mk_ix_usa"


def test_aliases_sqb_hull_angles_to_legacy_names() -> None:
    replay = {
        "entities": [
            {
                "uid": "1",
                "unit": "tankmodels/germ_leopard_2a4",
                "t": [1000, 250],
                "x": [1600, 16],
                "y": [64, 0],
                "z": [-3200, 160],
                "hull_yaw": [569, -3],
                "hull_pitch": [1, 0],
                "hull_roll": [3, -1],
            }
        ]
    }

    entity = normalize_spectra_replay(replay)["entities"][0]

    # Aliased, still delta-encoded (fixed-point radians * 256, accumulated by
    # the consumer), and the hull_* originals are left intact.
    assert entity["yaw"] == [569, -3]
    assert entity["pitch"] == [1, 0]
    assert entity["roll"] == [3, -1]
    assert entity["hull_yaw"] == [569, -3]


def test_keeps_camera_and_aim_on_their_own_time_axis() -> None:
    # view_t deliberately has a different sample count and cadence from t -
    # it cannot be resampled onto the position axis, so it stays separate.
    replay = {
        "entities": [
            {
                "uid": "1",
                "unit": "tankmodels/germ_leopard_2a4",
                "t": [1000, 250],
                "x": [1600, 16],
                "y": [64, 0],
                "z": [-3200, 160],
                "view_t": [1200, 100, 100],
                "cam_yaw": [-1040, 0, -9],
                "cam_pitch": [51, 0, 4],
                "cam_roll": [0, 1, -1],
                "aim_yaw": [570, -1, 0],
                "aim_pitch": [-2, -1, 0],
            }
        ]
    }

    entity = normalize_spectra_replay(replay)["entities"][0]

    assert entity["view"]["t"] == [1200, 1300, 1400]
    assert entity["view"]["cam_yaw"] == [-1040, 0, -9]
    assert entity["view"]["aim_pitch"] == [-2, -1, 0]
    assert len(entity["view"]["t"]) != len(entity["path"])


def test_omits_view_when_no_such_axis_is_present() -> None:
    replay = {"entities": [{"uid": "1", "t": [1000], "x": [1600], "y": [64], "z": [-3200]}]}

    assert "view" not in normalize_spectra_replay(replay)["entities"][0]


def test_expands_projectile_delta_columns() -> None:
    replay = {
        "projectiles": [
            {
                "uid": "1",
                "type": "rocket",
                "unit": "tankModels/ussr_zprk_2s6",
                "t": [1000, 250],
                "x": [1600, 16],
                "y": [64, 0],
                "z": [-3200, 160],
            }
        ]
    }

    projectile = normalize_spectra_replay(replay)["projectiles"][0]

    assert projectile["unit"] == "ussr_zprk_2s6"
    assert projectile["model_path"] == "tankModels/ussr_zprk_2s6"
    assert projectile["path"] == [[1000, 100.0, 4.0, -200.0], [1250, 101.0, 4.0, -190.0]]


def test_folds_projectiles_into_entities_as_weapon_entities() -> None:
    # sqb moved the shots out of `entities`, where every consumer reads them.
    # Copy them back in, and key them the way a weapon entity is keyed: the
    # missile's own weapon_id as the unit, the launcher as the owner, and a
    # uid of its own, because one uid fires many shots.
    replay = {
        "entities": [
            {"uid": "7", "unit": "fa_18c_early", "t": [1000], "x": [1600],
             "y": [64], "z": [-3200]}
        ],
        "projectiles": [
            {
                "uid": "7",
                "type": "rocket",
                "unit": "fa_18c_early",
                "weapon_id": "us_aim7p_sparrow",
                "t": [1000, 250],
                "x": [1600, 16],
                "y": [64, 0],
                "z": [-3200, 160],
                "yaw": [12, 3],
            },
            {
                "uid": "7",
                "type": "rocket",
                "unit": "fa_18c_early",
                "weapon_id": "us_aim7p_sparrow",
                "t": [2000],
                "x": [1600],
                "y": [64],
                "z": [-3200],
            },
        ],
    }

    entities = normalize_spectra_replay(replay)["entities"]

    assert len(entities) == 3
    assert entities[0]["uid"] == "7"  # the aircraft is left where it was
    first, second = entities[1], entities[2]
    assert first["weapon"] == "rocket"
    assert first["owner"] == "7"
    assert first["unit"] == "us_aim7p_sparrow"
    assert first["path"] == [[1000, 100.0, 4.0, -200.0], [1250, 101.0, 4.0, -190.0]]
    assert first["yaw"] == [12, 3]  # left delta-encoded, as a vehicle's is
    # Two shots from one launcher must not collide on one uid.
    assert first["uid"] != second["uid"]


def test_keeps_projectiles_out_of_entities_without_a_weapon_type() -> None:
    # An unknown type is not a missile the viewer can name or draw, and
    # guessing one would put a phantom entity on the map.
    replay = {
        "entities": [{"uid": "1", "unit": "ussr_kv_220", "t": [1000], "x": [1600],
                      "y": [64], "z": [-3200]}],
        "projectiles": [{"uid": "1", "unit": "ussr_kv_220", "t": [1000], "x": [1600],
                         "y": [64], "z": [-3200]}],
    }

    assert len(normalize_spectra_replay(replay)["entities"]) == 1


def test_leaves_legacy_payloads_untouched() -> None:
    # A pre-sqb payload must round-trip unchanged - no view key, no aliasing,
    # and an already-absolute path is never rebuilt from columns.
    replay = {
        "entities": [
            {
                "uid": "1",
                "unit": "ussr_kv_220",
                "path": [[1000, 100.0, 4.0, -200.0]],
                "yaw": [12, 3],
            }
        ]
    }

    entity = normalize_spectra_replay(replay)["entities"][0]

    assert entity["path"] == [[1000, 100.0, 4.0, -200.0]]
    assert entity["yaw"] == [12, 3]
    assert "view" not in entity


def test_position_scale_follows_pos_quant() -> None:
    # The Protobuf format states its own divisor. A payload that carries
    # pos_quant must be scaled by it, not by the historical 16.
    replay = {
        "pos_quant": 32,
        "entities": [{"uid": "1", "unit": "ussr_kv_220", "t": [1000], "x": [3200],
                      "y": [128], "z": [-6400]}],
        "projectiles": [{"uid": "1", "unit": "ussr_kv_220", "t": [1000], "x": [3200],
                         "y": [128], "z": [-6400]}],
        "events": {"kills": [{"offender_uid": "1", "offender_pos": [3200, 128, -6400]}]},
    }

    normalized = normalize_spectra_replay(replay)

    assert normalized["entities"][0]["path"] == [[1000, 100.0, 4.0, -200.0]]
    assert normalized["projectiles"][0]["path"] == [[1000, 100.0, 4.0, -200.0]]
    assert normalized["events"]["kills"][0]["offender_pos"] == [100.0, 4.0, -200.0]


def test_position_scale_defaults_to_sixteen() -> None:
    # Every payload written before pos_quant existed used 16.
    replay = {"entities": [{"uid": "1", "unit": "ussr_kv_220", "t": [1000], "x": [1600],
                            "y": [64], "z": [-3200]}]}

    assert normalize_spectra_replay(replay)["entities"][0]["path"] == [
        [1000, 100.0, 4.0, -200.0]
    ]


def test_protobuf_zones_and_tickets_pass_through() -> None:
    # spectra_protobuf already expands these to absolute rows; expanding them
    # again would double every timestamp.
    replay = {
        "zones": {"A": {"center": [1.0, 2.0, 3.0], "radius": 40.0,
                        "cap": [[1000, -100], [2000, 100]]}},
        "tickets": {"1": [[0, 300], [1000, 290]], "2": [[0, 300], [1000, 280]]},
    }

    normalized = normalize_spectra_replay(replay)

    assert normalized["zones"] == replay["zones"]
    assert normalized["tickets"] == replay["tickets"]
