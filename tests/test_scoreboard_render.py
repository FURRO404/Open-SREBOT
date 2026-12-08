"""The scoreboard image: its helpers always, the full render when the game art is present."""
import pytest
from PIL import Image

from bot.config import FONTS_DIR, ICONS_DIR
from bot.render import scoreboard as sb

needs_art = pytest.mark.skipif(
    not (FONTS_DIR / "arial_unicode_ms.otf").is_file() or not ICONS_DIR.is_dir(),
    reason="needs the game fonts and icons (SREBOT_GAMEDATA_DIR)",
)


def test_points_color_scale():
    assert sb.get_pts_color(None) == (180, 180, 180, 255)
    assert sb.get_pts_color(900) == (0, 255, 0, 255)
    assert sb.get_pts_color(1550) == (127, 255, 0, 255)
    assert sb.get_pts_color(1600) == (255, 255, 0, 255)
    assert sb.get_pts_color(1750) == (255, 140, 0, 255)
    assert sb.get_pts_color(1850) == (255, 60, 0, 255)
    assert sb.get_pts_color(2500) == (255, 0, 0, 255)


def test_win_rate_color_scale():
    assert sb.get_gradient_color(0) == (255, 0, 0, 255)
    assert sb.get_gradient_color(50) == (255, 255, 0, 255)
    assert sb.get_gradient_color(100) == (0, 255, 0, 255)
    assert sb.get_gradient_color(150) == (0, 255, 0, 255)


def test_duration_and_delay_text():
    assert sb._format_duration(383) == "Duration: 00:06:23"
    assert sb._format_duration(0) is None
    assert sb._format_duration("x") is None
    assert sb.Board._delivery_delay(None, 100) is None
    assert sb.Board._delivery_delay(130, 100) is None
    assert sb.Board._delivery_delay(400, 100) == 300


def test_squad_diffs_match_long_then_short_name():
    diffs = {"Alpha Wolves": {"diff_total": 5}, "BRAVO": {"diff_total": -3}}
    assert sb._match_squad_diffs(diffs, {"squadron_long": "alpha  wolves"}) == {"diff_total": 5}
    assert sb._match_squad_diffs(diffs, {"squadron": "bravo"}) == {"diff_total": -3}
    assert sb._match_squad_diffs(diffs, {"squadron": "CHRLY"}) is None
    assert sb._match_squad_diffs([], {"squadron": "BRAVO"}) is None


def test_session_record():
    assert sb._winloss({"A": {"wins": 7, "losses": 3}}, "A") == ("7", "3", "70%", sb.get_gradient_color(70))
    assert sb._winloss({}, "A") is None


def _team(squadron, n, deaths=1):
    return {
        "squadron": squadron,
        "players": [
            {"uid": 1000 + n * 10 + i, "nick": f"{squadron}_{i}", "vehicle": "us_m1a2_abrams",
             "vehicle_new": "M1A2 Abrams", "air_kills": i % 2, "ground_kills": i, "assists": 1,
             "deaths": deaths, "captures": 0, "score": 100 * i}
            for i in range(n)
        ],
    }


@needs_art
@pytest.mark.parametrize("diffs", [None, {"ALPHA": {"diff_total": 12, "points_diff": {"1000": 5},
                                                    "current_points": {"1000": 1700}}}])
def test_render_writes_a_scaled_png(tmp_path, diffs):
    out = tmp_path / "board.png"
    sb._create_scoreboard_sync(
        {"utc_timestamp": 1797000000, "session_id": "abc123", "received_unix": 1797000400, "duration": 600,
         "cluster": "EU"},
        "ALPHA", _team("ALPHA", 8), _team("BRAVO", 8), "[Domination] Red Desert", str(out),
        bar_color="win", diffs=diffs, WL={"ALPHA": {"wins": 2, "losses": 1}}, level_path="levels/no_such_level.bin",
    )
    with Image.open(out) as img:
        assert img.mode == "RGB"
        w, h = sb._load_background("levels/no_such_level.bin").size
        assert img.size == (int(w * sb.OUTPUT_SCALE), int(h * sb.OUTPUT_SCALE))


@needs_art
def test_render_handles_empty_teams_and_draws(tmp_path):
    out = tmp_path / "draw.png"
    sb._create_scoreboard_sync({"utc_timestamp": "1797000000", "session_id": "s"}, "", _team("A", 0),
                               _team("B", 3, deaths=0), "Map", str(out), bar_color="draw", is_draw=True)
    assert out.stat().st_size > 1000
