"""Player props-infrastrukturen (src/props/): Kambi-tolkning, gamelog, urval/stealth, rättning.
Modellen ersätts av en låtsasmodell - den har egna tester (tests/test_props_model.py)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest

from src.data_fetchers.espn_fetcher import NbaRosterPlayer
from src.database.db_manager import DatabaseManager
from src.models.nba_injuries import InjuredPlayer
from src.notifications.telegram_sender import _take_callback_data
from src.props import pipeline as pp
from src.props.grader import grade_props, outcome, parse_box
from src.props.kambi_props import PropLine, parse_props
from src.props.nba_stats import parse_gamelog
from src.sheets_sync.webhook_sender import record_shadow, suggest_bet

NOW = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
START = NOW + timedelta(minutes=60)          # inom 30-90-minutersfönstret


def _bo(label, player, line, over, under, status="OPEN"):
    return {"criterion": {"englishLabel": label}, "outcomes": [
        {"participant": player, "type": "OT_OVER", "line": int(line * 1000), "odds": int(over * 1000), "status": status},
        {"participant": player, "type": "OT_UNDER", "line": int(line * 1000), "odds": int(under * 1000), "status": status}]}


def test_parse_props_main_line_two_sided_only():
    pts = "Points scored by the player - Including Overtime"
    out = parse_props([
        _bo(pts, "Jamal Murray", 22.5, 1.86, 1.87),
        _bo(pts, "Thompson, Ausar", 12.5, 1.9, 1.8),                       # "Efternamn, Förnamn" vänds
        _bo("14+ Points Scored By The Player - Including Overtime", "X", 14.0, 1.5, 2.4),   # stege: ignoreras
        _bo(pts, "Two Lines", 10.5, 1.9, 1.9), _bo(pts, "Two Lines", 11.5, 2.1, 1.7),        # tvetydig: hoppas över
        _bo(pts, "Suspended", 8.5, 1.9, 1.9, status="SUSPENDED"),
    ])
    assert out == {("Jamal Murray", "pts"): (22.5, 1.86, 1.87), ("Ausar Thompson", "pts"): (12.5, 1.9, 1.8)}


def test_parse_gamelog_real_shape_and_skips_bad_rows():
    names = ["minutes", "fieldGoalsMade-fieldGoalsAttempted", "threePointFieldGoalsMade-threePointFieldGoalsAttempted",
             "freeThrowsMade-freeThrowsAttempted", "totalRebounds", "assists", "steals", "blocks", "turnovers",
             "fouls", "points"]
    data = {"names": names, "events": {
        "1": {"gameDate": "2026-11-29T23:00:00.000+00:00", "team": {"id": "7"}, "opponent": {"id": "28"},
              "homeTeamId": "28"},
        "2": {"gameDate": "2026-11-27T00:30:00.000+00:00", "team": {"id": "7"}, "opponent": {"id": "9"},
              "homeTeamId": "7"}},
        "seasonTypes": [{"displayName": "2026-27 Regular Season", "categories": [{"events": [
            {"eventId": "1", "stats": ["34", "7-19", "0-5", "4-4", "3", "4", "2", "0", "2", "3", "18"]},
            {"eventId": "2", "stats": ["30", "x", "1-3", "0-0", "5", "6", "1", "1", "1", "2", "12"]}]}]},
            {"displayName": "2026-27 Preseason", "categories": [{"events": [
                {"eventId": "2", "stats": ["20", "1-2", "0-1", "0-0", "1", "1", "0", "0", "0", "0", "2"]}]}]}]}
    games = parse_gamelog(data)
    assert [g.game_id for g in games] == ["1"]          # trasig rad och försäsong hoppas över
    g = games[0]
    assert (g.minutes, g.pts, g.reb, g.ast, g.fg3m, g.fga, g.fta, g.home, g.opp_id) == (34, 18, 3, 4, 0, 19, 4, False, "28")
    assert parse_gamelog({"nope": 1}) is None


ROSTERS = {"home": [NbaRosterPlayer("10", "Jamal Murray", "G", None), NbaRosterPlayer("11", "Aaron Gordon", "F", None)],
           "away": [NbaRosterPlayer("20", "Cade Cunningham", "G", None)]}


def test_match_player_exact_fuzzy_and_unknown():
    assert pp.match_player("Jamal Murray", ROSTERS) == ("home", "10")
    assert pp.match_player("Cade Cunninghm", ROSTERS) == ("away", "20")
    assert pp.match_player("LeBron James", ROSTERS) is None


@dataclass
class FakeProj:
    p: float
    def p_over(self, market, line): return self.p
    def mean(self, market): return 20.0
    def sd(self, market): return 5.0


@dataclass
class FakeCtx:      # ersätter nba_model.PropContext i testet (samma fält)
    as_of: datetime
    home: bool
    team_id: str
    opp_id: str
    rest_days: object
    position: object = None


def _history(pid):
    from src.props.nba_stats import PlayerGame
    return [PlayerGame(game_id=f"g{i}", date=START - timedelta(days=2 * i + 1), season_type="regular season",
                       team_id="7", opp_id="9", home=True, minutes=30, pts=20, reb=5, ast=4, fg3m=2, fgm=8, fga=16,
                       fg3a=5, ftm=2, fta=3, stl=1, blk=0, tov=2, pf=2) for i in range(12)][::-1]


def _game(lines, injuries=None):
    return pp.GameInputs(match_id="g1", name="Denver Nuggets at Detroit Pistons", start=START,
                         home={"id": "7", "name": "Denver Nuggets", "abbr": "DEN"},
                         away={"id": "8", "name": "Detroit Pistons", "abbr": "DET"},
                         lines=lines, rosters=ROSTERS, injuries=injuries or {})


def _line(player="Jamal Murray", market="pts", line=22.5, over=1.90, under=1.90, p_over=0.5):
    return PropLine(player=player, market=market, line=line, over_price=over, under_price=under, over_book="paf",
                    under_book="paf", p_over=p_over, n_books=3, prices=(("paf", over, under), ("atg", over, under)))


@pytest.fixture(autouse=True)
def _fake_ctx(monkeypatch):
    import src.props.nba_model as model
    monkeypatch.setattr(model, "PropContext", FakeCtx, raising=False)


def test_evaluate_game_both_sides_snapshot_and_stake_cap():
    ds, snaps, reasons, counts = pp.evaluate_game(_game([_line(p_over=0.5)]), lambda h, c: FakeProj(0.56),
                                                  _history, bankroll_sek=100000, now=NOW)
    assert counts["evaluated"] == 1 and len(ds) == 2 and reasons == {}
    over = next(d for d in ds if d.pick == "Over")
    assert over.match_id == "g1:10" and over.market == "prop_pts" and over.sport == "props"
    assert abs(over.edge_pct - (0.56 * 1.90 - 1) * 100) < 1e-9 and over.stealth_status == "PASS"
    assert over.stake_sek <= 0.01 * 100000                     # props-tak 1 % av bankrullen
    assert snaps == [{"match_id": "g1:10", "sport": "props", "market": "prop_pts", "selection": "Jamal Murray över 22.5 poäng",
                      "pick": "Over", "line": 22.5, "model_prob": 0.56, "no_vig_prob": 0.5, "odds": 1.9,
                      "start_time": START.isoformat()}]
    assert over.analysis["series"][0]["n"] == 10 and over.analysis["player_espn_id"] == "10"


def test_edge_over_10_pct_is_anomaly_and_out_player_skipped():
    ds, *_ = pp.evaluate_game(_game([_line(p_over=0.5)]), lambda h, c: FakeProj(0.60), _history, 100000, NOW)
    assert next(d for d in ds if d.pick == "Over").stealth_status == "REJECT_ANOMALY"      # 14 % edge
    out = {"home": [InjuredPlayer(name="Jamal Murray", espn_id="10", status="Out", return_date=None)]}
    ds, snaps, _r, counts = pp.evaluate_game(_game([_line()], out), lambda h, c: FakeProj(0.56), _history, 100000, NOW)
    assert ds == [] and snaps == [] and counts["out"] == 1


def test_questionable_and_new_rotation_absence_are_shadow_reasons():
    q = {"home": [InjuredPlayer(name="Jamal Murray", espn_id="10", status="Day-To-Day", return_date=None)]}
    _ds, _s, reasons, _c = pp.evaluate_game(_game([_line()], q), lambda h, c: FakeProj(0.56), _history, 100000, NOW)
    assert reasons == {"g1:10": "questionable"}
    t = {"home": [InjuredPlayer(name="Aaron Gordon", espn_id="11", status="Out", return_date=None)]}
    _ds, _s, reasons, _c = pp.evaluate_game(_game([_line()], t), lambda h, c: FakeProj(0.56), _history, 100000, NOW)
    assert reasons == {"g1:10": "teammate_out"}        # Gordon spelade 30 min nyligen -> ny frånvaro


def test_select_game_window_validation_quota(monkeypatch):
    ds, *_ = pp.evaluate_game(_game([_line(), _line(player="Cade Cunningham", p_over=0.5)]),
                              lambda h, c: FakeProj(0.56), _history, 100000, NOW)
    assert pp.select_game(ds, {}, in_window=False, day_quota_left=3) == ([], [])
    picks, shadows = pp.select_game(ds, {}, in_window=True, day_quota_left=3)
    assert picks == [] and len(shadows) == 1 and shadows[0].shadow_reason == "unvalidated"   # inga bevisade marknader
    monkeypatch.setattr(pp, "PROPS_LIVE_MARKETS", frozenset({"pts"}))
    picks, shadows = pp.select_game(ds, {}, in_window=True, day_quota_left=3)
    assert len(picks) == 1 and shadows == []                                  # högst ett spel per match
    picks, shadows = pp.select_game(ds, {}, in_window=True, day_quota_left=0)
    assert picks == [] and shadows[0].shadow_reason == "quota"
    picks, shadows = pp.select_game(ds, {picks[0].match_id if picks else "g1:10": "questionable"}, True, 3)
    assert picks == [] and shadows[0].shadow_reason == "questionable"


def test_bet_window_and_season_ids():
    assert pp.in_bet_window(START, NOW) and not pp.in_bet_window(NOW + timedelta(hours=3), NOW)
    assert not pp.in_bet_window(NOW + timedelta(minutes=20), NOW)
    assert pp.season_ids(datetime(2026, 12, 1, tzinfo=timezone.utc)) == (None, 2026)
    assert pp.season_ids(datetime(2027, 3, 1, tzinfo=timezone.utc)) == (None, 2026)


def _box(stats, dnp=False, completed=True):
    labels = ["MIN", "PTS", "REB", "AST", "3PT"]
    return {"header": {"competitions": [{"status": {"type": {"completed": completed}}}]},
            "boxscore": {"players": [{"statistics": [{"labels": labels, "athletes": [
                {"athlete": {"id": "10"}, "didNotPlay": dnp, "stats": [] if dnp else stats}]}]}]}}


def test_outcome_and_box_parsing():
    row = parse_box(_box(["34", "24", "5", "6", "3-7"]))["players"]["10"]
    assert row == {"MIN": 34, "PTS": 24, "REB": 5, "AST": 6, "3PT": 3}
    assert outcome(row, "prop_pts", "Over", 22.5, 1.9, 100) == ("WON", 90.0, "utfall 24")
    assert outcome(row, "prop_pra", "Over", 35.5, 1.9, 100)[0] == "LOST"            # 24+5+6 = 35
    assert outcome(row, "prop_fg3m", "Under", 3.0, 1.9, 100)[0] == "VOID"           # heltalslinje exakt
    assert parse_box(_box([], dnp=True))["players"]["10"] is None
    assert outcome(None, "prop_pts", "Over", 22.5, 1.9, 100)[0] == "VOID"           # spelade inte


def test_grade_props_end_to_end_shadow_and_snapshot(tmp_path):
    db = DatabaseManager(tmp_path / "p.db")
    ds, snaps, *_ = pp.evaluate_game(_game([_line()]), lambda h, c: FakeProj(0.56), _history, 100000, NOW)
    over = next(d for d in ds if d.pick == "Over").model_copy(update={"stealth_status": "REJECT_LOW_EDGE",
                                                                       "shadow_reason": "unvalidated"})
    assert record_shadow(over, db) == "SHADOW"
    db.upsert_line_snapshots(snaps, now=NOW)
    later = START + timedelta(hours=3)
    counts = grade_props(db, now=later, fetch=lambda url: _box(["34", "24", "5", "6", "3-7"]))
    assert counts["graded_shadow"] == 1 and counts["graded_snapshots"] == 1
    row = db.get_match("g1:10", "prop_pts", over.selection)
    assert row["status"] == "WON" and row["profit_sek"] == 90.0
    assert db.get_line_snapshots(sport="props")[0]["status"] == "WON"
    # Inte avslutad -> ingen rättning; vanliga rättningen rör aldrig props-raderna
    assert grade_props(db, now=later, fetch=lambda url: _box(["1", "1", "1", "1", "0-0"], completed=False))["graded"] == 0


def test_telegram_button_uses_row_id_when_selection_too_long():
    long_sel = "Giannis Antetokounmpo över 32.5 poäng + returer + assist"
    assert _take_callback_data("props", "401910066:3032977", "prop_pra", long_sel) is None
    assert _take_callback_data("props", "401910066:3032977", "prop_pra", long_sel, row_id=1234) == "props:#1234"


def test_real_suggestion_quota_counts_by_swedish_day(tmp_path):
    db = DatabaseManager(tmp_path / "q.db")
    ds, *_ = pp.evaluate_game(_game([_line()]), lambda h, c: FakeProj(0.56), _history, 100000, NOW)
    assert suggest_bet(next(d for d in ds if d.pick == "Over"), db) == "SUGGESTED"
    assert pp.props_today(db, START) == 1
    # Granskningsfynd: kvoten räknas på KANDIDATMATCHENS svenska startdag, inte på klockan nu -
    # en match som startar kvällen innan (svensk tid) hör till en annan dag.
    assert pp.props_today(db, START - timedelta(hours=6)) == 0


def test_player_missing_from_finished_box_is_void(tmp_path):
    db = DatabaseManager(tmp_path / "v.db")
    ds, *_ = pp.evaluate_game(_game([_line()]), lambda h, c: FakeProj(0.56), _history, 100000, NOW)
    sh = next(d for d in ds if d.pick == "Over").model_copy(update={"stealth_status": "REJECT_LOW_EDGE",
                                                                     "shadow_reason": "unvalidated"})
    assert record_shadow(sh, db) == "SHADOW"
    empty_box = {"header": {"competitions": [{"status": {"type": {"completed": True}}}]},
                 "boxscore": {"players": [{"statistics": [{"labels": ["MIN", "PTS", "REB", "AST", "3PT"], "athletes": []}]}]}}
    assert grade_props(db, now=START + timedelta(hours=3), fetch=lambda u: empty_box)["void"] == 1
    assert db.get_match("g1:10", "prop_pts", sh.selection)["status"] == "VOID"


def test_teammate_absence_quantified_is_normal_bet_unquantified_stays_shadow():
    from types import SimpleNamespace
    seen = []

    def project(h, c, adjustment=None):
        seen.append(adjustment)
        return FakeProj(0.56)

    out = {"home": [InjuredPlayer(name="Aaron Gordon", espn_id="11", status="Out", return_date=None)]}
    calls = []

    def adjust(history, absent, as_of, team_id=None):
        calls.append((sorted(absent), as_of, team_id))
        return SimpleNamespace(quantified=True, minutes_delta=3.5, n_without=7, rate_mult={}, notes=())

    ds, _s, reasons, _c = pp.evaluate_game(_game([_line()], out), project, _history, 100000, NOW, adjust=adjust)
    assert calls == [(["Aaron Gordon"], START, "7")] and seen[-1].minutes_delta == 3.5
    assert reasons == {}                                       # kvantifierad -> vanligt beslut
    over = next(d for d in ds if d.pick == "Over")
    assert over.analysis["expected"]["Minuter, justering för frånvaro"] == 3.5
    assert any("justerat ur 7 matcher" in f for f in over.risk_flags)

    unq = lambda h, a, t, team_id=None: SimpleNamespace(quantified=False, minutes_delta=2.0, n_without=1, rate_mult={}, notes=())
    seen.clear()
    _ds, _s, reasons, _c = pp.evaluate_game(_game([_line()], out), project, _history, 100000, NOW, adjust=unq)
    # Populationsbaserad justering används i sannolikheten, men inga riktiga spel på den -> skugga
    assert reasons == {"g1:10": "teammate_out"} and seen[-1].minutes_delta == 2.0

    def boom(*a, **k):
        raise RuntimeError("x")
    _ds, _s, reasons, counts = pp.evaluate_game(_game([_line()], out), project, _history, 100000, NOW, adjust=boom)
    assert reasons == {"g1:10": "teammate_out"} and counts["evaluated"] == 1    # fel fäller aldrig analysen


def test_untaken_props_suggestion_is_graded_hypothetically(tmp_path):
    db = DatabaseManager(tmp_path / "u.db")
    ds, *_ = pp.evaluate_game(_game([_line()]), lambda h, c: FakeProj(0.56), _history, 100000, NOW)
    over = next(d for d in ds if d.pick == "Over")
    assert suggest_bet(over, db) == "SUGGESTED"
    later = START + timedelta(hours=3)
    assert db.expire_stale_suggestions(later) == 1
    counts = grade_props(db, now=later, fetch=lambda url: _box(["34", "24", "5", "6", "3-7"]))
    row = db.get_match("g1:10", "prop_pts", over.selection)
    assert counts["graded_untaken"] == 1 and counts["graded"] == 0
    assert (row["status"], row["hypo_status"], row["profit_sek"]) == ("EXPIRED", "WON", None)
    assert row["hypo_profit_sek"] == round(row["stake_sek"] * 0.9, 2)


def test_grade_props_also_grades_draftkings_snapshots(tmp_path):
    """'props_dk'-rader (DraftKings mot Kambi, src/agents/props_reference.py) rättas av samma rättare."""
    db = DatabaseManager(tmp_path / "dk.db")
    _ds, snaps, *_ = pp.evaluate_game(_game([_line()]), lambda h, c: FakeProj(0.56), _history, 100000, NOW)
    dk = [{**snaps[0], "sport": "props_dk", "selection": snaps[0]["selection"] + " [DK]"}]
    db.upsert_line_snapshots(snaps + dk, now=NOW)
    counts = grade_props(db, now=START + timedelta(hours=3), fetch=lambda url: _box(["34", "24", "5", "6", "3-7"]))
    assert counts["graded_snapshots"] == 2
    assert db.get_line_snapshots(sport="props_dk")[0]["status"] == "WON"
