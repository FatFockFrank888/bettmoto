"""Etapp 5: resultatbesked i Telegram när ett riktigt spel avgörs (src/notifications/result_notifier.py)."""
from __future__ import annotations

import json

from src.database.db_manager import DatabaseManager
from src.grader import grade_pending_bets
from src.notifications import result_notifier as rn
from src.sheets_sync.webhook_sender import record_shadow, suggest_bet
from tests.test_etapp3 import NOW, _decision, _nba_comp


def _taken_db(tmp_path):
    db = DatabaseManager(tmp_path / "r.db")
    suggest_bet(_decision(match_name="Los Angeles Lakers at Boston Celtics"), db)
    db.confirm_suggested_match("m1", "spreads", "Boston Celtics -5.5", now=NOW)
    record_shadow(_decision(market="totals", selection="Over 220.5", line=220.5, pick="Over",
                            stealth_status="REJECT_LOW_EDGE", edge_pct=2.0, stake_sek=0.0), db)
    return db


def _grade(db, home=115, away=100):
    board = {"events": [{"competitions": [_nba_comp(home, away)]}]}
    return grade_pending_bets(db, now=NOW, fetch=lambda u: board if "nba" in u else None)


def test_real_bet_queued_once_shadow_never(tmp_path):
    db = _taken_db(tmp_path)
    _grade(db)
    q = json.loads(db.get_setting(rn.QUEUE_KEY))
    assert len(q) == 1 and q[0]["key"] == "m1|spreads|Boston Celtics -5.5"   # skuggspelet köas inte
    text = q[0]["text"]
    assert text.startswith("✅ VUNNET – Boston Celtics -5.5 @ 1.95 · +142 kr")
    assert "Resultat: Los Angeles Lakers 100 – 115 Boston Celtics" in text
    assert "Hittills NBA: +142 kr på 1 spel (ROI +95.0 %)" in text
    assert "?sport=nba&match=m1#spel" in text
    _grade(db)   # en andra körning rättar inget nytt -> köas inte igen
    assert len(json.loads(db.get_setting(rn.QUEUE_KEY))) == 1


def test_flush_sends_and_keeps_failed_until_next_run(tmp_path):
    db = _taken_db(tmp_path)
    _grade(db, home=100, away=110)
    sent = []
    assert rn.flush_results(db, "tok", "chat", post=lambda u, p: None) == {"sent": 0, "failed": 1, "dropped": 0}
    assert len(json.loads(db.get_setting(rn.QUEUE_KEY))) == 1          # ligger kvar
    # Telegram svarar 200 med ok:false (t.ex. fel chat) räknas som misslyckat
    assert rn.flush_results(db, "tok", "chat", post=lambda u, p: {"ok": False})["failed"] == 1
    out = rn.flush_results(db, "tok", "chat", post=lambda u, p: sent.append(p) or {"ok": True})
    assert out["sent"] == 1 and json.loads(db.get_setting(rn.QUEUE_KEY)) == []
    assert sent[0]["chat_id"] == "chat" and sent[0]["text"].startswith("❌ FÖRLORAT")
    assert rn.flush_results(db, "tok", "chat", post=lambda u, p: sent.append(p))["sent"] == 0   # inget dubbelt


def test_flush_without_credentials_keeps_queue_and_gives_up_after_max_attempts(tmp_path):
    db = _taken_db(tmp_path)
    _grade(db)
    assert rn.flush_results(db, None, None)["sent"] == 0
    assert len(json.loads(db.get_setting(rn.QUEUE_KEY))) == 1
    for _ in range(rn.MAX_ATTEMPTS - 1):
        rn.flush_results(db, "tok", "chat", post=lambda u, p: None)
    assert rn.flush_results(db, "tok", "chat", post=lambda u, p: None)["dropped"] == 1
    assert json.loads(db.get_setting(rn.QUEUE_KEY)) == []


def test_score_line_tennis_sets_and_missing_data():
    comp = {"competitors": [
        {"athlete": {"displayName": "A"}, "linescores": [{"value": 6.0}, {"value": 3.0}, {"value": 7.0}]},
        {"athlete": {"displayName": "B"}, "linescores": [{"value": 4.0}, {"value": 6.0}, {"value": 6.0}]}]}
    assert rn.score_line(comp, "tennis") == "A – B: 6-4 3-6 7-6"
    assert rn.score_line({"competitors": comp["competitors"][:1]}, "tennis") is None
    assert rn.score_line({"competitors": [{"homeAway": "home", "score": None, "team": {"displayName": "X"}},
                                          {"homeAway": "away", "score": "90", "team": {"displayName": "Y"}}]}, "nba") is None


def test_void_text_has_reason_and_no_fake_score():
    bet = {"match_id": "t 1", "sport": "tennis", "market": "totals", "selection": "Over 22.5", "odds": 1.9,
           "match_name": "A – B", "bookmaker": "atg"}
    t = rn.format_result_text(bet, "VOID", 0.0, "exakt på linjen", None, {"n": 0})
    assert t.splitlines()[0] == "↩️ VOID – Over 22.5 games @ 1.90 · ±0 kr"
    assert "Void: exakt på linjen" in t and "Resultat:" not in t and "Hittills" not in t
    assert "match=t%201#spel" in t
