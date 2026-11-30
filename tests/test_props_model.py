"""Offline-tester för NBA-propsmodellen (src/props/nba_model.py) och walk-forward-hjälpen
(src/props/backtest.py). Bara syntetiska PlayerGame - inget nätverk."""
from __future__ import annotations

import json
import math
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from scipy.stats import nbinom

from src.props import backtest as B
from src.props import nba_model as M
from src.props.nba_stats import PlayerGame

T0 = datetime(2026, 1, 1, 0, 30, tzinfo=timezone.utc)


def _games(n: int, seed: int = 1, start: datetime = T0, step_days: int = 2, mins: float = 32.0,
           rates: tuple[float, float, float, float] = (0.6, 0.2, 0.15, 0.07), team: str = "1") -> list[PlayerGame]:
    rng = np.random.default_rng(seed)
    out = []
    for i in range(n):
        m = float(np.clip(rng.normal(mins, 4.0), 5, 48))
        pts, reb, ast, fg3 = (int(rng.poisson(r * m)) for r in rates)
        fg3 = min(fg3, pts // 3)
        out.append(PlayerGame(game_id=f"{seed}-{i}", date=start + timedelta(days=step_days * i),
                              season_type="regular season", team_id=team, opp_id=str(2 + i % 28),
                              home=i % 2 == 0, minutes=m, pts=pts, reb=reb, ast=ast, fg3m=fg3,
                              fgm=pts // 2, fga=pts, fg3a=fg3 * 3, ftm=0, fta=0, stl=1, blk=0, tov=2, pf=2))
    return out


def _ctx(as_of: datetime, **kw) -> M.PropContext:
    base = dict(as_of=as_of, home=True, team_id="1", opp_id="5", rest_days=1, position="G")
    base.update(kw)
    return M.PropContext(**base)


@pytest.fixture(scope="module")
def league() -> dict:
    return {f"p{i}": _games(40, seed=100 + i, mins=24 + i % 12) for i in range(25)}


@pytest.fixture(scope="module")
def priors(league) -> M.LeaguePriors:
    pri = M.build_league_priors(league, T0 + timedelta(days=70), {k: "G" for k in league})
    assert pri is not None
    return pri


# ------------------------------------------------------------------------- tidsspärr (läcka)


def test_future_games_are_ignored(priors):
    hist = _games(30, seed=7)
    as_of = hist[20].date
    proj_past = M.project_player(hist[:20], _ctx(as_of), priors)
    proj_all = M.project_player(hist, _ctx(as_of), priors)            # framtiden skickas med
    # Framtida matcher med absurda siffror får inte påverka något.
    absurd = hist[:20] + [replace(g, pts=200, reb=90, ast=80, fg3m=40, minutes=48.0) for g in hist[20:]]
    proj_absurd = M.project_player(absurd, _ctx(as_of), priors)
    for mk in M.MARKETS:
        for line in (0.5, 5.5, 20.5):
            assert proj_past.p_over(mk, line) == proj_all.p_over(mk, line) == proj_absurd.p_over(mk, line)


def test_game_at_exactly_as_of_is_excluded(priors):
    hist = _games(25, seed=8)
    as_of = hist[15].date
    a = M.project_player(hist[:15], _ctx(as_of), priors)
    b = M.project_player(hist[:15] + [replace(hist[15], pts=150)], _ctx(as_of), priors)
    assert a.p_over("pts", 20.5) == b.p_over("pts", 20.5)


def test_league_priors_ignore_games_on_or_after_as_of(league):
    as_of = T0 + timedelta(days=50)
    a = M.build_league_priors(league, as_of)
    poisoned = {k: [g if g.date < as_of else replace(g, pts=300, minutes=1.0) for g in v] for k, v in league.items()}
    b = M.build_league_priors(poisoned, as_of)
    assert a.rate_mean == b.rate_mean and a.rate_tau2 == b.rate_tau2
    assert a.minutes_sd == b.minutes_sd and a.short_rate == b.short_rate and a.dispersion == b.dispersion


def test_backtest_targets_use_only_earlier_games(league):
    players = {k: {"games": v, "position": "G", "team_id": "1"} for k, v in league.items()}
    targets = B.build_targets(players)
    assert targets
    for t in targets:
        hist = players[t.pid]["games"][:t.idx]
        assert all(g.date < t.ctx.as_of for g in hist)
        assert t.ctx.as_of == t.game.date
        assert B._day_start_utc(t.day) <= t.ctx.as_of     # priors byggs före speldagens början


# --------------------------------------------------------------------------- sannolikheter


def test_p_over_monotone_in_line(priors):
    proj = M.project_player(_games(40, seed=3), _ctx(T0 + timedelta(days=200)), priors)
    for mk in M.MARKETS:
        ps = [proj.p_over(mk, x + 0.5) for x in range(0, 120)]
        assert all(a >= b for a, b in zip(ps, ps[1:])), mk
        assert ps[0] > ps[-1]


def test_combo_markets_dominate_components(priors):
    proj = M.project_player(_games(40, seed=4), _ctx(T0 + timedelta(days=200)), priors)
    for x in np.arange(0.5, 90.5, 1.0):
        p = {mk: proj.p_over(mk, x) for mk in M.MARKETS}
        assert p["pra"] >= p["pts"] and p["pra"] >= p["pr"] and p["pra"] >= p["pa"] and p["pra"] >= p["ra"]
        assert p["pr"] >= max(p["pts"], p["reb"]) and p["pa"] >= max(p["pts"], p["ast"])
        assert p["ra"] >= max(p["reb"], p["ast"])
    # väntevärdena summeras exakt (lambda summeras drag för drag), spridningen växer
    assert proj.mean("pra") == pytest.approx(proj.mean("pts") + proj.mean("reb") + proj.mean("ast"), rel=1e-9)
    assert proj.sd("pra") > proj.sd("pts")


def test_combo_uses_measured_correlation(priors):
    """Positiv latent korrelation ger bredare pra-fördelning än noll korrelation (summan behandlas
    inte som oberoende)."""
    hist = _games(40, seed=5)
    ctx = _ctx(T0 + timedelta(days=200))
    indep = M.project_player(hist, ctx, priors)
    corr = tuple(tuple(1.0 if i == j else 0.6 for j in range(4)) for i in range(4))
    pos = M.project_player(hist, ctx, priors, replace(M.DEFAULT_PARAMS, latent_corr=corr))
    assert pos.sd("pra") > indep.sd("pra")


def test_probabilities_strictly_between_0_and_1(priors):
    proj = M.project_player(_games(30, seed=6), _ctx(T0 + timedelta(days=200)), priors)
    for mk in M.MARKETS:
        for line in (0.5, 1.5, 300.5, 10_000.5):
            p = proj.p_over(mk, line)
            assert 0.0 < p < 1.0
    assert proj.p_over("nope", 5.5) is None and proj.mean("nope") is None
    assert proj.p_over("pts", -1.0) is None and proj.p_over("pts", float("nan")) is None


def test_none_when_too_little_data(priors):
    hist = _games(M.MIN_GAMES, seed=9)
    as_of = hist[-1].date + timedelta(days=2)
    assert M.project_player(hist[:-1], _ctx(as_of), priors) is None
    assert M.project_player(hist, _ctx(as_of), priors) is not None
    assert M.project_player([], _ctx(as_of), priors) is None
    # matcher efter as_of räknas inte som underlag
    assert M.project_player(hist, _ctx(hist[3].date), priors) is None
    # en 0-minutersrad (DNP) räknas inte som underlag
    dnp = [replace(g, minutes=0.0, pts=0, reb=0, ast=0, fg3m=0) for g in hist]
    assert M.project_player(dnp, _ctx(as_of), priors) is None


def test_league_priors_none_when_population_too_small(league):
    small = dict(list(league.items())[:5])
    assert M.build_league_priors(small, T0 + timedelta(days=70)) is None


def test_deterministic_and_default_priors_work():
    hist = _games(30, seed=10)
    ctx = _ctx(T0 + timedelta(days=100))
    a, b = M.project_player(hist, ctx), M.project_player(hist, ctx)
    assert a.p_over("pra", 30.5) == b.p_over("pra", 30.5)
    assert a.model_version == M.MODEL_VERSION


def test_projection_tracks_the_players_level(priors):
    """En spelare som gör ~0.9 p/min i 34 min ska prognostiseras högre än en som gör ~0.3."""
    hi = M.project_player(_games(40, seed=11, mins=34, rates=(0.9, 0.2, 0.15, 0.07)), _ctx(T0 + timedelta(days=200)), priors)
    lo = M.project_player(_games(40, seed=11, mins=34, rates=(0.3, 0.2, 0.15, 0.07)), _ctx(T0 + timedelta(days=200)), priors)
    assert hi.mean("pts") > 25 > 14 > lo.mean("pts")   # krympning mot populationen drar något mot mitten
    assert hi.p_over("pts", 20.5) > 0.7 > 0.1 > lo.p_over("pts", 20.5)


def test_short_games_widen_minutes_not_ignored(priors):
    hist = _games(40, seed=12)
    with_short = [replace(g, minutes=6.0, pts=2) if i % 8 == 0 else g for i, g in enumerate(hist)]
    ctx = _ctx(T0 + timedelta(days=200))
    a = M.project_player(hist, ctx, priors)
    b = M.project_player(with_short, ctx, priors)
    assert b.p_short > a.p_short
    assert b.p_over("pts", 0.5 + math.floor(a.mean("pts") * 0.3)) < 1.0
    assert b.minutes_sd > a.minutes_sd


# ------------------------------------------------------------------------------ hjälpfunktioner


def test_rest_days_use_et_game_day():
    # 23:30 UTC och 00:30 UTC nästa natt = två kvällsmatcher i följd i ET -> back-to-back
    g1 = _games(1, seed=13, start=datetime(2026, 1, 10, 0, 30, tzinfo=timezone.utc))
    assert M.rest_days_before(g1, datetime(2026, 1, 10, 23, 30, tzinfo=timezone.utc)) == 0
    assert M.rest_days_before(g1, datetime(2026, 1, 12, 0, 30, tzinfo=timezone.utc)) == 1
    assert M.rest_days_before([], T0) is None
    assert M.season_of(datetime(2025, 11, 1, tzinfo=timezone.utc)) == 2026
    assert M.season_of(datetime(2026, 3, 1, tzinfo=timezone.utc)) == 2026
    assert M.season_of(datetime(2026, 11, 1, tzinfo=timezone.utc)) == 2027


def test_position_groups():
    assert M.position_group("PG") == "G" and M.position_group("SF") == "F" and M.position_group("C") == "C"
    assert M.position_group("F") == "F" and M.position_group(None) is None


def test_baseline_helpers_match_scipy():
    for mu, k, line in ((3.2, 4.0, 2.5), (25.0, 8.0, 24.5), (0.7, 2.5, 0.5)):
        assert B._nb_over(mu, k, line) == pytest.approx(nbinom.sf(math.floor(line), k, k / (k + mu)), rel=1e-9)
        assert B._nb_cdf(mu, k, 3) == pytest.approx(nbinom.cdf(3, k, k / (k + mu)), rel=1e-9)
    assert B.base_line(_games(12, seed=14), "pts") % 1 == 0.5


def test_block_bootstrap_and_pit():
    rng = np.random.default_rng(0)
    diff = rng.normal(0.0, 1.0, 2000)
    days = np.repeat(np.arange(200), 10)
    se = B.block_bootstrap_se(diff, days)
    assert 0.01 < se < 0.05
    u = rng.random(5000)
    q = B.pit_summary(u, u)
    assert abs(q["cov80"] - 0.8) < 0.03 and abs(q["cov50"] - 0.5) < 0.03


def test_load_dataset_caches_and_respects_budget(tmp_path):
    from src.data_fetchers.espn_fetcher import NbaRosterPlayer
    calls = {"roster": 0, "json": 0, "games": 0}

    def fake_roster(tid):
        calls["roster"] += 1
        return [NbaRosterPlayer(player_id=f"{tid}-{j}", full_name=f"P{tid}-{j}", position="G", injury_status=None)
                for j in range(8)]

    def fake_json(url):
        calls["json"] += 1
        tids = range(1, 31)
        return {"categories": [{"name": "general", "names": ["gamesPlayed", "minutes"]}],
                "athletes": [{"athlete": {"id": f"{t}-{j}"}, "categories": [{"name": "general", "totals": ["10", str(100 * j)]}]}
                             for t in tids for j in range(8)]}

    def fake_games(pid, season=None):
        calls["games"] += 1
        return _games(5, seed=sum(map(ord, pid)), start=T0 if season else T0 + timedelta(days=300))

    cache = tmp_path / "ds.json"
    d1 = B.load_dataset(cache, max_fetches=400, pause_s=0.0, players_per_team=2,
                        fetch_json=fake_json, fetch_roster=fake_roster, fetch_games=fake_games)
    assert len(d1["players"]) == 60 and d1["fetches"] == 30 + 2 + 120
    # spelarna med flest minuter väljs (j = 7 och 6 per lag)
    assert all(pid.split("-")[1] in ("6", "7") for pid in d1["players"])
    d2 = B.load_dataset(cache, max_fetches=400, pause_s=0.0, players_per_team=2,
                        fetch_json=fake_json, fetch_roster=fake_roster, fetch_games=fake_games)
    assert d2["fetches"] == 0 and len(d2["players"]) == 60
    assert json.loads(cache.read_text(encoding="utf-8"))["gamelogs"]
    # budgeten hålls: 10 hämtningar räcker inte till alla trupper
    d3 = B.load_dataset(tmp_path / "small.json", max_fetches=10, pause_s=0.0, players_per_team=2,
                        fetch_json=fake_json, fetch_roster=fake_roster, fetch_games=fake_games)
    assert d3["fetches"] == 10


def test_gamma_multiplier_family_keeps_guarantees(priors):
    params = replace(M.DEFAULT_PARAMS, multiplier={s: "gamma" for s in M.STATS},
                     game_sigma={s: 0.3 for s in M.STATS})
    proj = M.project_player(_games(40, seed=15), _ctx(T0 + timedelta(days=200)), priors, params)
    ps = [proj.p_over("pra", x + 0.5) for x in range(0, 100)]
    assert all(a >= b for a, b in zip(ps, ps[1:]))
    for x in np.arange(0.5, 60.5, 1.0):
        assert proj.p_over("pra", x) >= proj.p_over("pts", x)
        assert 0.0 < proj.p_over("ast", x) < 1.0
    z = np.random.default_rng(2).standard_normal(100_000)
    g = M.multiplier("gamma", 0.3, z)
    assert g.mean() == pytest.approx(1.0, abs=0.01) and g.var() == pytest.approx(math.expm1(0.09), rel=0.05)
