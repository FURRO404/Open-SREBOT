"""
Tests for the /session embeds and their session browser in bot/commands/matches.py.

One message carries the whole session: one embed for each row of two players,
then the overview last. The buttons step between sessions, not between pages, so the
index maths decides whether the oldest and newest slots are reachable.

Discord caps a message at 10 embeds and 6000 characters summed over all of
them, so a busy session has to trim. The colour bands are a stated
requirement: the squadron K/D decides whether the message reads as a bad
session or a good one.

"""


from discord import Color  # noqa: E402

from bot.commands import matches as session_cmd
from bot.services import stats
from bot.text import DEFAULT_FOOTER_CAT


class FakeUser:
    id = 1


def _row(uid, nick, vehicle, internal, session_id, ground, air, deaths, endtime,
         victor="Loss"):
    return (uid, nick, vehicle, internal, session_id, ground, air, deaths, endtime,
            victor)


def _report(rows, point_diffs=None, squadron_points=0, label="2026-09-24-EU"):
    report = stats.aggregate_session(rows, point_diffs or {}, squadron_points)
    report["slot"] = stats.resolve_slot(label)
    return report


#: Real internal names, so the comp classifier runs for real.
TANK = "ussr_t_80u_yt_cup_2019"    # T
FIGHTER = "nt_mig_23mld"           # F
HELI = "scout_ah_mk1"              # H


_REAL = (TANK, FIGHTER, HELI)


def _squad(players, vehicles=2, matches=3, name="P"):
    return [
        _row(str(uid), f"{name}{uid}", f"Vehicle {v}", _REAL[v % len(_REAL)],
             f"s{match}", 3, 1, 2, 100 + match)
        for uid in range(players) for v in range(vehicles) for match in range(matches)
    ]


def _crowd(players):
    """Long names and many vehicles, to run the limits down."""
    return [
        _row(str(uid), f"AVeryLongPlayerName{uid}", f"Some Long Vehicle Name {v} ▂",
             _REAL[v % len(_REAL)] + ("_x" * v), f"s{match}", 3, 1, 2, 100 + match)
        for uid in range(players) for v in range(5) for match in range(6)
    ]


def _player_fields(embeds):
    """Player fields only. The last embed is the overview, which holds comps."""
    return [f.name for e in embeds[:-1] for f in e.fields]


def _players_per_embed(embeds):
    return [len(e.fields) for e in embeds[:-1]]


# ============================================================================
# THE EMBEDS
# ============================================================================

def test_two_players_fit_one_embed_plus_the_overview():
    embeds = session_cmd.build_session_embeds(_report(_squad(2)), "DSPL", "en")
    assert len(embeds) == 2, len(embeds)
    assert _players_per_embed(embeds) == [2]
    # The overview carries no player field, only the comps table.
    assert [f.name for f in embeds[1].fields][-1] == "Comps Seen", embeds[1].fields
    print("PASS two players fit one embed plus the overview")


def test_the_overview_comes_last():
    embeds = session_cmd.build_session_embeds(_report(_squad(8), {}, 255), "DSPL", "en")
    last = embeds[-1]
    assert "+255 points" in last.description, last.description
    names = [f.name for f in last.fields]
    for want in ("Players", "Games", "Kills / Deaths", "K/D", "KPS"):
        assert want in names, (want, names)
    # and nowhere else
    assert all(f.name != "Players" for e in embeds[:-1] for f in e.fields)
    print("PASS the overview comes last")


def test_an_odd_player_count_leaves_the_last_row_half_full():
    embeds = session_cmd.build_session_embeds(_report(_squad(3)), "DSPL", "en")
    assert _players_per_embed(embeds) == [2, 1], _players_per_embed(embeds)
    print("PASS an odd player count leaves the last row half full")


def test_the_overview_holds_no_player_field():
    embeds = session_cmd.build_session_embeds(_report(_squad(3)), "DSPL", "en")
    assert all(" · " not in f.name for f in embeds[-1].fields), embeds[-1].fields
    print("PASS the overview holds no player field")


def test_each_row_of_two_players_is_its_own_embed():
    embeds = session_cmd.build_session_embeds(_report(_squad(14)), "DSPL", "en")
    assert _players_per_embed(embeds) == [2] * 7, _players_per_embed(embeds)
    assert all(f.inline for e in embeds[:-1] for f in e.fields)
    print("PASS each row of two players is its own embed")


