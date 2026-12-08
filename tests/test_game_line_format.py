"""
Tests for format_game_line in bot/text.py (no Discord calls, no I/O).

"""

from bot.config import SITE_BASE_URL
from bot.text import format_game_line


def test_map_name_becomes_a_link_to_the_game_page():
    line = format_game_line("en", "a1b2c3", "Ash River", 1700000000)
    assert line == (
        f"**Game:** [Ash River]({SITE_BASE_URL}/games/a1b2c3) | <t:1700000000:R>"
    )


def test_missing_session_id_leaves_the_map_name_as_plain_text():
    line = format_game_line("en", None, "Ash River", 1700000000)
    assert line == "**Game:** Ash River | <t:1700000000:R>"


def test_empty_map_name_falls_back_to_the_unknown_map_text():
    line = format_game_line("en", "a1b2c3", "", 1700000000)
    assert line == (
        f"**Game:** [Unknown map]({SITE_BASE_URL}/games/a1b2c3) | <t:1700000000:R>"
    )


def test_mode_tag_is_stripped_from_the_map_name():
    line = format_game_line("en", "a1b2c3", "[Domination] Poland", 1700000000)
    assert line == (
        f"**Game:** [Poland]({SITE_BASE_URL}/games/a1b2c3) | <t:1700000000:R>"
    )


def test_missing_endtime_falls_back_to_the_unknown_time_text():
    line = format_game_line("en", "a1b2c3", "Ash River", None)
    assert line == (
        f"**Game:** [Ash River]({SITE_BASE_URL}/games/a1b2c3) | Unknown time"
    )


def test_markdown_in_the_map_name_is_escaped():
    line = format_game_line("en", "a1b2c3", "Test_Map*Name", 1700000000)
    assert line == (
        f"**Game:** [Test\\_Map\\*Name]({SITE_BASE_URL}/games/a1b2c3) | <t:1700000000:R>"
    )


def test_labels_follow_the_requested_locale():
    line = format_game_line("ru", "a1b2c3", "Ash River", 1700000000)
    assert line.startswith("**Игра:**")
