"""Prisspåret (fotbollsuppgradering B1/B2): ändringsloggning och fördröjningsrapport."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src.agents.reference_shadow import track_report
from src.database.db_manager import DatabaseManager

T0 = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
START = T0 + timedelta(hours=10)


def _row(odds: float, pin: float | None, st: datetime = START) -> dict:
    return {"match_id": "k1", "sport": "soccer", "market": "x12", "side": "a", "line": None,
            "kambi_odds": odds, "pin_fair": pin, "cons_fair": 0.5, "start_time": st.isoformat()}


def test_append_only_on_change(tmp_path):
    db = DatabaseManager(str(tmp_path / "t.db"))
    assert db.append_ref_track([_row(2.2, 0.48)], now=T0) == 1
    assert db.append_ref_track([_row(2.2, 0.48)], now=T0 + timedelta(minutes=30)) == 0       # oförändrat
    assert db.append_ref_track([_row(2.2, 0.4803)], now=T0 + timedelta(minutes=60)) == 0     # under 0.05 pe
    assert db.append_ref_track([_row(2.2, 0.50)], now=T0 + timedelta(minutes=90)) == 1       # Pinnacle flyttat
    assert db.append_ref_track([_row(2.3, 0.50)], now=T0 + timedelta(minutes=120)) == 1      # Kambi flyttat
    assert db.append_ref_track([_row(2.3, 0.50, START)], now=START + timedelta(minutes=1)) == 0   # efter start
    assert len(db.get_ref_track("soccer")) == 3


def test_track_report_lag_groups(tmp_path):
    db = DatabaseManager(str(tmp_path / "t.db"))
    db.append_ref_track([_row(2.2, 0.48)], now=T0)
    db.append_ref_track([_row(2.2, 0.50)], now=T0 + timedelta(hours=1))      # Pinnacle mot, Kambi kvar
    # Pinnacles stängning (färsk, före start)
    db.upsert_ref_quotes([{"match_id": "k1", "sport": "soccer", "source": "pinnacle", "market": "x12", "side": "a",
                           "line": None, "odds": 1.9, "fair_prob": 0.50, "start_time": START.isoformat()}],
                         now=START - timedelta(minutes=10))
    rep = track_report(db, now=START + timedelta(hours=3))
    g = rep["groups"]
    assert g["alla"]["n"] == 2
    assert g["Pinnacle flyttat mot, Kambi kvar"]["n"] == 1
    assert abs(g["Pinnacle flyttat mot, Kambi kvar"]["avg_pct"] - 10.0) < 1e-6      # 2.2 x 0.50 - 1
    assert g["första steget"]["n"] == 1