def test_a_nineteenth_player_opens_a_second_page():
    report = _report(_squad(20, vehicles=1))
    first = session_cmd.build_session_embeds(report, "DSPL", "en", page=0)
    second = session_cmd.build_session_embeds(report, "DSPL", "en", page=1)
    assert len(first) == 10, len(first)
    assert len(_player_fields(first)) == 18
    assert len(_player_fields(second)) == 2
    assert first[-1].footer.text.endswith(f"· 1/2 · {DEFAULT_FOOTER_CAT}"), first[-1].footer.text
    assert second[-1].footer.text.endswith(f"· 2/2 · {DEFAULT_FOOTER_CAT}"), second[-1].footer.text
    # Every page repeats the overview.
    assert second[-1].description == first[-1].description
    print("PASS a nineteenth player opens a second page")


def test_the_overview_counts_wins_and_losses_per_match():
    rows = [
        _row("1", "One", "Strv 122B+", TANK, "s1", 1, 0, 1, 100, "Win"),
        _row("2", "Two", "T-80BVM", TANK, "s1", 1, 0, 1, 100, "Win"),
        _row("1", "One", "Strv 122B+", TANK, "s2", 1, 0, 1, 200, "Loss"),
    ]
    last = session_cmd.build_session_embeds(_report(rows), "DSPL", "en")[-1].description
    assert last.startswith("### 1W - 1L · "), last
    assert "WR" not in last, last
    grid = {f.name: f.value for f in session_cmd.build_session_embeds(_report(rows), "DSPL", "en")[-1].fields}
    assert grid["WR"] == "50.0%", grid
    title = session_cmd.build_session_embeds(_report(rows), "DSPL", "en")[0].title
    assert title == "DSPL - 50.0%", title
    print("PASS the overview counts wins and losses per match")


def test_a_session_with_nobody_in_it_is_just_the_overview():
    embeds = session_cmd.build_session_embeds(_report([]), "DSPL", "en")
    assert len(embeds) == 1, len(embeds)
    assert "DSPL" in embeds[0].description
    print("PASS a session with nobody in it is just the overview")


def test_only_the_first_embed_carries_the_title():
    embeds = session_cmd.build_session_embeds(_report(_squad(8)), "DSPL", "en")
    assert embeds[0].title.startswith("DSPL"), embeds[0].title
    assert all(not e.title for e in embeds[1:]), [e.title for e in embeds[1:]]
    print("PASS only the first embed carries the title")


def test_every_embed_carries_the_squadron_kd_colour():
    report = _report(_squad(8))
    embeds = session_cmd.build_session_embeds(report, "DSPL", "en")
    want = session_cmd._session_color(report["kd"])
    assert all(e.colour == want for e in embeds), [e.colour for e in embeds]
    print("PASS every embed carries the squadron K/D colour")


def test_a_players_vehicles_sit_in_that_players_field():
    rows = [
        _row("1", "One", "Strv 122B+", "a", "s1", 1, 0, 1, 100),
        _row("1", "One", "BMP-2M", "b", "s1", 1, 0, 1, 100),
        _row("2", "Two", "T-80BVM", "c", "s1", 1, 0, 1, 100),
    ]
    embeds = session_cmd.build_session_embeds(_report(rows), "DSPL", "en")
    by_player = {f.name: f.value for e in embeds for f in e.fields}
    one = next(v for k, v in by_player.items() if "One" in k)
    two = next(v for k, v in by_player.items() if "Two" in k)
    assert "Strv 122B+" in one and "BMP-2M" in one, one
    assert "T-80BVM" in two and "Strv 122B+" not in two, two
    print("PASS a player's vehicles sit in that player's field")


def _all_pages(report, lang="en"):
    count = max(1, len(session_cmd._session_pages(report, "DSPL", lang)))
    return [session_cmd.build_session_embeds(report, "DSPL", lang, page) for page in range(count)]


def test_every_player_lands_on_exactly_one_page():
    report = _report(_crowd(60))
    names = [n for page in _all_pages(report) for n in _player_fields(page)]
    assert len(names) == 60 and len(set(names)) == 60, (len(names), len(set(names)))
    print(f"PASS every player lands on exactly one page ({len(_all_pages(report))} pages)")


def test_a_page_past_the_end_shows_the_last_page():
    report = _report(_squad(3))
    assert _player_fields(session_cmd.build_session_embeds(report, "DSPL", "en", page=9)) == \
        _player_fields(session_cmd.build_session_embeds(report, "DSPL", "en", page=0))
    print("PASS a page past the end shows the last page")


