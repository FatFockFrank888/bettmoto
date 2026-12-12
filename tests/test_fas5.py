"""Offline-tester för FAS 5: decision_engine, backtester, webhook_sender, grader, main.py.
Inga riktiga nätverksanrop eller API-nycklar - allt injiceras (samma mönster som Fas 2-4)."""
from __future__ import annotations

import json
import math
import random
from datetime import datetime, timedelta, timezone
from typing import Optional

import pandas as pd
import pytest

import main as app
import src.agents.bet_selector as bsel
import src.data_fetchers.tennis_biometrics_loader as loader
from src.agents.decision_engine import KeyFactor, evaluate_bet
from src.agents.injury_classifier import InjuryFact
from src.backtest import backtester as bt
from src.data_fetchers import live_tennis_api as lta
from src.data_fetchers.espn_fetcher import UpcomingMatch
from src.data_fetchers.news_aggregator import NewsItem
from src.database.db_manager import DatabaseManager
from src.grader import grade_pending_bets
from src.sheets_sync.webhook_sender import confirm_and_publish, send_grade_update, suggest_bet
from src.utils.tournament_surface import build_tournament_surface_index, resolve_tournament_surface, update_tournament_surfaces

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def _ml(side, p, price, market="h2h", line=None, main=True):
    """Kambi-utfall (etapp 3:s MarketLine) för live-testerna."""
    return app.kambi.MarketLine(market=market, side=side, line=line, true_prob=p, best_price=price,
                                best_bookmaker="paf", n_bookmakers=1, is_main_line=main,
                                prices=(("paf", price),))


# =================================================================== decision_engine
def test_evaluate_bet_pass_computes_kelly_and_key_factors():
    r = evaluate_bet(
        match_id="m1", sport="tennis", match_name="A vs B", market="h2h", selection="A",
        best_price=2.0, no_vig_prob=0.50, model_prob=0.55, bankroll_sek=10000,
        key_diagnostics={"elo": KeyFactor("Elo-skillnad", 42.5), "spw": KeyFactor("SPW-edge", 3.2, "%")},
    )
    assert r.stealth_status == "PASS"
    assert r.edge_pct == pytest.approx(10.0, abs=1e-6)
    assert r.key_factors == ["Elo-skillnad: +42.5", "SPW-edge: +3.2%"]
    assert r.risk_flags == []


def test_evaluate_bet_reject_anomaly_flags_risk():
    r = evaluate_bet(
        match_id="m1", sport="tennis", match_name="A vs B", market="h2h", selection="A",
        best_price=2.5, no_vig_prob=0.4, model_prob=0.70, bankroll_sek=10000, key_diagnostics={},
    )
    assert r.stealth_status == "REJECT_ANOMALY" and r.stake_sek == 0.0
    assert any("REJECT_ANOMALY" in f for f in r.risk_flags)


def test_evaluate_bet_includes_injury_risk_flags_only_for_relevant_statuses():
    facts = [
        InjuryFact(entity_name="B", sport="ATP", status="CONFIRMED_OUT", fatigue_flag=False,
                  impact_summary="Out with injury.", source="ESPN_INJURY"),
        InjuryFact(entity_name="A", sport="ATP", status="HEALTHY", fatigue_flag=False,
                  impact_summary="Fine.", source="ESPN_INJURY"),
    ]
    r = evaluate_bet(
        match_id="m1", sport="tennis", match_name="A vs B", market="h2h", selection="A",
        best_price=2.0, no_vig_prob=0.5, model_prob=0.55, bankroll_sek=10000,
        key_diagnostics={}, injury_facts=facts,
    )
    assert len(r.risk_flags) == 1 and "B: CONFIRMED_OUT" in r.risk_flags[0]


def test_evaluate_bet_more_than_three_diagnostics_keeps_only_three():
    diag = {str(i): KeyFactor(f"Faktor{i}", float(i)) for i in range(5)}
    r = evaluate_bet(match_id="m1", sport="nba", match_name="X vs Y", market="h2h", selection="X",
                     best_price=1.9, no_vig_prob=0.5, model_prob=0.55, bankroll_sek=10000, key_diagnostics=diag)
    assert len(r.key_factors) == 3


# ======================================================================= backtester
def test_brier_score_perfect_and_worst():
    assert bt.brier_score([1.0, 0.0], [1, 0]) == pytest.approx(0.0, abs=1e-12)
    assert bt.brier_score([0.0, 1.0], [1, 0]) == pytest.approx(1.0, abs=1e-12)
    assert bt.brier_score([0.5, 0.5], [1, 0]) == pytest.approx(0.25, abs=1e-12)


def test_brier_score_matches_hand_calculation():
    probs, outcomes = [0.7, 0.3, 0.9], [1, 0, 1]
    expected = ((0.7 - 1) ** 2 + (0.3 - 0) ** 2 + (0.9 - 1) ** 2) / 3
    assert bt.brier_score(probs, outcomes) == pytest.approx(expected, abs=1e-12)


def test_log_loss_matches_hand_calculation():
    probs, outcomes = [0.8, 0.2], [1, 0]
    expected = -(math.log(0.8) + math.log(0.8)) / 2   # log(1-0.2)=log(0.8) för o=0
    assert bt.log_loss_score(probs, outcomes) == pytest.approx(expected, abs=1e-9)


def test_log_loss_clips_extreme_probabilities_no_crash():
    assert bt.log_loss_score([1.0, 0.0], [1, 0]) == pytest.approx(0.0, abs=1e-6)
    assert bt.log_loss_score([0.0], [1]) > 30   # klippt, kastar inte math domain error


def test_calibration_curve_buckets_correctly_and_skips_empty_bins():
    probs = [0.15, 0.18, 0.95]
    outcomes = [1, 0, 1]
    curve = bt.calibration_curve(probs, outcomes, n_bins=10)
    assert len(curve) == 2   # bara hinkarna 0.1-0.2 och 0.9-1.0 har data
    first = next(b for b in curve if b.bucket_low == pytest.approx(0.1))
    assert first.n == 2 and first.actual_rate == pytest.approx(0.5, abs=1e-9)


def test_simulate_roi_wins_and_losses():
    # p=0.54, proxy_odds=1/0.50=2.0 -> edge = 0.54*2-1 = 0.08 (8%, inom 3.2-11%-fönstret -> PASS)
    records = [
        bt.BacktestRecord(date=NOW, surface="hard", best_of=3, p_model_a=0.54, p_elo_proxy_a=0.50, outcome_a=1),
        bt.BacktestRecord(date=NOW, surface="hard", best_of=3, p_model_a=0.54, p_elo_proxy_a=0.50, outcome_a=0),
    ]
    roi = bt.simulate_roi(records, bankroll_sek=10000)
    assert roi["n_bets"] == 2
    assert roi["total_staked_sek"] == pytest.approx(300.0, abs=1e-6)   # 150 SEK * 2 (0.016 Kelly-andel, avrundat)
    assert roi["total_profit_sek"] == pytest.approx(0.0, abs=1e-6)     # en vinst + en förlust av samma storlek
    assert roi["roi_pct"] == pytest.approx(0.0, abs=1e-6)


def test_simulate_roi_no_qualifying_bets_gives_none_roi():
    records = [bt.BacktestRecord(date=NOW, surface="hard", best_of=3, p_model_a=0.50, p_elo_proxy_a=0.50, outcome_a=1)]
    roi = bt.simulate_roi(records, bankroll_sek=10000)
    assert roi["n_bets"] == 0 and roi["roi_pct"] is None


