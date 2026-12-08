"""Indragning av öppna förslag (src/agents/suggestion_review.py + main._review_open_suggestions)."""
from __future__ import annotations

import json

import main as app
from src.agents.suggestion_review import anomaly_block, withdraw_reason
from src.database.db_manager import DatabaseManager
from src.notifications import telegram_sender as tg
from src.site_export import build_site
from src.sheets_sync.webhook_sender import confirm_and_publish, suggest_bet
from tests.test_etapp3 import NOW, _decision

ROW = {"market": "spreads", "selection": "Boston Celtics -5.5", "edge_pct": 9.2, "odds": 1.95, "min_odds": 1.84}


def test_withdraw_reason_only_below_min_odds_or_line_gone():
    # Edge långt under golvet men oddset kvar över "spelbar till" -> behålls (användarens regel 2026-12-08)
    keep = _decision(edge_pct=0.8, odds=1.85, stealth_status="REJECT_LOW_EDGE")
    assert withdraw_reason(ROW, [keep], None) is None
    assert withdraw_reason(ROW, [_decision(odds=1.84)], None) is None           # exakt på gränsen: behålls
    low = _decision(edge_pct=0.8, odds=1.80, stealth_status="REJECT_LOW_EDGE")
    assert withdraw_reason(ROW, [low], None) == "oddset 1.80 är under spelbar till 1.84 (var 1.95)"
    assert withdraw_reason(ROW, [_decision(selection="Boston Celtics -6.5")], None).startswith("linjen finns inte")
    # Linjen erbjuds fortfarande men modellen kunde inte prissätta den -> modellbortfall, behålls
    assert withdraw_reason(ROW, [], None, offered={("spreads", "Boston Celtics -5.5")}) is None
    assert withdraw_reason(ROW, [], None, offered={("spreads", "Boston Celtics -6.5")}).startswith("linjen finns inte")
    # Anomali/matchspärr drar inte tillbaka längre (stoppar bara nya förslag)
    assert withdraw_reason(ROW, [_decision(edge_pct=14.0, stealth_status="REJECT_ANOMALY")], None) is None
    assert withdraw_reason(ROW, [keep], "osäker rotationsspelare: X") is None
    side = _decision(market="h2h", selection="Boston Celtics", edge_pct=30.0, stealth_status="REJECT_ANOMALY")
    assert anomaly_block([side]).startswith("anomali i matchen")
    assert anomaly_block([side.model_copy(update={"is_main_line": False})]) is None


def _db_with_suggestion(tmp_path):
    db = DatabaseManager(tmp_path / "w.db")
    assert suggest_bet(_decision(match_name="Lakers at Celtics"), db) == "SUGGESTED"
    return db


def test_review_withdraws_sends_telegram_and_blocks_take_and_resuggest(tmp_path, monkeypatch):
    db = _db_with_suggestion(tmp_path)
    sent = []
    monkeypatch.setattr(tg, "send_text", lambda token, chat, text, post=None, silent=False: sent.append((text, silent)) or True)
    counts: dict = {}
    low = _decision(edge_pct=0.8, odds=1.80, stealth_status="REJECT_LOW_EDGE")
    app._review_open_suggestions(db, "m1", [low], None, "tok", "chat", counts)
    row = db.get_match("m1", "spreads", "Boston Celtics -5.5")
    assert row["status"] == "WITHDRAWN" and row["withdraw_reason"].startswith("oddset 1.80 är under spelbar till 1.84")
    assert counts == {"withdrawn": 1}
    assert len(sent) == 1 and sent[0][0].startswith("⚠️ Förslaget dras tillbaka") and "Lakers at Celtics" in sent[0][0]
    assert sent[0][1] is True          # indragning skickas tyst (inget pling)
    app._review_open_suggestions(db, "m1", [low], None, "tok", "chat", counts)   # redan indraget -> inget nytt
    assert len(sent) == 1
    posts = []
    assert confirm_and_publish("m1", "spreads", "Boston Celtics -5.5", "nba", db, "http://x",
                               post=lambda u, p: posts.append(p) or {"ok": True}) == "WITHDRAWN"
    assert posts == [] and db.get_match("m1", "spreads", "Boston Celtics -5.5")["status"] == "WITHDRAWN"
    # Ingen ny förslag i samma match och dimension (undviker förslag/indragning om vartannat)
    assert suggest_bet(_decision(selection="Boston Celtics -6.5", line=-6.5), db) == "DUPLICATE"


def test_review_keeps_good_suggestion_and_never_touches_taken_bet(tmp_path, monkeypatch):
    db = _db_with_suggestion(tmp_path)
    monkeypatch.setattr(tg, "send_text", lambda *a, **k: True)
    app._review_open_suggestions(db, "m1", [_decision(edge_pct=4.0)], None, None, None, {})
    assert db.get_match("m1", "spreads", "Boston Celtics -5.5")["status"] == "SUGGESTED"
    db.confirm_suggested_match("m1", "spreads", "Boston Celtics -5.5", now=NOW)
    app._review_open_suggestions(db, "m1", [], "matchen finns inte längre hos bolagen", None, None, {})
    assert db.get_match("m1", "spreads", "Boston Celtics -5.5")["status"] == "PENDING"


def test_withdrawn_not_shown_as_bet_on_site(tmp_path):
    db = _db_with_suggestion(tmp_path)
    db.withdraw_suggestion("m1", "spreads", "Boston Celtics -5.5", "test")
    build_site(db, tmp_path / "site", now=NOW, web_src=tmp_path / "none", fetch=lambda u: {"events": []})
    data = json.loads((tmp_path / "site" / "nba" / "data.json").read_text(encoding="utf-8"))
    assert data["bets"] == []


def test_withdrawal_text():
    t = tg.format_withdrawal_text({"match_name": "A – B", "market": "totals", "selection": "Over 22.5", "odds": 1.9,
                                   "sport": "tennis"}, "matchen finns inte längre hos bolagen")
    assert t.splitlines() == ["⚠️ Förslaget dras tillbaka", "🎯 A – B", "Totalt: Over 22.5 games @ 1.90",
                              "Skäl: matchen finns inte längre hos bolagen",
                              'Ta inte spelet. "Ta spelet" på det här förslaget avvisas nu.']