def test_a_crowded_session_stays_inside_every_discord_limit():
    for players in (1, 4, 8, 9, 25, 60, 120):
        for lang in ("en", "ru", "zh-CN"):
            for embeds in _all_pages(_report(_crowd(players)), lang):
                assert 1 <= len(embeds) <= 10, (players, lang, len(embeds))
                for embed in embeds:
                    assert len(embed.title or "") <= 256, (players, lang)
                    assert len(embed.description or "") <= 4096, (players, lang)
                    assert len(embed.fields) <= 25, (players, lang)
                    for field in embed.fields:
                        assert len(field.name) <= 256, (players, lang, field.name)
                        assert len(field.value) <= 1024, (players, lang, field.name)
                total = sum(len(e) for e in embeds)
                assert total <= 6000, (players, lang, total)
    print("PASS a crowded session stays inside every Discord limit")


def test_each_kd_band_picks_its_colour():
    bands = [
        (0.00, Color.red()),
        (0.99, Color.red()),
        (1.00, Color.orange()),
        (1.09, Color.orange()),
        (1.10, Color.yellow()),
        (1.49, Color.yellow()),
        (1.50, Color.yellow()),     # "above 1.5 is green", so 1.5 itself is not
        (1.51, Color.green()),
        (9.00, Color.green()),
    ]
    wrong = [
        f"kd {kd} gave {session_cmd._session_color(kd)}, wanted {want}"
        for kd, want in bands
        if session_cmd._session_color(kd) != want
    ]
    assert not wrong, wrong
    print("PASS each K/D band picks its colour")


def test_the_kd_and_the_comp_take_the_colour_of_their_kd_band():
    assert session_cmd._session_kd_colour(0.99) == 1     # red
    assert session_cmd._session_kd_colour(1.05) == 3     # yellow
    assert session_cmd._session_kd_colour(1.5) == 3
    assert session_cmd._session_kd_colour(1.51) == 2     # green
    rows = [_row("1", "One", "Strv 122B+", TANK, "s1", 1, 0, 2, 100)]
    embeds = session_cmd.build_session_embeds(_report(rows), "DSPL", "en")
    value = embeds[0].fields[0].value
    # The row is bold white, and only the K/D (0.50) is red.
    assert "```ansi" in value and "\u001b[1;37mStrv 122B+" in value, value
    assert "\u001b[31m  0.50" in value, value
    comps = embeds[-1].fields[-1].value
    # W-L 0-1 red, Δ 0 white, K/D 0.50 red, KPS 1.00 yellow, all bold; the
    # first comp itself is plain white.
    assert "\u001b[31m   0-1" in comps, comps
    assert "\u001b[37m      0" in comps, comps
    assert "\u001b[31m   0.50" in comps, comps
    assert "\u001b[33m   1.00" in comps, comps
    assert "\u001b[0;37m1T " in comps, comps
    print("PASS the K/D and the comp take the colour of their K/D band")


def test_only_a_comp_that_gained_and_won_more_is_bold():
    rows = [
        # 1T: won its only match and gained points -> bold
        _row("1", "One", "x", TANK, "s1", 1, 0, 1, 100, "Win"),
        # 1F: won but lost points -> plain
        _row("1", "One", "x", FIGHTER, "s2", 1, 0, 1, 200, "Win"),
        # 1H: gained points but lost the match -> plain
        _row("1", "One", "x", HELI, "s3", 1, 0, 1, 300, "Loss"),
    ]
    report = stats.aggregate_session(rows, {}, 0, {"s1": 20, "s2": -5, "s3": 10})
    table = session_cmd._session_comp_table(report["comps"], "en")
    assert "\u001b[1;37m1T " in table, table
    assert "\u001b[0;37m1F " in table, table
    assert "\u001b[0;37m1H " in table, table
    print("PASS only a comp that gained and won more is bold")


def test_a_negative_point_change_keeps_its_sign():
    rows = [_row("1", "One", "A", "a", "s1", 1, 0, 1, 100)]
    embeds = session_cmd.build_session_embeds(_report(rows, {"1": -12}, -40), "DSPL", "en")
    assert "-40" in embeds[-1].description, embeds[-1].description
    assert "-12" in embeds[0].fields[0].name, embeds[0].fields[0].name
    print("PASS a negative point change keeps its sign")


