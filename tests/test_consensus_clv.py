"""CLV för konsensusförslag i sajtens rekommenderade-bokföring (site_export._consensus_clvs)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src.site_export import _consensus_clvs, ledger

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
START = (NOW - timedelta(hours=2)).isoformat()
FRESH = (NOW - timedelta(hours=2, minutes=1)).isoformat()


class _Db:
    def __init__(self, quotes):
        self.quotes = quotes

    def get_ref_quotes(self, sport=None):
        return self.quotes

    def get_ref_candidates(self, sport=None):
        return [{"match_id": "m1", "match_name": "Hemma – Borta"}]


def _q(source, side, fair, market="x12", line_key=-999999):
    return {"match_id": "m1", "source": source, "market": market, "side": side, "line_key": line_key,
            "fair_prob": fair, "updated_at": FRESH}


def _row(**kw):
    base = dict(match_id="m1", market="x12", selection="Borta", pick="Borta", line=None, odds=3.0,
                start_time=START, engine="konsensus", clv_pct=None, status="WON", stake_sek=100.0,
                profit_sek=200.0, created_at=START, model_prob=0.35, edge_pct=4.0)
    base.update(kw)
    return base


def test_clv_against_pinnacle_close_and_ledger_picks_it_up():
    db = _Db([_q("pinnacle", "b", 0.36), _q("smarkets", "b", 0.30)])
    row = _row()
    out = _consensus_clvs(db, "soccer", [row], NOW)
    assert out == {("m1", "x12", "Borta"): 8.0}                    # 3.0 x 0.36 - 1
    s = ledger([{**row, "clv_pct": 8.0}])["total"]
    assert s["clv_n"] == 1 and s["clv_avg_pct"] == 8.0


def test_no_clv_before_start_without_pinnacle_or_for_other_engines():
    db = _Db([_q("smarkets", "b", 0.36)])
    assert _consensus_clvs(db, "soccer", [_row()], NOW) == {}                       # ingen Pinnacle
    db = _Db([_q("pinnacle", "b", 0.36)])
    assert _consensus_clvs(db, "soccer", [_row(start_time=(NOW + timedelta(hours=1)).isoformat())], NOW) == {}
    assert _consensus_clvs(db, "soccer", [_row(engine=None)], NOW) == {}
    d = _row(pick="Oavgjort", selection="Oavgjort")
    assert _consensus_clvs(_Db([_q("pinnacle", "draw", 0.30)]), "soccer", [d], NOW) == {("m1", "x12", "Oavgjort"): -10.0}