# --------------------------------------------------- run_backtest (syntetisk, snabb)
def _synthetic_matches_csv(n: int, seed: int = 0) -> str:
    """Syntetiska Sackmann-liknande matcher: spelare 1 är klart bäst, inkl. best_of (riktig data har
    alltid detta, se Fas 5-verifiering mot Aneeshers/tennis-sackmann-archive 2026-11-30)."""
    rng = random.Random(seed)
    ids = list(range(1, 9))
    rows = []
    base = datetime(2024, 1, 1)
    for k in range(n):
        a, b = rng.sample(ids, 2)
        p_a = 0.5 + (0.35 if a == 1 else -0.35 if b == 1 else 0.0)
        w, l = (a, b) if rng.random() < p_a else (b, a)
        d = base + timedelta(days=k * 2)
        rows.append({
            "tourney_date": int(d.strftime("%Y%m%d")), "match_num": k, "surface": "Hard",
            "winner_id": w, "loser_id": l, "winner_hand": "R", "loser_hand": "R",
            "winner_ht": 185, "loser_ht": 185, "score": "6-4 6-4", "minutes": 90, "best_of": 3,
            "w_svpt": 80, "w_1stWon": 35, "w_2ndWon": 15, "l_svpt": 80, "l_1stWon": 28, "l_2ndWon": 10,
        })
    return pd.DataFrame(rows).to_csv(index=False)


def _synthetic_players_csv() -> str:
    rows = [{"player_id": i, "name_first": f"First{i}", "name_last": f"Last{i}", "hand": "R", "height": 185}
            for i in range(1, 9)]
    return pd.DataFrame(rows).to_csv(index=False)


def test_run_backtest_end_to_end_synthetic(tmp_path, monkeypatch):
    # KRITISKT: RAW_DIR MÅSTE isoleras till tmp_path - annars skriver fetch_sackmann_csv:s
    # cache-fallback (use_cache=True som default) syntetisk testdata till PROJEKTETS RIKTIGA
    # data/raw/atp/, vilket hände på riktigt (hittat av ett kontrollpass 2026-11-30: 9-raders
    # syntetiska atp_players.csv/atp_matches_2024.csv låg kvar i data/raw/atp/ efter en testkörning,
    # och skulle tysta kunna användas som "cachad fallback" i en framtida RIKTIG körning).
    monkeypatch.setattr(loader, "RAW_DIR", tmp_path / "raw")
    n_total = 300

    def fake_fetch(url: str) -> Optional[str]:
        if url.endswith("_players.csv"):
            return _synthetic_players_csv()
        if url.endswith("_matches_2024.csv"):
            return _synthetic_matches_csv(n_total)
        return None

    report = bt.run_backtest("atp", n_matches=30, seasons_back=1, fetch_text=fake_fetch,
                             now=datetime(2024, 12, 1, tzinfo=timezone.utc))
    assert report.n_requested == 30
    assert report.n_evaluated + report.n_skipped_insufficient_data + report.n_skipped_unknown_surface == 30
    assert 0.0 <= report.brier_score <= 1.0
    assert report.log_loss >= 0.0
    assert isinstance(report.meets_brier_target, bool)
    assert "n_bets" in report.roi


def test_run_backtest_no_lookahead_bias_regression(tmp_path, monkeypatch):
    """Permanent regressionstest (ersätter ett engångs-kontrollskript ett kontrollpass körde
    2026-11-30): Elo-staten ska ha EXAKT alla matcher FÖRE en testmatch tillämpade - varken fler
    (framtida dataläckage) eller färre (en missad uppdatering) - när predict_tennis_match anropas
    för just den matchen. Spionerar på EloState.update och predict_tennis_match för att räkna."""
    monkeypatch.setattr(loader, "RAW_DIR", tmp_path / "raw")
    n_total, n_matches = 150, 10   # gott om inkörningshistorik (130 matcher) så inget hoppas över

    def fake_fetch(url: str) -> Optional[str]:
        if url.endswith("_players.csv"):
            return _synthetic_players_csv()
        if url.endswith("_matches_2024.csv"):
            return _synthetic_matches_csv(n_total)
        return None

    update_count = [0]
    orig_update = bt.EloState.update

    def counting_update(self, *a, **kw):
        update_count[0] += 1
        return orig_update(self, *a, **kw)

    seen_counts_at_predict: list[int] = []
    orig_predict = bt.predict_tennis_match

    def spying_predict(*a, **kw):
        seen_counts_at_predict.append(update_count[0])
        return orig_predict(*a, **kw)

    monkeypatch.setattr(bt.EloState, "update", counting_update)
    monkeypatch.setattr(bt, "predict_tennis_match", spying_predict)

    report = bt.run_backtest("atp", n_matches=n_matches, seasons_back=1, fetch_text=fake_fetch,
                             now=datetime(2024, 12, 1, tzinfo=timezone.utc))

    test_start = n_total - n_matches
    assert report.n_evaluated == n_matches, "förväntade gott om historik så inget hoppas över"
    assert seen_counts_at_predict == list(range(test_start, test_start + n_matches)), (
        "Lookahead-bias (eller en missad uppdatering): Elo-uppdateringsräknaren vid varje "
        "prediktion ska öka med exakt 1 per testmatch, aldrig hoppa framåt eller bakåt."
    )


def test_run_backtest_raises_without_enough_history(tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "RAW_DIR", tmp_path / "raw")

    def fake_fetch(url: str) -> Optional[str]:
        if url.endswith("_players.csv"):
            return _synthetic_players_csv()
        if url.endswith("_matches_2024.csv"):
            return _synthetic_matches_csv(10)
        return None

    with pytest.raises(RuntimeError):
        bt.run_backtest("atp", n_matches=500, seasons_back=1, fetch_text=fake_fetch,
                        now=datetime(2024, 12, 1, tzinfo=timezone.utc))


# ===================================================================== webhook_sender
def test_suggest_bet_not_pass_short_circuits(tmp_path):
    from src.agents.decision_engine import DecisionResult
    db = DatabaseManager(tmp_path / "w.db")
    decision = DecisionResult(match_id="m1", sport="tennis", match_name="A v B", market="h2h",
                              selection="A", odds=2.0, no_vig_prob=0.5, model_prob=0.5, edge_pct=0.0,
                              stake_sek=0.0, stealth_status="REJECT_LOW_EDGE")
    assert suggest_bet(decision, db) == "NOT_PASS"
    assert db.get_matches_by_status("SUGGESTED") == []


def test_suggest_bet_creates_suggestion_and_dedupes(tmp_path):
    """FAS: 'Ta spelet' - ett PASS-beslut lagras som SUGGESTED, skickas INTE till Sheets än."""
    from src.agents.decision_engine import DecisionResult
    db = DatabaseManager(tmp_path / "w.db")
    decision = DecisionResult(match_id="m1", sport="tennis", match_name="A v B", market="h2h",
                              selection="A", odds=2.0, no_vig_prob=0.48, model_prob=0.55, edge_pct=10.0,
                              stake_sek=200.0, stealth_status="PASS", key_factors=["Elo: +100"])
    assert suggest_bet(decision, db) == "SUGGESTED"
    rows = db.get_matches_by_status("SUGGESTED")
    assert len(rows) == 1 and rows[0]["match_id"] == "m1"
    assert json.loads(rows[0]["key_factors_json"]) == ["Elo: +100"]
    # samma spel igen -> dubblett
    assert suggest_bet(decision, db) == "DUPLICATE"
    assert len(db.get_matches_by_status("SUGGESTED")) == 1


def test_suggest_bet_sends_telegram_when_configured(tmp_path):
    from src.agents.decision_engine import DecisionResult
    db = DatabaseManager(tmp_path / "w.db")
    decision = DecisionResult(match_id="m1", sport="tennis", match_name="A v B", market="h2h",
                              selection="A", odds=2.0, no_vig_prob=0.48, model_prob=0.55, edge_pct=10.0,
                              stake_sek=200.0, stealth_status="PASS")
    calls = []
    post = lambda url, payload: calls.append(payload) or {"ok": True}
    assert suggest_bet(decision, db, telegram_token="TOK", telegram_chat_id="123", telegram_post=post) == "SUGGESTED"
    assert len(calls) == 1 and calls[0]["chat_id"] == "123"
    assert "reply_markup" in calls[0]   # "Ta spelet"-knappen


def test_suggest_bet_telegram_failure_does_not_lose_the_suggestion(tmp_path):
    from src.agents.decision_engine import DecisionResult
    db = DatabaseManager(tmp_path / "w.db")
    decision = DecisionResult(match_id="m1", sport="tennis", match_name="A v B", market="h2h",
                              selection="A", odds=2.0, no_vig_prob=0.48, model_prob=0.55, edge_pct=10.0,
                              stake_sek=200.0, stealth_status="PASS")
    status = suggest_bet(decision, db, telegram_token="TOK", telegram_chat_id="123", telegram_post=lambda u, p: None)
    assert status == "SUGGESTED"   # Telegram-fel förloras inte - raden finns ändå lokalt
    assert len(db.get_matches_by_status("SUGGESTED")) == 1


