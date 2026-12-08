"""Small autolog helpers: team names, the winner, the bar colour and the log buttons' text."""
from bot.autolog import post, teams


class _Table:
    def get_translate(self, key):
        return {"us_m1": "M1 Abrams"}.get(key)


def _teams():
    return [{"squadron": "ALPHA", "players": [{"vehicle": "us_m1"}, {"vehicle": "xx_unknown"}, {}]},
            {"squadron": "BRAVO", "players": []}]


def test_vehicle_names_with_and_without_internal_fallback():
    with_fallback, without = _teams(), _teams()
    teams.translate_vehicles(with_fallback, _Table(), internal_fallback=True)
    teams.translate_vehicles(without, _Table(), internal_fallback=False)
    assert [p["vehicle_new"] for p in with_fallback[0]["players"]] == ["M1 Abrams", "xx_unknown", "DISCONNECTED"]
    assert [p["vehicle_new"] for p in without[0]["players"]] == ["M1 Abrams", None, "DISCONNECTED"]
    assert with_fallback[0]["players"][2]["vehicle"] == "DISCONNECTED"


def test_team_squadrons_skip_blank_and_unknown():
    assert teams.team_squadrons([{"squadron": "A"}, {"squadron": "B"}, {"squadron": "C"}]) == ["A", "B"]
    assert teams.team_squadrons([{"squadron": " "}, {"squadron": "unknown"}]) == []
    assert teams.team_squadrons([None]) == []


def test_winner_falls_back_to_the_winner_index():
    two = [{"squadron": "A"}, {"squadron": "B"}]
    assert teams.winner_squadron({}, two, "A") == "A"
    assert teams.winner_squadron({"winner": 1}, two, None) == "B"
    assert teams.winner_squadron({"winner": 2}, two, None) is None


async def test_names_resolve_per_team(monkeypatch):
    async def resolve(shorts=(), tags=()):
        name = (list(shorts) or list(tags))[0]
        return [{"long_name": f"{name} Long", "short_name": name}] if name != "NONE" else []

    monkeypatch.setattr(teams, "resolve_clans", resolve)
    two = [{"squadron": "A"}, {"squadron_tagged": "-B-"}, {"squadron": "NONE"}, {}]
    await teams.resolve_team_names(two)
    assert two[0] == {"squadron": "A", "squadron_long": "A Long", "squadron_short": "A"}
    assert two[1]["squadron_long"] == "-B- Long"
    assert "squadron_long" not in two[2] and "squadron_long" not in two[3]


def test_bar_color():
    assert post._bar_color(True, "A", "A", "B") == "draw"
    assert post._bar_color(False, "A", "A", "B") == "win"
    assert post._bar_color(False, "B", "A", "B") == "loss"
    assert post._bar_color(False, None, "A", "B") == "not_set"
    assert post._bar_color(False, "C", "A", "B") == "not_involved"


def test_long_logs_split_on_line_boundaries():
    lines = [f"line {i:03d} " + "x" * 90 for i in range(60)]
    chunks = post._chunk_lines(lines)
    assert len(chunks) > 1
    assert all(len(c) <= 1800 for c in chunks)
    assert "\n".join(chunks).split("\n") == lines


def test_chat_lines_are_coloured_by_team():
    data = {"winning_team_squadron": "ALPHA", "losing_team_squadron": "BRAVO", "chat_log": [
        "[00:01] [TEAM] [ALPHA] `Pilot09`: push",
        "[00:02] [all] [BRAVO] `Pilot01`: gg",
        "server message",
    ]}
    assert post._format_chat_lines(data) == [
        "\u001b[1;32m[00:01] [T] [ALPHA] Pilot09: push",
        "\u001b[0;31m[00:02] [A] [BRAVO] Pilot01: gg",
        "\u001b[0;37mserver message",
    ]
