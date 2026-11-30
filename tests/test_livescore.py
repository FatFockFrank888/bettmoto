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
               home_abbr: str = "BOS", away_abbr: str = "LAL") -> dict:
    return {
        "competitions": [{
            "id": event_id,
            "status": {"period": period, "displayClock": clock, "type": {"state": state}},
            "competitors": [
                {"id": "1", "homeAway": "home", "score": home_score,
                 "team": {"displayName": "Boston Celtics", "abbreviation": home_abbr}},
                {"id": "2", "homeAway": "away", "score": away_score,
                 "team": {"displayName": "LA Lakers", "abbreviation": away_abbr}},
            ],
        }],
    }


def test_fetch_live_scores_includes_in_and_post_excludes_pre():
    def fetch(url: str) -> Optional[dict]:
        if ef.NBA_SCOREBOARD.format(ymd=NOW.strftime("%Y%m%d")) == url:
            return {"events": [
                _nba_event("1", "in"),
                _nba_event("2", "post"),
                _nba_event("3", "pre"),
            ]}
        return {"events": []}

    out = ef.fetch_live_scores("nba", NOW, fetch=fetch)
    assert {s.event_id for s in out} == {"1", "2"}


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
    assert len(calls) == 2   # igår + idag anropade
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