def test_confirm_and_publish_requires_an_existing_suggestion(tmp_path):
    """Ett TAKE_BET mot ett match_id/market/selection som ALDRIG föreslagits (t.ex. ett
    förfalskat anrop mot sajtens begränsade TAKE_SECRET) ska INTE skapa något spel."""
    db = DatabaseManager(tmp_path / "w.db")
    calls = []
    post = lambda url, payload: calls.append(payload) or {"ok": True}
    status = confirm_and_publish("ghost", "h2h", "Nobody", "nba", db, "http://x", post=post)
    assert status == "NOT_FOUND" and calls == []


def test_confirm_and_publish_sends_new_bet_with_secret_and_stored_key_factors(tmp_path):
    """FAS 6: Apps Script-sidan avvisar allt utan rätt `secret` i JSON-kroppen (inte en header -
    doPost(e) exponerar inga request-headers, se webhook_sender.py:s moduldocstring). Odds/edge/
    key_factors som skickas är de som gällde NÄR FÖRSLAGET SKAPADES, inte omräknat vid bekräftelse."""
    from src.agents.decision_engine import DecisionResult
    db = DatabaseManager(tmp_path / "w.db")
    decision = DecisionResult(match_id="m1", sport="nba", match_name="A v B", market="h2h",
                              selection="A", odds=2.0, no_vig_prob=0.48, model_prob=0.55, edge_pct=10.0,
                              stake_sek=200.0, stealth_status="PASS", key_factors=["Pace: 99"],
                              risk_flags=["B2B"])
    assert suggest_bet(decision, db) == "SUGGESTED"
    calls = []
    post = lambda url, payload: calls.append(payload) or {"ok": True}
    status = confirm_and_publish("m1", "h2h", "A", "nba", db, "http://x", post=post, secret="s3cr3t")
    assert status == "PUBLISHED"
    assert calls[0]["secret"] == "s3cr3t" and calls[0]["sport"] == "nba" and calls[0]["action"] == "NEW_BET"
    assert calls[0]["odds"] == 2.0 and calls[0]["edge_pct"] == 10.0
    assert calls[0]["key_factors"] == ["Pace: 99"] and calls[0]["risk_flags"] == ["B2B"]
    assert db.get_match("m1", "h2h", "A")["status"] == "PENDING"
    # bekräftas en gång till (t.ex. ett dubbelt knapptryck) -> ingen ny publicering
    assert confirm_and_publish("m1", "h2h", "A", "nba", db, "http://x", post=post, secret="s3cr3t") == "NOT_FOUND"
    assert len(calls) == 1


def test_confirm_and_publish_post_failure_does_not_retry_silently(tmp_path):
    from src.agents.decision_engine import DecisionResult
    db = DatabaseManager(tmp_path / "w.db")
    decision = DecisionResult(match_id="m1", sport="tennis", match_name="A v B", market="h2h",
                              selection="A", odds=2.0, no_vig_prob=0.48, model_prob=0.55, edge_pct=10.0,
                              stake_sek=200.0, stealth_status="PASS")
    suggest_bet(decision, db)
    status = confirm_and_publish("m1", "h2h", "A", "tennis", db, "http://x", post=lambda u, p: None)
    assert status == "POST_FAILED"
    # raden är ändå bekräftad lokalt (PENDING) trots misslyckad POST - samma princip som tidigare
    assert db.get_match("m1", "h2h", "A")["status"] == "PENDING"


def test_http_post_json_retries_then_succeeds(monkeypatch):
    """Samma retry-mönster som GET-hjälparna i net_utils.py: en transient nätverksblipp ska inte
    räcka för att hela POST:en räknas som misslyckad."""
    import src.sheets_sync.webhook_sender as ws

    attempts = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"ok": True}

    def fake_post(url, json=None, timeout=None):
        attempts.append(1)
        if len(attempts) < 2:
            raise ws.requests.RequestException("transient")
        return FakeResponse()

    monkeypatch.setattr(ws, "requests", type("R", (), {"post": staticmethod(fake_post),
                                                       "RequestException": Exception})())
    monkeypatch.setattr(ws.time, "sleep", lambda *_a: None)
    result = ws.http_post_json("http://x", {"a": 1})
    assert result == {"ok": True}
    assert len(attempts) == 2   # misslyckades en gång, lyckades på försök 2


def test_http_post_json_gives_up_after_all_retries(monkeypatch):
    import src.sheets_sync.webhook_sender as ws

    attempts = []

    def always_fails(url, json=None, timeout=None):
        attempts.append(1)
        raise ws.requests.RequestException("down")

    monkeypatch.setattr(ws, "requests", type("R", (), {"post": staticmethod(always_fails),
                                                       "RequestException": Exception})())
    monkeypatch.setattr(ws.time, "sleep", lambda *_a: None)
    assert ws.http_post_json("http://x", {"a": 1}, retries=2) is None
    assert len(attempts) == 3   # 1 första försök + 2 omförsök


def test_send_grade_update_payload():
    calls = []
    post = lambda url, payload: calls.append(payload) or {}
    assert send_grade_update("m1", "h2h", "A", "WON", 150.0, "tennis", "http://x", post=post,
                             secret="s3cr3t") is True
    assert calls[0] == {"action": "GRADE", "secret": "s3cr3t", "match_id": "m1", "sport": "tennis",
                        "market": "h2h", "selection": "A", "status": "WON", "profit_sek": 150.0}


# ============================================================================ grader
def _espn_comp(cid: str, winner: str, loser: str, completed=True, description="Final") -> dict:
    return {"id": cid, "status": {"type": {"completed": completed, "description": description}},
            "competitors": [{"winner": True, "athlete": {"displayName": winner}},
                            {"winner": False, "athlete": {"displayName": loser}}]}


def _nba_scoreboard(cid: str, winner: str, loser: str, **kw) -> dict:
    return {"events": [{"competitions": [_espn_comp(cid, winner, loser, **kw)]}]}


def test_grade_pending_bets_won_lost_and_void_walkover_retirement(tmp_path):
    db = DatabaseManager(tmp_path / "g.db")
    db.insert_analyzed_match(match_id="m1", sport="nba", match_name="A v B", market="h2h",
                             selection="Player A", odds=2.0, no_vig_prob=0.5, model_prob=0.55,
                             edge_pct=10.0, stake_sek=200.0)
    db.insert_analyzed_match(match_id="m2", sport="nba", match_name="C v D", market="h2h",
                             selection="Player D", odds=1.8, no_vig_prob=0.55, model_prob=0.60,
                             edge_pct=8.0, stake_sek=150.0)
    db.insert_analyzed_match(match_id="m3", sport="tennis", match_name="E v F", market="h2h",
                             selection="Player E", odds=1.9, no_vig_prob=0.52, model_prob=0.58,
                             edge_pct=9.0, stake_sek=100.0)
    db.insert_analyzed_match(match_id="m4", sport="tennis", match_name="G v H", market="h2h",
                             selection="Player G", odds=2.1, no_vig_prob=0.47, model_prob=0.53,
                             edge_pct=6.0, stake_sek=100.0)
    db.insert_analyzed_match(match_id="m5", sport="nba", match_name="I v J", market="spreads",
                             selection="Player I -5.5", odds=1.91, no_vig_prob=0.5, model_prob=0.55,
                             edge_pct=5.0, stake_sek=100.0)

    def fake_fetch(url: str) -> Optional[dict]:
        if "basketball/nba" in url:
            return {"events": [
                {"competitions": [_espn_comp("m1", "Player A", "Player B")]},
                {"competitions": [_espn_comp("m2", "Player C", "Player D")]},
            ]}
        if "tennis/atp" in url:
            return {"events": [{"groupings": [{"grouping": {"slug": "mens-singles"}, "competitions": [
                _espn_comp("m3", "Player F", "Player E", description="Walkover"),
            ]}]}]}
        if "tennis/wta" in url:
            return {"events": [{"groupings": [{"grouping": {"slug": "womens-singles"}, "competitions": [
                _espn_comp("m4", "Player H", "Player G", description="Retired"),
            ]}]}]}
        return None

    counts = grade_pending_bets(db, now=NOW, fetch=fake_fetch)
    # m5 (spreads, legacy-rad utan sparad linje) finns inte i facit -> not_found, lämnas PENDING.
    assert counts == {"graded": 4, "graded_shadow": 0, "ungradeable_market": 0, "not_found": 1, "expired": 0,
                      "graded_snapshots": 0, "graded_untaken": 0}

    results = {r["match_id"]: r for r in db.get_matches_by_status("WON") + db.get_matches_by_status("LOST")
              + db.get_matches_by_status("VOID")}
    assert results["m1"]["status"] == "WON" and results["m1"]["profit_sek"] == pytest.approx(200.0, abs=1e-6)
    assert results["m2"]["status"] == "LOST" and results["m2"]["profit_sek"] == pytest.approx(-150.0, abs=1e-6)
    assert results["m3"]["status"] == "VOID" and results["m3"]["profit_sek"] == 0.0
    assert results["m4"]["status"] == "VOID" and results["m4"]["profit_sek"] == 0.0
    assert db.get_matches_by_status("PENDING")[0]["match_id"] == "m5"   # spreads lämnas orört


