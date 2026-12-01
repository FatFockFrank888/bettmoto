"""Konsensusmotorn fas C: fotboll - Kambi-parsning, lagnamn, motorns regler och rättning (offline)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.agents import consensus_engine as ce
from src.agents import reference_shadow as rs
from src.agents.bet_selector import format_line
from src.data_fetchers import kambi_football as kf
from src.data_fetchers import references as R
from src.data_fetchers.kambi_odds import MarketLine
from src.database.db_manager import DatabaseManager
from src.soccer_grader import EspnSoccer, grade_soccer, settle
from src.utils.labels import short_selection

T0 = datetime(2026, 12, 2, 19, 0, tzinfo=timezone.utc)


def _o(typ, odds, line=None, part=None, status="OPEN"):
    return {"type": typ, "odds": odds, "line": line, "participant": part, "label": part, "status": status}


RAW = {"betOffers": [
    {"criterion": {"englishLabel": "Full Time"}, "tags": ["MAIN"],
     "outcomes": [_o("OT_ONE", 2000), _o("OT_CROSS", 3400), _o("OT_TWO", 3800)]},
    {"criterion": {"englishLabel": "Asian Handicap"}, "tags": ["MAIN_LINE"],
     "outcomes": [_o("OT_UNTYPED", 1950, -250, "Arsenal"), _o("OT_UNTYPED", 1900, 250, "Chelsea")]},
    {"criterion": {"englishLabel": "Asian Total"}, "tags": [],
     "outcomes": [_o("OT_OVER", 1800, 2750), _o("OT_UNDER", 2000, 2750)]},
    {"criterion": {"englishLabel": "Total Goals"}, "tags": ["MAIN_LINE"],
     "outcomes": [_o("OT_OVER", 1900, 2500), _o("OT_UNDER", 1900, 2500, status="SUSPENDED")]},
    {"criterion": {"englishLabel": "Total Goals - 1st Half"}, "tags": [],
     "outcomes": [_o("OT_OVER", 1900, 500), _o("OT_UNDER", 1900, 500)]},
]}


def test_parse_offers():
    got = kf.parse_offers(RAW, "Arsenal", "Chelsea")
    keys = {(m, s, l, main) for m, s, l, _o2, main, _p in got}
    assert keys == {("x12", "a", None, True), ("x12", "draw", None, True), ("x12", "b", None, True),
                    ("spreads", "a", -0.25, True), ("spreads", "b", 0.25, True),
                    ("totals", "over", 2.75, False), ("totals", "under", 2.75, False)}
    assert sum(p for m, *_r, p in got if m == "x12") == pytest.approx(1.0)


def test_fetch_events_drops_esports_and_started():
    now = T0 - timedelta(hours=5)
    raw = {"events": [
        {"event": {"id": 1, "homeName": "Arsenal", "awayName": "Chelsea", "start": "2026-12-02T19:00:00Z",
                   "state": "NOT_STARTED", "path": [{"englishName": "Football"}, {"englishName": "England"}]}},
        {"event": {"id": 2, "homeName": "A (x)", "awayName": "B (y)", "start": "2026-12-02T18:00:00Z",
                   "state": "NOT_STARTED", "path": [{"englishName": "Football"}, {"englishName": "|Esports Football|"}]}},
        {"event": {"id": 3, "homeName": "C", "awayName": "D", "start": "2026-12-02T14:00:00Z", "state": "STARTED",
                   "path": [{"englishName": "Football"}]}}]}
    evs = kf.fetch_events(now, fetch=lambda url: raw)
    assert [e.event_id for e in evs] == [1]


def test_fetch_lines_best_price_over_books():
    ev = kf.FootballEvent(1, "Arsenal", "Chelsea", T0, "England")

    def fetch(url):
        raw = {"betOffers": [dict(b) for b in RAW["betOffers"]]}
        if "/svenskaspel/" in url:
            raw["betOffers"][0] = {"criterion": {"englishLabel": "Full Time"}, "tags": ["MAIN"],
                                   "outcomes": [_o("OT_ONE", 2100), _o("OT_CROSS", 3300), _o("OT_TWO", 3700)]}
        return raw
    lines = kf.fetch_lines(ev, fetch=fetch)
    home = next(l for l in lines if l.market == "x12" and l.side == "a")
    assert home.best_price == 2.1 and home.best_bookmaker == "svenskaspel" and home.n_bookmakers == 2


def test_team_names():
    assert R.name_score("FC Bayern München", "Bayern Munchen", "soccer") >= 80
    assert R.name_score("Liverpool U21", "Liverpool", "soccer") == 0.0
    assert R.name_score("Arsenal Women", "Arsenal", "soccer") == 0.0
    assert R.name_score("Real Madrid Castilla", "Real Madrid", "soccer") < 80
    assert R.match_side_map("soccer", "Brighton & Hove Albion", "Aston Villa", T0, "Brighton and Hove Albion",
                            "Aston Villa", T0 + timedelta(minutes=30)) == {"home": "a", "away": "b"}


def test_quarter_line_labels():
    assert format_line(2.25, signed=False) == "2.25" and format_line(-0.75, signed=True) == "-0.75"
    assert short_selection("totals", "Over 2.25", "Over", 2.25, "soccer") == "Ö 2.25"
    assert short_selection("x12", "Oavgjort", "Oavgjort", None, "soccer") == "X"


@pytest.mark.parametrize("market,side,line,h,a,status,profit", [
    ("x12", "a", None, 2, 1, "WON", 100.0), ("x12", "draw", None, 1, 1, "WON", 100.0), ("x12", "b", None, 1, 1, "LOST", -100.0),
    ("spreads", "a", -0.25, 1, 1, "LOST", -50.0),     # halv förlust
    ("spreads", "b", 0.25, 1, 1, "WON", 50.0),        # halv vinst
    ("spreads", "a", -1.0, 2, 1, "VOID", 0.0),        # hel linje exakt
    ("spreads", "a", -1.5, 2, 1, "LOST", -100.0),
    ("totals", "over", 2.75, 2, 1, "WON", 50.0),      # 3 mål: halv vinst
    ("totals", "over", 2.25, 1, 1, "LOST", -50.0),    # 2 mål: halv förlust
    ("totals", "under", 2.5, 1, 1, "WON", 100.0),
])
def test_settle(market, side, line, h, a, status, profit):
    assert settle(market, side, line, h, a, 2.0, 100.0) == (status, profit)


def _ev(eid, home, away, status="STATUS_FULL_TIME", hs=2, as_=1, date="2026-12-02T19:00Z"):
    return {"id": eid, "date": date, "status": {"type": {"completed": True, "name": status}},
            "competitions": [{"competitors": [
                {"homeAway": "home", "score": str(hs), "team": {"displayName": home}},
                {"homeAway": "away", "score": str(as_), "team": {"displayName": away}}]}]}


def test_score_90_after_extra_time():
    summary = {"header": {"competitions": [{"competitors": [
        {"homeAway": "home", "linescores": [{"displayValue": "1"}, {"displayValue": "0"}, {"displayValue": "1"}]},
        {"homeAway": "away", "linescores": [{"displayValue": "0"}, {"displayValue": "1"}, {"displayValue": "0"}]}]}]}}
    espn = EspnSoccer(lambda url: summary if "summary" in url else None)
    assert espn.score_90(_ev("9", "Arsenal", "Chelsea", "STATUS_FINAL_AET", 2, 1)) == (1, 1)
    assert espn.score_90(_ev("9", "Arsenal", "Chelsea")) == (2, 1)


def _line(market, side, line, price, prob, main=True):
    return MarketLine(market=market, side=side, line=line, true_prob=prob, best_price=price, best_bookmaker="paf",
                      n_bookmakers=2, is_main_line=main, prices=(("paf", price),))


class _Book:
    def __init__(self, quotes):
        self.quotes, self.status = quotes, {}

    def for_match(self, *a, **k):
        return self.quotes


def _pin(market, side, line, fair, limit):
    return R.RefQuote(source="pinnacle", sport="soccer", home="Arsenal", away="Chelsea", start=T0, market=market,
                      side=side, line=line, odds=1 / fair, fair_prob=fair, limit=limit, ref_id="1")


def test_engine_soccer_rules(tmp_path):
    db = DatabaseManager(str(tmp_path / "t.db"))
    ctx = rs.EngineCtx(weights=dict(ce.SOURCE_PRIOR), live={"soccer:x12", "soccer:totals"}, bankroll_sek=10000)
    lines = [_line("x12", "a", None, 2.20, 0.44), _line("x12", "draw", None, 3.4, 0.28), _line("x12", "b", None, 3.6, 0.28),
             _line("totals", "over", 2.5, 2.05, 0.47), _line("totals", "under", 2.5, 1.85, 0.53)]
    # svag Pinnacle-linje (tak 200) räknas inte -> inget spel
    weak = _Book([_pin("x12", "a", None, 0.48, 200), _pin("totals", "over", 2.5, 0.50, 200)])
    assert rs.record_match(db, weak, "soccer", "k1", "Arsenal – Chelsea", "Arsenal", "Chelsea", T0,
                           lines, T0 - timedelta(hours=5), ctx=ctx)["suggested"] == 0
    # Pinnacle ensam med tak 2000 räcker i fotboll; ETT spel per match (störst värde: 1X2 hemma 5.6 %)
    strong = _Book([_pin("x12", "a", None, 0.48, 2000), _pin("totals", "over", 2.5, 0.505, 2000)])
    c = rs.record_match(db, strong, "soccer", "k1", "Arsenal – Chelsea", "Arsenal", "Chelsea", T0,
                        lines, T0 - timedelta(hours=4), ctx=ctx)
    assert c["suggested"] == 1
    rows = [r for r in db.get_bets_for_match("k1") if r["status"] == "SUGGESTED"]
    assert len(rows) == 1 and rows[0]["market"] == "x12" and rows[0]["pick"] == "Arsenal"
    # senare körning: totalen har nu störst värde - men matchen har redan sitt spel
    lines2 = [_line("x12", "a", None, 2.12, 0.46), _line("totals", "over", 2.5, 2.12, 0.46)]
    c = rs.record_match(db, strong, "soccer", "k1", "Arsenal – Chelsea", "Arsenal", "Chelsea", T0,
                        lines2, T0 - timedelta(hours=3), ctx=ctx)
    assert c["suggested"] == 0
    # över 10 % värde och odds utanför 1.40-6.00 spelas aldrig i fotboll
    assert not ce.eligible(0.11, 0.5, True, "soccer", 2.2)
    assert not ce.eligible(0.05, 0.15, True, "soccer", 7.0)
    assert ce.eligible(0.11, 0.5, True, "nba", 2.2)


def test_grade_soccer_end_to_end(tmp_path):
    db = DatabaseManager(str(tmp_path / "t.db"))
    db.insert_analyzed_match(match_id="k1", sport="soccer", match_name="Arsenal – Chelsea", market="spreads",
                             selection="Arsenal -0.25", odds=2.0, no_vig_prob=0.48, model_prob=0.52, edge_pct=4.0,
                             stake_sek=200.0, status="PENDING", line=-0.25, pick="Arsenal", start_time=T0.isoformat())
    board = {"events": [_ev("77", "Arsenal FC", "Chelsea FC", hs=1, as_=1)]}
    c = grade_soccer(db, now=T0 + timedelta(hours=3), fetch=lambda url: board if "scoreboard" in url else None)
    assert c["graded"] == 1
    row = db.get_match("k1", "spreads", "Arsenal -0.25")
    assert row["status"] == "LOST" and row["profit_sek"] == -100.0


def test_draw_suggestion_can_be_withdrawn(tmp_path):
    db = DatabaseManager(str(tmp_path / "t.db"))
    ctx = rs.EngineCtx(weights=dict(ce.SOURCE_PRIOR), live={"soccer:x12"}, bankroll_sek=10000)
    lines = [_line("x12", "a", None, 2.0, 0.48), _line("x12", "draw", None, 3.7, 0.26), _line("x12", "b", None, 3.6, 0.26)]
    book = _Book([_pin("x12", "draw", None, 0.28, 2000)])
    assert rs.record_match(db, book, "soccer", "k2", "Arsenal – Chelsea", "Arsenal", "Chelsea", T0, lines,
                           T0 - timedelta(hours=5), ctx=ctx)["suggested"] == 1
    lines[1] = _line("x12", "draw", None, 3.4, 0.28)          # 3.4 x 0.28 = -4.8 % -> dras tillbaka
    c = rs.record_match(db, book, "soccer", "k2", "Arsenal – Chelsea", "Arsenal", "Chelsea", T0, lines,
                        T0 - timedelta(hours=4), ctx=ctx)
    assert c["withdrawn"] == 1


def test_ah_sides_by_name_not_order():
    raw = {"betOffers": [{"criterion": {"englishLabel": "Asian Handicap"}, "tags": ["MAIN_LINE"],
                          "outcomes": [_o("OT_UNTYPED", 1900, 250, "Chelsea FC"), _o("OT_UNTYPED", 1950, -250, "Arsenal FC")]}]}
    got = {(s, l) for m, s, l, *_r in kf.parse_offers(raw, "Arsenal", "Chelsea")}
    assert got == {("b", 0.25), ("a", -0.25)}
    raw["betOffers"][0]["outcomes"][0]["participant"] = raw["betOffers"][0]["outcomes"][0]["label"] = "Okänt lag"
    assert kf.parse_offers(raw, "Arsenal", "Chelsea") == []
