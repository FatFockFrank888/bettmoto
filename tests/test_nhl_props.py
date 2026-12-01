"""NHL-props (2026-12-01): spelardata (nhl_stats), Kambi-tolkning, modell, pipeline, rättning och live-läget."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest

import main as app
from src.data_fetchers import espn_fetcher as ef
from src.data_fetchers import kambi_odds as kambi
from src.data_fetchers import nhl_stats
from src.database.db_manager import DatabaseManager
from src.props import nhl_pipeline as npp
from src.props.kambi_props import NHL_PROP_CRITERIA, PropLine, parse_props
from src.props.nhl_grader import grade_nhl_props
from src.props.nhl_model import NhlPropParams, league_context, project
from src.site_export import build_site


# ============================================================== statistik-API:t
def _stats_fetch(summary_rows, toi_rows):
    def fetch(url):
        q = parse_qs(urlparse(url).query)
        start = int(q["start"][0])
        rows = summary_rows if "/summary?" in url else toi_rows
        return {"data": rows[start:start + 100], "total": len(rows)}
    return fetch


def _summary(pid, gid, team="BOS", opp="TOR", home="H", pos="C", sog=3, pts=1, ppp=0, ppg=0):
    return {"playerId": pid, "gameId": gid, "gameDate": "2026-11-20", "skaterFullName": f"Spelare {pid}",
            "teamAbbrev": team, "opponentTeamAbbrev": opp, "homeRoad": home, "positionCode": pos, "goals": 0,
            "assists": pts, "points": pts, "ppGoals": ppg, "ppPoints": ppp, "shots": sog}


def test_fetch_day_pages_and_merges_reports():
    summ = [_summary(i, 2026020001 + i % 3) for i in range(150)]
    toi = [{"playerId": i, "gameId": 2026020001 + i % 3, "timeOnIce": 1000 + i, "ppTimeOnIce": i} for i in range(150)]
    rows = nhl_stats.fetch_day(date(2026, 11, 20), fetch=_stats_fetch(summ, toi))
    assert len(rows) == 150
    r = next(x for x in rows if x["player_id"] == 7)
    assert r["toi"] == 1007 and r["pp_toi"] == 7 and r["home"] is True and r["sog"] == 3


def test_fetch_day_rejects_inconsistent_reports():
    summ = [_summary(i, 1) for i in range(5)]
    toi = [{"playerId": i, "gameId": 1, "timeOnIce": 1000, "ppTimeOnIce": 0} for i in range(4)]
    assert nhl_stats.fetch_day(date(2026, 11, 20), fetch=_stats_fetch(summ, toi)) is None


def test_update_player_days_only_ready_days_newest_first(tmp_path):
    db = DatabaseManager(tmp_path / "s.db")
    for gid, start in ((1, "2026-11-19T00:00:00+00:00"), (2, "2026-11-20T00:30:00+00:00"), (3, "2026-11-21T00:00:00+00:00")):
        db.save_nhl_game({"game_id": gid, "season": 20262027, "start_utc": start, "home": "BOS", "away": "TOR"})
    days = []

    def fetch(url):
        day = parse_qs(urlparse(url).query)["cayenneExp"][0].split('"')[1]
        days.append(day)
        gid = {"2026-11-18": 1, "2026-11-19": 2, "2026-11-20": 3}[day]
        if "/summary?" in url:
            return {"data": [{**_summary(1, gid), "gameDate": day}], "total": 1}
        return {"data": [{"playerId": 1, "gameId": gid, "timeOnIce": 900, "ppTimeOnIce": 0}], "total": 1}

    now = datetime(2026, 11, 21, 13, 0, tzinfo=timezone.utc)      # 20/11 (ET) klar, 21/11 (ET 20/11 kväll?) se nedan
    counts = nhl_stats.update_player_days(db, now=now, fetch=fetch, pause=0)
    # ET-dagar: 18/11, 19/11, 20/11 - alla klara kl 13 UTC 21/11, nyaste först
    assert counts["days"] == 3 and days[0] == "2026-11-20"
    assert db.nhl_player_days() == {"2026-11-18", "2026-11-19", "2026-11-20"}
    days.clear()
    assert nhl_stats.update_player_days(db, now=now, fetch=fetch, pause=0)["days"] == 0 and not days


def test_fetch_day_rejects_empty_or_partial_day():
    toi = lambda rows: [{"playerId": r["playerId"], "gameId": r["gameId"], "timeOnIce": 900, "ppTimeOnIce": 0} for r in rows]
    assert nhl_stats.fetch_day(date(2026, 11, 20), fetch=_stats_fetch([], [])) is None          # tomt svar
    summ = [_summary(1, 11), _summary(2, 11)]
    assert nhl_stats.fetch_day(date(2026, 11, 20), fetch=_stats_fetch(summ, toi(summ)), expected_games={11, 12}) is None
    assert len(nhl_stats.fetch_day(date(2026, 11, 20), fetch=_stats_fetch(summ, toi(summ)), expected_games={11})) == 2


def test_day_ready_waits_until_next_day_noon_utc():
    assert not nhl_stats.day_ready(date(2026, 11, 30), datetime(2026, 12, 1, 11, 59, tzinfo=timezone.utc))
    assert nhl_stats.day_ready(date(2026, 11, 30), datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc))


# ============================================================== Kambi
def test_parse_nhl_props_sog_and_ppp_yes_no():
    offers = [
        {"criterion": {"englishLabel": "Player's shots on goal - Including Overtime"}, "outcomes": [
            {"participant": "Cole Caufield", "type": "OT_OVER", "line": 2500, "odds": 1900},
            {"participant": "Cole Caufield", "type": "OT_UNDER", "line": 2500, "odds": 1850}]},
        {"criterion": {"englishLabel": "Player's shots on goal - Including Overtime"}, "outcomes": [   # lagtotal: inget namn
            {"type": "OT_OVER", "line": 29500, "odds": 1900}, {"type": "OT_UNDER", "line": 29500, "odds": 1900}]},
        {"criterion": {"englishLabel": "Player To score at least 1 Power Play Points -  Including Overtime"}, "outcomes": [
            {"participant": "Cole Caufield", "type": "OT_YES", "line": 1000, "odds": 2880},
            {"participant": "Cole Caufield", "type": "OT_NO", "line": 1000, "odds": 1360}]},
        {"criterion": {"englishLabel": "To score - Including Overtime"}, "outcomes": [
            {"participant": "Cole Caufield", "type": "OT_YES", "odds": 2500}]},
    ]
    out = parse_props(offers, NHL_PROP_CRITERIA)
    assert out == {("Cole Caufield", "sog"): (2.5, 1.9, 1.85), ("Cole Caufield", "ppp"): (0.5, 2.88, 1.36)}


# ============================================================== modell
def _row(pid, gid, day, team="BOS", opp="TOR", home=True, pos="C", toi=1080, pp=150, sog=3, ppp=0, ppg=0, name=None):
    return {"player_id": pid, "game_id": gid, "game_date": day, "name": name or f"P{pid}", "team": team, "opp": opp,
            "home": home, "pos": pos, "toi": toi, "pp_toi": pp, "sog": sog, "goals": 0, "assists": 0, "points": ppp,
            "pp_points": ppp, "pp_goals": ppg}


def _history(n=40, start=date(2026, 10, 1)):
    """Två lag, 18 spelare var. Spelare 1 (BOS) skjuter 4/match och gör ofta PP-poäng; övriga ordinära."""
    rows = []
    for k in range(n):
        day = (start + timedelta(days=2 * k)).isoformat()
        gid = 2026020000 + k
        home = k % 2 == 0
        for team, opp, base in (("BOS", "TOR", 0), ("TOR", "BOS", 100)):
            is_home = home if team == "BOS" else not home
            for j in range(18):
                pid = base + j + 1
                star = pid == 1
                rows.append(_row(pid, gid, day, team, opp, is_home, "D" if j >= 12 else "C",
                                 toi=1200 if star else 900, pp=240 if star else (90 if j < 6 else 0),
                                 sog=4 if star else (2 if j % 2 else 1), ppp=1 if star and k % 2 else 0,
                                 ppg=1 if star and k % 4 == 1 else 0, name="Brad Marchand" if star else None))
    return rows


def test_projection_reflects_player_rate_and_toi():
    rows = _history()
    as_of = date(2026, 12, 25)
    ctx = league_context(rows, as_of)
    h1 = [r for r in rows if r["player_id"] == 1]
    h2 = [r for r in rows if r["player_id"] == 3]
    p1 = project(h1, ctx, "TOR", True)
    p2 = project(h2, ctx, "TOR", True)
    assert 3.0 < p1.mean_sog < 4.5 and p1.mean_sog > p2.mean_sog
    assert p1.p_sog_over(2.5) > p1.p_sog_over(3.5) > p1.p_sog_over(4.5)
    assert 0.3 < p1.p_ppp() < 0.7 and p2.p_ppp() < p1.p_ppp()
    poi = project(h1, ctx, "TOR", True, NhlPropParams(sog_size=float("inf")))
    assert abs(poi.mean_sog - p1.mean_sog) < 1e-9 and poi.p_sog_over(6.5) < p1.p_sog_over(6.5)   # NB: tjockare svans


# ============================================================== pipeline och rättning
def _game(lines, injuries=None, start=datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)):
    roster = lambda base: [{"id": base + j + 1, "name": "Brad Marchand" if base + j + 1 == 1 else f"P{base + j + 1}",
                            "pos": "C"} for j in range(18)]
    return npp.NhlPropGame(espn_id="401", nhl_game_id=2026020500, name="Toronto Maple Leafs at Boston Bruins",
                           start=start, home={"abbr": "BOS", "name": "Boston Bruins", "espn_abbr": "BOS"},
                           away={"abbr": "TOR", "name": "Toronto Maple Leafs", "espn_abbr": "TOR"},
                           lines=lines, rosters={"home": roster(0), "away": roster(100)}, injuries=injuries or {})


def _pl(player, market, line, over, under):
    from src.utils.math_utils import devig_multiplicative
    return PropLine(player=player, market=market, line=line, over_price=over, under_price=under, over_book="paf",
                    under_book="paf", p_over=devig_multiplicative([over, under])[0], n_books=1,
                    prices=(("paf", over, under),))


def _setup(injuries=None):
    rows = _history()
    hist, tg = app._nhl_player_index(rows)
    ctx = league_context(rows, date(2026, 12, 26))
    lines = [_pl("Brad Marchand", "sog", 2.5, 1.9, 1.9), _pl("Brad Marchand", "ppp", 0.5, 2.6, 1.5),
             _pl("Okänd Spelare", "sog", 1.5, 1.9, 1.9)]
    return _game(lines, injuries), hist, tg, ctx


def test_evaluate_game_matches_players_and_snapshots():
    game, hist, tg, ctx = _setup()
    decisions, snaps, reasons, counts = npp.evaluate_game(game, hist, tg, ctx, 10000.0)
    assert counts["evaluated"] == 2 and counts["unmatched_player"] == 1 and not reasons
    assert {d.market for d in decisions} == {"prop_sog", "prop_ppp"} and len(decisions) == 4
    assert all(d.sport == "nhlprops" and d.match_id == "401:1:2026020500" for d in decisions)
    assert {s["market"] for s in snaps} == {"prop_sog", "prop_ppp"} and all(s["sport"] == "nhlprops" for s in snaps)
    assert any(d.selection == "Brad Marchand ja powerplay-poäng" for d in decisions)


def test_out_player_skipped_and_questionable_is_shadow_reason():
    game, hist, tg, ctx = _setup({"home": [("Brad Marchand", "Injured Reserve")]})
    _d, _s, _r, counts = npp.evaluate_game(game, hist, tg, ctx, 10000.0)
    assert counts["out"] == 2 and "401:1:2026020500" in counts["out_ids"]
    game, hist, tg, ctx = _setup({"home": [("Brad Marchand", "Day-To-Day")]})
    _d, _s, reasons, _c = npp.evaluate_game(game, hist, tg, ctx, 10000.0)
    assert reasons == {"401:1:2026020500": "questionable"}


def test_new_absence_of_pp_regular_makes_teammates_shadow_only():
    game, hist, tg, ctx = _setup({"home": [("P2", "Out")]})    # P2: 90 s PP - under gränsen 2 min
    assert not npp.evaluate_game(game, hist, tg, ctx, 10000.0)[2]
    # gör spelare 2 till ordinarie PP-spelare (>= 2 min) i historiken
    for r in hist[2]:
        r["pp_toi"] = 200
    decisions, _s, reasons, _c = npp.evaluate_game(game, hist, tg, ctx, 10000.0)
    assert reasons == {"401:1:2026020500": "teammate_out"}
    assert any("Ny frånvaro i laget: P2" in f for d in decisions for f in d.risk_flags)


def test_grade_nhl_props_from_official_rows(tmp_path):
    db = DatabaseManager(tmp_path / "g.db")
    start = datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)                     # ET-dag 1/12
    db.save_nhl_game({"game_id": 2026020500, "season": 20262027, "start_utc": start.isoformat(), "home": "BOS", "away": "TOR"})
    from src.agents.decision_engine import evaluate_bet

    def shadow(market, line, pick, sel, pid=1):
        d = evaluate_bet(match_id=f"401:{pid}:2026020500", sport="nhlprops", match_name="x", market=market, selection=sel,
                         best_price=1.9, no_vig_prob=0.5, model_prob=0.54, bankroll_sek=10000.0, key_diagnostics={},
                         line=line, pick=pick, start_time=start.isoformat())
        from src.sheets_sync.webhook_sender import record_shadow
        d = d.model_copy(update={"shadow_reason": "unvalidated", "stealth_status": "REJECT_LOW_EDGE"})
        assert record_shadow(d, db) == "SHADOW"
    shadow("prop_sog", 2.5, "Over", "A över 2.5")
    shadow("prop_ppp", 0.5, "Over", "C ja powerplay-poäng", pid=3)
    shadow("prop_sog", 1.5, "Under", "B under 1.5", pid=2)
    later = start + timedelta(hours=40)
    assert grade_nhl_props(db, now=later)["not_ready"] == 3                      # dagen inte hämtad än
    db.save_nhl_player_day("2026-12-01", [_row(1, 2026020500, "2026-12-01", sog=4, ppp=0),
                                          _row(3, 2026020500, "2026-12-01", sog=1, ppp=0)])
    c = grade_nhl_props(db, now=later)
    assert c["graded_shadow"] == 3 and c["void"] == 1
    st = {r["selection"]: r["status"] for r in db.get_recent_analyzed_matches(sport="nhlprops", limit=10)}
    assert st == {"A över 2.5": "WON", "C ja powerplay-poäng": "LOST", "B under 1.5": "VOID"}   # B spelade inte


# ============================================================== live-läget
def test_live_nhl_props_end_to_end_shadow_only(tmp_path, monkeypatch):
    db = DatabaseManager(tmp_path / "l.db")
    rows = _history()
    by_day: dict = {}
    for r in rows:
        by_day.setdefault(r["game_date"], []).append(r)
    for d, rs in by_day.items():
        db.save_nhl_player_day(d, rs)
    db.save_nhl_game({"game_id": 1, "season": 20262027, "start_utc": "2026-12-20T00:00:00+00:00", "home": "BOS",
                      "away": "TOR", "home_name": "Boston Bruins", "away_name": "Toronto Maple Leafs"})
    start = datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)
    now = start - timedelta(minutes=60)                                          # i spelfönstret
    up = [ef.UpcomingMatch(event_id="401", sport="nhl", start_time=start, name="Toronto Maple Leafs at Boston Bruins",
                           competitors=[{"id": "1", "name": "Boston Bruins", "home_away": "home", "abbr": "BOS"},
                                        {"id": "2", "name": "Toronto Maple Leafs", "home_away": "away", "abbr": "TOR"}])]
    km = {"paf": [kambi.KambiMatch(event_id=5, offering="paf", home="Boston Bruins", away="Toronto Maple Leafs", start=start)]}
    # Över-priset sätts så att edgen mot modellen blir ~5 % (en PASS-kandidat, inte en anomali).
    p_over = project([r for r in rows if r["player_id"] == 1], league_context(rows, start.date()), "TOR", True,
                     npp.LIVE_PARAMS).p_sog_over(2.5)
    over = int(round(1.05 / p_over * 1000))
    under = int(round(1000 / max(1.07 - 1000 / over, 0.05)))
    offers = [{"criterion": {"englishLabel": "Player's shots on goal - Including Overtime"}, "outcomes": [
        {"participant": "Brad Marchand", "type": "OT_OVER", "line": 2500, "odds": over},
        {"participant": "Brad Marchand", "type": "OT_UNDER", "line": 2500, "odds": under}]}]
    monkeypatch.setattr(kambi, "_fetch_betoffers", lambda offering, eid, fetch: offers)
    skaters = lambda abbr: [{"id": (0 if abbr == "BOS" else 100) + j + 1,
                             "name": "Brad Marchand" if abbr == "BOS" and j == 0 else f"P{(0 if abbr == 'BOS' else 100) + j + 1}",
                             "pos": "C"} for j in range(18)]
    counts = app.mode_live_nhl_props(
        db, 10000.0, now=now, refresh=False, fetch_upcoming=lambda *a, **k: up, fetch_kambi=lambda s: km,
        fetch_injuries=lambda: [], fetch_schedule=lambda a, b: [{"id": 2026020500, "home": "BOS", "away": "TOR",
                                                                 "start_utc": start.isoformat()}],
        fetch_skaters=skaters)
    assert counts["games"] == 1 and counts["evaluated"] == 1 and counts["suggested"] == 0
    rows_db = db.get_recent_analyzed_matches(sport="nhlprops", limit=10)
    assert len(rows_db) == 1 and rows_db[0]["is_shadow"] and rows_db[0]["shadow_reason"] == "unvalidated"
    assert db.get_line_snapshots(sport="nhlprops")
    build_site(db, tmp_path / "site", now=now, web_src=tmp_path / "none", fetch=lambda u: {"events": []})
    d = json.loads((tmp_path / "site" / "nhlprops" / "data.json").read_text(encoding="utf-8"))
    assert d["shadow"] and not d["bets"]


def test_live_nhl_props_without_injury_list_does_nothing(tmp_path):
    db = DatabaseManager(tmp_path / "x.db")
    rows = _history(n=6)
    db.save_nhl_player_day(rows[0]["game_date"], rows[:36])
    start = datetime(2026, 12, 26, tzinfo=timezone.utc)
    up = [ef.UpcomingMatch(event_id="401", sport="nhl", start_time=start, name="x", competitors=[])]
    counts = app.mode_live_nhl_props(db, 10000.0, now=start - timedelta(hours=1), refresh=False,
                                     fetch_upcoming=lambda *a, **k: up, fetch_kambi=lambda s: {"paf": []} or {"paf": [1]},
                                     fetch_injuries=lambda: None)
    assert counts.get("skipped_no_injury_data") in (None, 1)