def test_grade_pending_bets_selection_not_matching_either_competitor_voids_not_loses(tmp_path):
    """Verklig bugg hittad av ett kontrollpass 2026-11-30: ett namnavvikelse mellan oddskällan och
    ESPN (t.ex. "Alex Zverev" i selection mot "Alexander Zverev" hos ESPN) gav tidigare tyst LOST.
    Nu: VOID med en tydlig notis istället för att gissa vem som vann."""
    db = DatabaseManager(tmp_path / "g4.db")
    db.insert_analyzed_match(match_id="m1", sport="nba", match_name="A v B", market="h2h",
                             selection="Helt Okänt Namn", odds=2.0, no_vig_prob=0.5, model_prob=0.55,
                             edge_pct=10.0, stake_sek=200.0)
    counts = grade_pending_bets(
        db, now=NOW, fetch=lambda u: _nba_scoreboard("m1", "Player A", "Player B") if "nba" in u else None,
    )
    assert counts["graded"] == 1
    row = db.get_matches_by_status("VOID")[0]
    assert row["match_id"] == "m1" and row["profit_sek"] == 0.0


def test_names_match_rejects_empty_strings():
    from src.grader import _names_match
    assert _names_match("", "Player A") is False
    assert _names_match("Player A", "") is False
    assert _names_match("", "") is False


def test_grade_pending_bets_not_found_stays_pending(tmp_path):
    db = DatabaseManager(tmp_path / "g2.db")
    db.insert_analyzed_match(match_id="ghost", sport="nba", match_name="X v Y", market="h2h",
                             selection="X", odds=2.0, no_vig_prob=0.5, model_prob=0.55,
                             edge_pct=10.0, stake_sek=100.0)
    counts = grade_pending_bets(db, now=NOW, fetch=lambda u: None)
    assert counts["not_found"] == 1
    assert db.get_matches_by_status("PENDING")[0]["match_id"] == "ghost"


def test_grade_pending_bets_sends_grade_webhook_when_url_given(tmp_path):
    db = DatabaseManager(tmp_path / "g3.db")
    db.insert_analyzed_match(match_id="m1", sport="nba", match_name="A v B", market="h2h",
                             selection="Player A", odds=2.0, no_vig_prob=0.5, model_prob=0.55,
                             edge_pct=10.0, stake_sek=200.0)
    calls = []
    counts = grade_pending_bets(
        db, now=NOW, fetch=lambda u: _nba_scoreboard("m1", "Player A", "Player B") if "nba" in u else None,
        webhook_url="http://x", post=lambda u, p: calls.append(p) or {}, webhook_secret="s3cr3t",
    )
    assert counts["graded"] == 1
    assert calls[0]["action"] == "GRADE" and calls[0]["status"] == "WON"
    # FAS 6: sport (hämtat från den lokala DB-raden, inte gissat) och secret krävs för att Apps
    # Script-sidan ska kunna routa och godkänna uppdateringen mot rätt ark.
    assert calls[0]["sport"] == "nba" and calls[0]["secret"] == "s3cr3t"


# ======================================================================= main.py (live wiring)
def test_relevant_injury_facts_filters_by_name():
    facts = [
        InjuryFact(entity_name="Carlos Alcaraz", sport="ATP", status="HEALTHY", fatigue_flag=False,
                  impact_summary="", source="x"),
        InjuryFact(entity_name="Someone Else", sport="ATP", status="HEALTHY", fatigue_flag=False,
                  impact_summary="", source="x"),
    ]
    out = app._relevant_injury_facts(facts, "Carlos Alcaraz", "Jannik Sinner")
    assert len(out) == 1 and out[0].entity_name == "Carlos Alcaraz"


def test_mode_live_tennis_skips_unknown_surface_without_crashing(tmp_path, monkeypatch):
    db = DatabaseManager(tmp_path / "live.db")
    db.upsert_tennis_players([
        {"player_id": "ATP_1", "tour": "ATP", "full_name": "Player One", "normalized_name": "player one",
         "spw_pct": 0.65, "rpw_pct": 0.38, "elo_hard": 1800.0},
        {"player_id": "ATP_2", "tour": "ATP", "full_name": "Player Two", "normalized_name": "player two",
         "spw_pct": 0.60, "rpw_pct": 0.37, "elo_hard": 1700.0},
    ])
    match = UpcomingMatch(event_id="e1", sport="atp", start_time=NOW + timedelta(hours=5), name="One vs Two",
                          competitors=[{"id": "1", "name": "Player One", "home_away": None},
                                      {"id": "2", "name": "Player Two", "home_away": None}])
    monkeypatch.setattr(app.ef, "fetch_upcoming_matches", lambda tour, now, window_hours=36: [match] if tour == "atp" else [])
    monkeypatch.setattr(app, "aggregate_news", lambda: [])
    monkeypatch.setattr(app.kambi, "fetch_matches", lambda tour: {})
    counts = app.mode_live_tennis(db, bankroll_sek=10000, now=NOW)
    assert counts["skipped_unknown_surface"] == 1 and counts["analyzed"] == 0


def test_mode_live_tennis_full_pipeline_with_surface_and_odds(tmp_path, monkeypatch):
    db = DatabaseManager(tmp_path / "live2.db")
    db.upsert_tennis_players([
        {"player_id": "ATP_1", "tour": "ATP", "full_name": "Player One", "normalized_name": "player one",
         "spw_pct": 0.68, "rpw_pct": 0.38, "elo_hard": 1900.0},
        {"player_id": "ATP_2", "tour": "ATP", "full_name": "Player Two", "normalized_name": "player two",
         "spw_pct": 0.60, "rpw_pct": 0.37, "elo_hard": 1700.0},
    ])
    match = UpcomingMatch(event_id="e1", sport="atp", start_time=NOW + timedelta(hours=5), name="One vs Two",
                          competitors=[{"id": "1", "name": "Player One", "home_away": None},
                                      {"id": "2", "name": "Player Two", "home_away": None}])
    monkeypatch.setattr(app.ef, "fetch_upcoming_matches", lambda tour, now, window_hours=36: [match] if tour == "atp" else [])
    monkeypatch.setattr(app.kambi, "fetch_matches", lambda tour: {"paf": []})
    monkeypatch.setattr(app.kambi, "find_lines", lambda matches, name_a, name_b, sport, near_time=None: [
        _ml("a", 0.6, 1.70),
        _ml("b", 0.4, 2.30),
    ])
    monkeypatch.setattr(app, "aggregate_news", lambda: [])
    # Spionerar på evaluate_bet (anropas ALLTID, oavsett PASS/REJECT) - inte suggest_bet
    # (bara anropad vid PASS, och den riktiga edgen här kan hamna på REJECT_ANOMALY beroende på
    # testdatans Elo-skillnad - det är inte vad det här testet ska bero på).
    calls = []
    orig_evaluate_bet = bsel.evaluate_bet

    def spying_evaluate_bet(**kwargs):
        calls.append(kwargs)
        return orig_evaluate_bet(**kwargs)

    monkeypatch.setattr(bsel, "evaluate_bet", spying_evaluate_bet)

    counts = app.mode_live_tennis(db, bankroll_sek=10000,
                                  surface_resolver=lambda name: "hard", now=NOW)
    assert counts["analyzed"] == 1
    assert counts["skipped_no_odds"] == 0 and counts["skipped_unresolved_player"] == 0
    # Kärnan i kontrollpassets oro (4b): bekräfta att RÄTT spelares pris/namn hamnade i beslutet,
    # inte bara att något beslut gjordes - en ihopblandning av A/B skulle annars inte fångas.
    # Etapp 3: båda spelarnas h2h bedöms; match_name är spelarna (ESPN:s event-namn = turneringen).
    by_sel = {c["selection"]: c for c in calls}
    assert set(by_sel) == {"Player One", "Player Two"}
    assert by_sel["Player One"]["best_price"] == pytest.approx(1.70, abs=1e-9)
    assert by_sel["Player Two"]["best_price"] == pytest.approx(2.30, abs=1e-9)
    assert by_sel["Player One"]["model_prob"] + by_sel["Player Two"]["model_prob"] == pytest.approx(1.0)
    assert by_sel["Player One"]["match_name"] == "Player One – Player Two"


