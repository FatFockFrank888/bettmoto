"""Offline-tester för FAS 2 (syntetisk data, inga nätverksanrop)."""
from __future__ import annotations

import random
import sqlite3
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from src.data_fetchers import tennis_biometrics_loader as loader
from src.database.db_manager import DatabaseManager
from src.utils.entity_resolver import NBA_TEAMS, normalize_name, resolve_nba_team, resolve_tennis_player

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


# ------------------------------------------------------------ entity_resolver
def test_normalize_name_strips_accents():
    assert normalize_name("Novak Đoković") == "novak dokovic"
    assert normalize_name("  Iga   Świątek ") == "iga swiatek"


def test_resolve_tennis_player_fuzzy_and_reject():
    idx = {normalize_name("Carlos Alcaraz"): "ATP_1", normalize_name("Jannik Sinner"): "ATP_2"}
    assert resolve_tennis_player("Alcaraz Carlos", idx) == ("ATP_1", 100.0) or resolve_tennis_player("Alcaraz Carlos", idx)[0] == "ATP_1"
    assert resolve_tennis_player("Jannik Siner", idx)[0] == "ATP_2"
    assert resolve_tennis_player("Rafael Nadal", idx) is None


def test_nba_has_30_unique_teams_and_resolves_aliases():
    assert len(NBA_TEAMS) == 30
    assert resolve_nba_team("LA Clippers") == "LAC"
    assert resolve_nba_team("Los Angeles Lakers") == "LAL"
    assert resolve_nba_team("GS") == "GSW"
    assert resolve_nba_team("Philadelphia 76ers") == "PHI"
    assert resolve_nba_team("Portland Trail Blazers") == "POR"
    assert resolve_nba_team("Mars Rovers") is None
    for t in NBA_TEAMS:
        assert resolve_nba_team(t.full_name) == t.abbr


# ----------------------------------------------------------------- db_manager
@pytest.fixture()
def db(tmp_path):
    return DatabaseManager(tmp_path / "t.db")


def test_schema_tables_exist(db):
    with db.connect() as c:
        names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"tennis_players", "odds_cache", "analyzed_matches"} <= names


def test_upsert_player_keeps_nulls(db):
    db.upsert_tennis_players([{"player_id": "ATP_1", "tour": "ATP", "full_name": "A B", "normalized_name": "a b"}])
    p = db.get_tennis_players("ATP")[0]
    assert p["hand"] == "U" and p["spw_pct"] is None and p["minutes_played_7d"] is None
    db.upsert_tennis_players([{"player_id": "ATP_1", "tour": "ATP", "full_name": "A B", "normalized_name": "a b", "elo_overall": 1600.0}])
    assert len(db.get_tennis_players()) == 1 and db.get_tennis_players()[0]["elo_overall"] == 1600.0


def test_init_schema_migrates_existing_db_missing_new_columns(tmp_path):
    """Simulerar en databasfil skapad FÖRE last_match_*-kolumnerna fanns (t.ex. en GitHub Actions-
    cachad data/betting_engine.db). DatabaseManager ska migrera den med ALTER TABLE, inte krascha."""
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE tennis_players ("
        "player_id TEXT PRIMARY KEY, tour TEXT NOT NULL, full_name TEXT NOT NULL, "
        "normalized_name TEXT NOT NULL, hand TEXT NOT NULL DEFAULT 'U', height_cm REAL, "
        "elo_overall REAL, elo_hard REAL, elo_clay REAL, elo_grass REAL, spw_pct REAL, rpw_pct REAL, "
        "overall_win_pct REAL, win_vs_lefty_pct REAL, win_vs_tall_pct REAL, win_vs_short_pct REAL, "
        "minutes_played_7d REAL, matches_played_7d INTEGER, espn_id TEXT, updated_at TEXT NOT NULL)"
    )
    conn.commit()
    conn.close()
    old_db = DatabaseManager(db_path)  # init_schema körs i __init__ -> ska migrera utan fel
    old_db.upsert_tennis_players([{"player_id": "ATP_1", "tour": "ATP", "full_name": "A B",
                                   "normalized_name": "a b", "last_match_sets_played": 3}])
    p = old_db.get_tennis_players("ATP")[0]
    assert p["last_match_sets_played"] == 3 and p["last_match_date"] is None


def test_odds_cache_ttl(db):
    db.set_cached_odds("k", {"x": 1})
    assert db.get_cached_odds("k", 60) == {"x": 1}
    old = (datetime.now(timezone.utc) - timedelta(minutes=61)).isoformat()
    with db.connect() as c:
        c.execute("UPDATE odds_cache SET fetched_at=? WHERE cache_key='k'", (old,))
    assert db.get_cached_odds("k", 60) is None
    assert db.get_cached_odds("missing") is None


