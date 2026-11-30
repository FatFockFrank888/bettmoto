"""Etapp 3 (alla marknader + alt-linjer): beslutslager, selektor, skuggspel, gradering av
spreads/totals, analysserier och tennisens senaste-matcher. Offline - allt injiceras."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

import main as app
import src.agents.bet_selector as bsel
from src.agents.decision_engine import DecisionResult, KeyFactor, evaluate_bet
from src.analysis.recent_form import analysis_payload, build_series, nba_recent_games, tennis_recent_games
from src.data_fetchers import stat_api_nba as stat_nba
from src.data_fetchers import tennis_biometrics_loader as loader
from src.data_fetchers.espn_fetcher import UpcomingMatch
from src.data_fetchers.kambi_odds import MarketLine
from src.database.db_manager import DatabaseManager
from src.grader import grade_bet, grade_pending_bets
from src.notifications.telegram_sender import format_suggestion_text
from src.sheets_sync.webhook_sender import confirm_and_publish, record_shadow, suggest_bet

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
START = (NOW + timedelta(hours=6)).isoformat()


def _ml(market, side, line, p, price, main=True):
    return MarketLine(market=market, side=side, line=line, true_prob=p, best_price=price, best_bookmaker="paf",
                      n_bookmakers=1, is_main_line=main, prices=(("paf", price),))


def _decision(**kw) -> DecisionResult:
    base = dict(match_id="m1", sport="nba", match_name="A at B", market="spreads", selection="Boston Celtics -5.5",
                odds=1.95, no_vig_prob=0.5, model_prob=0.56, edge_pct=9.2, stake_sek=150.0, stealth_status="PASS",
                line=-5.5, pick="Boston Celtics", bookmaker="paf", min_odds=1.84, start_time=START)
    base.update(kw)
    return DecisionResult(**base)


# ================================================================ decision_engine
def test_evaluate_bet_min_odds_is_exact_edge_floor_and_push_flag():
    r = evaluate_bet(match_id="m", sport="nba", match_name="x", market="spreads", selection="X -5",
                     best_price=2.0, no_vig_prob=0.5, model_prob=0.56, bankroll_sek=10000,
                     key_diagnostics={}, line=-5.0, pick="X", bookmaker="atg", p_push=0.03, start_time=START)
    assert r.min_odds == pytest.approx(round(1.032 / 0.56, 2))
    assert r.model_prob * r.min_odds - 1 >= 0.032 - 0.01 / 0.56   # avrundat till 2 decimaler
    assert r.line == -5.0 and r.pick == "X" and r.bookmaker == "atg" and r.p_push == 0.03
    assert any("push" in f for f in r.risk_flags)
    with pytest.raises(ValueError):
        evaluate_bet(match_id="m", sport="nba", match_name="x", market="h2h", selection="X", best_price=2.0,
                     no_vig_prob=0.5, model_prob=0.5, bankroll_sek=1000, key_diagnostics={}, p_push=1.0)


# ================================================================ bet_selector
def _ctx():
    return bsel.MatchContext(match_id="m1", sport="nba", match_name="LAL at BOS",
                             names={"a": "Boston Celtics", "b": "Los Angeles Lakers"}, start_time=START,
                             bankroll_sek=10000, key_diagnostics={"h2h": {"m": KeyFactor("Marginal", 3.0)}})


def test_selection_labels_and_line_formatting():
    names = {"a": "Boston Celtics", "b": "Los Angeles Lakers"}
    assert bsel.selection_label(_ml("spreads", "a", -5.5, .5, 1.9), names) == ("Boston Celtics -5.5", "Boston Celtics")
    assert bsel.selection_label(_ml("spreads", "b", 5.0, .5, 1.9), names) == ("Los Angeles Lakers +5", "Los Angeles Lakers")
    assert bsel.selection_label(_ml("totals", "over", 220.5, .5, 1.9), names) == ("Over 220.5", "Over")
    assert bsel.selection_label(_ml("totals", "under", 221.0, .5, 1.9), names) == ("Under 221", "Under")
    assert bsel.selection_label(_ml("h2h", "b", None, .5, 1.9), names) == ("Los Angeles Lakers", "Los Angeles Lakers")


def test_evaluate_lines_conditions_on_push_and_carries_line_data():
    lines = [_ml("spreads", "a", -5.0, 0.5, 2.0, main=False)]
    out = bsel.evaluate_lines(lines, lambda ln: (0.50, 0.05), _ctx())
    d = out[0]
    assert d.model_prob == pytest.approx(0.50 / 0.95)
    assert d.p_push == 0.05 and d.line == -5.0 and d.pick == "Boston Celtics" and not d.is_main_line
    assert d.analysis["prices"] == [{"bookmaker": "paf", "odds": 2.0}]
    # ogiltig modellsannolikhet hoppas över, kraschar inte
    assert bsel.evaluate_lines(lines, lambda ln: (0.99, 0.05), _ctx()) == []
    assert bsel.evaluate_lines(lines, lambda ln: None, _ctx()) == []


def test_select_bets_one_per_dimension_highest_edge_and_guard():
    ds = [
        _decision(market="h2h", selection="Boston Celtics", edge_pct=4.0, model_prob=0.6),
        _decision(market="spreads", selection="Boston Celtics -5.5", edge_pct=6.0, model_prob=0.55),
        _decision(market="spreads", selection="Boston Celtics -12.5", edge_pct=10.0, model_prob=0.15,
                  is_main_line=False),   # utanför alt-linje-spärren [0.20, 0.80]
        _decision(market="totals", selection="Over 220.5", edge_pct=3.5, model_prob=0.53),
        _decision(market="totals", selection="Over 224.5", edge_pct=5.0, model_prob=0.47, is_main_line=False),
    ]
    sel = bsel.select_bets(ds)
    assert sorted(d.selection for d in sel.picks) == ["Boston Celtics -5.5", "Over 224.5"]
    assert sel.shadows == []


def test_select_bets_main_line_anomaly_blocks_dimension_and_shadow_fallback():
    ds = [
        _decision(market="spreads", selection="B -5.5", edge_pct=12.0, stealth_status="REJECT_ANOMALY", stake_sek=0),
        _decision(market="spreads", selection="B -7.5", edge_pct=6.0, is_main_line=False),
        _decision(market="totals", selection="Over 220.5", edge_pct=2.1, stealth_status="REJECT_LOW_EDGE", stake_sek=0),
        _decision(market="totals", selection="Under 220.5", edge_pct=-4.0, stealth_status="REJECT_LOW_EDGE", stake_sek=0),
    ]
    sel = bsel.select_bets(ds)
    assert sel.picks == []
    assert [d.selection for d in sel.shadows] == ["Over 220.5"]
    assert any("REJECT_ANOMALY" in n for n in sel.notes)


def test_select_bets_anomaly_on_side_main_line_blocks_totals_pick_too():
    """Verkligt fall (live-torrkörning 2026-11-30, Wizards-Hornets): sidan 35.7 % 'edge' på
    huvudlinjen, totalen 10.4 % PASS - inget riktigt spel i matchen. Etapp 4: den stoppade PASS-
    kandidaten spåras som skuggspel med skälet match_block (så att spärren kan utvärderas), inte
    nära-missen - aldrig båda i samma dimension."""
    ds = [
        _decision(market="h2h", selection="Washington Wizards", edge_pct=35.7, stealth_status="REJECT_ANOMALY", stake_sek=0),
        _decision(market="totals", selection="Under 214.5", edge_pct=10.4, model_prob=0.58),
        _decision(market="totals", selection="Under 208.5", edge_pct=2.0, model_prob=0.41,
                  stealth_status="REJECT_LOW_EDGE", stake_sek=0, is_main_line=False),
    ]
    sel = bsel.select_bets(ds)
    assert sel.picks == []
    assert [(d.selection, d.stealth_status, d.shadow_reason) for d in sel.shadows] == [
        ("Under 214.5", "REJECT_LOW_EDGE", "match_block")]


def test_shadow_reasons_low_edge_and_persisted(tmp_path):
    """Skälet följer med hela vägen till databasen; ett skuggspel som senare blir PASS tappar det."""
    from src.database.db_manager import DatabaseManager
    from src.sheets_sync.webhook_sender import record_shadow
    ds = [_decision(market="h2h", selection="A", edge_pct=2.5, stealth_status="REJECT_LOW_EDGE", stake_sek=0)]
    sel = bsel.select_bets(ds)
    assert [d.shadow_reason for d in sel.shadows] == ["low_edge"]
    db = DatabaseManager(tmp_path / "t.db"); db.init_schema()
    assert record_shadow(sel.shadows[0], db) == "SHADOW"
    row = db.get_bets_for_match(sel.shadows[0].match_id)[0]
    assert row["shadow_reason"] == "low_edge" and row["status"] == "SHADOW"
    blocked = _decision(market="totals", selection="Over 220.5", edge_pct=6.0, match_id="m2").model_copy(
        update={"stealth_status": "REJECT_LOW_EDGE", "shadow_reason": "totals_off"})
    assert record_shadow(blocked, db) == "SHADOW"
    assert db.get_bets_for_match("m2")[0]["shadow_reason"] == "totals_off"
    d = sel.shadows[0]
    assert db.promote_shadow_to_suggestion(
        match_id=d.match_id, market=d.market, selection=d.selection, odds=d.odds, no_vig_prob=d.no_vig_prob,
        model_prob=d.model_prob, edge_pct=4.0, stake_sek=100, key_factors=[], risk_flags=[], bookmaker=None,
        min_odds=None, p_push=0.0, analysis=None)
    assert db.get_bets_for_match(d.match_id)[0]["shadow_reason"] is None


def test_select_bets_no_shadow_for_negative_edge():
    sel = bsel.select_bets([_decision(market="totals", selection="Over 1", edge_pct=-0.5,
                                      stealth_status="REJECT_LOW_EDGE", stake_sek=0)])
    assert sel.picks == [] and sel.shadows == []


# ================================================================ persistens
def test_suggest_bet_stores_all_line_fields_and_dedupes_per_dimension(tmp_path):
    db = DatabaseManager(tmp_path / "s.db")
    assert suggest_bet(_decision(), db) == "SUGGESTED"
    row = db.get_match("m1", "spreads", "Boston Celtics -5.5")
    assert row["line"] == -5.5 and row["pick"] == "Boston Celtics" and row["bookmaker"] == "paf"
    assert row["min_odds"] == 1.84 and row["start_time"] == START and row["is_shadow"] == 0
    # samma match, annan linje/sida i samma dimension -> inget andra förslag
    assert suggest_bet(_decision(selection="Los Angeles Lakers +4.5", line=4.5), db) == "DUPLICATE"
    assert suggest_bet(_decision(market="h2h", selection="Boston Celtics", line=None), db) == "DUPLICATE"
    # totals är en egen dimension
    assert suggest_bet(_decision(market="totals", selection="Over 220.5", line=220.5, pick="Over"), db) == "SUGGESTED"


def test_shadow_recorded_once_and_promoted_when_it_becomes_pass(tmp_path):
    db = DatabaseManager(tmp_path / "sh.db")
    shadow = _decision(stealth_status="REJECT_LOW_EDGE", edge_pct=2.0, stake_sek=0.0)
    assert record_shadow(shadow, db) == "SHADOW"
    row = db.get_match("m1", "spreads", "Boston Celtics -5.5")
    assert row["status"] == "SHADOW" and row["is_shadow"] == 1 and row["stake_sek"] == 100.0
    assert record_shadow(shadow, db) == "DUPLICATE"
    assert record_shadow(_decision(stealth_status="PASS"), db) == "NOT_SHADOW"
    # nästa körning: samma utfall har nu PASS -> samma rad blir ett riktigt förslag
    assert suggest_bet(_decision(edge_pct=5.0, stake_sek=150.0), db) == "SUGGESTED"
    row = db.get_match("m1", "spreads", "Boston Celtics -5.5")
    assert row["status"] == "SUGGESTED" and row["is_shadow"] == 0 and row["edge_pct"] == 5.0


def test_pass_in_dimension_with_other_shadow_is_still_suggested(tmp_path):
    db = DatabaseManager(tmp_path / "sh2.db")
    record_shadow(_decision(selection="Boston Celtics -7.5", line=-7.5, stealth_status="REJECT_LOW_EDGE",
                            edge_pct=1.5, stake_sek=0.0), db)
    assert suggest_bet(_decision(), db) == "SUGGESTED"


def test_confirm_refuses_after_start_and_expiry(tmp_path):
    db = DatabaseManager(tmp_path / "c.db")
    real_now = datetime.now(timezone.utc)   # confirm_and_publish använder verklig tid
    suggest_bet(_decision(start_time=(real_now - timedelta(minutes=1)).isoformat()), db)
    status = confirm_and_publish("m1", "spreads", "Boston Celtics -5.5", "nba", db, "http://x",
                                 post=lambda u, p: {})
    assert status == "EXPIRED"
    assert db.expire_stale_suggestions(real_now - timedelta(minutes=2)) == 0   # före start: orörd
    assert db.expire_stale_suggestions(real_now) == 1
    assert db.get_match("m1", "spreads", "Boston Celtics -5.5")["status"] == "EXPIRED"


def test_confirm_publishes_line_bookmaker_and_min_odds(tmp_path):
    db = DatabaseManager(tmp_path / "c2.db")
    suggest_bet(_decision(start_time=(datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()), db)
    calls = []
    assert confirm_and_publish("m1", "spreads", "Boston Celtics -5.5", "nba", db, "http://x",
                               post=lambda u, p: calls.append(p) or {}) == "PUBLISHED"
    assert calls[0]["line"] == -5.5 and calls[0]["bookmaker"] == "paf" and calls[0]["min_odds"] == 1.84


def test_rejected_webhook_response_is_not_counted_as_published(tmp_path):
    """Apps Script svarar HTTP 200 även när den avvisar (fel hemlighet) - {"ok": false} får inte
    tyst räknas som publicerat, och en GRADE som inte hittade raden är inte lyckad."""
    from src.sheets_sync.webhook_sender import send_grade_update
    db = DatabaseManager(tmp_path / "rej.db")
    suggest_bet(_decision(start_time=(datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()), db)
    status = confirm_and_publish("m1", "spreads", "Boston Celtics -5.5", "nba", db, "http://x",
                                 post=lambda u, p: {"ok": False, "error": "forbidden"})
    assert status == "POST_FAILED"
    assert send_grade_update("m1", "h2h", "A", "WON", 1.0, "nba", "http://x",
                             post=lambda u, p: {"ok": True, "updated": False}) is False
    assert send_grade_update("m1", "h2h", "A", "WON", 1.0, "nba", "http://x",
                             post=lambda u, p: {"ok": True, "updated": True}) is True


def test_telegram_text_contains_everything_needed_to_place_the_bet():
    txt = format_suggestion_text(_decision(p_push=0.02))
    for part in ("Handikapp: Boston Celtics -5.5", "1.95", "Paf", "spelbar till 1.84", "Insats 150 kr", "Push-risk"):
        assert part in txt
    tennis = format_suggestion_text(_decision(sport="tennis", market="totals", selection="Over 21.5", line=21.5))
    assert "Totalt: Over 21.5 games" in tennis
    assert "📊 Analys: https://fatfockfrank888.github.io/bettmoto/?sport=tennis&m=m1#analys" in tennis
    assert "?sport=nba&m=m1#analys" in txt


# ================================================================ grader
def _nba_comp(home_pts, away_pts, cid="m1"):
    return {"id": cid, "status": {"type": {"completed": True, "description": "Final"}}, "competitors": [
        {"homeAway": "home", "score": str(home_pts), "winner": home_pts > away_pts,
         "team": {"displayName": "Boston Celtics"}},
        {"homeAway": "away", "score": str(away_pts), "winner": away_pts > home_pts,
         "team": {"displayName": "Los Angeles Lakers"}}]}


def _bet(**kw):
    b = {"match_id": "m1", "sport": "nba", "market": "spreads", "selection": "Boston Celtics -5.5",
         "pick": "Boston Celtics", "line": -5.5, "odds": 2.0, "stake_sek": 100.0}
    b.update(kw)
    return b


@pytest.mark.parametrize("home,away,bet,status,profit", [
    (110, 100, {}, "WON", 100.0),                                                   # vann med 10 > 5.5
    (104, 100, {}, "LOST", -100.0),                                                 # vann med 4 < 5.5
    (105, 100, {"line": -5.0, "selection": "Boston Celtics -5"}, "VOID", 0.0),      # push på heltalslinje
    (104, 100, {"pick": "Los Angeles Lakers", "line": 5.5}, "WON", 100.0),          # borta +5.5, förlorade med 4
    (110, 112, {"market": "totals", "pick": "Over", "line": 221.5}, "WON", 100.0),
    (110, 111, {"market": "totals", "pick": "Under", "line": 221.5}, "WON", 100.0),
    (110, 111, {"market": "totals", "pick": "Over", "line": 221.0}, "VOID", 0.0),
])
def test_grade_nba_spreads_and_totals(home, away, bet, status, profit):
    out = grade_bet(_nba_comp(home, away), _bet(**bet))
    assert out.status == status and out.profit_sek == pytest.approx(profit)


def _tennis_comp(sets_a, sets_b, description="Final"):
    ls = lambda sets: [{"value": float(v)} for v in sets]
    return {"id": "t1", "status": {"type": {"completed": True, "description": description}}, "competitors": [
        {"athlete": {"displayName": "Elena Pridankina"}, "winner": True, "linescores": ls(sets_a)},
        {"athlete": {"displayName": "Valentina Ryser"}, "winner": False, "linescores": ls(sets_b)}]}


def test_grade_tennis_game_handicap_total_and_retirement():
    comp = _tennis_comp([6, 7], [4, 6])   # 13-10, 23 games
    hcp = _bet(sport="tennis", match_id="t1", pick="Elena Pridankina", line=-2.5, selection="Elena Pridankina -2.5")
    assert grade_bet(comp, hcp).status == "WON"
    assert grade_bet(comp, {**hcp, "line": -3.0}).status == "VOID"          # exakt -3 = push
    assert grade_bet(comp, {**hcp, "pick": "Valentina Ryser", "line": 3.5}).status == "WON"
    tot = _bet(sport="tennis", match_id="t1", market="totals", pick="Under", line=22.5, selection="Under 22.5")
    assert grade_bet(comp, tot).status == "LOST"
    assert grade_bet(_tennis_comp([6, 2], [3, 1], description="Retired"), tot).status == "VOID"


def test_grade_tennis_match_tiebreak_reported_as_set_is_not_summed_as_games():
    """Granskningsfynd: ett 10-poängs match-tiebreak som eget 'set' (10-8) får inte bli 18 games."""
    tot = _bet(sport="tennis", match_id="t1", market="totals", pick="Over", line=20.5, selection="Over 20.5")
    assert grade_bet(_tennis_comp([6, 4, 10], [4, 6, 8]), tot) is None


def test_naive_start_time_is_read_as_utc_and_never_crashes(tmp_path):
    db = DatabaseManager(tmp_path / "naive.db")
    naive_past = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(tzinfo=None).isoformat()
    suggest_bet(_decision(start_time=naive_past), db)
    assert db.confirm_suggested_match("m1", "spreads", "Boston Celtics -5.5") is False
    assert db.expire_stale_suggestions() == 1


def test_grade_without_line_or_unknown_pick_is_not_guessed():
    assert grade_bet(_nba_comp(110, 100), _bet(line=None)) is None
    out = grade_bet(_nba_comp(110, 100), _bet(pick="Miami Heat"))
    assert out.status == "VOID" and "manuellt" in out.note


def test_grade_pending_bets_grades_shadows_locally_without_webhook(tmp_path):
    db = DatabaseManager(tmp_path / "g.db")
    suggest_bet(_decision(), db)
    db.confirm_suggested_match("m1", "spreads", "Boston Celtics -5.5", now=NOW)
    record_shadow(_decision(market="totals", selection="Over 220.5", line=220.5, pick="Over",
                            stealth_status="REJECT_LOW_EDGE", edge_pct=2.0, stake_sek=0.0), db)
    calls = []
    scoreboard = {"events": [{"competitions": [_nba_comp(115, 100)]}]}
    counts = grade_pending_bets(db, now=NOW, fetch=lambda u: scoreboard if "nba" in u else None,
                                webhook_url="http://x", post=lambda u, p: calls.append(p) or {})
    assert counts["graded"] == 1 and counts["graded_shadow"] == 1
    assert len(calls) == 1 and calls[0]["selection"] == "Boston Celtics -5.5" and calls[0]["status"] == "WON"
    shadow = db.get_match("m1", "totals", "Over 220.5")
    assert shadow["status"] == "LOST" and shadow["profit_sek"] == -100.0 and shadow["is_shadow"] == 1


# ================================================================ analysserier
def test_build_series_hits_for_pick_opponent_and_totals():
    games = [{"label": "g1", "own": 110, "opp": 100}, {"label": "g2", "own": 100, "opp": 104},
             {"label": "g3", "own": 106, "opp": 100}]
    s = build_series("x", games, "spreads", -5.5)
    assert [i["hit"] for i in s["items"]] == [True, False, True] and (s["hits"], s["n"]) == (2, 3)
    # motståndarens perspektiv: vårt lag +5.5 -> motståndaren (deras rader) får INTE vinna med >5.5
    o = build_series("y", games, "spreads", 5.5, perspective="opponent")
    assert [i["hit"] for i in o["items"]] == [False, True, False]
    push = build_series("z", games, "spreads", -6.0)
    assert push["items"][2]["hit"] is None and push["n"] == 2
    t = build_series("t", games, "totals", 205.5, total_side="over")
    assert [i["value"] for i in t["items"]] == [210, 204, 206] and t["hits"] == 2


def test_nba_recent_games_uses_final_scores_only():
    games = [
        stat_nba.GameRef(1, 20261128, 2, 1, "Final", 100, 110),      # team 1 borta, vann 110-100
        stat_nba.GameRef(2, 20261126, 1, 3, "Final", 120, 99),       # team 1 hemma
        stat_nba.GameRef(3, 20261125, 1, 3, "Scheduled", None, None),
    ]
    rows = nba_recent_games(games, 1, {2: "MIA", 3: "NYK"})
    assert rows == [{"label": "28/11 @ MIA", "own": 110, "opp": 100}, {"label": "26/11 vs NYK", "own": 120, "opp": 99}]


def test_stat_api_parse_games_reads_scores():
    out = stat_nba._parse_games({"games": [{"id": 5, "day": 20261127, "home_team_id": 1, "away_team_id": 11,
                                            "status": "Final", "home_team_score": 86, "away_team_score": 87}]})
    assert out[0].home_team_score == 86 and out[0].away_team_score == 87


def test_tennis_recent_games_filters_best_of():
    recent = [{"d": "2026-11-20", "opp": "X", "gw": 13, "gl": 9, "bo": 3},
              {"d": "2026-11-10", "opp": "Y", "gw": 25, "gl": 22, "bo": 5}]
    assert tennis_recent_games(recent, 3) == [{"label": "20/11 X", "own": 13, "opp": 9}]


def test_analysis_payload_shapes():
    g = [{"label": "a", "own": 1, "opp": 0}]
    p = analysis_payload("totals", "over", 200.5, "A", "B", g, g, {"Förväntat": 201.0}, unit="poäng")
    assert len(p["series"]) == 2 and p["expected"] == {"Förväntat": 201.0} and p["unit"] == "poäng"


# ================================================================ tennis-loader
@pytest.mark.parametrize("score,expected", [
    ("6-4 6-4", (12, 8, 2)),
    ("6-4 3-6 7-6(5)", (16, 16, 2)),
    ("7-6(10-8) 6-7(3) 7-5 6-4", (26, 22, 3)),
    ("6-4 3-6 7-6(5) 6-7(2) 7-6(10-6)", (29, 29, 3)),   # femsetare, lika många games
    ("6-4 2-1 RET", None), ("W/O", None), ("", None), (None, None), ("6-6 6-4", None), ("6-4", None),
])
def test_parse_sackmann_score(score, expected):
    assert loader.parse_sackmann_score(score) == expected


def test_build_recent_matches_merges_sources_without_duplicates():
    matches = pd.DataFrame({
        "winner_pid": ["ATP_1", "ATP_1"], "loser_pid": ["ATP_2", "ATP_3"],
        "tourney_date": pd.to_datetime(["2026-11-16", "2026-10-01"]),
        "score": ["6-4 6-4", "6-3 3-6 6-2"],
    })
    espn = [{"date": datetime(2026, 11, 20, tzinfo=timezone.utc), "winner": "Player One", "loser": "Player Two",
             "winner_games": 12, "loser_games": 8, "winner_sets": 2, "retired": False}]
    index = {"player one": "ATP_1", "player two": "ATP_2", "player three": "ATP_3"}
    names = {"ATP_1": "Player One", "ATP_2": "Player Two", "ATP_3": "Player Three"}
    out = loader.build_recent_matches(matches, espn, index, names, NOW)
    assert [m["d"] for m in out["ATP_1"]] == ["2026-11-20", "2026-10-01"]   # Sackmann-dubbletten borta
    assert out["ATP_1"][1] == {"d": "2026-10-01", "opp": "Player Three", "gw": 15, "gl": 11, "bo": 3}
    assert out["ATP_2"][0]["gw"] == 8 and out["ATP_2"][0]["gl"] == 12


def test_parse_espn_competition_per_player_games():
    comp = {"status": {"type": {"completed": True, "description": "Final"}}, "startDate": "2026-11-29T10:00Z",
            "competitors": [
                {"winner": True, "id": "1", "athlete": {"displayName": "A"},
                 "linescores": [{"value": 6.0}, {"value": 7.0, "tiebreak": 7}]},
                {"winner": False, "id": "2", "athlete": {"displayName": "B"},
                 "linescores": [{"value": 2.0}, {"value": 6.0, "tiebreak": 4}]}]}
    r = loader.parse_espn_competition(comp)
    assert (r["winner_games"], r["loser_games"], r["winner_sets"], r["retired"]) == (13, 8, 2, False)


def test_db_player_columns_roundtrip_ioc_and_recent(tmp_path):
    db = DatabaseManager(tmp_path / "p.db")
    db.upsert_tennis_players([{"player_id": "ATP_1", "tour": "ATP", "full_name": "A", "normalized_name": "a",
                               "ioc": "SWE", "recent_matches_json": json.dumps([{"d": "2026-11-01"}])}])
    row = db.get_tennis_players("ATP")[0]
    assert row["ioc"] == "SWE" and json.loads(row["recent_matches_json"]) == [{"d": "2026-11-01"}]


# ================================================================ end-to-end: tennis alla marknader
def test_mode_live_tennis_evaluates_all_markets_and_persists_pick_and_shadow(tmp_path, monkeypatch):
    db = DatabaseManager(tmp_path / "e2e.db")
    db.upsert_tennis_players([
        {"player_id": "ATP_1", "tour": "ATP", "full_name": "Player One", "normalized_name": "player one",
         "spw_pct": 0.66, "rpw_pct": 0.39, "elo_hard": 1850.0, "ioc": "SWE",
         "recent_matches_json": json.dumps([{"d": "2026-11-20", "opp": "X", "gw": 13, "gl": 9, "bo": 3}])},
        {"player_id": "ATP_2", "tour": "ATP", "full_name": "Player Two", "normalized_name": "player two",
         "spw_pct": 0.62, "rpw_pct": 0.37, "elo_hard": 1750.0},
    ])
    match = UpcomingMatch(event_id="e9", sport="atp", start_time=NOW + timedelta(hours=5), name="Stockholm Open",
                          competitors=[{"id": "1", "name": "Player One", "home_away": None},
                                       {"id": "2", "name": "Player Two", "home_away": None}])
    monkeypatch.setattr(app.ef, "fetch_upcoming_matches", lambda tour, now, window_hours=36: [match] if tour == "atp" else [])
    monkeypatch.setattr(app.kambi, "fetch_matches", lambda tour: {"paf": []})
    monkeypatch.setattr(app, "aggregate_news", lambda: [])
    captured = {}

    def fake_find_lines(matches, a, b, sport, near_time=None):
        captured["args"] = (a, b, sport, near_time)
        return [_ml("h2h", "a", None, 0.6, 1.60), _ml("h2h", "b", None, 0.4, 2.40),
                _ml("spreads", "a", -2.5, 0.5, 1.90), _ml("spreads", "b", 2.5, 0.5, 1.90),
                _ml("totals", "over", 22.5, 0.5, 1.90), _ml("totals", "under", 22.5, 0.5, 1.90)]

    monkeypatch.setattr(app.kambi, "find_lines", fake_find_lines)
    counts = app.mode_live_tennis(db, bankroll_sek=10000, surface_resolver=lambda n: "hard", now=NOW)
    assert captured["args"] == ("Player One", "Player Two", "atp", match.start_time)
    assert counts["analyzed"] == 1 and counts["lines_evaluated"] == 6 and counts.get("errors", 0) == 0
    rows = db.get_bets_for_match("e9")
    dims = [bsel.dimension_of(r["market"]) for r in rows]
    assert len(dims) == len(set(dims))      # högst ett spel per dimension
    for r in rows:
        assert r["match_name"] == "Player One – Player Two" and r["start_time"] == match.start_time.isoformat()
        analysis = json.loads(r["analysis_json"])
        assert analysis["context"]["tournament"] == "Stockholm Open"
        assert analysis["participants"][0] == {"name": "Player One", "ioc": "SWE"}
        assert r["status"] in ("SUGGESTED", "SHADOW")
