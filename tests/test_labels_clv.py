"""Korta spel-etiketter (src/utils/labels.py) och CLV mot stängningslinjen (site_export.closing_prob/clv_pct)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.agents.decision_engine import KeyFactor
from src.site_export import _clv_index, closing_prob, clv_pct, ledger
from src.utils.labels import short_selection


@pytest.mark.parametrize("market,selection,pick,line,sport,want", [
    ("prop_ppp", "Lane Hutson nej powerplay-poäng", "Under", 0.5, "nhlprops", "Nej"),
    ("prop_ppp", "Lane Hutson ja powerplay-poäng", "Over", 0.5, "nhlprops", "Ja"),
    ("prop_sog", "Cole Caufield över 2.5 skott på mål", "Over", 2.5, "nhlprops", "Ö 2.5"),
    ("prop_pts", "Ausar Thompson under 12.5 poäng", "Under", 12.5, "props", "U 12.5"),
    ("totals", "Over 6.5", "Over", 6.5, "nhl", "Ö 6.5"),
    ("totals", "Under 22.5", "Under", 22.5, "tennis", "U 22.5 games"),
    ("totals", "Over 220", "Over", 220.0, "nba", "Ö 220"),
    ("spreads", "Boston Celtics -5.5", "Boston Celtics", -5.5, "nba", "Boston Celtics -5.5"),
    ("h2h", "Boston Bruins", "Boston Bruins", None, "nhl", "Boston Bruins"),
    ("spreads", "Jannik Sinner -3.5", "Jannik Sinner", -3.5, "tennis", "Jannik Sinner -3.5 games"),
])
def test_short_selection(market, selection, pick, line, sport, want):
    assert short_selection(market, selection, pick, line, sport) == want


def test_level_key_factors_have_no_plus_sign():
    assert KeyFactor("Förväntad pace", 97.34).as_text() == "Förväntad pace: 97.3"
    assert KeyFactor("Förväntade mål totalt", 6.2, " mål").as_text() == "Förväntade mål totalt: 6.2 mål"
    assert KeyFactor("Förväntad marginal (hemma)", 3.2, " poäng").as_text() == "Förväntad marginal (hemma): +3.2 poäng"


NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
PAST = (NOW - timedelta(hours=3)).isoformat()


def _snap(market, pick, line, p, mid="m1"):
    return {"match_id": mid, "market": market, "pick": pick, "line": line, "no_vig_prob": p}


def _bet(market, pick, line, odds, mid="m1", start=PAST):
    return {"match_id": mid, "market": market, "pick": pick, "line": line, "odds": odds, "start_time": start}


@pytest.mark.parametrize("bet,want", [
    (_bet("h2h", "Boston", None, 2.0), 0.55),                 # samma sida
    (_bet("h2h", "Toronto", None, 2.0), 0.45),                # motsatt sida
    (_bet("spreads", "Boston", -1.5, 2.6), 0.40),             # samma linje
    (_bet("spreads", "Toronto", 1.5, 1.5), 0.60),             # motsatt sida, spegelvänd linje
    (_bet("spreads", "Toronto", 2.5, 1.4), None),             # alt-linje: ingen stängning att jämföra med
    (_bet("totals", "Under", 6.5, 1.9), 0.48),
    (_bet("totals", "Over", 5.5, 1.6), None),                 # linjen flyttades
])
def test_closing_prob_matches_side_and_line(bet, want):
    idx = _clv_index([_snap("h2h", "Boston", None, 0.55), _snap("spreads", "Boston", -1.5, 0.40),
                      _snap("totals", "Over", 6.5, 0.52)])
    got = closing_prob(bet, idx)
    assert (got is None and want is None) or abs(got - want) < 1e-12


def test_clv_only_after_start_and_in_ledger():
    idx = _clv_index([_snap("h2h", "Boston", None, 0.55)])
    assert clv_pct(_bet("h2h", "Boston", None, 2.0), idx, NOW) == pytest.approx(10.0)
    assert clv_pct(_bet("h2h", "Toronto", None, 2.0), idx, NOW) == pytest.approx(-10.0)
    assert clv_pct(_bet("h2h", "Boston", None, 2.0, start=(NOW + timedelta(hours=1)).isoformat()), idx, NOW) is None
    rows = [{"status": "WON", "stake_sek": 100.0, "profit_sek": 100.0, "odds": 2.0, "edge_pct": 5.0, "model_prob": 0.55,
             "market": "h2h", "created_at": PAST, "start_time": PAST, "selection": "x", "clv_pct": 10.0},
            {"status": "LOST", "stake_sek": 100.0, "profit_sek": -100.0, "odds": 2.0, "edge_pct": 5.0, "model_prob": 0.55,
             "market": "h2h", "created_at": PAST, "start_time": PAST, "selection": "y", "clv_pct": -4.0},
            {"status": "LOST", "stake_sek": 100.0, "profit_sek": -100.0, "odds": 2.0, "edge_pct": 5.0, "model_prob": 0.55,
             "market": "h2h", "created_at": PAST, "start_time": PAST, "selection": "z", "clv_pct": None}]
    t = ledger(rows)["total"]
    assert t["clv_n"] == 2 and t["clv_avg_pct"] == pytest.approx(3.0) and t["clv_beat_pct"] == pytest.approx(50.0)
