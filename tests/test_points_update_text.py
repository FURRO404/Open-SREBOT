"""The text of the points update and the leaderboard alarm."""
from bot.tasks import posts
from bot.text import discord_len


def _snap(n, base=1000):
    return {"total_points": 20000, "members": {str(900000 + i): {"nick": f"Member_{i:02d}", "points": base + i}
                                               for i in range(n)}}


def test_compare_points_counts_leavers_with_points():
    old, new = _snap(3), _snap(3, base=1010)
    del new["members"]["900002"]
    diffs, old_total = posts.compare_points(old, new)
    assert old_total == 20000
    assert diffs == {"900000": (10, 1010), "900001": (10, 1011), "900002": (-1002, 0)}


def test_long_change_lists_split_into_fields_under_the_limit():
    old, new = _snap(60), _snap(60, base=1100)
    changes = sorted(posts.compare_points(old, new)[0].items(), key=lambda kv: kv[1][1], reverse=True)
    stats = {uid: {"kdr": 1 + i / 10} for i, (uid, _) in enumerate(changes)}
    fields = posts._points_fields(changes, old, new, stats)
    assert len(fields) > 1
    assert all(discord_len(f) <= 1024 for f in fields)
    assert all(f.startswith(posts._POINTS_HEADER) and f.endswith("```") for f in fields)
    assert sum(f.count("Member_") for f in fields) == 60
    bold = sum(f.count("\u001b[1;37m") for f in fields)
    assert bold == 6  # the top tenth by KDR


def test_an_oversized_field_is_cut_and_marked():
    cut = posts._clamp_field("x" * 2000)
    assert discord_len(cut) <= 1024 and cut.endswith("(truncated)```")
    assert posts._clamp_field("short") == "short"


def test_placement_and_ordinals():
    assert posts.ordinal(1, "en") == "1st" and posts.ordinal(12, "en") == "12th" and posts.ordinal(23, "en") == "23rd"
    assert posts.ordinal(3, "de") == "3."
    assert posts._placement_line("en", "Alpha", 5, 5) == ""
    assert posts._placement_line("en", "Alpha", None, 5) == ""
    assert "4th" in posts._placement_line("en", "Alpha", 5, 4)


def test_leaderboard_change_markers():
    assert posts._change(10, 7) == "(🌲 3)"
    assert posts._change(7, 10) == "(🔻 3)"
    assert posts._change(5, 5) == ""
    assert posts._change(55.0, 50.0, precision=1, suffix="%", show_diff=False) == "(🌲 55.0%)"
    by_position = {0: {"clanrating": 30000}, 1: {"clanrating": 29000}}
    assert posts._position_change({"position": 1, "clanrating": 29000}, {"position": 3}, by_position) == \
        ("(🌲 2)", "(1,000 Behind)")
    assert posts._position_change({"position": 0, "clanrating": 30000}, {}, by_position) == ("🆕", "")
