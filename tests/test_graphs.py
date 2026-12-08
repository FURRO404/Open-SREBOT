"""The /sq-stats charts draw a PNG from plain data."""
from bot.render import graphs

T0 = 1_760_000_000


def test_all_three_charts_draw():
    timestamps = [T0 + i * 3600 for i in range(12)]
    scores = [1000 + (i // 2) * 15 for i in range(12)]
    path, dates, ticks, labels = graphs.draw_score_chart("Alpha Squad", timestamps, scores)
    assert path.stat().st_size > 0 and len(dates) == 12 and len(ticks) == len(labels)
    path.unlink()

    players = {
        "1": {"nick": "one", "points": [100 + i for i in range(12)]},
        "2": {"nick": "two", "points": [200 - i for i in range(12)]},
    }
    for refined in (False, True):
        path = graphs.draw_player_chart("Alpha Squad", players, dates, ticks, labels, refined)
        assert path.stat().st_size > 0
        path.unlink()

    histories = {
        "Alpha Squad": {"short_name": "ALPH", "position": 4, "timestamps": timestamps, "scores": scores},
        "Beta Squad": {"short_name": "BETA", "position": 5, "timestamps": timestamps,
                       "scores": [1040 - i for i in range(12)]},
    }
    path = graphs.draw_comparison_chart("Alpha Squad", histories)
    assert path.stat().st_size > 0
    path.unlink()