def test_analyzed_matches_dedupe_and_update(db):
    kw = dict(match_id="m1", sport="tennis", match_name="A v B", market="h2h", selection="A",
              odds=2.0, no_vig_prob=0.48, model_prob=0.55, edge_pct=10.0, stake_sek=200)
    assert db.insert_analyzed_match(**kw) is True
    assert db.insert_analyzed_match(**kw) is False
    assert db.update_match_result("m1", "h2h", "A", "WON", 200.0)
    assert db.get_matches_by_status("WON")[0]["profit_sek"] == 200.0


# ------------------------------------------------------------------ Elo
def test_elo_first_update_is_symmetric_half_k():
    s = loader.EloState()
    s.update("W", "L", "Hard")
    k = 250 / (5 ** 0.4)
    assert s.overall["W"] == pytest.approx(1500 + k * 0.5)
    assert s.overall["L"] == pytest.approx(1500 - k * 0.5)
    assert s.surface["hard"]["W"] == s.overall["W"]
    assert "L" not in s.surface["clay"]


def test_elo_unknown_surface_updates_only_overall():
    s = loader.EloState()
    s.update("W", "L", "Carpet")
    assert "W" in s.overall and all("W" not in d for d in s.surface.values())


# ------------------------------------------------------- syntetisk Sackmann
def make_matches(year: int, n: int = 400, seed: int = 0) -> pd.DataFrame:
    rng = random.Random(seed + year)
    ids = list(range(1, 13))
    hands = {i: ("L" if i in (3, 4) else "R") for i in ids}
    hts = {i: (195 if i in (5, 6) else 178 if i in (7, 8) else 185) for i in ids}
    rows = []
    for k in range(n):
        a, b = rng.sample(ids, 2)
        # spelare 1 är klart bäst
        p_a = 0.5 + (0.3 if a == 1 else -0.3 if b == 1 else 0.0)
        w, l = (a, b) if rng.random() < p_a else (b, a)
        d = datetime(year, 1, 1) + timedelta(days=(k * 360 // n))
        rows.append({
            "tourney_date": int(d.strftime("%Y%m%d")), "match_num": k, "surface": rng.choice(["Hard", "Clay", "Grass"]),
            "winner_id": w, "loser_id": l, "winner_hand": hands[w], "loser_hand": hands[l],
            "winner_ht": hts[w], "loser_ht": hts[l], "score": "6-4 6-4", "minutes": 90,
            "w_svpt": 80, "w_1stWon": 35, "w_2ndWon": 15, "l_svpt": 80, "l_1stWon": 28, "l_2ndWon": 10,
        })
    return pd.DataFrame(rows)


def players_csv() -> str:
    rows = [{"player_id": i, "name_first": f"First{i}", "name_last": f"Last{i}",
             "hand": "L" if i in (3, 4) else "R", "height": 195 if i in (5, 6) else 178 if i in (7, 8) else 185}
            for i in range(1, 13)]
    return pd.DataFrame(rows).to_csv(index=False)


def fake_text_fetch(url: str):
    if url.endswith("_players.csv"):
        return players_csv()
    for year in range(NOW.year - 4, NOW.year + 1):
        if url.endswith(f"_matches_{year}.csv"):
            if year == NOW.year:
                return None  # innevarande år saknas ofta -> ska hanteras
            return make_matches(year).to_csv(index=False)
    return None


def test_prepare_matches_drops_walkovers_and_requires_columns():
    m = make_matches(2025, 20)
    m.loc[0, "score"] = "W/O"
    prepared = loader.prepare_matches(m, "atp")
    assert len(prepared) == 19
    assert prepared["winner_pid"].iloc[0].startswith("ATP_")
    with pytest.raises(RuntimeError):
        loader.prepare_matches(m.drop(columns=["winner_id"]), "atp")


def test_stats_match_manual_calculation():
    m = loader.prepare_matches(make_matches(2025, 600), "atp")
    stats = loader.compute_player_stats(m)
    pid = "ATP_2"
    rows_w = m[m["winner_pid"] == pid]
    rows_l = m[m["loser_pid"] == pid]
    svpt = 80 * (len(rows_w) + len(rows_l))
    svwon = 50 * len(rows_w) + 38 * len(rows_l)
    assert stats.loc[pid, "spw_pct"] == pytest.approx(svwon / svpt)
    # RPW = andel av motståndarens servepoäng som spelaren vann
    opp_svpt = 80 * (len(rows_w) + len(rows_l))
    opp_won = 38 * len(rows_w) + 50 * len(rows_l)
    assert stats.loc[pid, "rpw_pct"] == pytest.approx((opp_svpt - opp_won) / opp_svpt)
    assert stats.loc[pid, "overall_win_pct"] == pytest.approx(len(rows_w) / (len(rows_w) + len(rows_l)))


def test_small_sample_gives_none():
    m = loader.prepare_matches(make_matches(2025, 12), "atp")
    stats = loader.compute_player_stats(m)
    assert stats["spw_pct"].isna().all()  # < 500 servepoäng
    assert stats["win_vs_lefty_pct"].isna().all()


def test_best_player_gets_highest_elo_and_biometric_split():
    m = loader.prepare_matches(pd.concat([make_matches(y, 400) for y in (2024, 2025)]), "atp")
    state = loader.build_elo(m)
    assert max(state.overall, key=state.overall.get) == "ATP_1"
    stats = loader.compute_player_stats(m)
    assert stats.loc["ATP_1", "win_vs_lefty_pct"] > 0.6
    assert 0.0 <= stats.loc["ATP_2", "win_vs_tall_pct"] <= 1.0


# ---------------------------------------------------------------------- ESPN
def comp(cid, w, l, dt, desc="Final", completed=True, linescores=None):
    competitors = [{"id": "10", "winner": True, "athlete": {"displayName": w}},
                   {"id": "20", "winner": False, "athlete": {"displayName": l}}]
    if linescores is not None:
        competitors[0]["linescores"], competitors[1]["linescores"] = linescores
    return {"id": cid, "startDate": dt.strftime("%Y-%m-%dT%H:%MZ"),
            "status": {"type": {"completed": completed, "description": desc}},
            "competitors": competitors}


def test_parse_espn_competition_rules():
    assert loader.parse_espn_competition(comp("1", "A", "B", NOW))["winner"] == "A"
    assert loader.parse_espn_competition(comp("1", "A", "B", NOW, desc="Retired"))["loser"] == "B"
    assert loader.parse_espn_competition(comp("1", "A", "B", NOW, desc="Walkover")) is None
    assert loader.parse_espn_competition(comp("1", "A", "B", NOW, completed=False)) is None


def test_parse_espn_competition_sets_and_games_proxy():
    # ingen linescores-data -> proxy okänd, aldrig gissad
    r = loader.parse_espn_competition(comp("1", "A", "B", NOW))
    assert r["sets_played"] is None and r["total_games"] is None
    # 3-set match: 6-4, 3-6, 7-6 -> 6+4+3+6+7+6 = 32 games över 3 set
    ls = ([{"value": 6.0}, {"value": 3.0}, {"value": 7.0}],
          [{"value": 4.0}, {"value": 6.0}, {"value": 6.0}])
    r2 = loader.parse_espn_competition(comp("2", "A", "B", NOW, linescores=ls))
    assert r2["sets_played"] == 3 and r2["total_games"] == 32
    # retirement efter ofullständigt set (ingen "value") -> sets kända, games okänt
    ls_ret = ([{"value": 6.0}, {"value": None}], [{"value": 2.0}, {"value": 3.0}])
    r3 = loader.parse_espn_competition(comp("3", "A", "B", NOW, desc="Retired", linescores=ls_ret))
    assert r3["sets_played"] == 2 and r3["total_games"] is None


def test_match_sets_and_games_never_crashes_on_malformed_data():
    # strängvärde "6.0" (ej heltalssträng) ska inte krascha med ValueError på int()
    ls_str = ([{"value": "6.0"}, {"value": "4"}], [{"value": "3.0"}, {"value": "6"}])
    r = loader.parse_espn_competition(comp("1", "A", "B", NOW, linescores=ls_str))
    assert r["sets_played"] == 2 and r["total_games"] == 19
    # ett linescores-element som är None (inte en dict) ska inte krascha med AttributeError
    ls_none = ([{"value": 6.0}, None], [{"value": 4.0}, {"value": 6.0}])
    r2 = loader.parse_espn_competition(comp("2", "A", "B", NOW, linescores=ls_none))
    assert r2["sets_played"] == 2 and r2["total_games"] is None
    # competitors som inte är en lista med två element ska ge (None, None), inte krascha
    assert loader._match_sets_and_games([{"linescores": []}]) == (None, None)
    assert loader._match_sets_and_games(None) == (None, None)


def test_apply_espn_results_updates_elo_dedupes_and_counts_7d():
    state = loader.EloState()
    idx = {"first1 last1": "ATP_1", "first2 last2": "ATP_2", "first3 last3": "ATP_3"}
    res = [
        {"date": NOW - timedelta(days=2), "winner": "First1 Last1", "winner_espn_id": "10",
         "loser": "First2 Last2", "loser_espn_id": "20", "sets_played": 3, "total_games": 30},
        {"date": NOW - timedelta(days=20), "winner": "First3 Last3", "winner_espn_id": "30",
         "loser": "First2 Last2", "loser_espn_id": "20", "sets_played": 2, "total_games": 13},  # Sackmann-dubblett
        {"date": NOW - timedelta(days=1), "winner": "Okänd Spelare", "winner_espn_id": "99",
         "loser": "First1 Last1", "loser_espn_id": "10", "sets_played": 2, "total_games": 12},  # omatchad
    ]
    sack = {("ATP_3", "ATP_2", (NOW - timedelta(days=23)).date())}
    applied, p7, ids, unmatched, last_match = loader.apply_espn_results(res, state, idx, sack, NOW)
    assert applied == 1 and state.overall["ATP_1"] > 1500 and "ATP_3" not in state.overall
    assert p7 == {"ATP_1": 1, "ATP_2": 1}
    assert unmatched == ["Okänd Spelare"] and ids["ATP_1"] == "10"
    # senaste matchen för ATP_1 är dagen innan (omatchad motståndare, men ATP_1 själv löst) -> sets/games därifrån
    assert last_match["ATP_1"]["date"] == NOW - timedelta(days=1)
    assert last_match["ATP_1"]["sets_played"] == 2 and last_match["ATP_1"]["total_games"] == 12
    # ATP_2:s senaste är 2 dagar sedan (den äldre Sackmann-dubbletten ignoreras inte här, bara för Elo)
    assert last_match["ATP_2"]["date"] == NOW - timedelta(days=2)
    assert last_match["ATP_2"]["sets_played"] == 3 and last_match["ATP_2"]["total_games"] == 30


def test_fetch_espn_results_parses_groupings():
    payload = {"events": [{"groupings": [
        {"grouping": {"slug": "mens-singles"}, "competitions": [comp("1", "A", "B", NOW)]},
        {"grouping": {"slug": "mens-doubles"}, "competitions": [comp("2", "C", "D", NOW)]},
    ]}]}
    out = loader.fetch_espn_results("atp", lambda url: payload, NOW, days=1, pause=0)
    assert len(out) == 1 and out[0]["winner"] == "A"
    assert loader.fetch_espn_results("atp", lambda url: None, NOW, days=1, pause=0) is None


# ------------------------------------------------------------- end-to-end
def test_end_to_end_run_update(tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "RAW_DIR", tmp_path / "raw")
    db = DatabaseManager(tmp_path / "e2e.db")
    ls = ([{"value": 6.0}, {"value": 6.0}], [{"value": 4.0}, {"value": 3.0}])  # 6-4 6-3 till vinnaren
    espn_payload = {"events": [{"groupings": [{"grouping": {"slug": "mens-singles"},
                    "competitions": [comp("1", "First1 Last1", "First2 Last2", NOW - timedelta(days=1),
                                          linescores=ls)]}]}]}
    n = loader.run_update(db, tours=("atp",), fetch_text=fake_text_fetch,
                           fetch_json=lambda u: espn_payload, now=NOW)
    assert n == 12
    players = {p["player_id"]: p for p in db.get_tennis_players("ATP")}
    assert players["ATP_3"]["hand"] == "L" and players["ATP_5"]["height_cm"] == 195
    assert players["ATP_1"]["matches_played_7d"] == 1 and players["ATP_1"]["espn_id"] == "10"
    assert players["ATP_1"]["minutes_played_7d"] is None      # Sackmann når inte nutid -> NULL, aldrig gissat
    assert players["ATP_1"]["last_match_date"] == (NOW - timedelta(days=1)).isoformat()
    assert players["ATP_1"]["last_match_sets_played"] == 2 and players["ATP_1"]["last_match_total_games"] == 19
    assert players["ATP_2"]["last_match_sets_played"] == 2 and players["ATP_2"]["last_match_total_games"] == 19
    assert players["ATP_3"]["last_match_date"] is None  # ingen ESPN-match i detta test
    assert players["ATP_1"]["elo_overall"] == max(p["elo_overall"] for p in players.values())
    assert players["ATP_1"]["elo_hard"] is not None
    assert len(db.get_name_index("ATP")) == 12


def test_run_update_aborts_without_data(tmp_path, monkeypatch):
    # RAW_DIR måste isoleras till tmp_path - annars kan en tidigare RIKTIG körning (som lämnat
    # kvar cachade CSV:er i projektets data/raw/) få detta test att hitta en cachad fallback och
    # tyst sluta testa det den påstår sig testa (hänt på riktigt, se Fas 5-anteckningar).
    monkeypatch.setattr(loader, "RAW_DIR", tmp_path / "raw")
    db = DatabaseManager(tmp_path / "x.db")
    with pytest.raises(RuntimeError):
        loader.run_update(db, tours=("atp",), fetch_text=lambda u: None, fetch_json=None)