def test_the_footer_names_the_session_and_the_title_does_not():
    embeds = session_cmd.build_session_embeds(_report(_squad(8)), "DSPL", "en")
    want = f"Session 2026-09-24-EU · {DEFAULT_FOOTER_CAT}"
    assert embeds[-1].footer.text == want, embeds[-1].footer.text
    assert all(e.footer.text is None for e in embeds[:-1])
    assert "2026-09-24-EU" not in embeds[0].title, embeds[0].title
    print("PASS the footer names the session and the title does not")


def test_the_table_heads_its_match_column_with_g_for_games():
    embeds = session_cmd.build_session_embeds(_report(_squad(1)), "DSPL", "en")
    head = embeds[0].fields[0].value.splitlines()[2]
    assert head.startswith("\u001b[0;1m") and head.endswith("\u001b[0m"), head
    assert head[6:-4].split() == ["Vehicle", "G", "K/D"], head
    print("PASS the table heads its match column with G for games")


def test_the_overview_lists_the_comps_that_were_seen():
    rows = [
        _row("1", "A", "x", TANK, "s1", 4, 0, 2, 100),
        _row("2", "B", "x", FIGHTER, "s1", 2, 0, 1, 100),
        _row("1", "A", "x", TANK, "s2", 1, 0, 1, 200),
        _row("2", "B", "x", TANK, "s2", 1, 0, 1, 200),
    ]
    report = stats.aggregate_session(
        rows, {}, 300, per_game_points={"s1": 212, "s2": -88})
    report["slot"] = stats.resolve_slot("2026-09-24-EU")

    overview = session_cmd.build_session_embeds(report, "DSPL", "en")[-1]
    comps = next(f for f in overview.fields if "Comp" in f.name).value
    assert "1F/1T" in comps, comps
    assert "2T" in comps, comps
    assert "+212" in comps and "-88" in comps, comps
    print("PASS the overview lists the comps that were seen")


def test_a_session_with_no_comps_grows_no_comp_field():
    embeds = session_cmd.build_session_embeds(_report([]), "DSPL", "en")
    assert embeds[-1].fields == [], embeds[-1].fields
    print("PASS a session with no comps grows no comp field")


def test_the_comp_table_stays_inside_the_field_cap():
    # Many distinct comps, so the table has to stop somewhere.
    rows = []
    for session in range(40):
        for slot in range(8):
            internal = (TANK, FIGHTER, HELI)[(session + slot) % 3]
            rows.append(_row(str(slot), f"P{slot}", "x", internal,
                             f"s{session}", 3, 1, 2, 100 + session))
    report = stats.aggregate_session(rows, {}, 0)
    report["slot"] = stats.resolve_slot("2026-09-24-EU")

    for lang in ("en", "ru", "zh-CN"):
        embeds = session_cmd.build_session_embeds(report, "DSPL", lang)
        for field in embeds[-1].fields:
            assert len(field.value) <= 1024, (lang, len(field.value))
        assert sum(len(e) for e in embeds) <= 6000, (lang, sum(len(e) for e in embeds))
    print("PASS the comp table stays inside the field cap")


# ============================================================================
# NAMES
# ============================================================================

def test_markdown_in_a_nick_is_escaped_rather_than_rendered():
    rows = [_row("1", "__Bold__*x*`y`", "A", "a", "s1", 1, 0, 1, 100)]
    name = session_cmd.build_session_embeds(_report(rows), "DSPL", "en")[0].fields[0].name
    assert "\\_\\_Bold\\_\\_" in name, name
    assert "\\*x\\*" in name, name
    print("PASS markdown in a nick is escaped rather than rendered")


def test_a_struck_through_nick_loses_its_overlay_marks():
    # U+0336 after each letter is what renders a name with a line through it.
    struck = "".join(c + "̶" for c in "Toothless")
    rows = [_row("1", struck, "A", "a", "s1", 1, 0, 1, 100)]
    name = session_cmd.build_session_embeds(_report(rows), "DSPL", "en")[0].fields[0].name
    assert name.startswith("Toothless"), repr(name)
    assert "̶" not in name, repr(name)
    print("PASS a struck-through nick loses its overlay marks")


def test_an_accent_survives_the_overlay_strip():
    rows = [_row("1", "Rénè_Ü", "A", "a", "s1", 1, 0, 1, 100)]
    name = session_cmd.build_session_embeds(_report(rows), "DSPL", "en")[0].fields[0].name
    assert "Rénè" in name, repr(name)
    print("PASS an accent survives the overlay strip")