def test_mode_live_tennis_forwards_telegram_credentials(tmp_path, monkeypatch):
    """FAS: 'Ta spelet' - telegram_token/telegram_chat_id som mode_live_tennis fått in ska nå
    suggest_bet oförändrat, annars skickas inget förslag ut trots korrekt konfigurerad bot."""
    from src.agents.decision_engine import DecisionResult

    db = DatabaseManager(tmp_path / "sec1.db")
    db.upsert_tennis_players([
        {"player_id": "ATP_1", "tour": "ATP", "full_name": "Player One", "normalized_name": "player one",
         "spw_pct": 0.68, "rpw_pct": 0.38, "elo_hard": 1900.0},
        {"player_id": "ATP_2", "tour": "ATP", "full_name": "Player Two", "normalized_name": "player two",
         "spw_pct": 0.60, "rpw_pct": 0.37, "elo_hard": 1700.0},
    ])
    match = UpcomingMatch(event_id="e1", sport="atp", start_time=NOW + timedelta(hours=5), name="One vs Two",
                          competitors=[{"id": "1", "name": "Player One", "home_away": None},
                                      {"id": "2", "name": "Player Two", "home_away": None}])
    monkeypatch.setattr(app.ef, "fetch_upcoming_matches", lambda tour, now, window_hours=36: [match] if tour == "atp" else [])
    monkeypatch.setattr(app.kambi, "fetch_matches", lambda tour: {"paf": []})
    monkeypatch.setattr(app.kambi, "find_lines", lambda matches, name_a, name_b, sport, near_time=None: [
        _ml("a", 0.6, 1.70),
        _ml("b", 0.4, 2.30),
    ])
    monkeypatch.setattr(app, "aggregate_news", lambda: [])
    monkeypatch.setattr(bsel, "evaluate_bet", lambda **kw: DecisionResult(
        match_id="e1", sport="tennis", match_name="One vs Two", market="h2h", selection="Player One",
        odds=1.70, no_vig_prob=0.6, model_prob=0.65, edge_pct=5.0, stake_sek=100.0, stealth_status="PASS",
    ))
    telegram_calls = []
    monkeypatch.setattr(app, "suggest_bet", lambda decision, db, telegram_token=None, telegram_chat_id=None:
                        telegram_calls.append((telegram_token, telegram_chat_id)) or "SUGGESTED")

    monkeypatch.setattr(app, "TENNIS_LIVE_MARKETS", {"h2h", "spreads", "totals"})   # flödet, inte spärren, prövas här
    app.mode_live_tennis(db, bankroll_sek=10000, telegram_token="TOK", telegram_chat_id="123",
                         surface_resolver=lambda name: "hard", now=NOW)
    assert telegram_calls == [("TOK", "123")]
    # Med spärren på (TENNIS_LIVE_MARKETS tom, som i drift): inget förslag, bara skuggspel "unvalidated".
    telegram_calls.clear()
    shadows = []
    monkeypatch.setattr(app, "TENNIS_LIVE_MARKETS", set())
    monkeypatch.setattr(app, "record_shadow", lambda d, db: shadows.append(d) or "SHADOW")
    app.mode_live_tennis(db, bankroll_sek=10000, telegram_token="TOK", telegram_chat_id="123",
                         surface_resolver=lambda name: "hard", now=NOW)
    assert telegram_calls == [] and [d.shadow_reason for d in shadows] == ["unvalidated"]


def test_mode_live_tennis_matches_correct_player_regardless_of_odds_outcome_order(tmp_path, monkeypatch):
    """Samma som ovan men med utfallsordningen i odds-svaret OMVÄND (Player Two listad först) -
    ska ändå plocka Player Ones pris till Player One, inte råka para ihop fel rad."""
    db = DatabaseManager(tmp_path / "live3.db")
    db.upsert_tennis_players([
        {"player_id": "ATP_1", "tour": "ATP", "full_name": "Player One", "normalized_name": "player one",
         "spw_pct": 0.68, "rpw_pct": 0.38, "elo_hard": 1900.0},
        {"player_id": "ATP_2", "tour": "ATP", "full_name": "Player Two", "normalized_name": "player two",
         "spw_pct": 0.60, "rpw_pct": 0.37, "elo_hard": 1700.0},
    ])
    match = UpcomingMatch(event_id="e1", sport="atp", start_time=NOW + timedelta(hours=5), name="One vs Two",
                          competitors=[{"id": "1", "name": "Player One", "home_away": None},
                                      {"id": "2", "name": "Player Two", "home_away": None}])
    monkeypatch.setattr(app.ef, "fetch_upcoming_matches", lambda tour, now, window_hours=36: [match] if tour == "atp" else [])
    monkeypatch.setattr(app.kambi, "fetch_matches", lambda tour: {"paf": []})
    monkeypatch.setattr(app.kambi, "find_lines", lambda matches, name_a, name_b, sport, near_time=None: [
        _ml("b", 0.4, 2.30),
        _ml("a", 0.6, 1.70),
    ])
    monkeypatch.setattr(app, "aggregate_news", lambda: [])
    calls = []
    orig_evaluate_bet = bsel.evaluate_bet

    def spying_evaluate_bet(**kwargs):
        calls.append(kwargs)
        return orig_evaluate_bet(**kwargs)

    monkeypatch.setattr(bsel, "evaluate_bet", spying_evaluate_bet)

    app.mode_live_tennis(db, bankroll_sek=10000,
                        surface_resolver=lambda name: "hard", now=NOW)
    by_sel = {c["selection"]: c for c in calls}
    assert by_sel["Player One"]["best_price"] == pytest.approx(1.70, abs=1e-9)
    assert by_sel["Player Two"]["best_price"] == pytest.approx(2.30, abs=1e-9)


def test_db_setting_roundtrip_and_overwrite(tmp_path):
    db = DatabaseManager(tmp_path / "settings.db")
    assert db.get_setting("telegram_last_update_id") is None
    db.set_setting("telegram_last_update_id", "5")
    assert db.get_setting("telegram_last_update_id") == "5"
    db.set_setting("telegram_last_update_id", "9")   # samma nyckel igen -> uppdateras, inte dubblett
    assert db.get_setting("telegram_last_update_id") == "9"


