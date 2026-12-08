"""
Tests for reading point diffs out of the Spectra frame (bot/autolog/post.py)
(no network — the game API fallback is stubbed).

Spectra sends each squadron's points before and after the match on ``clan_elo``,
and each player's on ``elo``. Those are point-in-time, so they stay correct
however late the replay is processed. A live lookup on a backlogged replay
returns the squadron's points as they stand now, which is why a late scoreboard
showed a diff of zero. Coverage is per squadron, so one team can come from the
frame while the other falls back.

"""
import pytest

from bot.autolog import post


def _team(long_name, start, end, players):
    """players: list of (uid, points_start, points_end); None start means no elo."""
    team = {"squadron": long_name[:4].upper(), "squadron_long": long_name, "players": []}
    if start is not None:
        team["points_start"] = start
        team["points_end"] = end
    for uid, p_start, p_end in players:
        p = {"uid": uid, "nick": f"p{uid}"}
        if p_start is not None:
            p["points_start"] = p_start
            p["points_end"] = p_end
        team["players"].append(p)
    return team


# A squadron that went 11026 -> 11282.
WITH_ELO = _team("Alpha Wolves", 11026, 11282, [("1", 666, 665), ("2", 700, 760)])
# A squadron Spectra sent no elo for at all.
NO_ELO = _team("Bravo Company", None, None, [("3", None, None), ("4", None, None)])


class DiffSpy:
    """Stands in for get_point_diff; records which teams reached the game API."""

    def __init__(self):
        self.calls = []

    async def __call__(self, sid, team):
        self.calls.append(team["squadron_long"])
        return {"9": 5}, 50, {"9": 55, "total": 900}


@pytest.fixture
def spy(monkeypatch):
    spy = DiffSpy()
    monkeypatch.setattr(post, "get_point_diff", spy)
    monkeypatch.setattr(post, "record_frame_points", lambda *a, **k: None)
    return spy


async def test_frame_values_are_used_without_the_api(spy):

    diffs = await post.get_points_diffs("abc", 0, "", {}, {"teams": [WITH_ELO]})

    assert spy.calls == [], f"the game API was called anyway: {spy.calls}"
    got = diffs["Alpha Wolves"]
    assert got["diff_total"] == 256, got
    assert got["points_diff"] == {"1": -1, "2": 60}, got
    assert got["current_points"] == {"1": 665, "2": 760, "total": 11282}, got


async def test_missing_frame_falls_back_to_the_api(spy):

    diffs = await post.get_points_diffs("abc", 0, "", {}, {"teams": [NO_ELO]})

    assert spy.calls == ["Bravo Company"], spy.calls
    assert diffs["Bravo Company"]["diff_total"] == 50


async def test_one_team_each_way(spy):
    """Spectra omits a whole squadron at a time, so both paths run in one game."""

    diffs = await post.get_points_diffs("abc", 0, "", {}, {"teams": [WITH_ELO, NO_ELO]})

    assert spy.calls == ["Bravo Company"], spy.calls
    assert diffs["Alpha Wolves"]["diff_total"] == 256
    assert diffs["Bravo Company"]["diff_total"] == 50


async def test_a_player_without_elo_sends_the_team_to_the_api(spy):
    """A half-filled team must not mix a real delta with a guessed zero."""
    partial = _team("Partial", 100, 120, [("1", 10, 12), ("2", None, None)])

    await post.get_points_diffs("abc", 0, "", {}, {"teams": [partial]})

    assert spy.calls == ["Partial"], spy.calls


async def test_a_player_starting_at_zero_reports_no_change(spy):
    """Matches the game API rule: no prior points means no reported change."""
    team = _team("Zeroes", 100, 120, [("1", 0, 20), ("2", 5, 8)])

    diffs = await post.get_points_diffs("abc", 0, "", {}, {"teams": [team]})

    assert spy.calls == []
    assert diffs["Zeroes"]["points_diff"] == {"1": 0, "2": 3}, diffs["Zeroes"]
