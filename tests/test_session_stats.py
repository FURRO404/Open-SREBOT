"""
Tests for bot/services/stats.py — the data layer behind /session.

Two halves. The first pins the SQB slot maths: which window a label names,
which window "latest" picks inside and outside a slot, and how a live slot
clamps its end. The second pins the aggregation: matches counted per distinct
session, K/D over deaths, KPS over matches, and the point change joined on
session id.

"""
import sqlite3
from datetime import datetime, timezone

from bot.services import stats
from bot.storage.files import compress_json


def _utc(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


def _row(uid, nick, vehicle, internal, session_id, ground, air, deaths, endtime,
         victor="Loss"):
    """One player_games_hist row in the order gather_session_rows returns."""
    return (uid, nick, vehicle, internal, session_id, ground, air, deaths, endtime,
            victor)


#: Real internal names, one per type the scoreboard notation knows about.
TANK = "ussr_t_80u_yt_cup_2019"    # T
LIGHT = "ussr_t_80"                # L
FIGHTER = "nt_mig_23mld"           # F
BOMBER = "tu_95m"                  # B
HELI = "scout_ah_mk1"              # H
SPAA = "ussr_9a35_m2"              # AA


# ============================================================================
# SLOT WINDOWS
# ============================================================================

def test_label_names_the_region_and_the_utc_date_of_the_slot_start():
    slot = stats.resolve_slot("2026-09-24-EU")
    assert slot.label == "2026-09-24-EU"
    assert slot.region == "EU"
    assert slot.start_ts == int(_utc(2026, 9, 24, 14).timestamp())
    print("PASS label names the region and the UTC date")


def test_a_finished_slot_carries_the_end_grace():
    slot = stats.resolve_slot("2026-09-24-EU", now=_utc(2026, 9, 25, 12))
    expected = int(_utc(2026, 9, 24, 22).timestamp()) + stats.SLOT_END_GRACE_MIN * 60
    assert slot.end_ts == expected, slot.end_ts
    assert slot.ongoing is False
    print("PASS a finished slot carries the end grace")


def test_a_live_slot_is_ongoing_and_clamps_its_end_to_now():
    now = _utc(2026, 9, 24, 17, 30)
    slot = stats.resolve_slot("2026-09-24-EU", now=now)
    assert slot.ongoing is True
    assert slot.end_ts == int(now.timestamp())
    print("PASS a live slot is ongoing and clamps its end to now")


def test_latest_inside_a_window_picks_that_window():
    slot = stats.resolve_slot(None, now=_utc(2026, 9, 24, 15))
    assert slot.label == "2026-09-24-EU"
    assert slot.ongoing is True
    print("PASS latest inside a window picks that window")


def test_latest_between_windows_picks_the_one_that_ended_last():
    # 23:00 UTC: EU (14:00-22:00) closed an hour ago, NA (01:00-07:00) closed
    # this morning. EU is the more recent of the two.
    slot = stats.resolve_slot(None, now=_utc(2026, 9, 24, 23))
    assert slot.label == "2026-09-24-EU"
    assert slot.ongoing is False
    print("PASS latest between windows picks the one that ended last")


def test_latest_before_the_first_window_of_the_day_reaches_back_a_day():
    # 00:30 UTC is ahead of today's NA slot, so the last finished slot is
    # yesterday's EU slot.
    slot = stats.resolve_slot(None, now=_utc(2026, 9, 24, 0, 30))
    assert slot.label == "2026-09-23-EU"
    print("PASS latest before the first window reaches back a day")


def test_an_unparseable_label_resolves_to_nothing():
    assert stats.resolve_slot("not-a-slot") is None
    assert stats.resolve_slot("2026-09-24-ZZ") is None
    assert stats.resolve_slot("2026-13-40-EU") is None
    print("PASS an unparseable label resolves to nothing")


def test_recent_slots_run_newest_first_and_skip_a_slot_that_has_not_started():
    # 15:00 UTC: today's EU slot is open, today's NA slot already closed.
    slots = stats.list_recent_slots(4, now=_utc(2026, 9, 24, 15))
    assert [s.label for s in slots] == [
        "2026-09-24-EU",
        "2026-09-24-NA",
        "2026-09-23-EU",
        "2026-09-23-NA",
    ], [s.label for s in slots]
    print("PASS recent slots run newest first")


def test_recent_slots_omit_a_slot_whose_start_is_still_ahead():
    # 08:00 UTC: today's NA slot has run, today's EU slot has not begun.
    slots = stats.list_recent_slots(2, now=_utc(2026, 9, 24, 8))
    assert [s.label for s in slots] == ["2026-09-24-NA", "2026-09-23-EU"]
    print("PASS recent slots omit a slot that has not started")


# ============================================================================
# AGGREGATION
# ============================================================================

def test_matches_count_distinct_sessions_per_vehicle_and_per_player():
    rows = [
        _row("1", "Toothless", "Strv 122B+", "sw_strv_122b_plss", "aaa", 2, 0, 1, 100),
        _row("1", "Toothless", "BMP-2M", "ru_bmp_2m", "aaa", 1, 0, 0, 100),
        _row("1", "Toothless", "Strv 122B+", "sw_strv_122b_plss", "bbb", 3, 1, 1, 200),
    ]
    report = stats.aggregate_session(rows, {}, 0)

    assert report["match_count"] == 2
    assert report["player_count"] == 1
    player = report["players"][0]
    assert player["matches"] == 2
    by_name = {v["name"]: v for v in player["vehicles"]}
    assert by_name["Strv 122B+"]["matches"] == 2
    assert by_name["BMP-2M"]["matches"] == 1
    print("PASS matches count distinct sessions")


def test_kd_divides_kills_by_deaths_and_kps_divides_kills_by_matches():
    rows = [
        _row("1", "Toothless", "Strv 122B+", "sw_strv", "aaa", 3, 1, 2, 100),
        _row("1", "Toothless", "Strv 122B+", "sw_strv", "bbb", 2, 0, 2, 200),
    ]
    report = stats.aggregate_session(rows, {}, 0)
    player = report["players"][0]

    assert player["kills"] == 6
    assert player["deaths"] == 4
    assert player["kd"] == 1.5           # 6 kills / 4 deaths
    assert player["kps"] == 3.0          # 6 kills / 2 matches
    assert report["kd"] == 1.5
    assert report["kps"] == 3.0
    print("PASS K/D divides by deaths and KPS divides by matches")


def test_a_player_who_never_died_scores_kd_equal_to_kills():
    rows = [_row("1", "Toothless", "Strv 122B+", "sw_strv", "aaa", 4, 0, 0, 100)]
    report = stats.aggregate_session(rows, {}, 0)
    assert report["players"][0]["kd"] == 4.0
    assert report["kd"] == 4.0
    print("PASS a player who never died scores K/D equal to kills")


def test_squadron_kps_averages_over_player_matches_not_over_sessions():
    # Two players, one shared match. Six kills over two player-matches is 3.0,
    # while six kills over one session would be 6.0.
    rows = [
        _row("1", "Toothless", "Strv 122B+", "sw_strv", "aaa", 4, 0, 1, 100),
        _row("2", "Rex", "BMP-2M", "ru_bmp", "aaa", 2, 0, 1, 100),
    ]
    report = stats.aggregate_session(rows, {}, 0)
    assert report["match_count"] == 1
    assert report["kps"] == 3.0
    print("PASS squadron KPS averages over player matches")


def test_the_most_recent_nick_wins_when_a_player_renames_mid_session():
    rows = [
        _row("1", "OldName", "Strv 122B+", "sw_strv", "aaa", 1, 0, 1, 100),
        _row("1", "NewName", "Strv 122B+", "sw_strv", "bbb", 1, 0, 1, 900),
    ]
    report = stats.aggregate_session(rows, {}, 0)
    assert report["players"][0]["nick"] == "NewName"
    print("PASS the most recent nick wins")


def test_a_decorated_vehicle_name_is_stripped_the_way_scoreboards_strip_it():
    rows = [_row("1", "Toothless", "M1A2 SEP▂", "us_m1a2_sep", "aaa", 1, 0, 1, 100)]
    report = stats.aggregate_session(rows, {}, 0)
    assert report["players"][0]["vehicles"][0]["name"] == "M1A2 SEP"
    print("PASS a decorated vehicle name is stripped")


def test_an_empty_vehicle_name_falls_back_to_the_internal_name():
    rows = [_row("1", "Toothless", "", "us_m1a2_sep", "aaa", 1, 0, 1, 100)]
    report = stats.aggregate_session(rows, {}, 0)
    assert report["players"][0]["vehicles"][0]["name"] == "us_m1a2_sep"
    print("PASS an empty vehicle name falls back to the internal name")


def test_the_point_change_lands_on_the_player_and_on_the_squadron():
    rows = [
        _row("1", "Toothless", "Strv 122B+", "sw_strv", "aaa", 1, 0, 1, 100),
        _row("2", "Rex", "BMP-2M", "ru_bmp", "aaa", 1, 0, 1, 100),
    ]
    report = stats.aggregate_session(rows, {"1": 38, "2": -12}, 26)
    by_uid = {p["uid"]: p for p in report["players"]}
    assert by_uid["1"]["points"] == 38
    assert by_uid["2"]["points"] == -12
    assert report["points"] == 26
    print("PASS the point change lands on the player and on the squadron")


def test_players_and_vehicles_sort_by_matches_then_by_kills():
    rows = [
        _row("1", "One", "A", "a", "s1", 1, 0, 1, 100),
        _row("2", "Two", "B", "b", "s1", 9, 0, 1, 100),
        _row("2", "Two", "B", "b", "s2", 9, 0, 1, 200),
        _row("2", "Two", "C", "c", "s3", 9, 0, 1, 300),
    ]
    report = stats.aggregate_session(rows, {}, 0)
    assert [p["nick"] for p in report["players"]] == ["Two", "One"]
    assert [v["name"] for v in report["players"][0]["vehicles"]] == ["B", "C"]
    print("PASS players and vehicles sort by matches then by kills")


# ============================================================================
# COMPS
# ============================================================================

def test_a_comp_signature_reads_in_the_order_the_scoreboard_uses():
    # The scoreboard draws F, B, H, L, T, AA, ? in that order.
    sig = stats.comp_signature(
        [TANK, SPAA, FIGHTER, TANK, HELI, LIGHT, BOMBER])
    assert sig == "1F / 1B / 1H / 1L / 2T / 1AA", sig
    print("PASS a comp signature reads in the order the scoreboard uses")


def test_a_comp_signature_leaves_out_a_type_nobody_brought():
    assert stats.comp_signature([TANK, TANK, FIGHTER]) == "1F / 2T"
    print("PASS a comp signature leaves out a type nobody brought")


def test_an_empty_comp_signature_is_empty():
    assert stats.comp_signature([]) == ""
    print("PASS an empty comp signature is empty")


def test_comps_group_the_sessions_that_shared_one():
    rows = [
        # two sessions of 1F / 2T
        _row("1", "A", "x", TANK, "s1", 2, 0, 1, 100),
        _row("2", "B", "x", TANK, "s1", 2, 0, 1, 100),
        _row("3", "C", "x", FIGHTER, "s1", 2, 0, 1, 100),
        _row("1", "A", "x", TANK, "s2", 2, 0, 1, 200),
        _row("2", "B", "x", TANK, "s2", 2, 0, 1, 200),
        _row("3", "C", "x", FIGHTER, "s2", 2, 0, 1, 200),
        # one session of 3T
        _row("1", "A", "x", TANK, "s3", 2, 0, 1, 300),
        _row("2", "B", "x", TANK, "s3", 2, 0, 1, 300),
        _row("3", "C", "x", TANK, "s3", 2, 0, 1, 300),
    ]
    comps = stats.aggregate_session(rows, {}, 0)["comps"]
    by_sig = {c["signature"]: c for c in comps}
    assert by_sig["1F / 2T"]["games"] == 2, comps
    assert by_sig["3T"]["games"] == 1, comps
    print("PASS comps group the sessions that shared one")


def test_a_comp_carries_the_kills_and_deaths_of_its_own_sessions():
    rows = [
        _row("1", "A", "x", TANK, "s1", 4, 0, 1, 100),
        _row("2", "B", "x", FIGHTER, "s1", 2, 0, 1, 100),
        _row("1", "A", "x", TANK, "s2", 1, 0, 4, 200),
        _row("2", "B", "x", TANK, "s2", 1, 0, 4, 200),
    ]
    by_sig = {c["signature"]: c for c in
              stats.aggregate_session(rows, {}, 0)["comps"]}
    assert by_sig["1F / 1T"]["kills"] == 6
    assert by_sig["1F / 1T"]["deaths"] == 2
    assert by_sig["1F / 1T"]["kdr"] == 3.0     # 6 / 2
    assert by_sig["1F / 1T"]["kps"] == 3.0     # 6 kills / 2 player-games
    assert by_sig["2T"]["kdr"] == 0.25         # 2 / 8
    print("PASS a comp carries the kills and deaths of its own sessions")


def test_a_comp_carries_the_point_change_of_its_own_sessions():
    rows = [
        _row("1", "A", "x", TANK, "s1", 1, 0, 1, 100),
        _row("1", "A", "x", FIGHTER, "s2", 1, 0, 1, 200),
    ]
    report = stats.aggregate_session(
        rows, {}, 300, per_game_points={"s1": 212, "s2": 88})
    by_sig = {c["signature"]: c for c in report["comps"]}
    assert by_sig["1T"]["points"] == 212
    assert by_sig["1F"]["points"] == 88
    print("PASS a comp carries the point change of its own sessions")


def test_a_comp_with_no_point_row_reports_zero_rather_than_nothing():
    rows = [_row("1", "A", "x", TANK, "s1", 1, 0, 1, 100)]
    comps = stats.aggregate_session(rows, {}, 0)["comps"]
    assert comps[0]["points"] == 0
    print("PASS a comp with no point row reports zero")


def test_comps_sort_by_games_then_by_point_change():
    rows = []
    for session, count, internal in (("s1", 1, TANK), ("s2", 1, TANK),
                                     ("s3", 1, FIGHTER), ("s4", 1, HELI)):
        rows.append(_row("1", "A", "x", internal, session, 1, 0, 1, 100))
    report = stats.aggregate_session(
        rows, {}, 0, per_game_points={"s3": 500, "s4": 10})
    assert [c["signature"] for c in report["comps"]] == ["1T", "1F", "1H"], report["comps"]
    print("PASS comps sort by games then by point change")


def test_each_player_fills_exactly_one_slot_of_the_comp():
    # A squadron battle locks a player into one vehicle, so eight players make
    # an eight-slot comp. Counting rows instead of players would break that.
    rows = [_row(str(uid), f"P{uid}", "x", TANK if uid < 6 else FIGHTER,
                 "s1", 1, 0, 1, 100) for uid in range(8)]
    comps = stats.aggregate_session(rows, {}, 0)["comps"]
    assert comps[0]["signature"] == "2F / 6T", comps
    print("PASS each player fills exactly one slot of the comp")


def test_a_session_with_no_rows_reports_no_comps():
    assert stats.aggregate_session([], {}, 0)["comps"] == []
    print("PASS a session with no rows reports no comps")


def test_wins_and_losses_count_matches_not_rows():
    rows = [
        _row("1", "Toothless", "Strv 122B+", "sw_strv", "aaa", 1, 0, 0, 100, "Win"),
        _row("2", "Rex", "BMP-2M", "ru_bmp", "aaa", 1, 0, 0, 100, "Win"),
        _row("1", "Toothless", "Strv 122B+", "sw_strv", "bbb", 1, 0, 1, 200, "Loss"),
        _row("1", "Toothless", "Strv 122B+", "sw_strv", "ccc", 1, 0, 1, 300, "WIN"),
    ]
    report = stats.aggregate_session(rows, {}, 0)
    assert (report["wins"], report["losses"]) == (2, 1), report
    assert report["wr"] == 66.7
    comps = report["comps"]
    assert sum(c["wins"] for c in comps) == 2, comps
    assert sum(c["losses"] for c in comps) == 1, comps
    print("PASS wins and losses count matches, not rows")


def test_a_session_with_no_rows_reports_zeroes_rather_than_dividing_by_zero():
    report = stats.aggregate_session([], {}, 0)
    assert report["player_count"] == 0
    assert report["match_count"] == 0
    assert report["kd"] == 0.0
    assert report["kps"] == 0.0
    assert report["wr"] == 0.0
    assert report["players"] == []
    print("PASS an empty session reports zeroes")


# ============================================================================
# DATABASE READS
# ============================================================================

#: Two slots the fixture squadron played in, and the clock the tests read them
#: against. EU runs 14:00-22:00 UTC and NA 01:00-07:00 UTC.
_PLAYED_EU = int(_utc(2026, 9, 24, 15).timestamp())
_PLAYED_NA = int(_utc(2026, 9, 23, 3).timestamp())
_AFTER_BOTH = _utc(2026, 9, 24, 23)


def _seed_battles_db(path):
    con = sqlite3.connect(path)
    con.execute("""
        CREATE TABLE IF NOT EXISTS player_games_hist (
            UID TEXT NOT NULL, nick TEXT NOT NULL, squadron_name TEXT NOT NULL,
            squadron_tagged TEXT NOT NULL, session_id TEXT NOT NULL,
            vehicle TEXT, vehicle_internal TEXT,
            ground_kills INTEGER NOT NULL DEFAULT 0, air_kills INTEGER NOT NULL DEFAULT 0,
            assists INTEGER NOT NULL DEFAULT 0, captures INTEGER NOT NULL DEFAULT 0,
            deaths INTEGER NOT NULL DEFAULT 0,
            victor_bool TEXT NOT NULL DEFAULT 'Loss',
            endtime_unix INTEGER NOT NULL DEFAULT 0, clan_id INTEGER,
            UNIQUE (UID, session_id, vehicle_internal)
        )""")
    # Under pytest other test modules share this database.
    con.execute("DELETE FROM player_games_hist")
    con.executemany(
        "INSERT INTO player_games_hist (UID, nick, squadron_name, squadron_tagged, "
        "session_id, vehicle, vehicle_internal, ground_kills, air_kills, deaths, "
        "endtime_unix, clan_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            # inside the window, our clan
            ("1", "Toothless", "DSPL", "DSPL", "in1", "Strv 122B+", "sw_strv", 3, 0, 1, 1500, 77),
            ("2", "Rex", "DSPL", "DSPL", "in1", "BMP-2M", "ru_bmp", 1, 0, 2, 1500, 77),
            # inside the window, a different clan
            ("9", "Enemy", "OTHR", "OTHR", "in1", "T-80BVM", "ru_t80", 5, 0, 0, 1500, 88),
            # our clan, but before and after the window
            ("1", "Toothless", "DSPL", "DSPL", "early", "Strv 122B+", "sw_strv", 7, 0, 0, 500, 77),
            ("1", "Toothless", "DSPL", "DSPL", "late", "Strv 122B+", "sw_strv", 7, 0, 0, 9000, 77),
            # one match in each of two real slots, for the played-slot listing
            ("1", "Toothless", "DSPL", "DSPL", "eu1", "Strv 122B+", "sw_strv", 2, 0, 1, _PLAYED_EU, 77),
            ("1", "Toothless", "DSPL", "DSPL", "na1", "Strv 122B+", "sw_strv", 2, 0, 1, _PLAYED_NA, 77),
            # another clan played a third slot; it must not show up as ours
            ("9", "Enemy", "OTHR", "OTHR", "eu2", "T-80BVM", "ru_t80", 2, 0, 1,
             int(_utc(2026, 9, 22, 15).timestamp()), 88),
        ],
    )
    con.commit()
    con.close()