def test_mode_poll_telegram_confirms_and_persists_offset(tmp_path, monkeypatch):
    """FAS: 'Ta spelet' via Telegram-polling - end-to-end genom main.py:s tunna CLI-lager."""
    from src.agents.decision_engine import DecisionResult
    from src.notifications import telegram_sender

    db = DatabaseManager(tmp_path / "poll.db")
    decision = DecisionResult(match_id="m1", sport="nba", match_name="A v B", market="h2h",
                              selection="A", odds=1.8, no_vig_prob=0.55, model_prob=0.6, edge_pct=5.0,
                              stake_sek=150.0, stealth_status="PASS")
    assert suggest_bet(decision, db) == "SUGGESTED"

    req = telegram_sender.TakeRequest(sport="nba", match_id="m1", market="h2h", selection="A", callback_query_id="cq1")
    monkeypatch.setattr(telegram_sender, "poll_callback_queries", lambda token, chat_id, offset=None: ([req], 99))
    answer_calls = []
    monkeypatch.setattr(telegram_sender, "answer_callback_query", lambda *a, **kw: answer_calls.append(a) or True)
    confirm_calls = []
    monkeypatch.setattr(telegram_sender, "send_confirmation", lambda *a, **kw: confirm_calls.append(a) or True)
    publish_calls = []
    monkeypatch.setattr(app, "confirm_and_publish", lambda match_id, market, selection, sport, db, url, secret=None:
                        publish_calls.append(match_id) or "PUBLISHED")

    counts = app.mode_poll_telegram(db, "TOK", "123", "http://x", webhook_secret="s3cr3t")
    assert counts == {"checked": 1, "confirmed": 1, "not_found": 0}
    assert publish_calls == ["m1"]
    assert len(answer_calls) == 1 and len(confirm_calls) == 1
    assert db.get_setting("telegram_last_update_id") == "99"   # sparat för nästa polling


def test_mode_poll_telegram_not_found_still_answers_and_does_not_confirm(tmp_path, monkeypatch):
    from src.notifications import telegram_sender

    db = DatabaseManager(tmp_path / "poll2.db")
    req = telegram_sender.TakeRequest(sport="nba", match_id="ghost", market="h2h", selection="X", callback_query_id="cq2")
    monkeypatch.setattr(telegram_sender, "poll_callback_queries", lambda token, chat_id, offset=None: ([req], 5))
    answer_calls = []
    monkeypatch.setattr(telegram_sender, "answer_callback_query", lambda *a, **kw: answer_calls.append(a[-1]) or True)
    confirm_calls = []
    monkeypatch.setattr(telegram_sender, "send_confirmation", lambda *a, **kw: confirm_calls.append(True) or True)

    counts = app.mode_poll_telegram(db, "TOK", "123", "http://x")   # riktig confirm_and_publish, ingen SUGGESTED finns
    assert counts == {"checked": 1, "confirmed": 0, "not_found": 1}
    assert confirm_calls == []
    assert len(answer_calls) == 1 and "Hittades inte" in answer_calls[0]


def test_mode_process_taken_publishes_and_sends_telegram_confirmation(tmp_path, monkeypatch):
    """FAS: 'Ta spelet' end-to-end genom main.py:s tunna CLI-lager."""
    from src.agents.decision_engine import DecisionResult

    db = DatabaseManager(tmp_path / "taken.db")
    decision = DecisionResult(match_id="m1", sport="nba", match_name="A v B", market="h2h",
                              selection="A", odds=1.8, no_vig_prob=0.55, model_prob=0.6, edge_pct=5.0,
                              stake_sek=150.0, stealth_status="PASS")
    assert suggest_bet(decision, db) == "SUGGESTED"

    webhook_calls = []
    telegram_calls = []
    monkeypatch.setattr(app, "confirm_and_publish", lambda match_id, market, selection, sport, db, url, secret=None:
                        webhook_calls.append((match_id, sport)) or "PUBLISHED")
    monkeypatch.setattr("src.notifications.telegram_sender.send_confirmation",
                       lambda token, chat_id, match_name, selection, stake_sek: telegram_calls.append(
                           (token, chat_id, match_name, selection, stake_sek)) or True)

    status = app.mode_process_taken(db, "nba", "m1", "h2h", "A", "http://x", webhook_secret="s3cr3t",
                                    telegram_token="TOK", telegram_chat_id="123")
    assert status == "PUBLISHED"
    assert webhook_calls == [("m1", "nba")]
    assert telegram_calls == [("TOK", "123", "A v B", "A", 150.0)]


def test_mode_process_taken_without_webhook_url_does_not_crash(tmp_path):
    db = DatabaseManager(tmp_path / "taken2.db")
    assert app.mode_process_taken(db, "nba", "m1", "h2h", "A", None) == "POST_FAILED"


def test_mode_process_taken_not_found_sends_no_telegram_confirmation(tmp_path, monkeypatch):
    """Ett TAKE_BET mot ett påhittat/redan bekräftat spel ska INTE trigga en falsk
    "taget"-bekräftelse i Telegram."""
    db = DatabaseManager(tmp_path / "taken3.db")
    telegram_calls = []
    monkeypatch.setattr("src.notifications.telegram_sender.send_confirmation",
                       lambda *a, **kw: telegram_calls.append(True) or True)
    status = app.mode_process_taken(db, "nba", "ghost", "h2h", "Nobody", "http://x",
                                    telegram_token="TOK", telegram_chat_id="123")
    assert status == "NOT_FOUND" and telegram_calls == []


def test_mode_update_db_and_mode_grade_wire_through(tmp_path, monkeypatch):
    db = DatabaseManager(tmp_path / "md.db")
    calls = {"update": 0, "grade": 0, "surfaces": 0}
    monkeypatch.setattr(app, "update_tennis_db", lambda db, tours: calls.__setitem__("update", calls["update"] + 1) or 1)
    monkeypatch.setattr(app, "update_tournament_surfaces",
                        lambda db, tour: calls.__setitem__("surfaces", calls["surfaces"] + 1) or 0)
    monkeypatch.setattr(app, "random_delay", lambda *a, **k: None)
    app.mode_update_db(db)
    assert calls["update"] == 2 and calls["surfaces"] == 2   # atp + wta, båda

    monkeypatch.setattr(app, "grade_pending_bets",
                        lambda db, webhook_url=None, webhook_secret=None: calls.__setitem__("grade", 1) or {"graded": 0})
    app.mode_grade(db, None)
    assert calls["grade"] == 1


# ============================================================= tournament_surface
def _sackmann_matches_df(rows: list[dict]) -> pd.DataFrame:
    base = {"tourney_date": pd.Timestamp("2024-01-01"), "surface": "Hard", "tourney_name": "X"}
    return pd.DataFrame([{**base, **r} for r in rows])


def test_build_tournament_surface_index_takes_latest_and_skips_unknown_surface():
    df = _sackmann_matches_df([
        {"tourney_name": "Wimbledon", "surface": "Grass", "tourney_date": pd.Timestamp("2023-07-01")},
        # Olika yta på en SENARE rad - bevisar att "senaste vinner" verkligen testas (en tidigare
        # version av testet hade samma yta på båda raderna, vilket inte hade fångat en trasig
        # sorterings-/grupperingsordning - påpekat av ett kontrollpass 2026-11-30).
        {"tourney_name": "Wimbledon", "surface": "Hard", "tourney_date": pd.Timestamp("2024-07-01")},
        {"tourney_name": "Monte Carlo Masters", "surface": "Clay", "tourney_date": pd.Timestamp("2024-04-01")},
        {"tourney_name": "Some Carpet Event", "surface": "Carpet", "tourney_date": pd.Timestamp("2024-02-01")},
        {"tourney_name": "No Surface Event", "surface": None, "tourney_date": pd.Timestamp("2024-02-01")},
    ])
    idx = build_tournament_surface_index(df)
    assert idx["wimbledon"] == "hard"   # den senare (2024) raden, inte 2023 Grass
    assert idx["monte carlo masters"] == "clay"
    assert "some carpet event" not in idx and "no surface event" not in idx


def test_build_tournament_surface_index_ignores_rows_with_invalid_date():
    """Verklig bugg hittad av ett kontrollpass 2026-11-30: pandas sort_values sorterar NaT SIST
    (na_position='last'), så en rad med ogiltigt datum skulle felaktigt "vinna" som senaste
    observation i groupby().last() - en Hard-rad med NaT skulle då slå en riktig, daterad Grass-rad."""
    df = _sackmann_matches_df([
        {"tourney_name": "Wimbledon", "surface": "Grass", "tourney_date": pd.Timestamp("2024-07-01")},
        {"tourney_name": "Wimbledon", "surface": "Hard", "tourney_date": pd.NaT},
    ])
    idx = build_tournament_surface_index(df)
    assert idx["wimbledon"] == "grass"   # NaT-raden ska INTE vinna bara för att den sorteras sist


