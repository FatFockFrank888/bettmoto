"""Sena NBA-skadebesked ur @UnderdogNBA (src/agents/nba_news_injuries.py). Rubrikerna är RIKTIGA
inlägg hämtade 2026-11-30 via Google News-bryggan."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src.agents.nba_news_injuries import NewsInjury, applies_to_game, apply_news, parse_headline, parse_news
from src.data_fetchers.espn_fetcher import NbaRosterPlayer
from src.data_fetchers.news_aggregator import NewsItem
from src.models.nba_injuries import InjuredPlayer, split_by_availability

PUB = datetime(2026, 11, 30, 18, 15, tzinfo=timezone.utc)          # måndag 13:15 ET
GAME = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)            # måndag 19:00 ET


def test_parses_real_underdog_lines_and_ignores_everything_else():
    g = parse_headline("Aaron Gordon (injury management) listed questionable Monday. - X", PUB)
    assert (g.name, g.status, g.weekday, g.long_term) == ("Aaron Gordon", "Questionable", 0, False)
    m = parse_headline("Evan Mobley (toe) to miss at least 1-2 more weeks. He has been cleared for full "
                       "basketball activities. - X", PUB)
    assert (m.status, m.long_term) == ("Out", True)            # första meningen avgör, inte "cleared"
    t = parse_headline("Nae'Quan Tomlin (back) without timetable for return. Recent imaging \"revealed no "
                       "significant improvement\" - X", PUB)
    assert (t.name, t.status, t.long_term) == ("Nae'Quan Tomlin", "Out", True)
    assert parse_headline("Jaren Jackson Jr. (knee) ruled out Wednesday. - X", PUB).name == "Jaren Jackson Jr."
    for ignored in ["Nurse: Sixers expect Joel Embiid, LeBron James (injury management) to be available for "
                    "first leg of back-to-back - X",
                    "Injuries 11/30 DEN: Yet to submit (b2b) DET: Yet to submit (b2b) WAS: Justin Champagnie - Out",
                    "Karl-Anthony Towns (ankle) upgraded to available. - X",              # positivt: aldrig
                    "Stephen Curry (thumb) questionable, expected to play Monday. - X",   # blandat: tolkas inte
                    "Three generations What a photo - X"]:
        assert parse_headline(ignored, PUB) is None, ignored
    assert parse_headline("Aaron Gordon (rest) listed questionable Monday. - X", None) is None   # ingen tid
    items = [NewsItem(source="RSS:google_news_x", headline="Jamal Murray (injury management) listed questionable Monday. - X",
                      summary="", url=None, published_at=PUB),
             NewsItem(source="RSS:rotowire_nba", headline="Jamal Murray (rest) ruled out Monday.", summary="",
                      url=None, published_at=PUB)]
    assert [n.name for n in parse_news(items)] == ["Jamal Murray"]   # bara bryggan har Underdog-formatet


def _n(status="Questionable", weekday=None, today=False, long_term=False, pub=PUB, name="Aaron Gordon"):
    return NewsInjury(name=name, status=status, text=f"{name} (x) y", published_at=pub, weekday=weekday,
                      today=today, long_term=long_term)


def test_freshness_rules():
    assert applies_to_game(_n(weekday=0), GAME)                        # måndag = matchens ET-dag
    assert not applies_to_game(_n(weekday=6), GAME)                    # "questionable Sunday" gäller inte måndag
    assert not applies_to_game(_n(weekday=0, pub=GAME - timedelta(days=7, hours=1)), GAME)   # förra måndagen
    assert applies_to_game(_n(today=True), GAME)
    assert not applies_to_game(_n(today=True, pub=PUB - timedelta(days=1)), GAME)
    assert applies_to_game(_n(long_term=True, pub=GAME - timedelta(days=5)), GAME)
    assert not applies_to_game(_n(long_term=True, pub=GAME - timedelta(days=8)), GAME)
    assert applies_to_game(_n(pub=GAME - timedelta(hours=17)), GAME)
    assert not applies_to_game(_n(pub=GAME - timedelta(hours=19)), GAME)
    assert not applies_to_game(_n(pub=GAME + timedelta(minutes=5)), GAME)   # efter start


ROSTERS = {"DEN": [NbaRosterPlayer("3936", "Aaron Gordon", "F", None), NbaRosterPlayer("3936299", "Jamal Murray", "G", None)],
           "DET": [NbaRosterPlayer("4432166", "Cade Cunningham", "G", None)]}


def test_apply_news_adds_tightens_never_relaxes_and_needs_roster_hit():
    espn = {"DEN": [InjuredPlayer(name="Jamal Murray", espn_id="3936299", status="Out", return_date=None)],
            "DET": [InjuredPlayer(name="Cade Cunningham", espn_id="4432166", status="Day-To-Day", return_date=None)],
            "LAL": [InjuredPlayer(name="X", espn_id="1", status="Out", return_date=None)]}
    news = [_n(weekday=0),                                                # ny: Gordon questionable
            _n(weekday=0, name="Jamal Murray"),                           # ESPN har redan Out -> behålls Out
            _n("Out", weekday=0, name="Cade Cunningham"),                 # Day-To-Day -> skärps till Out
            _n("Out", weekday=0, name="LeBron James")]                    # inte i någon av trupperna -> ignoreras
    out, flags = apply_news(espn, news, ROSTERS, GAME)
    assert set(out) == {"DEN", "DET"} and espn["DET"][0].status == "Day-To-Day"     # indata orörd
    den = {p.name: p for p in out["DEN"]}
    assert den["Jamal Murray"].status == "Out"
    assert den["Aaron Gordon"].espn_id == "3936" and den["Aaron Gordon"].status == "Questionable (@UnderdogNBA)"
    assert out["DET"][0].status == "Out" and out["DET"][0].return_date is None
    assert flags["DEN"] == ["QUESTIONABLE enligt @UnderdogNBA: Aaron Gordon (x) y"]
    assert flags["DET"] == ["OUT enligt @UnderdogNBA: Cade Cunningham (x) y"]
    absent, questionable = split_by_availability(out["DEN"], GAME.date())
    assert [p.name for p in absent] == ["Jamal Murray"] and [p.name for p in questionable] == ["Aaron Gordon"]


def test_apply_news_ambiguous_name_in_both_rosters_is_ignored():
    rosters = {"A": [NbaRosterPlayer("1", "Jalen Williams", "F", None)], "B": [NbaRosterPlayer("2", "Jalen Williams", "G", None)]}
    out, flags = apply_news({}, [_n("Out", weekday=0, name="Jalen Williams")], rosters, GAME)
    assert out == {"A": [], "B": []} and flags == {"A": [], "B": []}
