"""NBA-skadejustering (src/models/nba_injuries.py + kopplingen i main.py). Offline, injicerat."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest

import main as app
from src.data_fetchers import espn_fetcher as ef
from src.models import nba_model as nba
from src.models.nba_injuries import (
    InjuredPlayer, SampleGame, estimate_team_adjustment, split_by_availability,
)

DAY = date(2026, 12, 1)


def _p(name="Star", pid="1", status="Out", ret=None):
    return InjuredPlayer(name=name, espn_id=pid, status=status, return_date=ret)


def _sample(n=30, with_days=(), with_net=8.0, base_o=110.0, base_d=112.0):
    """Lagets matcher: +with_net/2 i ORtg och -with_net/2 i DRtg de dagar stjärnan spelade."""
    out = []
    for i in range(n):
        played = i in with_days
        noise = ((i * 7) % 5 - 2) * 0.3          # deterministiskt "brus"
        out.append(SampleGame(day=20261100 + i, ortg=base_o + (with_net / 2 if played else 0) + noise,
                              drtg=base_d - (with_net / 2 if played else 0) - noise / 2))
    return out


def test_split_by_availability_uses_status_and_return_date():
    players = [_p("A", status="Out"), _p("B", status="Out", ret="2026-12-05"), _p("C", status="Out", ret="2026-12-01"),
               _p("D", status="Day-To-Day"), _p("E", status="Suspension")]
    absent, questionable = split_by_availability(players, DAY)
    assert [p.name for p in absent] == ["A", "B", "E"]
    assert [p.name for p in questionable] == ["C", "D"]   # tillbaka senast matchdagen / DTD = osäkert


def test_adjustment_recovers_true_effect_scaled_by_share_played():
    played = set(range(0, 30, 3)) | set(range(1, 30, 3))      # 20 av 30
    sample = _sample(with_days=played, with_net=8.0)
    days = {sample[i].day for i in played}
    adj = estimate_team_adjustment(sample, [_p()], {"1": days}, {"1": 34.0})
    f = 20 / 30
    assert adj.d_net == pytest.approx(-8.0 * f, abs=0.4)       # bara andelen han spelade dras av
    # oberoende kontroll: urvalssnitt + delta == snittet i matcherna UTAN honom
    without = [g for i, g in enumerate(sample) if i not in played]
    mean_net = np.mean([g.ortg - g.drtg for g in sample])
    assert mean_net + adj.d_net == pytest.approx(np.mean([g.ortg - g.drtg for g in without]), abs=1e-9)
    assert adj.var_net > 0 and adj.quantified and not adj.unquantified


def test_long_term_absent_player_is_already_in_the_sample_no_double_count():
    sample = _sample(with_days={0, 1}, with_net=10.0)
    adj = estimate_team_adjustment(sample, [_p()], {"1": {sample[0].day, sample[1].day}}, {"1": 33.0})
    assert adj.d_ortg == 0.0 and adj.d_drtg == 0.0 and adj.already_absent


def test_rotation_player_who_never_missed_is_unquantifiable_return_null():
    sample = _sample(with_days=set(range(29)), with_net=6.0)
    adj = estimate_team_adjustment(sample, [_p()], {"1": {g.day for g in sample[:29]}}, {"1": 36.0})
    assert adj.unquantified and adj.d_net == 0.0


def test_bench_player_is_marginal_and_no_season_games_is_already_absent():
    sample = _sample()
    adj = estimate_team_adjustment(sample, [_p("Bench", "2"), _p("Rookie", "3")], {"2": {sample[0].day}}, {"2": 9.0})
    assert adj.marginal == ["Bench (9 min/match)"]
    assert adj.already_absent == ["Rookie (ingen match för laget i säsong)"]
    assert adj.d_net == 0.0 and not adj.unquantified


def test_two_absent_players_estimated_jointly():
    rng = np.random.default_rng(7)
    a_days, b_days = set(rng.choice(30, 20, replace=False)), set(rng.choice(30, 18, replace=False))
    sample = []
    for i in range(30):
        o = 110 + 3.0 * (i in a_days) + 1.0 * (i in b_days) + rng.normal(0, .2)
        d = 112 - 1.0 * (i in a_days) - 2.0 * (i in b_days) + rng.normal(0, .2)
        sample.append(SampleGame(day=i, ortg=o, drtg=d))
    adj = estimate_team_adjustment(sample, [_p("A", "a"), _p("B", "b")], {"a": a_days, "b": b_days},
                                   {"a": 30.0, "b": 28.0})
    fa, fb = len(a_days) / 30, len(b_days) / 30
    assert adj.d_ortg == pytest.approx(-(3.0 * fa + 1.0 * fb), abs=0.2)
    assert adj.d_drtg == pytest.approx(1.0 * fa + 2.0 * fb, abs=0.2)


def test_nba_model_extra_variance_widens_distribution():
    t = nba.NbaTeamInputs(pace_last10=99, pace_season=99, ortg=118, drtg=108, is_back_to_back=False)
    u = nba.NbaTeamInputs(pace_last10=99, pace_season=99, ortg=110, drtg=113, is_back_to_back=False)
    base = nba.predict_nba_game(t, u, [], [], "Boston", 99.0, 112.0)
    wide = nba.predict_nba_game(t, u, [], [], "Boston", 99.0, 112.0, extra_margin_var=36.0, extra_total_var=16.0)
    assert wide.margin == base.margin and wide.margin_sd == pytest.approx((11.5 ** 2 + 36) ** .5)
    assert 0.5 < wide.h2h_win_prob_home < base.h2h_win_prob_home
    assert nba.side_spread_probs(5.0, -2.5, sd=15.0)[0] < nba.side_spread_probs(5.0, -2.5)[0]
    with pytest.raises(ValueError):
        nba.predict_nba_game(t, u, [], [], "Boston", 99.0, 112.0, extra_margin_var=-1.0)


def test_fetch_player_season_games_distinguishes_no_games_from_failure():
    meta = {"1": {"gameDate": "2026-11-20T00:30:00.000+00:00", "team": {"id": "13"}},
            "2": {"gameDate": "2026-11-22T00:30:00.000+00:00", "team": {"id": "13"}}}
    payload = {"names": ["minutes", "points"], "events": meta, "seasonTypes": [{"categories": [{"events": [
        {"eventId": "1", "stats": ["31", "20"]}, {"eventId": "2", "stats": ["0", "0"]}]}]}]}
    games = ef.fetch_nba_player_season_games("9", fetch=lambda u: payload)
    assert [(g.team_espn_id, g.minutes) for g in games] == [("13", 31.0)]   # 0 min = spelade inte
    assert ef.fetch_nba_player_season_games("9", fetch=lambda u: {"filters": []}) == []   # rookie utan matcher
    assert ef.fetch_nba_player_season_games("9", fetch=lambda u: None) is None          # nätverksfel
    assert ef.fetch_nba_player_season_games("9", fetch=lambda u: {"names": ["points"]}) is None  # schemaändring


def test_team_adjustment_wiring_maps_gamelog_dates_to_sample_and_filters_team(monkeypatch):
    """main._nba_team_injury_adjustment: ESPN-gamelogens UTC-datum -> ET-dag i STAT-API-urvalet,
    och matcher för ett ANNAT lag (trejd) räknas inte som att han spelade för det här laget."""
    from src.data_fetchers import stat_api_nba as stat_nba
    games = [stat_nba.GameRef(game_id=i, day=20261101 + i, home_team_id=1, away_team_id=2, status="Final")
             for i in range(12)]
    rows = [stat_nba.TeamGameAdvancedStats(game_id=i, team_id=1, pace=99.0, offensive_rating=110.0 + (5 if i % 2 else 0),
                                           defensive_rating=110.0, possessions=99.0) for i in range(12)]
    monkeypatch.setattr(app.stat_nba, "fetch_team_recent_advanced_stats", lambda *a, **k: rows)
    # spelade udda matcher för lag 13; ESPN-tiden 00:30 UTC = föregående ET-dag
    played = [ef.NbaPlayerGame(date=datetime(2026, 11, 2 + i, 0, 30, tzinfo=timezone.utc), team_espn_id="13", minutes=32.0)
              for i in range(12) if i % 2]
    played.append(ef.NbaPlayerGame(date=datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc), team_espn_id="99", minutes=40.0))
    monkeypatch.setattr(app.ef, "fetch_nba_player_season_games", lambda pid: played)
    adj = app._nba_team_injury_adjustment(
        "BOS", "13", 1, games, 2026, "KEY", {}, {"BOS": [_p()]}, {},
        datetime(2026, 11, 20, 0, 30, tzinfo=timezone.utc))
    assert adj.quantified and not adj.unquantified
    assert adj.d_ortg == pytest.approx(-5.0 * 0.5, abs=1e-9)     # +5 med honom, spelade 6/12


BBREF_HTML = """<table><tr><th data-stat="player">Player</th></tr>
<tr><th data-stat="player"><a href="/players/l/landajo01.html">Jock Landale</a></th>
<td data-stat="team_name"><a href="/teams/ATL/2027.html">Atlanta Hawks</a></td>
<td data-stat="date_update">Sat, Nov 28, 2026</td>
<td data-stat="note">Out (Hip) - Landale is Out for Sunday&#39;s game.</td></tr>
<tr><th data-stat="player">Trae Young</th><td data-stat="team_name">Atlanta Hawks</td>
<td data-stat="date_update">Sun, Nov 29, 2026</td><td data-stat="note">Day To Day (Ankle) - questionable.</td></tr>
<tr><th data-stat="player">Okänd Rad</th><td data-stat="team_name">Atlanta Hawks</td>
<td data-stat="date_update">x</td><td data-stat="note">Signed a contract.</td></tr></table>"""


def test_parse_bbref_injuries_real_structure():
    reps = ef.parse_bbref_injuries(BBREF_HTML)
    assert [(r.player_name, r.team_name, r.status) for r in reps] == [
        ("Jock Landale", "Atlanta Hawks", "Out"), ("Trae Young", "Atlanta Hawks", "Day-To-Day")]
    assert reps[0].player_id is None and reps[0].return_date is None
    assert reps[0].date == datetime(2026, 11, 28, tzinfo=timezone.utc)
    assert ef.parse_bbref_injuries("") == []


def test_merge_sources_espn_primary_bbref_adds_flags_or_replaces():
    espn = [ef.NbaInjuryReport(team_name="Atlanta Hawks", player_id="11", player_name="Jock Landale", status="Out",
                               short_comment="", long_comment="", return_date="2026-12-01", date=None)]
    bbref = ef.parse_bbref_injuries(BBREF_HTML)
    by_team, only = app.merge_injury_sources(espn, bbref)
    assert [p.name for p in by_team["ATL"]] == ["Jock Landale"]            # ingen dubblett
    assert only["ATL"] == ["Trae Young (Day-To-Day enligt Basketball-Reference, saknas i ESPN:s lista)"]
    by_team, only = app.merge_injury_sources([], bbref)                     # ESPN nere -> BBRef ersätter
    assert [(p.name, p.espn_id) for p in by_team["ATL"]] == [("Jock Landale", ""), ("Trae Young", "")]
    assert only == {}


def test_bbref_player_without_espn_id_is_looked_up_in_roster(monkeypatch):
    from src.data_fetchers import stat_api_nba as stat_nba
    games = [stat_nba.GameRef(game_id=i, day=20261101 + i, home_team_id=1, away_team_id=2, status="Final") for i in range(12)]
    rows = [stat_nba.TeamGameAdvancedStats(game_id=i, team_id=1, pace=99.0, offensive_rating=110.0 + (4 if i % 2 else 0),
                                           defensive_rating=110.0, possessions=99.0) for i in range(12)]
    monkeypatch.setattr(app.stat_nba, "fetch_team_recent_advanced_stats", lambda *a, **k: rows)
    monkeypatch.setattr(app.ef, "fetch_nba_roster", lambda tid: [ef.NbaRosterPlayer("77", "Star Player", "G", "Out")])
    seen = []
    played = [ef.NbaPlayerGame(date=datetime(2026, 11, 2 + i, 0, 30, tzinfo=timezone.utc), team_espn_id="13", minutes=30.0)
              for i in range(12) if i % 2]
    monkeypatch.setattr(app.ef, "fetch_nba_player_season_games", lambda pid: seen.append(pid) or played)
    adj = app._nba_team_injury_adjustment("BOS", "13", 1, games, 2026, "KEY", {},
                                          {"BOS": [_p("Star Player", pid="")]}, {},
                                          datetime(2026, 11, 20, 0, 30, tzinfo=timezone.utc))
    assert seen == ["77"] and adj.quantified and adj.d_ortg == pytest.approx(-2.0)


def test_bbref_player_missing_from_roster_is_unquantified(monkeypatch):
    from src.data_fetchers import stat_api_nba as stat_nba
    monkeypatch.setattr(app.stat_nba, "fetch_team_recent_advanced_stats", lambda *a, **k: [])
    monkeypatch.setattr(app.ef, "fetch_nba_roster", lambda tid: [])
    adj = app._nba_team_injury_adjustment("BOS", "13", 1, [], 2026, "KEY", {},
                                          {"BOS": [_p("Ghost", pid="")]}, {},
                                          datetime(2026, 11, 20, tzinfo=timezone.utc))
    assert adj.unquantified == ["Ghost (ESPN-gamelog kunde inte hämtas)"]


def test_mode_live_nba_skips_all_when_injury_list_unavailable(tmp_path, monkeypatch):
    from src.database.db_manager import DatabaseManager
    from src.data_fetchers import stat_api_nba as stat_nba
    from src.data_fetchers.espn_fetcher import UpcomingMatch
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    db = DatabaseManager(tmp_path / "x.db")
    db.upsert_nba_league_averages(stat_nba.current_nba_season_id(now), 98.0, 113.0)
    db.upsert_nba_regression(stat_nba.current_nba_season_id(now), 10.0, 120.0, 7.0, 122.0, 30, 24.0)
    m = UpcomingMatch(event_id="e1", sport="nba", start_time=now + timedelta(hours=5), name="A at B",
                      competitors=[{"id": "1", "name": "Boston Celtics", "home_away": "home"},
                                   {"id": "2", "name": "Los Angeles Lakers", "home_away": "away"}])
    monkeypatch.setattr(app.ef, "fetch_upcoming_matches", lambda *a, **k: [m])
    monkeypatch.setattr(app.kambi, "fetch_matches", lambda s: {})
    monkeypatch.setattr(app.ef, "fetch_nba_injuries", lambda: [])
    monkeypatch.setattr(app.ef, "fetch_bbref_injuries", lambda: [])
    counts = app.mode_live_nba(db, 10000, "KEY", now=now)
    assert counts["skipped_no_injury_data"] == 1 and counts["analyzed"] == 0


def test_nba_totals_are_shadow_only_by_default():
    """Beslut ur backtestet: NBA-totaler har ingen bevisad förmåga -> skuggspel, sidor opåverkade."""
    assert app.NBA_TOTALS_LIVE is False
