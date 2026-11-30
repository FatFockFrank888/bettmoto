"""Offline-tester för espn_fetcher.fetch_live_scores (FAS: interface/overlay-livescore).
Inga riktiga nätverksanrop - allt injiceras."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

import pytest

from src.data_fetchers import espn_fetcher as ef

NOW = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)


def _nba_event(event_id: str, state: str, period: int = 3, clock: str = "5:12 - 3rd",
               home_score: object = "99", away_score: object = "101",
               home_abbr: str = "BOS", away_abbr: str = "LAL", start: object = "default") -> dict:
    if start == "default":
        start = (NOW - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    return {
        "competitions": [{
            "id": event_id, "date": start,
            "status": {"period": period, "displayClock": clock, "type": {"state": state}},
            "competitors": [
                {"id": "1", "homeAway": "home", "score": home_score,
                 "team": {"displayName": "Boston Celtics", "abbreviation": home_abbr}},
                {"id": "2", "homeAway": "away", "score": away_score,
                 "team": {"displayName": "LA Lakers", "abbreviation": away_abbr}},
            ],
        }],
    }


def test_fetch_live_scores_window_in_pre_and_recent_post_only():
    """Etapp 4: pågående alltid; kommande inom 24 h; avslutade bara om de startade inom 9 h;
    utan tolkbar starttid bara om matchen pågår (gissa aldrig fönstret)."""
    iso = lambda dt: dt.isoformat().replace("+00:00", "Z")

    def fetch(url: str) -> Optional[dict]:
        if ef.NBA_SCOREBOARD.format(ymd=NOW.strftime("%Y%m%d")) == url:
            return {"events": [
                _nba_event("1", "in", start=None),
                _nba_event("2", "post", start=iso(NOW - timedelta(hours=3))),
                _nba_event("3", "pre", start=iso(NOW + timedelta(hours=5))),
                _nba_event("4", "post", start=iso(NOW - timedelta(hours=14))),     # för gammal
                _nba_event("5", "pre", start=iso(NOW + timedelta(hours=30))),      # för långt fram
                _nba_event("6", "post", start=None),                               # okänd tid
            ]}
        return {"events": []}

    out = {s.event_id: s for s in ef.fetch_live_scores("nba", NOW, fetch=fetch)}
    assert set(out) == {"1", "2", "3"}
    assert out["3"].home_score is None and out["3"].home_lines == ()   # inga poäng före start


def test_fetch_live_scores_parses_fields_and_nba_logo():
    def fetch(url: str) -> Optional[dict]:
        if ef.NBA_SCOREBOARD.format(ymd=NOW.strftime("%Y%m%d")) == url:
            return {"events": [_nba_event("1", "in", period=3, clock="5:12 - 3rd")]}
        return {"events": []}

    out = ef.fetch_live_scores("nba", NOW, fetch=fetch)
    assert len(out) == 1
    s = out[0]
    assert s.home_name == "Boston Celtics" and s.away_name == "LA Lakers"
    assert s.home_score == 99 and s.away_score == 101
    assert s.period == 3 and s.display_clock == "5:12 - 3rd"
    assert s.home_logo == "https://a.espncdn.com/i/teamlogos/nba/500/bos.png"
    assert s.away_logo == "https://a.espncdn.com/i/teamlogos/nba/500/lal.png"


def test_fetch_live_scores_deduplicates_across_yesterday_and_today():
    """En NBA-nattmatch som startade i US Eastern Time kan dyka upp i BÅDA UTC-dagarnas svar -
    ska bara räknas en gång."""
    calls = []

    def fetch(url: str) -> Optional[dict]:
        calls.append(url)
        return {"events": [_nba_event("1", "in")]}

    out = ef.fetch_live_scores("nba", NOW, fetch=fetch)
    assert len(calls) == 3   # igår + idag + imorgon anropade (ESPN:s datum är amerikanska)
    assert [s.event_id for s in out] == ["1"]   # men deduplicerat


def test_fetch_live_scores_no_logo_for_tennis():
    def fetch(url: str) -> Optional[dict]:
        if ef.TENNIS_SCOREBOARD.format(tour="atp", ymd=NOW.strftime("%Y%m%d")) == url:
            return {"events": [{
                "groupings": [{"grouping": {"slug": "mens-singles"}, "competitions": [{
                    "id": "5",
                    "status": {"period": None, "displayClock": None, "type": {"state": "in"}},
                    "competitors": [
                        {"id": "1", "homeAway": None, "score": "2", "athlete": {"displayName": "Player One"}},
                        {"id": "2", "homeAway": None, "score": "1", "athlete": {"displayName": "Player Two"}},
                    ],
                }]}],
            }]}
        return {"events": []}

    out = ef.fetch_live_scores("atp", NOW, fetch=fetch)
    assert len(out) == 1
    s = out[0]
    assert s.home_name == "Player One" and s.away_name == "Player Two"   # positionellt (inget homeAway)
    assert s.home_logo is None and s.away_logo is None


def test_fetch_live_scores_requires_aware_now():
    with pytest.raises(ValueError):
        ef.fetch_live_scores("nba", datetime(2026, 11, 30), fetch=lambda u: {"events": []})


def test_fetch_live_scores_tolerates_malformed_competitor_without_crashing():
    def fetch(url: str) -> Optional[dict]:
        if ef.NBA_SCOREBOARD.format(ymd=NOW.strftime("%Y%m%d")) == url:
            return {"events": [{
                "competitions": [{
                    "id": "1", "status": {"type": {"state": "in"}},
                    "competitors": [{"id": "1", "homeAway": "home"}],   # bara en - ska hoppas över
                }],
            }]}
        return {"events": []}

    out = ef.fetch_live_scores("nba", NOW, fetch=fetch)
    assert out == []


def test_tennis_sets_won_and_games_per_set_from_linescores():
    """Riktig ESPN-struktur (verifierad 2026-11-30): competitor.score saknas för tennis, varje set har
    value (games) och winner. Pågående set räknas inte som vunnet."""
    def fetch(url: str) -> Optional[dict]:
        if ef.TENNIS_SCOREBOARD.format(tour="wta", ymd=NOW.strftime("%Y%m%d")) == url:
            return {"events": [{"groupings": [{"grouping": {"slug": "womens-singles"}, "competitions": [{
                "id": "9", "date": "2026-11-30T01:00Z",
                "status": {"period": 3, "type": {"state": "in"}},
                "competitors": [
                    {"id": "1", "athlete": {"displayName": "A"}, "linescores": [
                        {"value": 6.0, "winner": True}, {"value": 4.0, "winner": False}, {"value": 2.0}]},
                    {"id": "2", "athlete": {"displayName": "B"}, "linescores": [
                        {"value": 3.0, "winner": False}, {"value": 6.0, "winner": True}, {"value": 1.0}]},
                ]}]}]}]}
        return {"events": []}

    s = ef.fetch_live_scores("wta", NOW, fetch=fetch)[0]
    assert (s.home_score, s.away_score) == (1, 1)
    assert s.home_lines == (6, 4, 2) and s.away_lines == (3, 6, 1)
    assert s.start_time == "2026-11-30T01:00Z"


def test_upcoming_tennis_match_gets_venue_city():
    """Verifierad ESPN-struktur: comp.venue.fullName / event.venue.displayName = "Auckland, New Zealand"."""
    start = (NOW + timedelta(hours=3)).isoformat().replace("+00:00", "Z")

    def fetch(url):
        if url == ef.TENNIS_SCOREBOARD.format(tour="atp", ymd=NOW.strftime("%Y%m%d")):
            return {"events": [{"name": "ASB Classic", "venue": {"displayName": "Auckland, New Zealand"},
                                "groupings": [{"grouping": {"slug": "mens-singles"}, "competitions": [{
                                    "id": "c1", "date": start, "status": {"type": {"state": "pre", "completed": False}},
                                    "competitors": [{"id": "1", "athlete": {"displayName": "A"}},
                                                    {"id": "2", "athlete": {"displayName": "B"}}]}]}]}]}
        return {"events": []}

    up = ef.fetch_upcoming_matches("atp", NOW, fetch=fetch)
    assert [(m.name, m.venue_city) for m in up] == [("ASB Classic", "Auckland")]