def _seed_points_db(path):
    con = sqlite3.connect(path)
    con.execute("""
        CREATE TABLE IF NOT EXISTS game_cache(
          game_id TEXT NOT NULL, clan_id INTEGER NOT NULL, squadron TEXT NOT NULL,
          diffs_json TEXT NOT NULL, diff_total INTEGER NOT NULL,
          updated_json TEXT NOT NULL, created_at REAL NOT NULL DEFAULT 0,
          PRIMARY KEY (game_id, clan_id))""")
    con.execute("DELETE FROM game_cache")
    con.executemany(
        "INSERT INTO game_cache (game_id, clan_id, squadron, diffs_json, diff_total, "
        "updated_json) VALUES (?,?,?,?,?,?)",
        [
            ("in1", 77, "Despot", compress_json({"1": 12, "2": -4}), 8, compress_json({})),
            ("in2", 77, "Despot", compress_json({"1": 5}), 5, compress_json({})),
            # another clan's row for the same game must not leak in
            ("in1", 88, "Other", compress_json({"9": 30}), 30, compress_json({})),
            # a game outside the session must not be summed
            ("late", 77, "Despot", compress_json({"1": 99}), 99, compress_json({})),
        ],
    )
    con.commit()
    con.close()


async def test_gather_rows_reads_only_our_clan_inside_the_window():
    rows = await stats.gather_session_rows(77, "DSPL", 1000, 2000)

    assert {r[0] for r in rows} == {"1", "2"}, rows
    assert {r[4] for r in rows} == {"in1"}
    print("PASS gather_session_rows reads only our clan inside the window")


