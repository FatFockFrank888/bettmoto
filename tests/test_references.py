"""Konsensusmotorn fas A: referenskällor, matchning, lagring och CLV-rapport (offline)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.agents import reference_shadow as rs
from src.data_fetchers import references as R
from src.data_fetchers.kambi_odds import MarketLine
from src.database.db_manager import DatabaseManager

T0 = datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)


def test_american_and_power_devig():
    assert R.american_to_decimal("-200") == pytest.approx(1.5)
    assert R.american_to_decimal("+150") == pytest.approx(2.5)
    assert R.american_to_decimal("EVEN") == 2.0
    assert R.american_to_decimal("abc") is None
    p = R.devig_power([1.5, 4.0, 6.0])
    assert sum(p) == pytest.approx(1.0)
    # potensmetoden tar mer marginal från långskotten än den multiplikativa
    mult = [(1 / o) / sum(1 / x for x in (1.5, 4.0, 6.0)) for o in (1.5, 4.0, 6.0)]
    assert p[0] > mult[0] and p[2] < mult[2]


def _dk_event(eid="401", home="Boston Celtics", away="New York Knicks"):
    return {"id": eid, "date": "2026-12-02T00:00Z", "competitions": [{
        "id": eid, "date": "2026-12-02T00:00Z",
        "competitors": [{"homeAway": "home", "team": {"displayName": home}},
                        {"homeAway": "away", "team": {"displayName": away}}],
        "odds": [{"provider": {"id": "100", "name": "DraftKings"},
                  "moneyline": {"home": {"open": {"odds": "-150"}, "close": {"odds": "-160"}},
                                "away": {"open": {"odds": "+130"}, "close": {"odds": "+136"}}},
                  "pointSpread": {"home": {"close": {"line": "-3.5", "odds": "-110"}, "open": {"line": "-3", "odds": "-110"}},
                                  "away": {"close": {"line": "+3.5", "odds": "-110"}, "open": {"line": "+3", "odds": "-110"}}},
                  "total": {"over": {"close": {"line": "o220.5", "odds": "-105"}},
                            "under": {"close": {"line": "u220.5", "odds": "-115"}}}}]}]}


def test_parse_espn_dk():
    qs = R.parse_espn_dk("nba", {"events": [_dk_event()]})
    by = {(q.market, q.side): q for q in qs}
    assert set(by) == {("h2h", "home"), ("h2h", "away"), ("spreads", "home"), ("spreads", "away"),
                       ("totals", "over"), ("totals", "under")}
    assert by[("h2h", "home")].fair_prob + by[("h2h", "away")].fair_prob == pytest.approx(1.0)
    assert by[("h2h", "home")].open_odds == pytest.approx(1 + 100 / 150)
    assert by[("spreads", "home")].line == -3.5 and by[("spreads", "away")].line == 3.5
    assert by[("totals", "over")].line == 220.5 and by[("totals", "over")].open_odds is None
    assert by[("totals", "over")].fair_prob < 0.5        # Över -105 (högre odds) mot Under -115
    assert all(q.ref_id == "401" for q in qs)


def test_parse_espn_dk_skips_half_market():
    ev = _dk_event()
    del ev["competitions"][0]["odds"][0]["moneyline"]["away"]
    qs = R.parse_espn_dk("nba", {"events": [ev]})
    assert not any(q.market == "h2h" for q in qs)


def _pin(matchups_extra=(), markets_extra=()):
    mus = [{"id": 1, "type": "matchup", "startTime": "2026-12-02T00:00:00Z", "league": {"name": "NBA"},
            "participants": [{"alignment": "home", "name": "Boston Celtics"},
                             {"alignment": "away", "name": "New York Knicks"}]},
           {"id": 2, "type": "matchup", "parent": {"id": 1}, "league": {"name": "NBA"},
            "participants": [{"alignment": "home", "name": "x"}, {"alignment": "away", "name": "y"}],
            "startTime": "2026-12-02T00:00:00Z"}, *matchups_extra]
    mks = [{"matchupId": 1, "period": 0, "status": "open", "type": "moneyline",
            "prices": [{"designation": "home", "price": -170}, {"designation": "away", "price": 150}],
            "limits": [{"amount": 15000}]},
           {"matchupId": 1, "period": 0, "status": "open", "type": "spread", "isAlternate": False,
            "prices": [{"designation": "home", "points": -3.5, "price": -105}, {"designation": "away", "points": 3.5, "price": -105}]},
           {"matchupId": 1, "period": 0, "status": "open", "type": "spread", "isAlternate": True,
            "prices": [{"designation": "home", "points": -5.5, "price": 130}, {"designation": "away", "points": 5.5, "price": -150}]},
           {"matchupId": 1, "period": 1, "status": "open", "type": "total",
            "prices": [{"designation": "over", "points": 110.5, "price": -110}, {"designation": "under", "points": 110.5, "price": -110}]},
           {"matchupId": 2, "period": 0, "status": "open", "type": "moneyline",
            "prices": [{"designation": "home", "price": -110}, {"designation": "away", "price": -110}]},
           *markets_extra]
    return mus, mks


def test_parse_pinnacle():
    mus, mks = _pin()
    qs = R.parse_pinnacle("nba", mus, mks)
    assert {(q.market, q.side, q.line, q.is_main) for q in qs} == {
        ("h2h", "home", None, True), ("h2h", "away", None, True),
        ("spreads", "home", -3.5, True), ("spreads", "away", 3.5, True),
        ("spreads", "home", -5.5, False), ("spreads", "away", 5.5, False)}
    assert next(q for q in qs if q.market == "h2h").limit == 15000


def test_parse_pinnacle_three_way_is_x12():
    mus, mks = _pin()
    mus[0]["league"]["name"] = "England - Premier League"
    mks[0]["prices"].append({"designation": "draw", "price": 300})
    qs = R.parse_pinnacle("soccer", mus, mks)
    x12 = [q for q in qs if q.market == "x12"]
    assert {q.side for q in x12} == {"home", "draw", "away"}
    assert sum(q.fair_prob for q in x12) == pytest.approx(1.0)


def test_fetch_pinnacle_without_key_is_none():
    assert R.fetch_pinnacle("nba", key=None) is None


def test_match_side_map():
    assert R.match_side_map("nba", "Boston Celtics", "New York Knicks", T0, "Boston Celtics", "New York Knicks", T0) == \
        {"home": "a", "away": "b"}
    assert R.match_side_map("nba", "Boston Celtics", "New York Knicks", T0, "New York Knicks", "Boston Celtics", T0) == \
        {"home": "b", "away": "a"}
    assert R.match_side_map("nba", "Boston Celtics", "New York Knicks", T0, "Boston Celtics", "New York Knicks",
                            T0 + timedelta(hours=5)) is None
    assert R.match_side_map("nba", "Boston Celtics", "New York Knicks", T0, "Boston Celtics", "Brooklyn Nets", T0) is None
    # tennis: olika namnformer hos källorna
    assert R.match_side_map("tennis", "Jannik Sinner", "Carlos Alcaraz", T0, "Alcaraz C", "Sinner J",
                            T0 + timedelta(hours=4)) == {"home": "b", "away": "a"}
    # samma efternamn, olika förnamn = olika spelare; delat förnamn/partikel räcker aldrig
    assert R.match_side_map("tennis", "Stefanos Tsitsipas", "Novak Djokovic", T0, "Petros Tsitsipas",
                            "Novak Djokovic", T0) is None
    assert R.match_side_map("tennis", "Stefanos Tsitsipas", "Novak Djokovic", T0, "Tsitsipas P", "Djokovic N", T0) is None
    assert R.match_side_map("tennis", "Alexander Zverev", "Alex de Minaur", T0, "Alexander Bublik",
                            "Botic van de Zandschulp", T0) is None
    assert R.match_side_map("tennis", "Alex de Minaur", "Felix Auger-Aliassime", T0, "De Minaur A",
                            "Auger-Aliassime F", T0) == {"home": "a", "away": "b"}


def test_quotes_for_match_translates_and_requires_unique():
    q = R.RefQuote(source="pinnacle", sport="nba", home="New York Knicks", away="Boston Celtics", start=T0,
                   market="spreads", side="home", line=3.5, odds=1.9, fair_prob=0.5, ref_id="9")
    out = R.quotes_for_match([q], "nba", "Boston Celtics", "New York Knicks", T0)
    assert len(out) == 1 and out[0].side == "b" and out[0].line == 3.5
    q2 = R.RefQuote(**{**q.__dict__, "ref_id": "10"})
    assert R.quotes_for_match([q, q2], "nba", "Boston Celtics", "New York Knicks", T0) == []


def test_smarkets_quotes_fake_getter():
    ev = R.SmkEvent("e1", "Arsenal", "Chelsea", T0)

    def get(url, params, headers):
        if url.endswith("/events/e1/markets/"):
            return {"markets": [{"id": 11, "name": "Full-time result"}, {"id": 12, "name": "Over/under 2.5"},
                                {"id": 13, "name": "Correct score"}]}
        if "/contracts/" in url:
            return {"contracts": [{"id": 1, "market_id": 11, "slug": "home", "name": "Arsenal"},
                                  {"id": 2, "market_id": 11, "slug": "draw", "name": "Draw"},
                                  {"id": 3, "market_id": 11, "slug": "away", "name": "Chelsea"},
                                  {"id": 4, "market_id": 12, "slug": "over", "name": "Over 2.5 goals"},
                                  {"id": 5, "market_id": 12, "slug": "under", "name": "Under 2.5 goals"}]}
        if "/quotes/" in url:
            return {"1": {"bids": [{"price": 4900}], "offers": [{"price": 5100}]},
                    "2": {"bids": [{"price": 2500}], "offers": [{"price": 2600}]},
                    "3": {"bids": [{"price": 2400}], "offers": [{"price": 2500}]},
                    "4": {"bids": [{"price": 5000}], "offers": [{"price": 6000}]},     # för bred -> hela marknaden bort
                    "5": {"bids": [{"price": 4400}], "offers": [{"price": 4500}]}}
        return None
    qs = R.smarkets_quotes("soccer", ev, get)
    assert {(q.market, q.side) for q in qs} == {("x12", "home"), ("x12", "draw"), ("x12", "away")}
    assert sum(q.fair_prob for q in qs) == pytest.approx(1.0)


def test_consensus_disagreement():
    assert rs.consensus({"pinnacle": 0.50, "draftkings": 0.52}) == pytest.approx(0.51)
    assert rs.consensus({"pinnacle": 0.40, "draftkings": 0.50}) is None
    assert rs.consensus({}) is None


class _Book:
    def __init__(self, quotes):
        self.quotes, self.status = quotes, {}

    def for_match(self, *a, **k):
        return self.quotes


def _line(market, side, line, price, prob, main=True):
    return MarketLine(market=market, side=side, line=line, true_prob=prob, best_price=price, best_bookmaker="paf",
                      n_bookmakers=3, is_main_line=main, prices=(("paf", price),))


def _ref(source, market, side, line, fair):
    return R.RefQuote(source=source, sport="nba", home="H", away="A", start=T0, market=market, side=side, line=line,
                      odds=1 / fair, fair_prob=fair, ref_id="1")


def test_record_and_clv(tmp_path):
    db = DatabaseManager(str(tmp_path / "t.db"))
    lines = [_line("h2h", "a", None, 2.10, 0.47), _line("h2h", "b", None, 1.80, 0.53),
             _line("spreads", "a", -6.5, 2.30, 0.42, main=False)]          # alt-linje utan referens: sparas inte
    book = _Book([_ref("pinnacle", "h2h", "a", None, 0.50), _ref("draftkings", "h2h", "a", None, 0.51),
                  _ref("pinnacle", "h2h", "b", None, 0.50), _ref("draftkings", "h2h", "b", None, 0.49)])
    t1 = T0 - timedelta(hours=6)
    c = rs.record_match(db, book, "nba", "401", "A at H", "H", "A", T0, lines, t1, espn_id="401")
    assert c == {"refs": 4, "candidates": 1, "disagree": 0, "with_ref": 2}
    cand = db.get_ref_candidates()
    assert len(cand) == 1 and cand[0]["side"] == "a" and cand[0]["value_pct"] == pytest.approx(100 * (2.10 * 0.505 - 1), abs=1e-3)
    assert not any(q["market"] == "spreads" for q in db.get_ref_quotes())
    # gammal stängning (6 h före start) räknas inte
    stale = rs.clv_report(db, T0 + timedelta(hours=3))
    assert stale["groups"] == {} and stale["started"] == 1 and stale["no_close"] == 1
    # färsk stängning 20 min före start: Pinnacle 0.52 -> CLV = 2.10 x 0.52 - 1
    book.quotes = [_ref("pinnacle", "h2h", "a", None, 0.52), _ref("draftkings", "h2h", "a", None, 0.52),
                   _ref("pinnacle", "h2h", "b", None, 0.48), _ref("draftkings", "h2h", "b", None, 0.48)]
    rs.record_match(db, book, "nba", "401", "A at H", "H", "A", T0, lines, T0 - timedelta(minutes=20), espn_id="401")
    # efter start fryses allt
    book.quotes = [_ref("pinnacle", "h2h", "a", None, 0.30)]
    rs.record_match(db, book, "nba", "401", "A at H", "H", "A", T0, lines, T0 + timedelta(minutes=5), espn_id="401")
    cand = db.get_ref_candidates()
    assert len(cand) == 1 and cand[0]["odds"] == 2.10            # första priset behålls
    rep = rs.clv_report(db, T0 + timedelta(hours=3))
    assert rep["groups"]["alla"]["pinnacle"]["avg_pct"] == pytest.approx(100 * (2.10 * 0.52 - 1), abs=0.01)
    assert rep["groups"]["alla"]["konsensus"]["n"] == 1
    assert rep["groups"]["alla"]["pinnacle"]["beat_pct"] == 100.0
    assert "Pinnacle" in rs.summary_line(rep)


def test_value_cap_and_disagreement(tmp_path):
    db = DatabaseManager(str(tmp_path / "t.db"))
    lines = [_line("h2h", "a", None, 3.0, 0.3), _line("h2h", "b", None, 1.4, 0.7)]
    book = _Book([_ref("pinnacle", "h2h", "a", None, 0.50), _ref("draftkings", "h2h", "b", None, 0.50)])
    c = rs.record_match(db, book, "nba", "402", "x", "H", "A", T0, lines, T0 - timedelta(hours=2))
    assert c["candidates"] == 0              # 3.0 x 0.5 - 1 = 50 % > taket: troligen annan regel/linje
    book = _Book([_ref("pinnacle", "h2h", "b", None, 0.70), _ref("draftkings", "h2h", "b", None, 0.80)])
    c = rs.record_match(db, book, "nba", "402", "x", "H", "A", T0, lines, T0 - timedelta(hours=2))
    assert c["disagree"] == 1 and c["candidates"] == 0