def test_a_platform_suffix_goes_the_way_the_scoreboard_drops_it():
    rows = [
        _row("1", "kocury_PL@psn", "A", "a", "s1", 1, 0, 1, 100),
        _row("2", "someone@live", "A", "a", "s1", 1, 0, 1, 100),
    ]
    names = " ".join(f.name for f in session_cmd.build_session_embeds(
        _report(rows), "DSPL", "en")[0].fields)
    assert "@psn" not in names and "@live" not in names, names
    assert "kocury" in names and "someone" in names, names
    print("PASS a platform suffix goes the way the scoreboard drops it")


def test_a_backtick_in_a_vehicle_name_cannot_break_the_code_block():
    rows = [_row("1", "One", "Str`v 122B+", "a", "s1", 1, 0, 1, 100)]
    value = session_cmd.build_session_embeds(_report(rows), "DSPL", "en")[0].fields[0].value
    assert value.count("```") == 2, value
    print("PASS a backtick in a vehicle name cannot break the code block")


def test_a_nick_of_nothing_but_overlay_marks_still_names_the_field():
    rows = [_row("1", "̶̶̶", "A", "a", "s1", 1, 0, 1, 100)]
    name = session_cmd.build_session_embeds(_report(rows), "DSPL", "en")[0].fields[0].name
    assert name.strip(), repr(name)
    print("PASS a nick of nothing but overlay marks still names the field")


# ============================================================================
# THE SESSION BROWSER
# ============================================================================

_PLAYED = ["2026-09-24-EU", "2026-09-24-NA", "2026-09-23-EU", "2026-09-22-NA"]


def _view(label, played_labels=None):
    played = [stats.resolve_slot(x) for x in (played_labels or _PLAYED)]
    report = _report(_squad(2), label=label)
    return session_cmd.SessionView(report, "DSPL", 77, FakeUser(), played, "en")


def test_a_session_that_fits_one_page_has_no_page_buttons():
    view = _view("2026-09-24-EU")
    assert view.page_prev_btn not in view.children
    assert view.page_next_btn not in view.children
    print("PASS a session that fits one page has no page buttons")


def test_the_page_buttons_start_on_page_one():
    played = [stats.resolve_slot(x) for x in _PLAYED]
    report = _report(_squad(20, vehicles=1), label="2026-09-24-EU")
    view = session_cmd.SessionView(report, "DSPL", 77, FakeUser(), played, "en")
    assert view.page_next_btn in view.children
    assert view.page_label_btn.label == "1/2"
    assert view.page_prev_btn.disabled is True
    assert view.page_next_btn.disabled is False
    print("PASS the page buttons start on page one")


def test_the_newest_session_cannot_step_newer():
    view = _view("2026-09-24-EU")
    assert view.next_btn.disabled is True
    assert view.prev_btn.disabled is False
    print("PASS the newest session cannot step newer")


def test_the_oldest_session_cannot_step_older():
    view = _view("2026-09-22-NA")
    assert view.prev_btn.disabled is True
    assert view.next_btn.disabled is False
    print("PASS the oldest session cannot step older")


def test_a_middle_session_can_step_both_ways():
    view = _view("2026-09-23-EU")
    assert view.prev_btn.disabled is False
    assert view.next_btn.disabled is False
    print("PASS a middle session can step both ways")


def test_prev_goes_older_and_next_goes_newer():
    view = _view("2026-09-24-NA")
    assert view.index == 1
    assert view.played[view.index + 1].label == "2026-09-23-EU"   # prev, older
    assert view.played[view.index - 1].label == "2026-09-24-EU"   # next, newer
    print("PASS prev goes older and next goes newer")


def test_a_session_outside_the_played_list_disables_both_steps():
    # An explicit label for a slot the squadron sat out. The dropdown still works.
    view = _view("2026-09-20-EU")
    assert view.index == -1
    assert view.prev_btn.disabled is True
    assert view.next_btn.disabled is True
    print("PASS a session outside the played list disables both steps")


def test_the_picker_holds_the_played_sessions_and_marks_the_current_one():
    view = _view("2026-09-23-EU")
    labels = [o.label for o in view.slot_select.options]
    assert labels[0] == "Latest / ongoing"
    assert labels[1:] == _PLAYED, labels
    assert [o.label for o in view.slot_select.options if o.default] == ["2026-09-23-EU"]
    print("PASS the picker holds the played sessions and marks the current one")
