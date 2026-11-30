"""Offline-tester för FAS 4: espn_fetcher, news_aggregator, odds_fetcher, injury_classifier.
Inga riktiga nätverksanrop eller API-nycklar - allt injiceras (samma mönster som Fas 2/3).

injury_classifier.py ersatte den ursprungliga LLM-baserade haiku_cleaner.py 2026-11-30
(användarbeslut: ingen löpande Anthropic API-kostnad, se CLAUDE.md p.3)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

import pytest

from src.agents import injury_classifier as ic
from src.data_fetchers import espn_fetcher as ef
from src.data_fetchers import news_aggregator as na
from src.data_fetchers import odds_fetcher as of
from src.data_fetchers.news_aggregator import NewsItem
from src.database.db_manager import DatabaseManager

NOW = datetime(2026, 11, 29, 18, 0, tzinfo=timezone.utc)


# =================================================================== espn_fetcher
def _nba_payload(event_id: str, start: datetime, completed: bool = False,
                 city: str = "Boston", home: str = "BOS", away: str = "MIA") -> dict:
    return {"events": [{
        "name": f"{away} at {home}",
        "competitions": [{
            "id": event_id, "date": start.strftime("%Y-%m-%dT%H:%MZ"),
            "status": {"type": {"completed": completed}},
            "venue": {"address": {"city": city}},
            "competitors": [
                {"id": "1", "homeAway": "home", "team": {"displayName": home}},
                {"id": "2", "homeAway": "away", "team": {"displayName": away}},
            ],
        }],
    }]}


def _tennis_payload(event_id: str, start: datetime, completed: bool = False,
                    slug: str = "mens-singles", p1: str = "A", p2: str = "B") -> dict:
    return {"events": [{
        "name": f"{p1} vs {p2}",
        "groupings": [{"grouping": {"slug": slug}, "competitions": [{
            "id": event_id, "date": start.strftime("%Y-%m-%dT%H:%MZ"),
            "status": {"type": {"completed": completed}},
            "competitors": [
                {"id": "10", "athlete": {"displayName": p1}},
                {"id": "20", "athlete": {"displayName": p2}},
            ],
        }]}],
    }]}


def _empty() -> dict:
    return {"events": []}


def test_fetch_upcoming_matches_requires_aware_now():
    with pytest.raises(ValueError):
        ef.fetch_upcoming_matches("nba", datetime(2026, 11, 29, 18, 0), fetch=lambda u: _empty())


def test_fetch_upcoming_matches_nba_filters_window_completed_and_dedupes():
    in_window = NOW + timedelta(hours=10)
    too_late = NOW + timedelta(hours=40)
    url_day0 = ef.NBA_SCOREBOARD.format(ymd=NOW.strftime("%Y%m%d"))
    url_day1 = ef.NBA_SCOREBOARD.format(ymd=(NOW + timedelta(days=1)).strftime("%Y%m%d"))
    url_day2 = ef.NBA_SCOREBOARD.format(ymd=(NOW + timedelta(days=2)).strftime("%Y%m%d"))
    payload_day0 = {"events": [
        _nba_payload("100", in_window, completed=False)["events"][0],
        _nba_payload("101", NOW - timedelta(hours=1), completed=True)["events"][0],  # redan spelad
    ]}

    def fetch(url: str) -> Optional[dict]:
        if url == url_day0:
            return payload_day0
        if url == url_day1:
            return _nba_payload("102", too_late, completed=False)   # utanför 36h-fönstret
        if url == url_day2:
            return _empty()
        return None

    out = ef.fetch_upcoming_matches("nba", NOW, window_hours=36, fetch=fetch)
    assert [m.event_id for m in out] == ["100"]
    assert out[0].venue_city == "Boston"
    assert out[0].competitors == [
        {"id": "1", "name": "BOS", "home_away": "home"},
        {"id": "2", "name": "MIA", "home_away": "away"},
    ]


def test_fetch_upcoming_matches_tennis_only_singles_slug():
    in_window = NOW + timedelta(hours=5)
    url = ef.TENNIS_SCOREBOARD.format(tour="atp", ymd=NOW.strftime("%Y%m%d"))

    def fetch(u: str) -> Optional[dict]:
        if u == url:
            return {"events": [{
                "name": "Doubles match", "groupings": [
                    {"grouping": {"slug": "mens-doubles"},
                     "competitions": [_tennis_payload("1", in_window)["events"][0]["groupings"][0]["competitions"][0]]},
                    {"grouping": {"slug": "mens-singles"},
                     "competitions": [{**_tennis_payload("2", in_window)["events"][0]["groupings"][0]["competitions"][0]}]},
                ],
            }]}
        return _empty()

    out = ef.fetch_upcoming_matches("atp", NOW, window_hours=36, fetch=fetch)
    assert [m.event_id for m in out] == ["2"]


def test_fetch_nba_teams_parses_real_shape():
    data = {"sports": [{"leagues": [{"teams": [
        {"team": {"id": "1", "abbreviation": "ATL", "displayName": "Atlanta Hawks"}},
        {"team": {"id": "2", "abbreviation": "BOS", "displayName": "Boston Celtics"}},
    ]}]}]}
    out = ef.fetch_nba_teams(fetch=lambda u: data)
    assert out == [ef.NbaTeamRef("1", "ATL", "Atlanta Hawks"), ef.NbaTeamRef("2", "BOS", "Boston Celtics")]
    assert ef.fetch_nba_teams(fetch=lambda u: None) == []


def test_fetch_nba_roster_extracts_injury_status_from_embedded_field():
    data = {"athletes": [
        {"id": "4278039", "fullName": "Player One", "position": {"abbreviation": "G"},
         "injuries": [{"status": "Out", "date": "2026-11-13T00:06Z"}]},
        {"id": "9999", "fullName": "Player Two", "position": {"abbreviation": "F"}, "injuries": []},
    ]}
    out = ef.fetch_nba_roster("1", fetch=lambda u: data)
    assert out[0] == ef.NbaRosterPlayer("4278039", "Player One", "G", "Out")
    assert out[1] == ef.NbaRosterPlayer("9999", "Player Two", "F", None)


def test_fetch_nba_injuries_extracts_player_id_from_playercard_link():
    data = {"injuries": [{"displayName": "Atlanta Hawks", "injuries": [{
        "id": "541412", "longComment": "Long.", "shortComment": "Short.", "status": "Out",
        "date": "2026-11-29T02:13Z",
        "details": {"returnDate": "2026-12-01"},
        "athlete": {"displayName": "Jock Landale", "links": [
            {"rel": ["playercard"], "href": "https://www.espn.com/nba/player/_/id/3146557/jock-landale"},
        ]},
    }]}]}
    out = ef.fetch_nba_injuries(fetch=lambda u: data)
    assert len(out) == 1
    r = out[0]
    assert r.player_id == "3146557" and r.player_name == "Jock Landale" and r.status == "Out"
    assert r.return_date == "2026-12-01" and r.team_name == "Atlanta Hawks"
    assert r.date == datetime(2026, 11, 29, 2, 13, tzinfo=timezone.utc)


def test_fetch_nba_injuries_missing_link_gives_none_player_id():
    data = {"injuries": [{"displayName": "T", "injuries": [{
        "id": "1", "longComment": "", "shortComment": "", "status": "Out", "date": None,
        "athlete": {"displayName": "X", "links": []},
    }]}]}
    out = ef.fetch_nba_injuries(fetch=lambda u: data)
    assert out[0].player_id is None and out[0].date is None


def test_fetch_nba_injuries_tolerates_explicit_nulls():
    """ESPN-fält som finns med värdet null (inte bara saknas) - t.ex. ett 'athlete': None - ska
    inte krascha hela hämtningen, bara ge en tom/okänd post."""
    data = {"injuries": [{"displayName": "T", "injuries": [
        {"id": "1", "longComment": "", "shortComment": "s", "status": "Out", "date": None, "athlete": None},
    ]}]}
    out = ef.fetch_nba_injuries(fetch=lambda u: data)
    assert len(out) == 1 and out[0].player_id is None and out[0].player_name == ""
    assert ef.fetch_nba_injuries(fetch=lambda u: {"injuries": None}) == []


def test_fetch_upcoming_matches_tolerates_null_status_and_null_competitor():
    url = ef.NBA_SCOREBOARD.format(ymd=NOW.strftime("%Y%m%d"))
    payload = {"events": [{"name": "X", "competitions": [{
        "id": "1", "date": (NOW + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%MZ"),
        "status": None, "venue": None,
        "competitors": [{"id": "1", "homeAway": "home", "team": {"displayName": "A"}},
                        {"id": "2", "homeAway": "away", "team": {"displayName": "B"}}],
    }]}]}
    out = ef.fetch_upcoming_matches("nba", NOW, fetch=lambda u: payload if u == url else _empty())
    assert len(out) == 1 and out[0].venue_city is None


def test_fetch_upcoming_matches_skips_naive_start_time_instead_of_crashing():
    url = ef.NBA_SCOREBOARD.format(ymd=NOW.strftime("%Y%m%d"))
    payload = {"events": [{"name": "X", "competitions": [{
        "id": "1", "date": "2026-11-29T20:00",   # ingen tidszon - ska hoppas över, inte krascha
        "status": {"type": {"completed": False}},
        "competitors": [{"id": "1", "homeAway": "home", "team": {"displayName": "A"}},
                        {"id": "2", "homeAway": "away", "team": {"displayName": "B"}}],
    }]}]}
    out = ef.fetch_upcoming_matches("nba", NOW, fetch=lambda u: payload if u == url else _empty())
    assert out == []


def test_fetch_nba_player_recent_minutes_sorts_desc_and_limits_and_uses_name_lookup():
    data = {
        "names": ["minutes", "points"],   # minutindex slås upp via namn, inte hårdkodat
        "events": {
            "1": {"gameDate": "2026-11-20T00:00:00.000+00:00"},
            "2": {"gameDate": "2026-11-28T00:00:00.000+00:00"},
            "3": {"gameDate": "2026-11-24T00:00:00.000+00:00"},
            "4": {"gameDate": "2026-11-10T00:00:00.000+00:00"},
            "5": {"gameDate": "2026-11-05T00:00:00.000+00:00"},
            "6": {"gameDate": "2026-11-01T00:00:00.000+00:00"},
        },
        "seasonTypes": [{"categories": [{"events": [
            {"eventId": "1", "stats": ["30", "10"]},
            {"eventId": "2", "stats": ["38", "20"]},
            {"eventId": "3", "stats": ["32", "15"]},
            {"eventId": "4", "stats": ["28", "12"]},
            {"eventId": "5", "stats": ["20", "8"]},
            {"eventId": "6", "stats": ["15", "5"]},
        ]}]}],
    }
    out = ef.fetch_nba_player_recent_minutes("4278039", n=5, fetch=lambda u: data)
    assert [e.event_id for e in out] == ["2", "3", "1", "4", "5"]   # 5 nyaste, fallande datumordning
    assert out[0].minutes == 38.0


def test_fetch_nba_player_recent_minutes_missing_minutes_column_returns_empty():
    data = {"names": ["points"], "events": {}, "seasonTypes": []}
    assert ef.fetch_nba_player_recent_minutes("1", fetch=lambda u: data) == []
    assert ef.fetch_nba_player_recent_minutes("1", fetch=lambda u: None) == []


def test_fetch_nba_player_recent_minutes_tolerates_null_stats_and_naive_date():
    data = {
        "names": ["minutes"],
        "events": {"1": {"gameDate": "2026-11-28T00:00:00.000+00:00"},
                   "2": {"gameDate": "2026-11-27T00:00:00"}},   # naivt - ska hoppas över
        "seasonTypes": [{"categories": [{"events": [
            {"eventId": "1", "stats": None},                    # null stats - ska hoppas över
            {"eventId": "2", "stats": ["30"]},
            {"eventId": "3", "stats": ["25"]},                   # saknar i events-dict -> hoppas över
        ]}]}],
    }
    out = ef.fetch_nba_player_recent_minutes("1", fetch=lambda u: data)
    assert out == []   # event 1: null stats, event 2: naiv tid, event 3: saknar gameDate


def test_fetch_tennis_recent_matches_filters_player_sorts_and_limits():
    def fake_espn_results(tour, fetch, now, days, pause):
        return [
            {"date": NOW - timedelta(days=2), "winner_espn_id": "10", "loser_espn_id": "20",
             "sets_played": 3, "total_games": 30},
            {"date": NOW - timedelta(days=5), "winner_espn_id": "20", "loser_espn_id": "10",
             "sets_played": 2, "total_games": 18},
            {"date": NOW - timedelta(days=1), "winner_espn_id": "99", "loser_espn_id": "88", "sets_played": 2, "total_games": 20},
        ]

    import src.data_fetchers.espn_fetcher as ef_mod
    orig = ef_mod.fetch_espn_results
    ef_mod.fetch_espn_results = fake_espn_results
    try:
        out = ef.fetch_tennis_recent_matches("atp", "10", NOW, n=5, fetch=lambda u: None)
    finally:
        ef_mod.fetch_espn_results = orig
    assert len(out) == 2
    assert out[0].date == NOW - timedelta(days=2) and out[0].won is True
    assert out[1].date == NOW - timedelta(days=5) and out[1].won is False


# =============================================================== news_aggregator
_RSS_TEMPLATE = """<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
{items}</channel></rss>"""


def _rss_item(title: str, link: str, summary: str = "s", pub: str = "Sun, 29 Nov 2026 12:00:00 GMT") -> str:
    return f"<item><title>{title}</title><link>{link}</link><description>{summary}</description><pubDate>{pub}</pubDate></item>"


def test_fetch_rss_news_parses_entries_and_strips_html():
    xml = _RSS_TEMPLATE.format(items=_rss_item("Player X: Out", "https://x/nba/1", summary="<p>Hurt his <b>knee</b>.</p>"))
    out = na.fetch_rss_news(xml, "x", fetch=lambda u: xml)
    assert len(out) == 1
    assert out[0].headline == "Player X: Out"
    assert out[0].summary == "Hurt his knee ."
    assert out[0].source == "RSS:x"
    assert out[0].published_at is not None


def test_fetch_rss_news_path_filter_removes_offtopic():
    xml = _RSS_TEMPLATE.format(items=(
        _rss_item("Tennis news", "https://site/tennis/1") + _rss_item("MLB news", "https://site/mlb/1")
    ))
    out = na.fetch_rss_news("u", "x", fetch=lambda u: xml, path_filter="/tennis/")
    assert len(out) == 1 and out[0].headline == "Tennis news"


def test_fetch_rss_news_unreachable_returns_empty():
    assert na.fetch_rss_news("u", "x", fetch=lambda u: None) == []


def test_fetch_rss_news_malformed_returns_empty():
    assert na.fetch_rss_news("u", "x", fetch=lambda u: "not xml at all {{{") == []


def test_fetch_espn_injury_news_wraps_espn_fetcher():
    data = {"injuries": [{"displayName": "Team", "injuries": [{
        "id": "1", "longComment": "Long comment.", "shortComment": "Short.", "status": "Out",
        "date": "2026-11-29T02:13Z", "athlete": {"displayName": "Player Y", "links": []},
    }]}]}
    out = na.fetch_espn_injury_news(fetch=lambda u: data)
    assert len(out) == 1
    assert out[0].source == "ESPN_INJURY"
    assert out[0].entity_hint == "Player Y"
    assert "Long comment." == out[0].summary


def test_aggregate_news_isolates_source_failures():
    """En trasig RSS-källa (None) ska inte stoppa ESPN-delen eller de andra RSS-källorna."""
    good_xml = _RSS_TEMPLATE.format(items=_rss_item("Headline", "https://x/nba/1"))

    def fetch_text(url: str) -> Optional[str]:
        if "rotowire" in url:
            return None   # otillgänglig
        return good_xml

    espn_data = {"injuries": [{"displayName": "T", "injuries": [{
        "id": "1", "longComment": "", "shortComment": "s", "status": "Out", "date": None,
        "athlete": {"displayName": "P", "links": []},
    }]}]}
    items = na.aggregate_news(fetch_text=fetch_text, fetch_json=lambda u: espn_data)
    sources = {i.source for i in items}
    assert "ESPN_INJURY" in sources
    assert "RSS:rotowire_nba" not in sources
    assert any(s.startswith("RSS:cbssports") for s in sources) or "RSS:google_news_x" in sources


# =================================================================== odds_fetcher
def test_fetch_active_sport_keys_filters_tennis_and_nba_only():
    data = [
        {"key": "tennis_atp_aus_open_singles", "active": True},
        {"key": "tennis_wta_wimbledon_singles", "active": True},
        {"key": "tennis_atp_challenger_x", "active": False},   # inaktiv -> bort
        {"key": "basketball_nba", "active": True},
        {"key": "basketball_ncaab", "active": True},            # fel sport -> bort
        {"key": "americanfootball_nfl", "active": True},
    ]
    out = of.fetch_active_sport_keys("KEY", fetch=lambda u: data)
    assert out == sorted(["tennis_atp_aus_open_singles", "tennis_wta_wimbledon_singles", "basketball_nba"])


def test_fetch_active_sport_keys_unreachable_returns_empty():
    assert of.fetch_active_sport_keys("KEY", fetch=lambda u: None) == []


def test_fetch_active_sport_keys_unexpected_shape_raises():
    with pytest.raises(ValueError):
        of.fetch_active_sport_keys("KEY", fetch=lambda u: {"not": "a list"})


def test_fetch_odds_for_sport_uses_cache(tmp_path):
    db = DatabaseManager(tmp_path / "odds.db")
    calls = {"n": 0}

    def fetch(url: str):
        calls["n"] += 1
        return [{"id": "e1"}]

    first = of.fetch_odds_for_sport("basketball_nba", "KEY", db, fetch=fetch)
    second = of.fetch_odds_for_sport("basketball_nba", "KEY", db, fetch=fetch)
    assert first == [{"id": "e1"}] and second == [{"id": "e1"}]
    assert calls["n"] == 1   # andra anropet togs ur cachen, inget nytt GET


def test_fetch_odds_for_sport_unreachable_returns_empty(tmp_path):
    db = DatabaseManager(tmp_path / "odds2.db")
    assert of.fetch_odds_for_sport("basketball_nba", "KEY", db, fetch=lambda u: None) == []


def test_fetch_odds_for_sport_unexpected_shape_raises(tmp_path):
    db = DatabaseManager(tmp_path / "odds3.db")
    with pytest.raises(ValueError):
        of.fetch_odds_for_sport("basketball_nba", "KEY", db, fetch=lambda u: {"not": "a list"})


def _bookmaker(key: str, market_key: str, outcomes: list[dict]) -> dict:
    return {"key": key, "markets": [{"key": market_key, "outcomes": outcomes}]}


def test_devig_event_market_h2h_averages_across_bookmakers_and_finds_best_price():
    event = {"id": "e1", "bookmakers": [
        _bookmaker("bm1", "h2h", [{"name": "A", "price": 1.80}, {"name": "B", "price": 2.10}]),
        _bookmaker("bm2", "h2h", [{"name": "A", "price": 1.90}, {"name": "B", "price": 2.00}]),
    ]}
    lines = of.devig_event_market(event, "h2h")
    by_name = {l.outcome_name: l for l in lines}
    # manuellt uträknat: bm1 -> p=[1/1.8,1/2.1] normerat; bm2 -> p=[1/1.9,1/2.0] normerat; medelvärde
    p_a_bm1 = (1 / 1.80) / (1 / 1.80 + 1 / 2.10)
    p_a_bm2 = (1 / 1.90) / (1 / 1.90 + 1 / 2.00)
    expected_a = (p_a_bm1 + p_a_bm2) / 2
    assert by_name["A"].true_prob == pytest.approx(expected_a, abs=1e-12)
    assert by_name["A"].best_price == pytest.approx(1.90, abs=1e-12) and by_name["A"].best_bookmaker == "bm2"
    assert by_name["A"].n_bookmakers == 2
    assert by_name["A"].true_prob + by_name["B"].true_prob == pytest.approx(1.0, abs=1e-9)


def test_devig_event_market_spreads_keeps_different_points_separate():
    event = {"id": "e1", "bookmakers": [
        _bookmaker("bm1", "spreads", [{"name": "A", "price": 1.91, "point": -5.5}, {"name": "B", "price": 1.91, "point": 5.5}]),
        _bookmaker("bm2", "spreads", [{"name": "A", "price": 1.95, "point": -6.0}, {"name": "B", "price": 1.87, "point": 6.0}]),
    ]}
    lines = of.devig_event_market(event, "spreads")
    keys = {(l.outcome_name, l.point) for l in lines}
    assert keys == {("A", -5.5), ("B", 5.5), ("A", -6.0), ("B", 6.0)}
    for line in lines:
        assert line.n_bookmakers == 1   # ingen blandning över olika points


def test_devig_event_market_skips_invalid_market_and_rejects_disallowed_key():
    event = {"id": "e1", "bookmakers": [
        _bookmaker("bm1", "h2h", [{"name": "A", "price": 1.0}, {"name": "B", "price": 2.0}]),  # 1.0 ogiltigt
        _bookmaker("bm2", "h2h", [{"name": "A", "price": 1.9}, {"name": "B", "price": 2.0}]),
    ]}
    lines = of.devig_event_market(event, "h2h")
    assert all(l.n_bookmakers == 1 for l in lines)   # bara bm2 räknades
    with pytest.raises(ValueError):
        of.devig_event_market(event, "player_points_over_under")   # STEALTH-PROTOKOLL


def test_devig_event_market_tolerates_null_values_and_string_prices():
    """Overifierat live-svar (ingen API-nyckel) - ska ändå aldrig krascha på null-värden eller
    pris serialiserat som sträng istället för tal. En trasig bookmaker-post hoppas bara över."""
    assert of.devig_event_market({"id": "e1", "bookmakers": None}, "h2h") == []
    assert of.devig_event_market({"id": "e1", "bookmakers": [{"key": "bm1", "markets": None}]}, "h2h") == []
    assert of.devig_event_market(
        {"id": "e1", "bookmakers": [{"key": "bm1", "markets": [{"key": "h2h", "outcomes": None}]}]}, "h2h"
    ) == []
    # pris som numerisk sträng ska tolereras (float()), men ett icke-numeriskt pris hoppas över
    ok = of.devig_event_market({"id": "e1", "bookmakers": [_bookmaker(
        "bm1", "h2h", [{"name": "A", "price": "1.90"}, {"name": "B", "price": "2.00"}])]}, "h2h")
    assert len(ok) == 2
    bad = of.devig_event_market({"id": "e1", "bookmakers": [_bookmaker(
        "bm1", "h2h", [{"name": "A", "price": "N/A"}, {"name": "B", "price": 2.00}])]}, "h2h")
    assert bad == []


# ================================================================ injury_classifier
def _espn_item(player: str, team: str, status: str, summary: str = "", source="ESPN_INJURY") -> NewsItem:
    return NewsItem(source=source, headline=f"{player} ({team}): {status}", summary=summary,
                    url=None, published_at=NOW, entity_hint=player)


def _classifier_news_item(headline: str, summary: str = "", source: str = "RSS:rotowire_nba") -> NewsItem:
    return NewsItem(source=source, headline=headline, summary=summary, url=None, published_at=NOW)


def test_classify_espn_injury_known_status():
    fact = ic.classify_news_item(_espn_item("Jock Landale", "Atlanta Hawks", "Out",
                                            summary="Landale (toe) has been ruled out for Sunday."))
    assert fact is not None
    assert fact.entity_name == "Jock Landale" and fact.sport == "NBA" and fact.status == "CONFIRMED_OUT"
    assert fact.source == "ESPN_INJURY" and fact.fatigue_flag is False


def test_classify_espn_injury_unknown_status_skips_never_guesses():
    assert ic.classify_news_item(_espn_item("X", "Team", "Probable-ish Weird Status")) is None


def test_classify_espn_injury_suspension_maps_to_confirmed_out():
    """Verifierat mot riktig live ESPN-data 2026-11-30: statussträngen är 'Suspension', inte
    'Suspended' som man annars kunde tro - en konkret bugg som hittades genom att köra klassen
    mot verkliga, just då hämtade nyheter (inte bara handskrivna testfall)."""
    fact = ic.classify_news_item(_espn_item("Y", "Team", "Suspension"))
    assert fact is not None and fact.status == "CONFIRMED_OUT"


def test_classify_espn_injury_missing_entity_hint_skips():
    item = NewsItem(source="ESPN_INJURY", headline="Player (Team): Out", summary="",
                    url=None, published_at=NOW, entity_hint=None)
    assert ic.classify_news_item(item) is None


def test_classify_rotowire_name_prefix_pattern():
    fact = ic.classify_news_item(_classifier_news_item(
        "Daniel Gafford: Questionable for Monday",
        summary="Gafford (shoulder) is questionable for Monday's game against the Celtics."))
    assert fact is not None
    assert fact.entity_name == "Daniel Gafford" and fact.status == "QUESTIONABLE" and fact.sport == "NBA"


def test_classify_rotowire_no_colon_prefix_skips_never_guesses_name():
    assert ic.classify_news_item(_classifier_news_item("Wizards fire coach Brian Keefe amid losing skid")) is None


def test_classify_minutes_limit_and_fatigue_extraction():
    fact = ic.classify_news_item(_classifier_news_item(
        "Jayson Tatum: On a 25-minute restriction",
        summary="Tatum is probable but on a 25-minute restriction after a grueling back-to-back stretch."))
    assert fact is not None
    assert fact.minutes_limit == 25 and fact.fatigue_flag is True and fact.status == "PROBABLE"


def test_classify_cbssports_tennis_requires_name_index_never_guesses_tour():
    item = _classifier_news_item("Coco Gauff: Doubtful for quarterfinal", source="RSS:cbssports_tennis")
    assert ic.classify_news_item(item) is None   # ingen tennis_name_index -> hoppar över
    assert ic.classify_news_item(item, tennis_name_index={}) is None   # namnet finns inte i indexet
    idx = {"coco gauff": "WTA"}
    fact = ic.classify_news_item(item, tennis_name_index=idx)
    assert fact is not None and fact.sport == "WTA" and fact.entity_name == "Coco Gauff"


def test_classify_google_news_x_always_skips_unreliable_free_text():
    item = _classifier_news_item("Soon #NewYorkForever - X", source="RSS:google_news_x")
    assert ic.classify_news_item(item) is None


def test_classify_news_items_batch_isolates_per_item_failures(monkeypatch):
    good = _classifier_news_item("Daniel Gafford: Doubtful for Monday", summary="Doubtful with a knee issue.")
    bad = _classifier_news_item("Someone: Doubtful for Monday")

    original = ic._classify_name_prefixed

    def flaky(item: NewsItem, sport: str):
        if "Someone" in item.headline:
            raise RuntimeError("boom")
        return original(item, sport)

    monkeypatch.setattr(ic, "_classify_name_prefixed", flaky)
    out = ic.classify_news_items([bad, good])
    assert len(out) == 1 and out[0].entity_name == "Daniel Gafford"


def test_classify_news_item_fatigue_requires_explicit_mention_never_guessed():
    fact = ic.classify_news_item(_classifier_news_item(
        "Jayson Tatum: Ruled out for Monday", summary="Tatum (ankle) has been ruled out for Monday's game."))
    assert fact is not None and fact.fatigue_flag is False   # ingen trötthetsrelaterad fras i texten

