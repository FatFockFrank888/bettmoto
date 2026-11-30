"""Offline-tester för FAS 5-uppföljningen: stat_api_nba.py och NBA-live-läget i main.py.
Inga riktiga nätverksanrop eller API-nycklar - allt injiceras (samma mönster som övriga faser)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

import pytest

import main as app
import src.agents.bet_selector as bsel
import src.data_fetchers.espn_fetcher as ef_mod
from src.agents.decision_engine import DecisionResult
from src.data_fetchers import stat_api_nba as stat_nba
from src.data_fetchers.espn_fetcher import UpcomingMatch
from src.database.db_manager import DatabaseManager

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


# =============================================================== stat_api_nba
@pytest.fixture(autouse=True)
def _offline_nba_injuries(monkeypatch):
    """NBA-livetesterna får aldrig nå ESPN:s riktiga skadelista/gamelogs. En irrelevant skadepost
    (annat lag) gör listan icke-tom, så analysen körs men utan justering."""
    monkeypatch.setattr(app.ef, "fetch_nba_injuries", lambda: [ef_mod.NbaInjuryReport(
        team_name="Utah Jazz", player_id="999", player_name="Ingen Relevans", status="Out",
        short_comment="", long_comment="", return_date=None, date=None)])
    monkeypatch.setattr(app.ef, "fetch_nba_player_season_games", lambda pid: [])
    monkeypatch.setattr(app.ef, "fetch_bbref_injuries", lambda: [])
    # Regression mot ligasnittet krävs i live (annars hoppas NBA över) - testdatabaserna har ingen.
    import src.database.db_manager as dbm
    orig = dbm.DatabaseManager.get_nba_regression
    monkeypatch.setattr(dbm.DatabaseManager, "get_nba_regression", lambda self, season: orig(self, season) or {
        "tau2_ortg": 10.0, "sigma2_ortg": 120.0, "tau2_drtg": 7.0, "sigma2_drtg": 122.0,
        "margin_sd": None, "total_sd": None})


def _ml(side, p, price, market="h2h", line=None, main=True):
    """Kambi-utfall (etapp 3:s MarketLine) för live-testerna."""
    return app.kambi.MarketLine(market=market, side=side, line=line, true_prob=p, best_price=price,
                                best_bookmaker="paf", n_bookmakers=1, is_main_line=main,
                                prices=(("paf", price),))


def test_current_nba_season_id_october_boundary():
    assert stat_nba.current_nba_season_id(datetime(2026, 11, 30, tzinfo=timezone.utc)) == 2026
    assert stat_nba.current_nba_season_id(datetime(2026, 10, 1, tzinfo=timezone.utc)) == 2026
    assert stat_nba.current_nba_season_id(datetime(2026, 9, 30, tzinfo=timezone.utc)) == 2025
    assert stat_nba.current_nba_season_id(datetime(2027, 3, 1, tzinfo=timezone.utc)) == 2026


def _games_payload(games: list[dict]) -> dict:
    return {"games": games, "has_more": False}


def test_fetch_team_games_merges_home_away_dedupes_and_sorts_desc():
    def fake_fetch(url: str, key: str) -> Optional[dict]:
        if "home_team_id=5" in url:
            return _games_payload([
                {"id": 1, "day": 20261101, "home_team_id": 5, "away_team_id": 9, "status": "Final"},
                {"id": 2, "day": 20261110, "home_team_id": 5, "away_team_id": 3, "status": "Final"},
            ])
        if "away_team_id=5" in url:
            return _games_payload([
                {"id": 3, "day": 20261105, "home_team_id": 7, "away_team_id": 5, "status": "Final"},
                # samma match som redan finns i home-svaret (teoretiskt omöjligt i praktiken, men
                # bekräftar att dedupe på game_id fungerar om servern skulle råka skicka samma rad):
                {"id": 1, "day": 20261101, "home_team_id": 5, "away_team_id": 9, "status": "Final"},
            ])
        return None

    games = stat_nba.fetch_team_games(5, 2026, "KEY", fetch=fake_fetch)
    assert [g.game_id for g in games] == [2, 3, 1]   # senaste (day) först
    assert len(games) == 3   # ingen dubblett trots överlappande svar


def test_fetch_game_team_stats_parses_real_shape():
    payload = {"game_team_stats": [
        {"game_id": 10, "team_id": 30, "pace": 90.5, "offensive_rating": 100.0,
         "defensive_rating": 103.3, "possessions": 90},
        {"game_id": 10, "team_id": 3, "pace": 90.5, "offensive_rating": 103.3,
         "defensive_rating": 100.0, "possessions": 91},
    ]}
    out = stat_nba.fetch_game_team_stats(10, "KEY", fetch=lambda u, k: payload)
    assert set(out.keys()) == {30, 3}
    assert out[30].pace == pytest.approx(90.5) and out[30].offensive_rating == pytest.approx(100.0)
    assert out[30].defensive_rating == pytest.approx(103.3) and out[30].possessions == pytest.approx(90)


def test_fetch_game_team_stats_coerces_string_team_id():
    """STAT-API har svarat med team_id som sträng i verkligheten - måste matcha samma lags
    int-id:n som används överallt annars (fetch_team_recent_advanced_stats slår upp med int)."""
    payload = {"game_team_stats": [{"game_id": 10, "team_id": "30", "pace": 90.5}]}
    out = stat_nba.fetch_game_team_stats(10, "KEY", fetch=lambda u, k: payload)
    assert out[30].pace == pytest.approx(90.5)   # nyckel 30 (int), inte "30" (sträng)


def test_fetch_team_games_tolerates_games_field_not_a_list():
    """Ett svar där `games` oväntat är t.ex. ett tal ska ge en tom lista, inte krascha."""
    assert stat_nba.fetch_team_games(5, 2026, "KEY", fetch=lambda u, k: {"games": 5}) == []
    assert stat_nba.fetch_team_games(5, 2026, "KEY", fetch=lambda u, k: 42) == []


def test_fetch_team_games_sorts_safely_with_mixed_day_types():
    """Blandade typer i `day` (sträng, saknas) mellan matcher skulle ge TypeError vid sortering
    om de inte tvingades till int först - ska ge en säker (om godtycklig) ordning, aldrig krascha."""
    payload = _games_payload([
        {"id": 1, "day": "20261101", "home_team_id": 5, "away_team_id": 9, "status": "Final"},
        {"id": 2, "day": None, "home_team_id": 5, "away_team_id": 9, "status": "Final"},
        {"id": 3, "home_team_id": 5, "away_team_id": 9, "status": "Final"},   # day saknas helt
    ])
    games = stat_nba.fetch_team_games(5, 2026, "KEY", fetch=lambda u, k: payload)
    assert {g.game_id for g in games} == {1, 2, 3}
    assert next(g for g in games if g.game_id == 1).day == 20261101   # strängen tolkad korrekt


def test_fetch_game_team_stats_tolerates_malformed_response():
    assert stat_nba.fetch_game_team_stats(10, "KEY", fetch=lambda u, k: None) == {}
    assert stat_nba.fetch_game_team_stats(10, "KEY", fetch=lambda u, k: 42) == {}
    bad = {"game_team_stats": ["not a dict", {"team_id": None, "pace": 1}, {"team_id": 1, "pace": "nan-ish"}]}
    out = stat_nba.fetch_game_team_stats(10, "KEY", fetch=lambda u, k: bad)
    assert out[1].pace is None   # icke-numeriskt pris/pace -> None, kraschar inte


def test_average_advanced_stats_skips_none_per_field():
    rows = [
        stat_nba.TeamGameAdvancedStats(game_id=1, team_id=1, pace=90.0, offensive_rating=110.0, defensive_rating=None, possessions=90),
        stat_nba.TeamGameAdvancedStats(game_id=2, team_id=1, pace=100.0, offensive_rating=None, defensive_rating=105.0, possessions=95),
    ]
    avg = stat_nba.average_advanced_stats(rows)
    assert avg["pace"] == pytest.approx(95.0)
    assert avg["offensive_rating"] == pytest.approx(110.0)   # bara ett värde fanns
    assert avg["defensive_rating"] == pytest.approx(105.0)


def test_average_advanced_stats_empty_list_gives_all_none():
    avg = stat_nba.average_advanced_stats([])
    assert avg == {"pace": None, "offensive_rating": None, "defensive_rating": None}


def test_build_team_inputs_unknown_abbreviation_returns_none():
    assert stat_nba.build_team_inputs("ZZZ", 2026, "KEY", is_back_to_back=False, fetch=lambda u, k: None) is None


def test_build_team_inputs_computes_last10_vs_season_separately():
    """Syntetisk serie: de 10 senaste matcherna har ett annat pace-snitt än den bredare
    säsongsserien - bevisar att pace_last10 och pace_season verkligen räknas separat, inte råkar
    bli samma tal av misstag."""
    team_id = stat_nba.TEAM_IDS["LAL"]
    # 15 matcher: de 10 senaste (dagar 15..6) har pace=100, de 5 äldre (dagar 5..1) har pace=80
    games = [{"id": i, "day": 20260100 + i, "home_team_id": team_id, "away_team_id": 99, "status": "Final"}
            for i in range(1, 16)]

    def fake_fetch(url: str, key: str) -> Optional[dict]:
        if "games" in url and f"home_team_id={team_id}" in url:
            return _games_payload(games)
        if "games" in url and f"away_team_id={team_id}" in url:
            return _games_payload([])
        if "game_team_stats" in url:
            gid = int(url.split("game_id=")[1])
            pace = 100.0 if gid > 5 else 80.0
            return {"game_team_stats": [
                {"team_id": team_id, "pace": pace, "offensive_rating": 110.0, "defensive_rating": 105.0},
                {"team_id": 99, "pace": pace, "offensive_rating": 105.0, "defensive_rating": 110.0},
            ]}
        return None

    out = stat_nba.build_team_inputs("LAL", 2026, "KEY", is_back_to_back=True, fetch=fake_fetch,
                                     last_n=10, season_sample_n=15)
    assert out is not None
    assert out["pace_last10"] == pytest.approx(100.0)
    assert out["pace_season"] == pytest.approx((100.0 * 10 + 80.0 * 5) / 15)
    assert out["is_back_to_back"] is True


def test_build_team_inputs_rejects_last_n_greater_than_season_sample_n():
    """last_n > season_sample_n skulle tyst göra pace_last10 identisk med pace_season (samma,
    hela urvalet) - ett konfigurationsfel som ska ge ett tydligt fel, inte ett tyst felaktigt tal."""
    with pytest.raises(ValueError):
        stat_nba.build_team_inputs("LAL", 2026, "KEY", is_back_to_back=False,
                                   fetch=lambda u, k: None, last_n=30, season_sample_n=10)


def test_build_team_inputs_reuses_provided_games_avoids_duplicate_fetch():
    """Om anroparen redan hämtat lagets `games` (t.ex. för en back-to-back-koll) och skickar in
    den, ska build_team_inputs INTE hämta den listan en gång till."""
    team_id = stat_nba.TEAM_IDS["LAL"]
    games = [stat_nba.GameRef(game_id=1, day=20261129, home_team_id=team_id, away_team_id=99, status="Final")]
    fetch_games_calls = []

    def fake_fetch(url: str, key: str):
        if "game_team_stats" in url:
            return {"game_team_stats": [{"team_id": team_id, "pace": 95.0, "offensive_rating": 110.0,
                                        "defensive_rating": 105.0}]}
        fetch_games_calls.append(url)   # skulle anropas om games hämtades på nytt
        return _games_payload([])

    out = stat_nba.build_team_inputs("LAL", 2026, "KEY", is_back_to_back=False, fetch=fake_fetch,
                                     last_n=1, season_sample_n=1, games=games)
    assert out is not None and out["pace_last10"] == pytest.approx(95.0)
    assert fetch_games_calls == []   # inget games-anrop gjordes - den inskickade listan användes


def test_fetch_team_recent_advanced_stats_uses_shared_stats_cache():
    """Två lag vars senaste matcher delar samma game_id (de mötte varandra) ska bara utlösa ETT
    game_team_stats-anrop för den matchen när ett delat stats_cache skickas in."""
    games = [stat_nba.GameRef(game_id=42, day=20261129, home_team_id=1, away_team_id=2, status="Final")]
    stats_calls = []

    def fake_fetch(url: str, key: str):
        stats_calls.append(url)
        return {"game_team_stats": [{"team_id": 1, "pace": 90.0, "offensive_rating": 100.0,
                                    "defensive_rating": 105.0},
                                   {"team_id": 2, "pace": 90.0, "offensive_rating": 105.0,
                                    "defensive_rating": 100.0}]}

    cache: dict = {}
    out1 = stat_nba.fetch_team_recent_advanced_stats(1, 2026, "KEY", n=1, fetch=fake_fetch,
                                                     games=games, stats_cache=cache)
    out2 = stat_nba.fetch_team_recent_advanced_stats(2, 2026, "KEY", n=1, fetch=fake_fetch,
                                                     games=games, stats_cache=cache)
    assert len(stats_calls) == 1   # andra anropet gick mot cachen, inte ett nytt fetch
    assert out1[0].team_id == 1 and out2[0].team_id == 2


def test_sample_recent_league_games_filters_final_and_sorts():
    payload = _games_payload([
        {"id": 1, "day": 20261101, "status": "Final"},
        {"id": 2, "day": 20261105, "status": "Scheduled"},   # inte avslutad -> bort
        {"id": 3, "day": 20261103, "status": "Final"},
    ])
    out = stat_nba.sample_recent_league_games(2026, "KEY", fetch=lambda u, k: payload, sample_size=10)
    assert [g.game_id for g in out] == [3, 1]


def test_compute_league_averages_averages_both_teams_across_sample():
    def fake_fetch(url: str, key: str) -> Optional[dict]:
        if "game_team_stats" in url:
            return {"game_team_stats": [
                {"team_id": 1, "pace": 90.0, "offensive_rating": 100.0},
                {"team_id": 2, "pace": 110.0, "offensive_rating": 120.0},
            ]}
        return _games_payload([{"id": 1, "day": 20261101, "status": "Final"}])

    out = stat_nba.compute_league_averages(2026, "KEY", fetch=fake_fetch, sample_size=5)
    assert out == {"avg_pace": pytest.approx(100.0), "avg_ortg": pytest.approx(110.0)}


def test_compute_league_averages_empty_sample_returns_none():
    assert stat_nba.compute_league_averages(2026, "KEY", fetch=lambda u, k: _games_payload([])) is None


def test_update_nba_league_averages_persists_or_reports_false(tmp_path):
    db = DatabaseManager(tmp_path / "nba.db")

    def fake_fetch(url: str, key: str) -> Optional[dict]:
        if "game_team_stats" in url:
            return {"game_team_stats": [{"team_id": 1, "pace": 95.0, "offensive_rating": 112.0}]}
        return _games_payload([{"id": 1, "day": 20261101, "status": "Final"}])

    assert stat_nba.update_nba_league_averages(db, "KEY", season_id=2026, fetch=fake_fetch) is True
    assert db.get_nba_league_averages(2026) == {"avg_pace": 95.0, "avg_ortg": 112.0}

    assert stat_nba.update_nba_league_averages(db, "KEY", season_id=2099, fetch=lambda u, k: _games_payload([])) is False
    assert db.get_nba_league_averages(2099) is None


def test_team_ids_cover_all_30_and_match_entity_resolver():
    from src.utils.entity_resolver import NBA_TEAMS
    assert len(stat_nba.TEAM_IDS) == 30
    assert set(stat_nba.TEAM_IDS.keys()) == {t.abbr for t in NBA_TEAMS}
    assert len(set(stat_nba.TEAM_IDS.values())) == 30   # inga dubblerade id:n


# ============================================================ main.py: NBA-läge
def test_played_day_before_detects_back_to_back():
    games = [stat_nba.GameRef(game_id=1, day=20261129, home_team_id=1, away_team_id=2, status="Final")]
    assert app._played_day_before(games, 20261130) is True
    assert app._played_day_before(games, 20261201) is False   # fel dag
    other = [stat_nba.GameRef(game_id=2, day=20261129, home_team_id=1, away_team_id=2, status="Scheduled")]
    assert app._played_day_before(other, 20261130) is False   # inte avslutad


def test_played_day_before_handles_month_and_year_boundaries():
    nov30 = [stat_nba.GameRef(game_id=1, day=20261130, home_team_id=1, away_team_id=2, status="Final")]
    assert app._played_day_before(nov30, 20261201) is True   # november -> december
    dec31 = [stat_nba.GameRef(game_id=2, day=20261231, home_team_id=1, away_team_id=2, status="Final")]
    assert app._played_day_before(dec31, 20270101) is True   # årsgräns


def test_nba_game_day_converts_utc_to_us_eastern():
    """Verifierat live mot STAT-API 2026-11-30: en match med game_time=2026-05-12T02:30:00+00:00
    UTC hade day=20260511 (ET-datumet), inte UTC-datumet 20260512."""
    utc_time = datetime(2026, 5, 12, 2, 30, tzinfo=timezone.utc)
    assert app._nba_game_day(utc_time) == 20260511


def _fail_if_called(*_a, **_k):
    raise AssertionError("fetch_upcoming_matches skulle inte anropas när förutsättningen saknas")


def test_mode_live_nba_without_stat_api_key_skips_entirely(tmp_path, monkeypatch):
    db = DatabaseManager(tmp_path / "n1.db")
    monkeypatch.setattr(app.ef, "fetch_upcoming_matches", _fail_if_called)   # inget nätverksanrop ska ske
    counts = app.mode_live_nba(db, bankroll_sek=10000,
                               stat_api_key=None, now=NOW)
    assert counts == {"analyzed": 0, "skipped_unresolved_team": 0, "skipped_no_stats": 0,
                      "skipped_no_odds": 0, "suggested": 0, "shadow": 0, "lines_evaluated": 0,
                      "skipped_unquantified_injury": 0, "skipped_no_injury_data": 0}


def test_mode_live_nba_without_league_averages_skips(tmp_path, monkeypatch):
    db = DatabaseManager(tmp_path / "n2.db")
    monkeypatch.setattr(app.ef, "fetch_upcoming_matches", _fail_if_called)   # inget nätverksanrop ska ske
    counts = app.mode_live_nba(db, bankroll_sek=10000,
                               stat_api_key="KEY", now=NOW)
    assert counts == {"analyzed": 0, "skipped_unresolved_team": 0, "skipped_no_stats": 0,
                      "skipped_no_odds": 0, "suggested": 0, "shadow": 0,
                      "lines_evaluated": 0, "skipped_unquantified_injury": 0, "skipped_no_injury_data": 0}   # inget ligasnitt sparat -> hoppar över utan krasch


def test_mode_live_nba_full_pipeline(tmp_path, monkeypatch):
    db = DatabaseManager(tmp_path / "n3.db")
    db.upsert_nba_league_averages(stat_nba.current_nba_season_id(NOW), 98.0, 113.0)

    match = UpcomingMatch(
        event_id="e1", sport="nba", start_time=NOW + timedelta(hours=5), name="Lakers at Celtics",
        competitors=[{"id": "1", "name": "Boston Celtics", "home_away": "home"},
                    {"id": "2", "name": "Los Angeles Lakers", "home_away": "away"}],
        venue_city="Boston",
    )
    monkeypatch.setattr(app.ef, "fetch_upcoming_matches", lambda sport, now, window_hours=36: [match] if sport == "nba" else [])
    monkeypatch.setattr(app.kambi, "fetch_matches", lambda sport: {"paf": []})
    monkeypatch.setattr(app.kambi, "find_lines", lambda matches, name_a, name_b, sport, near_time=None: [
        _ml("a", 0.55, 1.80),
        _ml("b", 0.45, 2.10),
    ])
    monkeypatch.setattr(app, "aggregate_news", lambda: [])

    # main.py anropar stat_nba.fetch_team_games/build_team_inputs UTAN att skicka ett eget `fetch`-
    # argument (de använder modulens egen default, bunden vid definitionstillfället) - att
    # monkeypatcha stat_nba.http_get_json_bearer skulle därför INTE fånga dessa anrop. De två
    # funktionerna main.py faktiskt anropar som modul-attribut fejkas direkt istället.
    # match.start_time = NOW + 5h = 2026-11-30 17:00 UTC = 2026-11-30 12:00 ET (samma ET-dag), så
    # "dagen innan" (ET) är 20261129. Hemmalaget (BOS) får en avslutad match just den dagen ->
    # ska ge is_back_to_back=True; bortalaget (LAL) får ingen -> ska ge False.
    bos_id, lal_id = stat_nba.TEAM_IDS["BOS"], stat_nba.TEAM_IDS["LAL"]

    def fake_fetch_team_games(team_id, season_id, key):
        days = [20261129, 20261126, 20261123] if team_id == bos_id else [20261125, 20261122, 20261119]
        return [stat_nba.GameRef(game_id=team_id * 1000 + i, day=d, home_team_id=team_id,
                                 away_team_id=1, status="Final") for i, d in enumerate(days)]

    monkeypatch.setattr(app.stat_nba, "fetch_team_games", fake_fetch_team_games)

    def fake_build_team_inputs(abbr, season_id, key, is_back_to_back, **kw):
        ortg, drtg = (118.0, 108.0) if abbr == "BOS" else (112.0, 110.0)
        return {"pace_last10": 99.0, "pace_season": 99.0, "ortg": ortg, "drtg": drtg,
               "is_back_to_back": is_back_to_back, "n_games": 25}

    monkeypatch.setattr(app.stat_nba, "build_team_inputs", fake_build_team_inputs)
    calls = []
    orig_evaluate_bet = bsel.evaluate_bet
    monkeypatch.setattr(bsel, "evaluate_bet", lambda **kw: calls.append(kw) or orig_evaluate_bet(**kw))
    predict_calls = []
    orig_predict = app.predict_nba_game
    monkeypatch.setattr(app, "predict_nba_game", lambda home_team, away_team, *a, **kw:
                        predict_calls.append((home_team, away_team)) or orig_predict(home_team, away_team, *a, **kw))

    counts = app.mode_live_nba(db, bankroll_sek=10000,
                               stat_api_key="FAKEKEY", now=NOW)
    assert counts["skipped_unresolved_team"] == 0 and counts["skipped_no_stats"] == 0
    assert counts["skipped_no_odds"] == 0
    assert counts["analyzed"] == 1 and counts["lines_evaluated"] == 2
    # Etapp 3: BÅDA lagens h2h-utfall bedöms (tidigare bara hemmalaget) - rätt pris till rätt lag.
    by_sel = {c["selection"]: c for c in calls}
    assert set(by_sel) == {"Boston Celtics", "Los Angeles Lakers"}
    assert by_sel["Boston Celtics"]["best_price"] == pytest.approx(1.80)
    assert by_sel["Los Angeles Lakers"]["best_price"] == pytest.approx(2.10)
    assert by_sel["Boston Celtics"]["sport"] == "nba" and by_sel["Boston Celtics"]["market"] == "h2h"
    p_home = by_sel["Boston Celtics"]["model_prob"]
    assert 0.0 < p_home < 1.0   # riktigt uträknat av predict_nba_game, inte ett dummy-värde
    assert by_sel["Los Angeles Lakers"]["model_prob"] == pytest.approx(1.0 - p_home, abs=1e-12)
    assert by_sel["Boston Celtics"]["start_time"] == (NOW + timedelta(hours=5)).isoformat()
    assert len(predict_calls) == 1
    home_team_inputs, away_team_inputs = predict_calls[0]
    assert home_team_inputs.is_back_to_back is True    # BOS: match dagen innan (ET) - verkligen kopplat in
    assert away_team_inputs.is_back_to_back is False   # LAL: ingen match dagen innan


def test_mode_live_nba_forwards_telegram_credentials(tmp_path, monkeypatch):
    """FAS: 'Ta spelet' - telegram_token/telegram_chat_id som mode_live_nba fått in ska nå
    suggest_bet oförändrat, annars skickas inget förslag ut trots korrekt konfigurerad bot."""
    db = DatabaseManager(tmp_path / "sec_nba.db")
    db.upsert_nba_league_averages(stat_nba.current_nba_season_id(NOW), 98.0, 113.0)
    match = UpcomingMatch(
        event_id="e1", sport="nba", start_time=NOW + timedelta(hours=5), name="Lakers at Celtics",
        competitors=[{"id": "1", "name": "Boston Celtics", "home_away": "home"},
                    {"id": "2", "name": "Los Angeles Lakers", "home_away": "away"}],
        venue_city="Boston",
    )
    monkeypatch.setattr(app.ef, "fetch_upcoming_matches", lambda sport, now, window_hours=36: [match] if sport == "nba" else [])
    monkeypatch.setattr(app.kambi, "fetch_matches", lambda sport: {"paf": []})
    monkeypatch.setattr(app.kambi, "find_lines", lambda matches, name_a, name_b, sport, near_time=None: [
        _ml("a", 0.55, 1.80),
        _ml("b", 0.45, 2.10),
    ])
    monkeypatch.setattr(app, "aggregate_news", lambda: [])
    monkeypatch.setattr(app.stat_nba, "fetch_team_games", lambda team_id, season_id, key: [
        stat_nba.GameRef(game_id=team_id * 1000, day=20261125, home_team_id=team_id, away_team_id=1, status="Final")
    ])
    monkeypatch.setattr(app.stat_nba, "build_team_inputs", lambda abbr, season_id, key, is_back_to_back, **kw: {
        "pace_last10": 99.0, "pace_season": 99.0, "ortg": 115.0, "drtg": 108.0, "is_back_to_back": is_back_to_back, "n_games": 25,
    })
    # Tvingar PASS oavsett vad den riktiga edge-uträkningen råkar ge för denna syntetiska data -
    # testet gäller bara att telegram-uppgifterna FÖRS VIDARE till suggest_bet, inte Kelly-matematiken.
    monkeypatch.setattr(bsel, "evaluate_bet", lambda **kw: DecisionResult(
        match_id="e1", sport="nba", match_name="Lakers at Celtics", market="h2h", selection="Boston Celtics",
        odds=1.80, no_vig_prob=0.6, model_prob=0.65, edge_pct=5.0, stake_sek=100.0, stealth_status="PASS",
    ))
    telegram_calls = []
    monkeypatch.setattr(app, "suggest_bet", lambda decision, db, telegram_token=None, telegram_chat_id=None:
                        telegram_calls.append((telegram_token, telegram_chat_id)) or "SUGGESTED")

    app.mode_live_nba(db, bankroll_sek=10000, stat_api_key="FAKEKEY", now=NOW,
                      telegram_token="TOK", telegram_chat_id="123")
    assert telegram_calls == [("TOK", "123")]


def test_mode_live_nba_unresolved_team_abbreviation_skips_without_crash(tmp_path, monkeypatch):
    """Om resolve_nba_team (av ett framtida expansionslag, eller en bugg i den) skulle returnera en
    förkortning som inte finns i stat_nba.TEAM_IDS, ska matchen hoppas över (skipped_unresolved_team)
    - inte krascha med KeyError (TEAM_IDS slås nu upp med .get(), inte [])."""
    db = DatabaseManager(tmp_path / "n4.db")
    db.upsert_nba_league_averages(stat_nba.current_nba_season_id(NOW), 98.0, 113.0)
    match = UpcomingMatch(
        event_id="e2", sport="nba", start_time=NOW + timedelta(hours=5), name="Expansion at Celtics",
        competitors=[{"id": "1", "name": "Boston Celtics", "home_away": "home"},
                    {"id": "2", "name": "Someday Expansion Team", "home_away": "away"}],
        venue_city="Boston",
    )
    monkeypatch.setattr(app.ef, "fetch_upcoming_matches", lambda sport, now, window_hours=36: [match] if sport == "nba" else [])
    monkeypatch.setattr(app.kambi, "fetch_matches", lambda sport: {})
    monkeypatch.setattr(app, "aggregate_news", lambda: [])
    monkeypatch.setattr(app, "resolve_nba_team", lambda name: "BOS" if "Celtics" in name else "ZZZ")

    counts = app.mode_live_nba(db, bankroll_sek=10000,
                               stat_api_key="FAKEKEY", now=NOW)
    assert counts["skipped_unresolved_team"] == 1
    assert counts.get("errors", 0) == 0


def test_mode_update_db_calls_nba_league_averages_when_key_present(tmp_path, monkeypatch):
    db = DatabaseManager(tmp_path / "upd.db")
    monkeypatch.setattr(app, "update_tennis_db", lambda db, tours: 1)
    monkeypatch.setattr(app, "update_tournament_surfaces", lambda db, tour: 0)
    monkeypatch.setattr(app, "random_delay", lambda *a, **k: None)
    calls = []
    monkeypatch.setattr(app.stat_nba, "update_nba_league_averages", lambda db, key: calls.append(key) or True)
    monkeypatch.setattr(app.stat_nba, "update_nba_regression", lambda db, key: calls.append(("reg", key)) or True)
    app.mode_update_db(db, stat_api_key="FAKEKEY")
    assert calls == ["FAKEKEY", ("reg", "FAKEKEY")]   # ligasnitt OCH regression mot ligasnittet


def test_mode_update_db_warns_without_stat_api_key(tmp_path, monkeypatch, caplog):
    db = DatabaseManager(tmp_path / "upd2.db")
    monkeypatch.setattr(app, "update_tennis_db", lambda db, tours: 1)
    monkeypatch.setattr(app, "update_tournament_surfaces", lambda db, tour: 0)
    monkeypatch.setattr(app, "random_delay", lambda *a, **k: None)
    called = []
    monkeypatch.setattr(app.stat_nba, "update_nba_league_averages", lambda db, key: called.append(True) or True)
    app.mode_update_db(db, stat_api_key=None)
    assert called == []   # anropades INTE utan nyckel


def test_mode_update_db_nba_failure_does_not_crash_run(tmp_path, monkeypatch):
    """Ett oväntat fel i NBA-ligasnittsuppdateringen (t.ex. ett trasigt STAT-API-svar) ska loggas
    och hoppas över - tennis-delen av update-db är redan sparad och ska inte kastas bort."""
    db = DatabaseManager(tmp_path / "upd3.db")
    monkeypatch.setattr(app, "update_tennis_db", lambda db, tours: 1)
    monkeypatch.setattr(app, "update_tournament_surfaces", lambda db, tour: 0)
    monkeypatch.setattr(app, "random_delay", lambda *a, **k: None)

    def raises(db, key):
        raise TypeError("'>' not supported between instances of 'str' and 'int'")

    monkeypatch.setattr(app.stat_nba, "update_nba_league_averages", raises)
    app.mode_update_db(db, stat_api_key="FAKEKEY")   # ska inte propagera undantaget


def test_mode_live_nba_totals_pass_becomes_shadow_side_pass_stays_live(tmp_path, monkeypatch):
    """NBA_TOTALS_LIVE=False: en PASS på totalen ska bli ett skuggspel, en PASS på sidan ett förslag."""
    db = DatabaseManager(tmp_path / "tot.db")
    db.upsert_nba_league_averages(stat_nba.current_nba_season_id(NOW), 98.0, 113.0)
    match = UpcomingMatch(
        event_id="e1", sport="nba", start_time=NOW + timedelta(hours=5), name="Lakers at Celtics",
        competitors=[{"id": "1", "name": "Boston Celtics", "home_away": "home"},
                     {"id": "2", "name": "Los Angeles Lakers", "home_away": "away"}], venue_city="Boston")
    monkeypatch.setattr(app.ef, "fetch_upcoming_matches", lambda sport, now, window_hours=36: [match])
    monkeypatch.setattr(app.kambi, "fetch_matches", lambda sport: {"paf": []})
    monkeypatch.setattr(app.kambi, "find_lines", lambda *a, **k: [
        _ml("a", 0.55, 1.80), _ml("over", 0.5, 1.90, market="totals", line=220.5)])
    monkeypatch.setattr(app, "aggregate_news", lambda: [])
    monkeypatch.setattr(app.stat_nba, "fetch_team_games", lambda *a: [])
    monkeypatch.setattr(app.stat_nba, "build_team_inputs", lambda abbr, season_id, key, is_back_to_back, **kw: {
        "pace_last10": 99.0, "pace_season": 99.0, "ortg": 112.0, "drtg": 112.0, "is_back_to_back": False,
        "n_games": 25})

    def fake_eval(**kw):
        return DecisionResult(match_id="e1", sport="nba", match_name="Lakers at Celtics", market=kw["market"],
                              selection=kw["selection"], odds=kw["best_price"], no_vig_prob=0.5, model_prob=0.56,
                              edge_pct=5.0, stake_sek=150.0, stealth_status="PASS", line=kw.get("line"),
                              pick=kw.get("pick") or kw["selection"], start_time=kw.get("start_time"))

    monkeypatch.setattr(bsel, "evaluate_bet", fake_eval)
    counts = app.mode_live_nba(db, bankroll_sek=10000, stat_api_key="FAKEKEY", now=NOW)
    rows = {r["market"]: r for r in db.get_bets_for_match("e1")}
    assert rows["h2h"]["status"] == "SUGGESTED" and rows["h2h"]["is_shadow"] == 0
    assert rows["totals"]["status"] == "SHADOW" and rows["totals"]["is_shadow"] == 1
    assert counts["suggested"] == 1 and counts["shadow"] == 1
