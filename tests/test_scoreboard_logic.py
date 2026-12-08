"""
Pure-logic tests for bot/render/scoreboard.py comparison helpers.

"""
from bot.render.scoreboard import _normalize_squad_key, _team_squad_identities, _unwrap_tagged_squadron


def test_tagged_squadron_unwraps_one_character_each_side():
    assert _unwrap_tagged_squadron("┾_ABC_┿") == "_ABC_"
    assert _unwrap_tagged_squadron("═DEFGH║") == "DEFGH"


def test_raw_squadron_punctuation_is_preserved():
    team = {"squadron": "_ABC_", "squadron_tagged": "┾_ABC_┿"}
    identities = _team_squad_identities(team)
    assert _normalize_squad_key("_ABC_") in identities
    assert _normalize_squad_key("ABC") not in identities


def test_winner_identity_keeps_the_underscores():
    team = {"squadron": "_ABC_", "squadron_tagged": "┾_ABC_┿"}
    assert _normalize_squad_key("_ABC_") in _team_squad_identities(team)