async def test_gather_rows_falls_back_to_the_short_name_without_a_clan_id():
    rows = await stats.gather_session_rows(None, "DSPL", 1000, 2000)
    assert {r[0] for r in rows} == {"1", "2"}, rows
    print("PASS gather_session_rows falls back to the short name")


async def test_gather_points_sums_only_our_clan_and_only_these_sessions():
    diffs, total, _per_game = await stats.gather_session_points(77, ["in1", "in2"])

    assert diffs == {"1": 17, "2": -4}, diffs
    assert total == 13, total
    print("PASS gather_session_points sums only our clan and only these sessions")


async def test_gather_points_reports_each_games_own_total():
    _diffs, _total, per_game = await stats.gather_session_points(77, ["in1", "in2"])
    assert per_game == {"in1": 8, "in2": 5}, per_game
    print("PASS gather_session_points reports each game's own total")


async def test_gather_points_with_no_sessions_returns_nothing():
    diffs, total, per_game = await stats.gather_session_points(77, [])
    assert diffs == {}
    assert total == 0
    assert per_game == {}
    print("PASS gather_session_points with no sessions returns nothing")


async def test_played_slots_list_only_the_slots_this_squadron_turned_up_for():
    slots = await stats.list_played_slots(77, "DSPL", now=_AFTER_BOTH)
    assert [s.label for s in slots] == ["2026-09-24-EU", "2026-09-23-NA"], [s.label for s in slots]
    print("PASS played slots list only the slots this squadron turned up for")