def test_build_tournament_surface_index_missing_columns_raises():
    with pytest.raises(RuntimeError):
        build_tournament_surface_index(pd.DataFrame([{"a": 1}]))


def test_resolve_tournament_surface_exact_and_fuzzy_and_none():
    index = {"wimbledon": "grass", "monte carlo masters": "clay"}
    assert resolve_tournament_surface("Wimbledon", index) == "grass"
    assert resolve_tournament_surface("Rolex Monte Carlo Masters", index) == "clay"   # fuzzy, delar de flesta ord
    assert resolve_tournament_surface("Completely Unrelated Event Name", index) is None


def test_resolve_tournament_surface_rejects_conflicting_digits():
    """Verklig falsk-positiv-risk hittad av ett kontrollpass 2026-11-30: "Open 13" mot "Open 12"
    gav 85.7% med fuzz.token_sort_ratio - en hög poäng för två sannolikt OLIKA turneringar (olika
    nummer, inte samma turnering olika år). Siffer-krock-spärren ska blockera sådana träffar."""
    index = {"open 13": "hard"}
    assert resolve_tournament_surface("Open 12", index) is None
    # men en sponsor-variant UTAN siffror ska fortfarande fungera (ingen krock att blockera på)
    index2 = {"monte carlo masters": "clay"}
    assert resolve_tournament_surface("Rolex Monte Carlo Masters", index2) == "clay"
    assert resolve_tournament_surface("anything", {}) is None


def test_update_tournament_surfaces_persists_to_db(tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "RAW_DIR", tmp_path / "raw")
    db = DatabaseManager(tmp_path / "surf.db")

    def fake_fetch(url: str) -> Optional[str]:
        if url.endswith("_players.csv"):
            return pd.DataFrame([{"player_id": 1, "name_first": "A", "name_last": "B", "hand": "R", "height": 185}]).to_csv(index=False)
        if url.endswith("_matches_2024.csv"):
            df = _sackmann_matches_df([
                {"tourney_name": "Wimbledon", "surface": "Grass", "tourney_date": 20240701,
                 "winner_id": 1, "loser_id": 1, "match_num": 1},
            ])
            df["tourney_date"] = 20240701
            df["winner_id"] = 1
            df["loser_id"] = 1
            return df.to_csv(index=False)
        return None

    n = update_tournament_surfaces(db, "atp", fetch_text=fake_fetch, seasons_back=1,
                                   now=datetime(2024, 12, 1, tzinfo=timezone.utc))
    assert n == 1
    assert db.get_tournament_surface_index() == {"atp|wimbledon": "grass"}   # nyckel per tur (2026-11-30)


def test_surface_index_is_per_tour_with_legacy_fallback_and_exact_city_reserve(tmp_path):
    """Stuttgart: ATP gräs, WTA grus - får inte skriva över varandra. ESPN:s sponsornamn ("ASB Classic")
    hittas via staden ("Auckland"), men bara exakt - aldrig en fuzzy stad. Äldre rader utan tur används
    bara tills turen har egna."""
    import main as app
    from src.utils.tournament_surface import resolve_by_city, tour_index
    db = DatabaseManager(tmp_path / "s.db")
    db.upsert_tournament_surfaces({"stuttgart": "clay"})
    assert app.db_surface_resolver(db, "atp")("Stuttgart") == "clay"          # bara äldre rader -> används
    db.upsert_tournament_surfaces({"atp|stuttgart": "grass", "wta|stuttgart": "clay", "atp|auckland": "hard"})
    full = db.get_tournament_surface_index()
    assert tour_index(full, "atp") == {"stuttgart": "grass", "auckland": "hard"}
    assert app.db_surface_resolver(db, "atp")("Stuttgart") == "grass"
    assert app.db_surface_resolver(db, "wta")("Stuttgart") == "clay"
    stg = {"Boss Open": "Stuttgart", "Porsche Tennis Grand Prix": "Stuttgart"}.get   # sponsornamn -> stad
    assert app.db_surface_resolver(db, "atp", city=stg)("Boss Open") == "grass"
    assert app.db_surface_resolver(db, "wta", city=stg)("Porsche Tennis Grand Prix") == "clay"
    city = {"ASB Classic": "Auckland", "Nowhere Open": "Aucklnd"}.get
    r = app.db_surface_resolver(db, "atp", city=city)
    assert r("ASB Classic") == "hard"
    assert r("Nowhere Open") is None                                          # felstavad stad -> ingen gissning
    assert resolve_by_city(None, {"a": "hard"}) is None


# =============================================================== live_tennis_api
def _lt_payload(matches: list[dict]) -> dict:
    return {"data": matches, "meta": {"count": len(matches), "has_more": False, "total": len(matches)}}


def _lt_match(mid, tour, tournament, surface, fmt, p1, p2, is_doubles=False, scheduled="2026-12-01T10:00:00Z") -> dict:
    return {
        "id": mid, "tour": tour, "tournament": tournament, "surface": surface, "format": fmt,
        "is_doubles": is_doubles, "scheduled_time": scheduled,
        "players": {"p1": {"name": p1}, "p2": {"name": p2}},
    }


def test_fetch_matches_parses_filters_doubles_and_unknown_fields():
    payload = _lt_payload([
        _lt_match("1", "atp", "Wimbledon", "grass", "BO5", "Carlos Alcaraz", "Jannik Sinner"),
        _lt_match("2", "atp", "Davis Cup", "hard", "BO3", "A / B", "C / D", is_doubles=True),
        _lt_match("3", "atp", "X", "indoor-carpet-unknown", "BO3", "E", "F"),   # okänt underlag -> None
    ])
    out = lta.fetch_matches("atp", "KEY", fetch=lambda u, k: payload)
    assert len(out) == 2   # dubbelmatchen filtrerad bort
    m1 = next(m for m in out if m.match_id == "1")
    assert m1.surface == "grass" and m1.best_of == 5
    assert m1.scheduled_time == datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    m3 = next(m for m in out if m.match_id == "3")
    assert m3.surface is None   # okänt underlag -> None, gissas inte


def test_fetch_matches_unreachable_returns_empty():
    assert lta.fetch_matches("atp", "KEY", fetch=lambda u, k: None) == []


def test_fetch_matches_tolerates_malformed_response_shapes():
    """Verifierat av ett kontrollpass 2026-11-30: utan skydd kraschar detta med AttributeError/
    TypeError. fetch_matches ska ALDRIG krascha på ett oväntat API-svar - bara hoppa över det som
    inte går att tolka (eller hela svaret, om toppnivån inte ens är en dict)."""
    assert lta.fetch_matches("atp", "KEY", fetch=lambda u, k: ["not", "a", "dict"]) == []
    assert lta.fetch_matches("atp", "KEY", fetch=lambda u, k: 42) == []
    # "players" null, ett namn som int, "data" som int, en post som inte är en dict
    payload = _lt_payload([
        {"id": "1", "players": None},
        {"id": "2", "players": {"p1": {"name": 123}, "p2": {"name": "Real Name"}}},
        "not a dict",
    ])
    assert lta.fetch_matches("atp", "KEY", fetch=lambda u, k: payload) == []


def test_find_match_by_names_order_independent_and_no_guess():
    matches = [lta.LiveTennisMatch(match_id="1", tour="atp", tournament="X", surface="hard", best_of=3,
                                   scheduled_time=NOW, player1_name="Carlos Alcaraz", player2_name="Jannik Sinner")]
    found = lta.find_match_by_names(matches, "Jannik Sinner", "Carlos Alcaraz")
    assert found is not None and found.match_id == "1"
    assert lta.find_match_by_names(matches, "Unknown One", "Unknown Two") is None
    assert lta.find_match_by_names(matches, "", "Carlos Alcaraz") is None


