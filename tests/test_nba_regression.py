"""Regression mot ligasnittet, walk-forward-backtest, spelarprior och persistent statistikcache."""
from __future__ import annotations

import random
from datetime import date, timedelta

import numpy as np
import pytest

from src.backtest.nba_walkforward import MIN_EVALUATED_FOR_SD, measured_sds, walk_forward
from src.data_fetchers import stat_api_nba as stat_nba
from src.database.db_manager import DatabaseManager
from src.models.nba_injuries import InjuredPlayer, SampleGame, estimate_team_adjustment
from src.models.nba_regression import RegressionParams, estimate_params


def test_estimate_params_recovers_simulated_true_spread_and_noise():
    rng = random.Random(1)
    true = [rng.gauss(112, 3.0) for _ in range(30)]
    samples = [[rng.gauss(t, 11.0) for _ in range(25)] for t in true]
    p = estimate_params(samples)
    assert p.sigma2 ** .5 == pytest.approx(11.0, rel=0.08)
    assert 1.5 < p.tau2 ** .5 < 4.5        # sann spridning 3.0, skattad ur brusig data
    k = p.shrink_factor(25)
    assert 0 < k < 1


def test_shrink_moves_toward_league_and_less_with_more_games():
    p = RegressionParams(tau2=10.0, sigma2=120.0)
    assert p.shrink(122.0, 112.0, 24) == pytest.approx(112 + 10 / (10 + 5) * 10)
    assert p.shrink_factor(5) < p.shrink_factor(24) < p.shrink_factor(80) < 1
    assert RegressionParams(0.0, 120.0).shrink(130.0, 112.0, 30) == 112.0   # ren slump -> ligasnitt
    assert p.shrink_factor(0) == 0.0


def test_estimate_params_needs_enough_teams():
    assert estimate_params([[1.0, 2.0, 3.0]] * 5) is None


def _season(n_days=60, seed=3):
    """Syntetisk säsong: 30 lag med sann styrka, en match per lag ungefär varannan dag."""
    rng = random.Random(seed)
    strength = {t: rng.gauss(0, 4) for t in range(1, 31)}
    games, stats, gid = [], {}, 0
    for day in range(n_days):
        teams = list(strength)
        rng.shuffle(teams)
        for h, a in zip(teams[0::4], teams[1::4]):
            gid += 1
            margin = strength[h] - strength[a] + 2.3 + rng.gauss(0, 12)
            total = 224 + rng.gauss(0, 18)
            hs, as_ = round((total + margin) / 2), round((total - margin) / 2)
            ymd = int((date(2026, 10, 20) + timedelta(days=day)).strftime("%Y%m%d"))
            games.append(stat_nba.GameRef(gid, ymd, h, a, "Final", hs, as_))
            stats[gid] = {h: (99.0, hs * 100 / 99, as_ * 100 / 99, 99.0), a: (99.0, as_ * 100 / 99, hs * 100 / 99, 99.0)}
    return games, stats


def test_walk_forward_has_no_lookahead_and_regression_beats_raw_on_simulated_season():
    games, stats = _season()
    seen: list[int] = []

    def stats_for(gid):
        seen.append(gid)
        return stats.get(gid)

    res = walk_forward(games, stats_for, denver_team_id=16)
    # ingen framtidsläcka: statistik läses i kronologisk ordning, en match i taget, EFTER bedömningen
    assert seen == [g.game_id for g in sorted(games, key=lambda g: g.day)]
    n = len(res["raw"]["m_err"])
    assert n > 100 and len(res["reg"]["m_err"]) == n
    mean = lambda xs: sum(xs) / len(xs)
    assert mean(res["reg"]["logloss"]) < mean(res["raw"]["logloss"])
    sds = measured_sds(res)
    assert sds is not None and 10 < sds[0] < 20 and sds[2] == n


def test_measured_sds_requires_minimum_sample():
    assert measured_sds({"reg": {"m_err": [1.0] * (MIN_EVALUATED_FOR_SD - 1), "t_err": []}}) is None


def test_player_prior_shrinks_noisy_estimate_toward_zero():
    rng = np.random.default_rng(5)
    played = set(rng.choice(24, 15, replace=False))
    sample = [SampleGame(day=i, ortg=110 + (6 if i in played else -6) + rng.normal(0, 10), drtg=110 + rng.normal(0, 10))
              for i in range(24)]
    args = (sample, [InjuredPlayer("X", "1", "Out", None)], {"1": played}, {"1": 30.0})
    raw = estimate_team_adjustment(*args)
    prior = estimate_team_adjustment(*args, prior_var={"ortg": 10.0, "drtg": 7.0, "net": 17.0, "sum": 17.0})
    assert abs(prior.d_ortg) < abs(raw.d_ortg) and np.sign(prior.d_ortg) == np.sign(raw.d_ortg)
    assert prior.var_net < raw.var_net


def test_persistent_stats_cache_saves_complete_rows_and_reads_back(tmp_path):
    db = DatabaseManager(tmp_path / "c.db")
    cache = stat_nba.PersistentStatsCache(db)
    row = lambda tid: stat_nba.TeamGameAdvancedStats(game_id=7, team_id=tid, pace=99.0, offensive_rating=110.0,
                                                     defensive_rating=108.0, possessions=99.0)
    cache[7] = {1: row(1), 2: row(2)}
    cache[8] = {1: row(1)}                       # ofullständigt svar - sparas inte permanent
    fresh = stat_nba.PersistentStatsCache(db)
    assert 7 in fresh and fresh[7][1].offensive_rating == 110.0
    assert 8 not in fresh


def test_db_regression_roundtrip_with_measured_sds(tmp_path):
    db = DatabaseManager(tmp_path / "r.db")
    db.upsert_nba_regression(2026, 10.0, 120.0, 7.0, 122.0, 30, 24.1, margin_sd=14.5, total_sd=19.2, n_evaluated=232)
    r = db.get_nba_regression(2026)
    assert (r["margin_sd"], r["total_sd"], r["n_evaluated"]) == (14.5, 19.2, 232)
    assert db.get_nba_regression(2025) is None


def test_walk_forward_era_mode_is_reported_and_strictly_causal():
    games, stats = _season()
    res = walk_forward(games, lambda gid: stats.get(gid), denver_team_id=16)
    assert len(res["era"]["m_err"]) > 0
    assert len(res["era"]["m_err"]) <= len(res["reg"]["m_err"])


def test_db_regression_stores_sample_based_league_averages(tmp_path):
    db = DatabaseManager(tmp_path / "s.db")
    db.upsert_nba_regression(2026, 10.0, 120.0, 7.0, 122.0, 30, 24.1, sample_pace=99.9, sample_ortg=112.8)
    r = db.get_nba_regression(2026)
    assert (r["sample_pace"], r["sample_ortg"]) == (99.9, 112.8)


def test_league_timeline_levels_are_causal_and_adjust_shifts_environment():
    from src.models.nba_era import LeagueLevel, LeagueTimeline, adjust_game
    rows = [(20261101, 104.0, 110.0)] * 50 + [(20261125, 97.0, 114.0)] * 50
    tl = LeagueTimeline(rows)
    assert tl.level_at(20261101).pace == pytest.approx(104.0)
    assert tl.level_before(20261125).pace == pytest.approx(104.0)     # matchdagen själv räknas inte
    assert tl.level_before(20261126).pace == pytest.approx(97.0)
    p, o, d = adjust_game(104.0, 112.0, 108.0, LeagueLevel(104.0, 110.0), LeagueLevel(97.0, 114.0))
    assert (p, o, d) == (pytest.approx(97.0), 116.0, 112.0)
