"""Offline-tester för kambi_odds.py (ny oddskälla, ersätter The Odds API). Inga riktiga
nätverksanrop - allt injiceras (samma mönster som övriga datafetchers)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.data_fetchers import kambi_odds as kambi


def _matches_payload(events: list[dict]) -> dict:
    return {"events": [{"event": e} for e in events]}


def test_fetch_matches_filters_by_league_path_and_parses_fields():
    def fake_fetch(url: str):
        if "basketball" not in url or "paf" not in url:
            return None
        return _matches_payload([
            {"id": 1, "homeName": "Boston Celtics", "awayName": "LA Lakers",
             "start": "2026-11-30T19:00:00Z", "path": [{"englishName": "Basketball"}, {"englishName": "NBA"}]},
            {"id": 2, "homeName": "Real Madrid", "awayName": "Barcelona",
             "start": "2026-11-30T19:00:00Z", "path": [{"englishName": "Basketball"}, {"englishName": "Euroleague"}]},
        ])

    out = kambi.fetch_matches("nba", fetch=fake_fetch, offerings=("paf",))
    assert len(out["paf"]) == 1
    m = out["paf"][0]
    assert m.home == "Boston Celtics" and m.away == "LA Lakers" and m.event_id == 1
    assert m.start == datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc)


def test_fetch_matches_tolerates_missing_bolag_without_crashing():
    out = kambi.fetch_matches("nba", fetch=lambda url: None, offerings=("paf", "atg"))
    assert out == {"paf": [], "atg": []}


def test_fetch_matches_skips_malformed_events():
    def fake_fetch(url: str):
        return _matches_payload([
            {"id": None, "homeName": "A", "awayName": "B", "start": "2026-11-30T19:00:00Z",
             "path": [{"englishName": "Basketball"}, {"englishName": "NBA"}]},   # id saknas
            {"id": 2, "homeName": "A", "awayName": "B", "start": "inte-ett-datum",
             "path": [{"englishName": "Basketball"}, {"englishName": "NBA"}]},   # trasigt datum
            {"id": 3, "awayName": "B", "start": "2026-11-30T19:00:00Z",
             "path": [{"englishName": "Basketball"}, {"englishName": "NBA"}]},   # homeName saknas
        ])
    out = kambi.fetch_matches("nba", fetch=fake_fetch, offerings=("paf",))
    assert out["paf"] == []


def _betoffers_payload(offers: list[dict]) -> dict:
    return {"betOffers": offers}


def _moneyline_offer(label: str, outcomes: list[dict], tags: list[str] | None = None) -> dict:
    return {"criterion": {"englishLabel": label}, "betOfferType": {"englishName": "Match"},
           "outcomes": outcomes, "tags": tags or []}


def test_find_h2h_line_devigs_only_over_bolag_som_har_matchen():
    matches = {
        "paf": [kambi.KambiMatch(event_id=10, offering="paf", home="Boston Celtics", away="LA Lakers",
                                 start=datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc))],
        "svenskaspel": [kambi.KambiMatch(event_id=20, offering="svenskaspel", home="Boston Celtics",
                                         away="LA Lakers", start=datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc))],
        "atg": [],   # ATG har INTE matchen - ska inte vara med i devigningen
    }

    def fake_fetch(url: str):
        if "event/10" in url:
            return _betoffers_payload([_moneyline_offer("Moneyline - Including Overtime", [
                {"participant": "Boston Celtics", "odds": 1800},
                {"participant": "LA Lakers", "odds": 2200},
            ])])
        if "event/20" in url:
            return _betoffers_payload([_moneyline_offer("Moneyline - Including Overtime", [
                {"participant": "Boston Celtics", "odds": 1850},
                {"participant": "LA Lakers", "odds": 2100},
            ])])
        return None

    lines = kambi.find_h2h_line(matches, "Boston Celtics", "LA Lakers", "nba", fetch=fake_fetch)
    assert lines is not None
    by_name = {l.outcome_name: l for l in lines}
    assert set(by_name) == {"Boston Celtics", "LA Lakers"}
    assert by_name["Boston Celtics"].n_bookmakers == 2   # bara paf+svenskaspel, inte atg
    assert by_name["Boston Celtics"].best_price == pytest.approx(1.85)   # bästa av 1.80/1.85
    assert by_name["Boston Celtics"].best_bookmaker == "svenskaspel"


def test_find_h2h_line_returns_none_when_no_bolag_has_the_match():
    matches = {"paf": [], "svenskaspel": [], "atg": []}
    assert kambi.find_h2h_line(matches, "X", "Y", "nba", fetch=lambda u: None) is None


def test_find_h2h_line_name_matching_ignores_order_and_case():
    matches = {
        "paf": [kambi.KambiMatch(event_id=1, offering="paf", home="la lakers", away="BOSTON CELTICS",
                                 start=datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc))],
    }

    def fake_fetch(url: str):
        return _betoffers_payload([_moneyline_offer("Moneyline - Including Overtime", [
            {"participant": "LA Lakers", "odds": 2200},
            {"participant": "Boston Celtics", "odds": 1800},
        ])])

    lines = kambi.find_h2h_line(matches, "Boston Celtics", "LA Lakers", "nba", fetch=fake_fetch)
    assert lines is not None and len(lines) == 2


def test_extract_outcomes_requires_exactly_one_main_line_for_spreads():
    """Spread/total har flera alternativa linjer per match hos Kambi - bara EN får ha
    MAIN_LINE-taggen. Noll eller flera kandidater -> None (gissar aldrig vilken linje)."""
    offers_none = [_moneyline_offer("Point Spread - Including Overtime", [{"odds": 1900}], tags=[])]
    assert kambi._extract_outcomes(offers_none, "Point Spread - Including Overtime", require_main_line=True) is None

    offers_two = [
        _moneyline_offer("Point Spread - Including Overtime", [{"odds": 1900}], tags=["MAIN_LINE"]),
        _moneyline_offer("Point Spread - Including Overtime", [{"odds": 2000}], tags=["MAIN_LINE"]),
    ]
    assert kambi._extract_outcomes(offers_two, "Point Spread - Including Overtime", require_main_line=True) is None

    offers_one = [
        _moneyline_offer("Point Spread - Including Overtime", [{"odds": 1900}], tags=[]),
        _moneyline_offer("Point Spread - Including Overtime", [{"odds": 2000}], tags=["MAIN_LINE"]),
    ]
    out = kambi._extract_outcomes(offers_one, "Point Spread - Including Overtime", require_main_line=True)
    assert out == [{"odds": 2000}]


def test_devig_outcomes_skips_bolag_with_invalid_odds_without_crashing():
    per_offering = [
        ("paf", [{"participant": "A", "odds": "trasigt"}, {"participant": "B", "odds": 2000}]),
        ("atg", [{"participant": "A", "odds": 1800}, {"participant": "B", "odds": 2200}]),
    ]
    out = kambi._devig_outcomes(per_offering)
    by_name = {l.outcome_name: l for l in out}
    assert by_name["A"].n_bookmakers == 1 and by_name["A"].best_bookmaker == "atg"