def test_find_match_by_names_picks_closest_time_among_duplicates():
    """Risk hittat av ett kontrollpass 2026-11-30: samma spelarpar kan i teorin förekomma två
    gånger i listan (t.ex. en felaktig dubblett-rad, eller samma par i två olika event samma dag).
    Utan tidsdisambiguering skulle den FÖRSTA alltid väljas, oavsett om den är rätt match."""
    near = lta.LiveTennisMatch(match_id="near", tour="atp", tournament="X", surface="hard", best_of=3,
                               scheduled_time=NOW + timedelta(hours=1), player1_name="A", player2_name="B")
    far = lta.LiveTennisMatch(match_id="far", tour="atp", tournament="Y", surface="clay", best_of=3,
                              scheduled_time=NOW + timedelta(days=3), player1_name="A", player2_name="B")
    # "far" listad FÖRST - utan tidsdisambiguering skulle den (felaktigt) väljas
    found = lta.find_match_by_names([far, near], "A", "B", near_time=NOW)
    assert found is not None and found.match_id == "near"


def test_http_get_json_bearer_handles_401_and_429_without_crashing(monkeypatch):
    import requests as requests_module

    class _Resp:
        def __init__(self, status_code, body=None):
            self.status_code = status_code
            self._body = body or {}
        def raise_for_status(self):
            pass
        def json(self):
            return self._body

    calls = {"n": 0}

    def fake_get(url, headers=None, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return _Resp(429)
        return _Resp(200, {"data": []})

    monkeypatch.setattr(requests_module, "get", fake_get)
    result = lta.http_get_json_bearer("http://x", "KEY", retries=2, timeout=1)
    assert result == {"data": []}   # andra försöket lyckades efter en 429

    def always_401(url, headers=None, timeout=None):
        return _Resp(401)

    monkeypatch.setattr(requests_module, "get", always_401)
    assert lta.http_get_json_bearer("http://x", "BADKEY") is None   # loggar, kraschar inte


def test_http_get_json_bearer_handles_404_500_timeout_and_connection_error(monkeypatch):
    import requests as requests_module

    class _Resp:
        def __init__(self, status_code):
            self.status_code = status_code
        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests_module.HTTPError(f"{self.status_code} error")
        def json(self):
            return {}

    monkeypatch.setattr(requests_module, "get", lambda url, headers=None, timeout=None: _Resp(404))
    assert lta.http_get_json_bearer("http://x", "KEY") is None

    monkeypatch.setattr(requests_module, "get", lambda url, headers=None, timeout=None: _Resp(500))
    assert lta.http_get_json_bearer("http://x", "KEY", retries=0) is None   # HTTPError fångas, kraschar inte

    def raise_timeout(url, headers=None, timeout=None):
        raise requests_module.exceptions.Timeout("timed out")

    monkeypatch.setattr(requests_module, "get", raise_timeout)
    assert lta.http_get_json_bearer("http://x", "KEY", retries=0) is None

    def raise_connection_error(url, headers=None, timeout=None):
        raise requests_module.exceptions.ConnectionError("no route")

    monkeypatch.setattr(requests_module, "get", raise_connection_error)
    assert lta.http_get_json_bearer("http://x", "KEY", retries=0) is None


# ================================================== main.py: lager-prioritet för underlag/best-of
def test_mode_live_tennis_prefers_live_tennis_api_over_fallback_resolver(tmp_path, monkeypatch):
    """Live Tennis API ska användas FÖRE surface_resolver/best_of_for_match när den har matchen -
    annars faller vi tillbaka. Det här testet bekräftar prioritetsordningen, inte bara att NÅGON
    källa användes."""
    db = DatabaseManager(tmp_path / "live4.db")
    db.upsert_tennis_players([
        {"player_id": "ATP_1", "tour": "ATP", "full_name": "Player One", "normalized_name": "player one",
         "spw_pct": 0.65, "rpw_pct": 0.38, "elo_grass": 1800.0, "elo_hard": 1800.0},
        {"player_id": "ATP_2", "tour": "ATP", "full_name": "Player Two", "normalized_name": "player two",
         "spw_pct": 0.60, "rpw_pct": 0.37, "elo_grass": 1700.0, "elo_hard": 1700.0},
    ])
    match = UpcomingMatch(event_id="e1", sport="atp", start_time=NOW + timedelta(hours=5), name="One vs Two",
                          competitors=[{"id": "1", "name": "Player One", "home_away": None},
                                      {"id": "2", "name": "Player Two", "home_away": None}])
    monkeypatch.setattr(app.ef, "fetch_upcoming_matches", lambda tour, now, window_hours=36: [match] if tour == "atp" else [])
    monkeypatch.setattr(app.kambi, "fetch_matches", lambda tour: {"paf": []})
    monkeypatch.setattr(app.kambi, "find_lines", lambda matches, name_a, name_b, sport, near_time=None: [
        _ml("a", 0.55, 1.80),
        _ml("b", 0.45, 2.10),
    ])
    monkeypatch.setattr(app, "aggregate_news", lambda: [])

    lt_match = lta.LiveTennisMatch(match_id="999", tour="atp", tournament="One vs Two", surface="grass",
                                   best_of=5, scheduled_time=NOW, player1_name="Player One", player2_name="Player Two")
    monkeypatch.setattr(app.lta, "fetch_matches", lambda tour, key, status="upcoming": [lt_match] if tour == "atp" else [])

    # surface_resolver/best_of_for_match ska INTE anropas alls när Live Tennis API redan har matchen.
    # OBS: mode_live_tennis fångar ALLA undantag per match (try/except Exception), så ett raise här
    # skulle bara räknas tyst som "errors" istället för att fälla testet - spåra anrop i en lista
    # istället och assertera EFTER körningen, så ett faktiskt anrop upptäcks garanterat.
    surface_calls: list = []
    best_of_calls: list = []
    monkeypatch.setattr(app, "best_of_for_match", lambda tour, name: best_of_calls.append((tour, name)) or 3)

    calls = []
    orig_evaluate_bet = bsel.evaluate_bet
    monkeypatch.setattr(bsel, "evaluate_bet", lambda **kw: calls.append(kw) or orig_evaluate_bet(**kw))

    counts = app.mode_live_tennis(db, bankroll_sek=10000,
                                  surface_resolver=lambda name: surface_calls.append(name) or "clay",
                                  live_tennis_api_key="FAKEKEY", now=NOW)
    assert counts.get("errors", 0) == 0   # inget dolt undantag svaldes
    assert surface_calls == [] and best_of_calls == []   # Live Tennis API täckte matchen - fallback aldrig anropad
    assert counts["analyzed"] == 1 and counts["skipped_no_odds"] == 0
    assert len(calls) == 2   # båda spelarnas h2h
    assert all(c["model_prob"] is not None for c in calls)   # nådde evaluate_bet med grass/best_of=5
    assert calls[0]["analysis"]["context"] == {"tournament": "One vs Two", "surface": "grass", "best_of": 5}


def _h2h_comp(a, a_won, b):
    return {"competitors": [{"athlete": {"displayName": a}, "winner": a_won},
                            {"athlete": {"displayName": b}, "winner": not a_won}]}


def test_h2h_ambiguous_surname_is_void_not_a_guess():
    from src.grader import _grade_h2h_winner
    comp = _h2h_comp("Serena Williams", True, "Venus Williams")
    out = _grade_h2h_winner(comp, "Williams", 2.0, 100.0)
    assert out.status == "VOID" and "tvetydigt" in out.note


def test_h2h_exact_full_name_wins_over_substring_hit():
    from src.grader import _grade_h2h_winner
    comp = _h2h_comp("Serena Williams", True, "Venus Williams")
    assert _grade_h2h_winner(comp, "Serena Williams", 2.0, 100.0).status == "WON"
    assert _grade_h2h_winner(comp, "Venus Williams", 2.0, 100.0).status == "LOST"


def test_h2h_unique_surname_still_grades():
    from src.grader import _grade_h2h_winner
    comp = _h2h_comp("Novak Djokovic", True, "Carlos Alcaraz")
    assert _grade_h2h_winner(comp, "Djokovic", 1.8, 100.0).status == "WON"
