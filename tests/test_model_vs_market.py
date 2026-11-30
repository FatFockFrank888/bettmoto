"""Modell mot marknad: huvudlinjer sparas, fryses vid matchstart, rättas och jämförs."""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import pytest

from src.database.db_manager import DatabaseManager
from src.grader import grade_pending_bets
from src.site_export import model_vs_market

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _snap(mid="m1", market="h2h", sel="Boston Celtics", model=0.6, market_p=0.55, odds=1.8, start=None, line=None,
          pick=None):
    return {"match_id": mid, "sport": "nba", "market": market, "selection": sel, "pick": pick or sel, "line": line,
            "model_prob": model, "no_vig_prob": market_p, "odds": odds,
            "start_time": (start or NOW + timedelta(hours=3)).isoformat()}


def test_snapshot_updates_until_start_then_frozen(tmp_path):
    db = DatabaseManager(tmp_path / "s.db")
    assert db.upsert_line_snapshots([_snap(model=0.60)], now=NOW) == 1
    db.upsert_line_snapshots([_snap(model=0.62, odds=1.75)], now=NOW + timedelta(hours=1))
    row = db.get_line_snapshots()[0]
    assert row["model_prob"] == 0.62 and row["odds"] == 1.75 and row["status"] == "OPEN"
    # efter matchstart: ingen ändring (det sista värdet FÖRE start gäller)
    assert db.upsert_line_snapshots([_snap(model=0.99)], now=NOW + timedelta(hours=4)) == 0
    assert db.get_line_snapshots()[0]["model_prob"] == 0.62
    # redan rättad rad ändras aldrig
    db.set_line_snapshot_status("m1", "h2h", "Boston Celtics", "WON")
    db.upsert_line_snapshots([_snap(model=0.10)], now=NOW)
    assert db.get_line_snapshots()[0]["model_prob"] == 0.62


def test_grader_grades_started_snapshots(tmp_path):
    db = DatabaseManager(tmp_path / "g.db")
    start = NOW - timedelta(hours=5)
    db.upsert_line_snapshots([_snap(start=start), _snap(market="totals", sel="Over 220.5", pick="Over", line=220.5,
                                                      start=start)], now=start - timedelta(hours=1))
    comp = {"id": "m1", "status": {"type": {"completed": True, "description": "Final"}}, "competitors": [
        {"homeAway": "home", "score": "112", "winner": True, "team": {"displayName": "Boston Celtics"}},
        {"homeAway": "away", "score": "104", "winner": False, "team": {"displayName": "Los Angeles Lakers"}}]}
    counts = grade_pending_bets(db, now=NOW, fetch=lambda u: {"events": [{"competitions": [comp]}]} if "nba" in u else None)
    assert counts["graded_snapshots"] == 2
    status = {r["market"]: r["status"] for r in db.get_line_snapshots()}
    assert status == {"h2h": "WON", "totals": "LOST"}      # 216 < 220.5


def test_model_vs_market_logloss_and_significance():
    rows = [{"market": "h2h", "status": "WON", "model_prob": 0.7, "no_vig_prob": 0.6},
            {"market": "h2h", "status": "LOST", "model_prob": 0.3, "no_vig_prob": 0.4},
            {"market": "totals", "status": "VOID", "model_prob": 0.5, "no_vig_prob": 0.5}]
    m = model_vs_market(rows)
    t = m["total"]
    assert t["n"] == 2                                       # VOID räknas inte
    assert t["model_logloss"] == pytest.approx(-math.log(0.7))
    assert t["market_logloss"] == pytest.approx(-math.log(0.6))
    assert t["edge_logloss"] == pytest.approx(math.log(0.7) - math.log(0.6))   # modellen bättre här
    assert m["by_market"]["totals"] == {"n": 0}
    assert model_vs_market([])["total"] == {"n": 0}


def test_moved_main_line_replaces_old_snapshot_no_double_count(tmp_path):
    """Granskningsfynd: huvudlinjen -5.5 -> -6.5 före start ska ge EN rad, inte två."""
    db = DatabaseManager(tmp_path / "m.db")
    db.upsert_line_snapshots([_snap(market="spreads", sel="Boston Celtics -5.5", pick="Boston Celtics", line=-5.5)], now=NOW)
    db.upsert_line_snapshots([_snap(market="spreads", sel="Boston Celtics -6.5", pick="Boston Celtics", line=-6.5),
                              _snap(market="totals", sel="Over 220.5", pick="Over", line=220.5)], now=NOW)
    rows = {(r["market"], r["selection"]) for r in db.get_line_snapshots()}
    assert rows == {("spreads", "Boston Celtics -6.5"), ("totals", "Over 220.5")}
    # en redan rättad rad rörs aldrig
    db.set_line_snapshot_status("m1", "spreads", "Boston Celtics -6.5", "WON")
    db.upsert_line_snapshots([_snap(market="spreads", sel="Boston Celtics -7.5", pick="Boston Celtics", line=-7.5)], now=NOW)
    assert ("spreads", "Boston Celtics -6.5") in {(r["market"], r["selection"]) for r in db.get_line_snapshots()}
