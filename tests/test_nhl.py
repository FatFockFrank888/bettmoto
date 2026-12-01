"""NHL (2026-12-01): datalager (nhl_api), modell (nhl_model), Kambi/ESPN/rättning och live-flödet."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest

import main as app
from src.data_fetchers import espn_fetcher as ef
from src.data_fetchers import kambi_odds as kambi
from src.data_fetchers import nhl_api
from src.database.db_manager import DatabaseManager
from src.grader import grade_bet
from src.models.nhl_model import (GameDistribution, NhlParams, final_score_pmf, fit, late_table, overtime_rates,
                                  poisson_ridge)
from src.site_export import build_site

HOME, AWAY = 1, 2


# ============================================================== play-by-play -> aggregat
def _play(kind, team, period, clock, goalie=None, ptype="REG"):
    det = {"eventOwnerTeamId": team}
    if goalie is not None:
        det["goalieInNetId"] = goalie
    return {"typeDescKey": kind, "periodDescriptor": {"number": period, "periodType": ptype},
            "timeInPeriod": clock, "details": det}


def _pbp(plays, hs, as_, last="REG", state="OFF", gid=2026020001, start="2026-11-20T00:00:00Z"):
    team = lambda tid, ab, place, common, sc: {"id": tid, "abbrev": ab, "score": sc, "placeName": {"default": place},
                                                "commonName": {"default": common}}
    return {"id": gid, "season": 20262027, "gameType": 2, "gameState": state, "startTimeUTC": start,
            "homeTeam": team(HOME, "BOS", "Boston", "Bruins", hs), "awayTeam": team(AWAY, "TOR", "Toronto", "Maple Leafs", as_),
            "gameOutcome": {"lastPeriodType": last}, "plays": plays}


def test_parse_regulation_game_with_goalie_change_and_empty_net_goal():
    plays = [
        _play("shot-on-goal", HOME, 1, "05:00", 20),
        _play("goal", HOME, 1, "10:00", 20),
        _play("shot-on-goal", AWAY, 2, "01:00", 10),
        _play("goal", AWAY, 2, "05:00", 10),
        _play("goal", HOME, 2, "15:00", 21),            # bortalaget har bytt målvakt
        _play("shot-on-goal", HOME, 3, "10:00", 21),     # 50:00 - före 55:00
        _play("goal", HOME, 3, "18:30"),                 # 58:30, tom bur
    ]
    r = nhl_api.parse_play_by_play(_pbp(plays, 3, 1))
    assert r["base"] == [2, 1] and r["late"] == [1, 0] and r["reg"] == [3, 1] and r["final"] == [3, 1]
    assert r["shots_base"] == [4, 2] and r["en"] == [1, 0] and r["last_period"] == "REG" and r["ot_winner"] is None
    assert r["starters"] == {"home": 10, "away": 20}
    assert {(s["side"], s["goalie"], s["shots"], s["goals"]) for s in r["stints"]} == {
        ("home", 10, 2, 1), ("away", 20, 2, 1), ("away", 21, 2, 1)}
    assert r["home_name"] == "Boston Bruins" and r["start_utc"] == "2026-11-20T00:00:00+00:00"


def test_parse_shootout_win_counts_one_goal_and_ignores_shootout_attempts():
    plays = [_play("goal", HOME, 1, "02:00", 20), _play("goal", AWAY, 3, "12:00", 10),
             _play("shot-on-goal", HOME, 4, "01:00", 20, ptype="OT"),
             _play("goal", HOME, 5, "00:00", 20, ptype="SO"), _play("goal", AWAY, 5, "00:00", 10, ptype="SO")]
    r = nhl_api.parse_play_by_play(_pbp(plays, 2, 1, last="SO"))
    assert r["reg"] == [1, 1] and r["final"] == [2, 1] and r["last_period"] == "SO" and r["ot_winner"] == "home"
    assert r["shots_base"] == [1, 1]          # förlängningens skott räknas inte i vanligt spel


def test_parse_rejects_unfinished_or_inconsistent_games():
    plays = [_play("goal", HOME, 1, "02:00", 20), _play("shot-on-goal", AWAY, 1, "03:00", 10)]
    assert nhl_api.parse_play_by_play(_pbp(plays, 1, 0, state="LIVE")) is None
    assert nhl_api.parse_play_by_play(_pbp(plays, 2, 0)) is None          # målsumman stämmer inte
    assert nhl_api.parse_play_by_play(_pbp(plays, 1, 0, last="OT")) is None  # OT men inte oavgjort


def test_update_fetches_only_new_finished_regular_season_games_newest_first():
    def g(gid, gtype, state, start):
        return {"id": gid, "gameType": gtype, "gameState": state, "startTimeUTC": start,
                "homeTeam": {"abbrev": "BOS"}, "awayTeam": {"abbrev": "TOR"}}
    week = {"gameWeek": [{"games": [g(1, 2, "OFF", "2026-11-20T00:00:00Z"), g(2, 2, "FINAL", "2026-11-21T00:00:00Z"),
                                    g(3, 2, "FUT", "2026-11-22T00:00:00Z"), g(4, 1, "OFF", "2026-11-20T00:00:00Z")]}]}
    calls = []

    def fetch(url):
        calls.append(url)
        if "/schedule/" in url:
            return week
        gid = int(url.split("/gamecenter/")[1].split("/")[0])
        plays = [_play("goal", HOME, 1, "02:00", 20), _play("shot-on-goal", AWAY, 1, "03:00", 10)]
        return _pbp(plays, 1, 0, gid=gid, start=f"2026-11-{19 + gid}T00:00:00Z")

    import os
    import tempfile
    db = DatabaseManager(os.path.join(tempfile.mkdtemp(), "n.db"))
    counts = nhl_api.update_nhl_games(db, date(2026, 11, 20), date(2026, 11, 22), fetch=fetch, pause=0)
    assert counts["new"] == 2 and db.nhl_game_ids() == {1, 2}
    pbp_calls = [u for u in calls if "play-by-play" in u]
    assert pbp_calls[0].endswith("/2/play-by-play")            # nyaste först
    calls.clear()
    assert nhl_api.update_nhl_games(db, date(2026, 11, 20), date(2026, 11, 22), fetch=fetch, pause=0)["new"] == 0
    assert not [u for u in calls if "play-by-play" in u]       # redan sparade hämtas aldrig igen


# ============================================================== modellen
def test_poisson_ridge_recovers_coefficients():
    rng = np.random.default_rng(1)
    x = rng.normal(size=4000)
    X = np.column_stack([np.ones_like(x), x])
    y = rng.poisson(np.exp(0.5 + 0.3 * x))
    b = poisson_ridge(X, y.astype(float), np.zeros(len(x)), np.ones(len(x)), np.zeros(2))
    assert abs(b[0] - 0.5) < 0.03 and abs(b[1] - 0.3) < 0.03


def _uniform_late():
    return late_table([])        # bara pseudoräkningar: symmetrisk, samma i alla ställningar


def test_final_score_distribution_is_consistent_across_markets():
    pmf = final_score_pmf(3.0, 2.4, _uniform_late(), p_ot=0.6, p_so_home=0.5)
    assert abs(pmf.sum() - 1) < 1e-12 and np.trace(pmf) < 1e-12          # inga oavgjorda slutresultat
    d = GameDistribution(pmf, 3.0, 2.4)
    assert abs(d.h2h("a")[0] - d.spread("a", -0.5)[0]) < 1e-12         # vinst = vinst med minst ett mål
    assert abs(d.spread("a", 1.5)[0] + d.spread("b", -1.5)[0] - 1) < 1e-12
    win, push = d.total("over", 6.0)
    assert abs(win + push + d.total("under", 6.0)[0] - 1) < 1e-12 and push > 0
    w, p = d.spread("a", -1.0)
    assert p > 0 and abs(w + p + d.spread("b", 1.0)[0] - 1) < 1e-12    # heltalslinje: push
    assert d.h2h("a")[0] > 0.5


def test_equal_teams_are_a_coin_flip_and_overtime_adds_one_goal():
    pmf = final_score_pmf(2.8, 2.8, _uniform_late(), p_ot=0.6, p_so_home=0.5)
    d = GameDistribution(pmf, 2.8, 2.8)
    assert abs(d.h2h("a")[0] - 0.5) < 1e-9
    # Margin +-1 är minst lika vanlig som i ordinarie tid ensam: oavgjort blir alltid +-1 efter förlängning.
    m, _ = d._margin_total()
    assert m[1] + m[-1] > 0.3


def _records(n=500, seed=7):
    """Syntetiska matcher: STR gör dubbelt så många skott, G99 är en mycket bra målvakt (för ANA)."""
    rng = np.random.default_rng(seed)
    teams = ["STR", "ANA", "BOS", "TOR", "MTL", "CHI"]
    t0 = datetime(2025, 10, 1, tzinfo=timezone.utc)
    out = []
    for k in range(n):
        h, a = rng.choice(teams, 2, replace=False)
        rec_shots, goals, stints = [], [], []
        for team, opp in ((h, a), (a, h)):
            lam_s = 28.0 * (2.0 if team == "STR" else 1.0)
            shots = int(rng.poisson(lam_s))
            conv = 0.09 * (0.4 if opp == "ANA" else 1.0)          # ANA:s målvakt 99 räddar nästan allt
            g = int(rng.binomial(shots, conv))
            rec_shots.append(shots)
            goals.append(g)
            stints.append({"side": "away" if team == h else "home", "goalie": 99 if opp == "ANA" else hash(opp) % 50,
                           "shots": shots, "goals": g})
        late = [int(rng.poisson(0.3)), int(rng.poisson(0.3))]
        reg = [goals[0] + late[0], goals[1] + late[1]]
        if reg[0] == reg[1]:
            last, w = ("OT", "home") if rng.random() < 0.6 else ("SO", "away")
            final = [reg[0] + (w == "home"), reg[1] + (w == "away")]
        else:
            last, w, final = "REG", None, reg
        out.append({"game_id": k, "season": 20252026, "game_type": 2,
                    "start_utc": (t0 + timedelta(hours=12 * k)).isoformat(), "home": h, "away": a,
                    "home_name": h, "away_name": a, "base": goals, "late": late, "reg": reg, "final": final,
                    "shots_base": rec_shots, "en": [0, 0], "last_period": last, "ot_winner": w,
                    "starters": {"home": stints[1]["goalie"], "away": stints[0]["goalie"]}, "stints": stints})
    return out


@pytest.mark.parametrize("model", ["A", "B"])
def test_fit_finds_strong_attack_and_good_goalie(model):
    recs = _records()
    as_of = datetime.fromisoformat(recs[-1]["start_utc"]) + timedelta(hours=1)
    f = fit(recs, as_of, NhlParams(model=model, half_life_days=400.0))
    assert f is not None and f.n_games == len(recs)
    lam_str, lam_bos = f.expected_goals("STR", "BOS", None, None)
    assert lam_str > 1.3 * lam_bos                                   # STR skapar mer
    vs_good = f.expected_goals("BOS", "ANA", None, 99)[0]            # ANA:s målvakt (99) i mål
    vs_avg = f.expected_goals("BOS", "ANA", None, None)[0]
    assert vs_good < vs_avg                                          # bra målvakt -> färre insläppta
    assert 0.4 < f.p_ot < 0.8
    assert dict(f.goalie_mix("ANA"))[99] == 1.0                       # okänd målvakt: lagets starter


def test_fit_needs_enough_history():
    recs = _records(n=60)
    assert fit(recs, datetime(2027, 1, 1, tzinfo=timezone.utc)) is None


def test_overtime_rates_are_smoothed_shares():
    recs = [{"last_period": "OT", "ot_winner": "home"}] * 6 + [{"last_period": "SO", "ot_winner": "away"}] * 2
    p_ot, p_so_home, n = overtime_rates(recs)
    assert n == 8 and abs(p_ot - 7 / 10) < 1e-12 and abs(p_so_home - 1 / 4) < 1e-12


# ============================================================== Kambi, ESPN, rättning
def test_kambi_reads_nhl_markets_including_lowercase_label():
    match = {"paf": [kambi.KambiMatch(event_id=5, offering="paf", home="Boston Bruins", away="Toronto Maple Leafs",
                                      start=datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc))]}
    offers = {"betOffers": [
        {"criterion": {"englishLabel": "Moneyline - Including Overtime and penalty shootout"}, "tags": [], "outcomes": [
            {"participant": "Boston Bruins", "type": "OT_ONE", "odds": 1800, "status": "OPEN"},
            {"participant": "Toronto Maple Leafs", "type": "OT_TWO", "odds": 2050, "status": "OPEN"}]},
        {"criterion": {"englishLabel": "Puck Line - Including Overtime and Penalty Shootout"}, "tags": ["MAIN_LINE"],
         "outcomes": [{"participant": "Boston Bruins", "type": "OT_ONE", "odds": 2650, "line": -1500, "status": "OPEN"},
                      {"participant": "Toronto Maple Leafs", "type": "OT_TWO", "odds": 1490, "line": 1500, "status": "OPEN"}]},
        {"criterion": {"englishLabel": "Total Goals - Including Overtime and Penalty Shootout"}, "tags": ["MAIN_LINE"],
         "outcomes": [{"type": "OT_OVER", "odds": 1860, "line": 5500, "status": "OPEN"},
                      {"type": "OT_UNDER", "odds": 1980, "line": 5500, "status": "OPEN"}]},
        {"criterion": {"englishLabel": "Total Goals - Regular Time"}, "tags": ["MAIN_LINE"],   # sidomarknad: läses inte
         "outcomes": [{"type": "OT_OVER", "odds": 1900, "line": 5500, "status": "OPEN"},
                      {"type": "OT_UNDER", "odds": 1900, "line": 5500, "status": "OPEN"}]},
    ]}
    lines = kambi.find_lines(match, "Boston Bruins", "Toronto Maple Leafs", "nhl", fetch=lambda u: offers,
                             near_time=datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc))
    got = {(ln.market, ln.side, ln.line) for ln in lines}
    assert got == {("h2h", "a", None), ("h2h", "b", None), ("spreads", "a", -1.5), ("spreads", "b", 1.5),
                   ("totals", "over", 5.5), ("totals", "under", 5.5)}


def test_kambi_fetch_matches_uses_nhl_league_path():
    urls = []

    def fetch(url):
        urls.append(url)
        return {"events": [{"event": {"id": 9, "homeName": "Boston Bruins", "awayName": "Toronto Maple Leafs",
                                      "start": "2026-12-02T00:00:00Z",
                                      "path": [{"englishName": "Ice Hockey"}, {"englishName": "NHL"}]}}]}
    out = kambi.fetch_matches("nhl", fetch=fetch, offerings=("paf",))
    assert len(out["paf"]) == 1 and "listView/ice_hockey/nhl/all/all/matches.json" in urls[0]


def test_espn_upcoming_nhl_has_probable_goalie_and_logo():
    sb = {"events": [{"name": "Toronto Maple Leafs at Boston Bruins", "competitions": [{
        "id": "401", "date": "2026-12-02T00:00Z", "status": {"type": {"completed": False}}, "competitors": [
            {"homeAway": "home", "id": "1", "team": {"displayName": "Boston Bruins", "abbreviation": "BOS"},
             "probables": [{"name": "probableStartingGoalie", "athlete": {"id": "77", "fullName": "Jeremy Swayman"}}]},
            {"homeAway": "away", "id": "2", "team": {"displayName": "Toronto Maple Leafs", "abbreviation": "TOR"}}]}]}]}
    now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    up = ef.fetch_upcoming_matches("nhl", now, fetch=lambda u: sb if "hockey/nhl" in u else None)
    assert len(up) == 1
    home = next(c for c in up[0].competitors if c["home_away"] == "home")
    away = next(c for c in up[0].competitors if c["home_away"] == "away")
    assert home["probable_goalie"] == {"id": "77", "name": "Jeremy Swayman"} and away["probable_goalie"] is None
    assert ef.team_logo_url("nhl", "BOS") == "https://a.espncdn.com/i/teamlogos/nhl/500/bos.png"


def _nhl_comp(home, away, cid="g1"):
    """Straffläggning: ESPN redovisar slutresultatet inkl. det avgörande målet (verifierat live)."""
    return {"id": cid, "status": {"type": {"completed": True, "description": "Final/SO"}}, "competitors": [
        {"homeAway": "home", "score": str(home), "winner": home > away, "team": {"displayName": "Nashville Predators"}},
        {"homeAway": "away", "score": str(away), "winner": away > home, "team": {"displayName": "Utah Mammoth"}}]}


@pytest.mark.parametrize("market,selection,pick,line,status", [
    ("h2h", "Utah Mammoth", "Utah Mammoth", None, "WON"),
    ("h2h", "Nashville Predators", "Nashville Predators", None, "LOST"),
    ("spreads", "Utah Mammoth -1.5", "Utah Mammoth", -1.5, "LOST"),       # vann med ett mål (straffar)
    ("spreads", "Nashville Predators +1.5", "Nashville Predators", 1.5, "WON"),
    ("totals", "Over 10.5", "Over", 10.5, "WON"),                           # 5-6 = 11 mål inkl. straffmålet
    ("totals", "Over 11", "Over", 11.0, "VOID"),
])
def test_grade_nhl_shootout_game(market, selection, pick, line, status):
    bet = {"match_id": "g1", "sport": "nhl", "market": market, "selection": selection, "pick": pick, "line": line,
           "odds": 2.0, "stake_sek": 100.0}
    assert grade_bet(_nhl_comp(5, 6), bet).status == status


# ============================================================== live-flödet (skuggläge)
def _setup_live(tmp_path, monkeypatch, goalie_name=None):
    db = DatabaseManager(tmp_path / "nhl.db")
    recs = _records()
    for r in recs:
        r["home_name"] = {"BOS": "Boston Bruins", "TOR": "Toronto Maple Leafs"}.get(r["home"], r["home"])
        r["away_name"] = {"BOS": "Boston Bruins", "TOR": "Toronto Maple Leafs"}.get(r["away"], r["away"])
        db.save_nhl_game(r)
    now = datetime.fromisoformat(recs[-1]["start_utc"]) + timedelta(hours=2)
    start = now + timedelta(hours=6)
    probable = {"id": "77", "name": goalie_name} if goalie_name else None
    up = [ef.UpcomingMatch(event_id="401", sport="nhl", start_time=start, name="Toronto Maple Leafs at Boston Bruins",
                           competitors=[{"id": "1", "name": "Boston Bruins", "home_away": "home", "abbr": "BOS",
                                         "probable_goalie": probable},
                                        {"id": "2", "name": "Toronto Maple Leafs", "home_away": "away", "abbr": "TOR",
                                         "probable_goalie": probable}])]
    km = {"paf": [kambi.KambiMatch(event_id=5, offering="paf", home="Boston Bruins", away="Toronto Maple Leafs", start=start)]}
    # Priser satta så att hemmalaget och Över får ~5 % edge mot modellen (en PASS-kandidat per dimension).
    from src.models.nhl_model import LIVE_PARAMS
    f = fit(recs, now, LIVE_PARAMS)
    gk = [(99, 1.0)] if goalie_name else None      # fetch_goalies nedan kopplar namnet till id 99
    d = f.distribution("BOS", "TOR", gk or f.goalie_mix("BOS"), gk or f.goalie_mix("TOR"))
    p_h, p_o = d.h2h("a")[0], d.total("over", 5.5)[0]
    o = lambda p: int(round(1.05 / p * 1000))
    other = lambda p: int(round(1000 / max(1.06 - 1 / (1.05 / p), 0.05)))
    offers = [
        {"criterion": {"englishLabel": "Moneyline - Including Overtime and Penalty Shootout"}, "tags": [], "outcomes": [
            {"participant": "Boston Bruins", "type": "OT_ONE", "odds": o(p_h), "status": "OPEN"},
            {"participant": "Toronto Maple Leafs", "type": "OT_TWO", "odds": other(p_h), "status": "OPEN"}]},
        {"criterion": {"englishLabel": "Total Goals - Including Overtime and Penalty Shootout"}, "tags": ["MAIN_LINE"],
         "outcomes": [{"type": "OT_OVER", "odds": o(p_o), "line": 5500, "status": "OPEN"},
                      {"type": "OT_UNDER", "odds": other(p_o), "line": 5500, "status": "OPEN"}]}]
    monkeypatch.setattr(kambi, "_fetch_betoffers", lambda offering, eid, fetch: offers)
    monkeypatch.setattr(nhl_api, "fetch_goalies", lambda abbr, fetch=None: [{"id": 99, "name": "Jeremy Swayman"}])
    return db, now, up, km


def test_live_nhl_is_shadow_only_and_snapshots_main_lines(tmp_path, monkeypatch):
    db, now, up, km = _setup_live(tmp_path, monkeypatch, goalie_name="Jeremy Swayman")
    counts = app.mode_live_nhl(db, 10000.0, now=now, fetch_upcoming=lambda *a, **k: up,
                               fetch_kambi=lambda s: km, refresh_history=False)
    assert counts["analyzed"] == 1 and counts["suggested"] == 0 and counts["goalie_unknown"] == 0
    rows = db.get_recent_analyzed_matches(sport="nhl", limit=50)
    assert rows and all(r["is_shadow"] for r in rows)
    assert {r["shadow_reason"] for r in rows} == {"unvalidated"}
    snaps = db.get_line_snapshots(sport="nhl")
    assert {(s["market"], s["pick"]) for s in snaps} == {("h2h", "Boston Bruins"), ("totals", "Over")}
    kf = json.loads(rows[0]["key_factors_json"])
    assert any("Målvakt Jeremy Swayman" in k for k in kf)
    build_site(db, tmp_path / "site", now=now, web_src=tmp_path / "none", fetch=lambda u: {"events": []})
    d = json.loads((tmp_path / "site" / "nhl" / "data.json").read_text(encoding="utf-8"))
    assert d["shadow"] and not d["bets"]


def test_live_nhl_unknown_goalie_is_questionable(tmp_path, monkeypatch):
    db, now, up, km = _setup_live(tmp_path, monkeypatch, goalie_name=None)
    monkeypatch.setattr(app, "NHL_LIVE_MARKETS", {"h2h", "spreads", "totals"})   # även "bevisade" marknader spärras
    counts = app.mode_live_nhl(db, 10000.0, now=now, fetch_upcoming=lambda *a, **k: up,
                               fetch_kambi=lambda s: km, refresh_history=False)
    assert counts["goalie_unknown"] == 1 and counts["suggested"] == 0
    rows = db.get_recent_analyzed_matches(sport="nhl", limit=50)
    assert rows and {r["shadow_reason"] for r in rows} == {"questionable"}
    assert any("ingen trolig startmålvakt" in f for r in rows for f in json.loads(r["risk_flags_json"]))


def test_live_nhl_without_history_reports_it(tmp_path):
    db = DatabaseManager(tmp_path / "empty.db")
    counts = app.mode_live_nhl(db, 10000.0, now=datetime(2026, 12, 1, tzinfo=timezone.utc), refresh_history=False)
    assert counts.get("skipped_no_history") == 1