async def test_played_slots_leave_out_another_clans_slot():
    slots = await stats.list_played_slots(77, "DSPL", now=_AFTER_BOTH)
    assert "2026-09-22-EU" not in [s.label for s in slots]
    print("PASS played slots leave out another clan's slot")


async def test_a_squadron_that_never_played_gets_an_empty_list():
    slots = await stats.list_played_slots(4242, "NONE", now=_AFTER_BOTH)
    assert slots == []
    print("PASS a squadron that never played gets an empty list")


async def test_latest_played_prefers_the_slot_that_is_running_now():
    # 2026-09-25 15:00 is inside that day's EU slot, which holds no rows. A
    # live slot still wins, so the command opens on the session in progress.
    slot = await stats.resolve_latest_played(
        77, "DSPL", now=_utc(2026, 9, 25, 15))
    assert slot.label == "2026-09-25-EU"
    assert slot.ongoing is True
    print("PASS latest played prefers the slot that is running now")


async def test_latest_played_falls_back_to_the_newest_slot_with_rows():
    slot = await stats.resolve_latest_played(77, "DSPL", now=_AFTER_BOTH)
    assert slot.label == "2026-09-24-EU"
    print("PASS latest played falls back to the newest slot with rows")


async def test_latest_played_for_a_squadron_with_no_rows_falls_back_to_the_calendar():
    slot = await stats.resolve_latest_played(4242, "NONE", now=_AFTER_BOTH)
    assert slot.label == "2026-09-24-EU"
    print("PASS latest played for a squadron with no rows falls back to the calendar")


# ============================================================================
# RUNNER
# ============================================================================

def setup_module(module=None):
    from bot import config
    from bot.services import game_api
    _seed_battles_db(config.SQ_BATTLES_DB_PATH)
    _seed_points_db(game_api._POINTS_DB)
