"""Modellens bokföring: alla rekommenderade spel, tagna eller inte (src/suggestion_ledger.py,
src/sheets_sync/suggestion_sync.py, rättning av EXPIRED/WITHDRAWN i grader.py och props/grader.py)."""
from __future__ import annotations

import json
from datetime import timedelta

from src.database.db_manager import DatabaseManager
from src.grader import grade_pending_bets
from src.sheets_sync.suggestion_sync import sync_suggestions
from src.sheets_sync.webhook_sender import suggest_bet
from src.site_export import build_site
from src.suggestion_ledger import as_settled_rows, category, outcome
from tests.test_etapp3 import NOW, START, _decision, _nba_comp


def _db(tmp_path):
    db = DatabaseManager(tmp_path / "r.db")
    for mid, sel in (("m1", "Boston Celtics -5.5"), ("m2", "Boston Celtics -5.5"), ("m3", "Boston Celtics -5.5"),
                     ("m4", "Boston Celtics -5.5")):
        assert suggest_bet(_decision(match_id=mid, selection=sel), db) == "SUGGESTED"
    db.confirm_suggested_match("m1", "spreads", "Boston Celtics -5.5", now=NOW)      # tagen
    db.withdraw_suggestion("m3", "spreads", "Boston Celtics -5.5", "edge nu 0.5 %")    # indragen
    return db                                                                          # m2 + m4: ej tagna / öppna


def test_untaken_and_withdrawn_are_graded_hypothetically_never_as_real_money(tmp_path):
    db = _db(tmp_path)
    later = NOW + timedelta(hours=9)
    board = {"events": [{"competitions": [_nba_comp(115, 100, cid=c)]} for c in ("m1", "m2", "m3", "m4")]}
    counts = grade_pending_bets(db, now=later, fetch=lambda u: board if "nba" in u else None)
    # m2 och m4 gick ut vid matchstart (EXPIRED) -> rättas hypotetiskt, liksom indragna m3
    assert counts["graded"] == 1 and counts["graded_untaken"] == 3
    m1 = db.get_match("m1", "spreads", "Boston Celtics -5.5")
    m2 = db.get_match("m2", "spreads", "Boston Celtics -5.5")
    m3 = db.get_match("m3", "spreads", "Boston Celtics -5.5")
    assert m1["status"] == "WON" and m1["hypo_status"] is None                           # riktiga pengar
    assert (m2["status"], m2["hypo_status"], m2["profit_sek"]) == ("EXPIRED", "WON", None)
    assert m2["hypo_profit_sek"] == round(m2["stake_sek"] * (m2["odds"] - 1), 2)
    assert (m3["status"], m3["hypo_status"]) == ("WITHDRAWN", "WON")
    assert [category(r) for r in (m1, m2, m3)] == ["taken", "untaken", "withdrawn"]
    assert outcome(m2) == ("WON", m2["hypo_profit_sek"])
    # andra körningen rättar inget igen
    assert grade_pending_bets(db, now=later, fetch=lambda u: board if "nba" in u else None)["graded_untaken"] == 0
    rows = as_settled_rows(db.get_suggestion_rows())
    assert {r["category"] for r in rows} == {"taken", "untaken", "withdrawn"} and all(r["status"] == "WON" for r in rows)


def test_sync_to_sheets_payload_state_and_retry(tmp_path):
    db = _db(tmp_path)
    posts = []
    ok = lambda url, p: posts.append(p) or {"ok": True}
    counts = sync_suggestions(db, "http://hook", "s3cr3t", post=ok)
    assert counts["synced"] == 4 and len(posts) == 4
    by = {p["match_id"]: p for p in posts}
    assert by["m1"]["taken"] == "Tagen" and by["m3"]["taken"] == "Indragen" and by["m3"]["reason"] == "edge nu 0.5 %"
    assert by["m2"]["taken"] == "Öppen" and by["m2"]["status"] == "PENDING"
    assert all(p["action"] == "SUGGESTION_UPSERT" and p["secret"] == "s3cr3t" and p["sport"] == "nba" for p in posts)
    posts.clear()
    assert sync_suggestions(db, "http://hook", "s3cr3t", post=ok)["synced"] == 0 and posts == []   # oförändrat: inget skickas
    db.set_hypothetical_result("m3", "spreads", "Boston Celtics -5.5", "LOST", -150.0)            # läget ändras
    fail = sync_suggestions(db, "http://hook", "s3cr3t", post=lambda u, p: {"ok": False})
    assert fail == {"synced": 0, "failed": 1, "pending": 0}
    assert sync_suggestions(db, "http://hook", "s3cr3t", post=ok)["synced"] == 1                   # nytt försök
    assert posts[-1]["status"] == "LOST" and posts[-1]["profit_sek"] == -150.0
    assert sync_suggestions(db, None, None)["synced"] == 0                                           # ingen webhook


def test_site_has_personal_and_model_ledgers_apart(tmp_path):
    db = _db(tmp_path)
    later = NOW + timedelta(hours=9)
    board = {"events": [{"competitions": [_nba_comp(90, 100, cid=c)]} for c in ("m1", "m2", "m3", "m4")]}
    grade_pending_bets(db, now=later, fetch=lambda u: board if "nba" in u else None)
    build_site(db, tmp_path / "site", now=later, web_src=tmp_path / "none", fetch=lambda u: {"events": []})
    d = json.loads((tmp_path / "site" / "nba" / "data.json").read_text(encoding="utf-8"))
    assert d["ledger"]["total"]["n"] == 1                       # personlig: bara det tagna spelet
    assert d["recommended_ledger"]["total"]["n"] == 4           # modellen: alla fyra förslag
    s = d["suggestions"]
    assert (s["all"]["n"], s["taken"]["n"], s["untaken"]["n"], s["withdrawn"]["n"]) == (4, 1, 2, 1)
    assert {r["category"] for r in d["recommended"]} == {"taken", "untaken", "withdrawn"}
