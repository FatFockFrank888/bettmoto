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


def test_minutes_rate_correlation_widens_and_keeps_guarantees(priors):
    hist = _games(40, seed=17)
    ctx = _ctx(T0 + timedelta(days=200))
    zero = replace(M.DEFAULT_PARAMS, minutes_rate_corr={s: 0.0 for s in M.STATS})
    pos = replace(M.DEFAULT_PARAMS, minutes_rate_corr={"pts": 0.3, "reb": 0.1, "ast": 0.0, "fg3m": 0.2})
    a, b = M.project_player(hist, ctx, priors, zero), M.project_player(hist, ctx, priors, pos)
    assert b.sd("pts") > a.sd("pts")                     # fler minuter OCH bättre takt samtidigt
    assert b.minutes_mean == a.minutes_mean               # minuterna själva rörs inte
    assert b.mean("pts") == pytest.approx(a.mean("pts"), rel=0.03)
    for x in np.arange(0.5, 60.5, 1.0):
        assert b.p_over("pra", x) >= b.p_over("pts", x) and b.p_over("pa", x) >= b.p_over("ast", x)


def test_normal_multiplier_family_keeps_guarantees(priors):
    params = replace(M.DEFAULT_PARAMS, multiplier={s: "normal" for s in M.STATS},
                     game_sigma={s: 0.3 for s in M.STATS})
    proj = M.project_player(_games(40, seed=16), _ctx(T0 + timedelta(days=200)), priors, params)
    ps = [proj.p_over("pra", x + 0.5) for x in range(0, 100)]
    assert all(a >= b for a, b in zip(ps, ps[1:]))
    for x in np.arange(0.5, 60.5, 1.0):
        assert proj.p_over("pra", x) >= proj.p_over("pts", x) and proj.p_over("pr", x) >= proj.p_over("reb", x)
    z = np.random.default_rng(2).standard_normal(200_000)
    g = M.multiplier("normal", 0.3, z)
    assert g.min() >= M.NORMAL_FLOOR
    assert g.mean() == pytest.approx(1.0, abs=0.01) and g.var() == pytest.approx(math.expm1(0.09), rel=0.05)
    # symmetrisk: ingen extra högerskevhet (gamma är högerskev vid samma varians)
    skew = lambda a: float(np.mean((a - a.mean()) ** 3) / a.std() ** 3)
    assert abs(skew(g)) < 0.05 < skew(M.multiplier("gamma", 0.3, z))
    # log-likelihooden i walk-forward-skattningen stämmer med en direkt summa över dragen
    y, mu, var = np.array([3.0, 12.0, 25.0]), np.array([5.0, 10.0, 22.0]), np.array([0.05, 0.08, 0.1])
    from scipy.stats import poisson
    direct = 0.0
    for yi, mi, vi in zip(y, mu, var):
        lam = mi * M.multiplier("normal", math.sqrt(vi), z)
        direct += math.log(float(np.mean(poisson.pmf(yi, lam))))
    assert B.pnorm_loglik(y, mu, var) == pytest.approx(direct, abs=0.01)


# ------------------------------------------------------------------ lagkamraters frånvaro

# Kända parametrar för logiktesterna: tau^2 enormt -> posteriorn = den observerade skillnaden.
TM = M.TeammateParams(min_without=3, min_with=5, minutes_coef=(1.5, 0.0, 0.0), minutes_tau2=1e6,
                      rate_coef={s: (0.05, 0.0) for s in M.STATS}, rate_tau2={s: 1e6 for s in M.STATS},
                      rate_dispersion={s: 1.0 for s in M.STATS}, use_prior_unquantified=False,
                      max_total_minutes_delta=8.0, minutes_scale=1.0, rate_scale={s: 1.0 for s in M.STATS})
TM_PARAMS = replace(M.DEFAULT_PARAMS, teammate=TM)


def _team_games(n: int, absent_idx: set, seed: int = 21, team: str = "1", mins_with: float = 28.0,
                mins_without: float = 36.0, start: datetime = T0, a_minutes: float = 32.0) -> tuple[list, list]:
    """Målspelare T och lagkamrat A i samma lag (samma game_id); A saknas i matcherna absent_idx
    och T spelar då mins_without minuter i stället för mins_with."""
    rng = np.random.default_rng(seed)
    tg, ag = [], []
    for i in range(n):
        base = dict(game_id=f"g{seed}-{i}", date=start + timedelta(days=2 * i), season_type="regular season",
                    team_id=team, opp_id=str(2 + i % 28), home=i % 2 == 0, fgm=5, fga=10, fg3a=3, ftm=1, fta=2,
                    stl=1, blk=0, tov=1, pf=2)
        m = (mins_without if i in absent_idx else mins_with) + float(rng.normal(0, 1.0))
        tg.append(PlayerGame(minutes=m, pts=int(0.5 * m), reb=int(0.2 * m), ast=int(0.15 * m), fg3m=1, **base))
        if i not in absent_idx:
            ag.append(PlayerGame(minutes=a_minutes, pts=18, reb=6, ast=4, fg3m=2, **base))
    return tg, ag


def _idx(g: PlayerGame) -> int:
    return int(g.game_id.split("-")[1])


def test_adjustment_none_is_identical(priors):
    hist = _games(40, seed=31)
    ctx = _ctx(T0 + timedelta(days=200))
    a = M.project_player(hist, ctx, priors)
    b = M.project_player(hist, ctx, priors, adjustment=None)
    c = M.project_player(hist, ctx, priors, adjustment=M.teammate_adjustment(hist, {}, ctx.as_of))
    for mk in M.MARKETS:
        assert np.array_equal(a._lam[mk], b._lam[mk]) and np.array_equal(a._lam[mk], c._lam[mk])
        for line in (0.5, 5.5, 12.5, 25.5, 40.5):
            assert a.p_over(mk, line) == b.p_over(mk, line) == c.p_over(mk, line)
    assert a.minutes_mean == b.minutes_mean == c.minutes_mean and a.rate == b.rate == c.rate
    assert a.p_short == c.p_short and a.minutes_sd == c.minutes_sd


def test_teammate_adjustment_no_leak():
    tg, ag = _team_games(40, absent_idx={5, 12, 20, 27, 33})
    as_of = tg[30].date
    base = M.teammate_adjustment(tg[:30], {"A": ag}, as_of, TM_PARAMS)
    # framtida matcher (>= as_of) för både målspelaren och den frånvarande får inte påverka något
    t_fut = tg[:30] + [replace(g, minutes=48.0, pts=90) for g in tg[30:]]
    a_fut = [g if g.date < as_of else replace(g, minutes=1.0, pts=0) for g in ag] + [
        replace(ag[0], game_id="future", date=as_of + timedelta(days=50), team_id="9")]
    assert M.teammate_adjustment(t_fut, {"A": a_fut}, as_of, TM_PARAMS) == base
    # matchen exakt vid as_of räknas inte
    at = M.teammate_adjustment(tg[:30] + [replace(tg[30], minutes=48.0)], {"A": ag}, as_of, TM_PARAMS)
    assert at == base


def test_teammate_adjustment_direction_and_projection(priors):
    tg, ag = _team_games(40, absent_idx={3, 9, 14, 22, 30, 35})
    as_of = tg[-1].date + timedelta(days=2)
    adj = M.teammate_adjustment(tg, {"A": ag}, as_of, TM_PARAMS)
    assert adj.quantified and adj.n_without == 6
    # T spelar ~8 min mer utan A; A spelade de senaste matcherna, så nästan hela skillnaden läggs till
    assert 4.0 < adj.minutes_delta < 8.0
    ctx = _ctx(as_of)
    p0 = M.project_player(tg, ctx, priors, TM_PARAMS)
    p1 = M.project_player(tg, ctx, priors, TM_PARAMS, adjustment=adj)
    assert p1.minutes_mean > p0.minutes_mean + 3.0
    assert p1.mean("pts") > p0.mean("pts")


def test_share_scales_effect_when_absence_already_in_history():
    """Har A redan saknats de senaste matcherna väger den vanliga prognosen redan in det -> liten
    justering; spelade han de senaste matcherna -> större."""
    tg_recent, ag_recent = _team_games(40, absent_idx=set(range(34, 40)))
    tg_old, ag_old = _team_games(40, absent_idx=set(range(4, 10)))
    as_of = tg_recent[-1].date + timedelta(days=2)
    recent = M.teammate_adjustment(tg_recent, {"A": ag_recent}, as_of, TM_PARAMS)
    old = M.teammate_adjustment(tg_old, {"A": ag_old}, as_of, TM_PARAMS)
    assert recent.quantified and old.quantified
    # halveringstid 3 matcher: 6 senaste utan A -> andelen med-matcher 0.5^2 = 0.25
    assert 0.0 < recent.minutes_delta < 0.3 * old.minutes_delta and old.minutes_delta > 6.0


def test_without_counted_only_when_absent_belonged_to_team():
    """A tillhör laget bara i matcherna 10..25 (första..sista match för laget). T:s matcher innan
    A kom och efter att han bytt lag räknas aldrig som "utan A"."""
    tg, ag_all = _team_games(40, absent_idx={14, 17, 20})
    ag = [g for g in ag_all if 10 <= _idx(g) <= 25]
    assert len(ag) == 13
    as_of = tg[-1].date + timedelta(days=2)
    # efter bytet spelar A för lag 2 (andra matcher)
    ag_traded = ag + [replace(ag[-1], game_id=f"other-{k}", team_id="2", date=tg[26 + k].date + timedelta(hours=1))
                      for k in range(5)]
    adj = M.teammate_adjustment(tg, {"A": ag_traded}, as_of, TM_PARAMS, team_id="1")
    assert adj.n_without == 3 and adj.quantified           # bara 14, 17, 20
    # Utan bytet: A:s senaste match var för T:s lag i år och han är frånvarande nu -> han tillhör
    # laget fram till as_of, så matcherna 26..39 är också "utan A". Matcherna 0..9 räknas aldrig.
    adj2 = M.teammate_adjustment(tg, {"A": ag}, as_of, TM_PARAMS, team_id="1")
    assert adj2.n_without == 3 + 14
    # A spelade MOT T (samma game_id, annat lag) -> varken med eller utan
    vs = [replace(g, team_id="2") for g in ag_all]
    adj3 = M.teammate_adjustment(tg, {"A": vs}, as_of, TM_PARAMS, team_id="1")
    assert adj3.n_without == 0 and not adj3.quantified
    assert adj3.minutes_delta == 0.0 and all(v == 1.0 for v in adj3.rate_mult.values())


def test_without_counts_need_same_season():
    """A spelade för laget förra säsongen men inte i år: årets matcher räknas inte som "utan A"."""
    tg_prev, ag_prev = _team_games(20, absent_idx={4, 8, 12}, start=datetime(2025, 11, 1, 0, 30, tzinfo=timezone.utc),
                                   seed=40)
    tg_cur, _ = _team_games(15, absent_idx=set(range(15)), start=datetime(2026, 11, 1, 0, 30, tzinfo=timezone.utc),
                            seed=41)
    as_of = tg_cur[-1].date + timedelta(days=2)
    adj = M.teammate_adjustment(tg_prev + tg_cur, {"A": ag_prev}, as_of, TM_PARAMS)
    assert adj.n_without == 3


def test_unquantified_when_too_few_without_games():
    tg, ag = _team_games(40, absent_idx={20, 31})          # 2 utan-matcher < min_without 3
    as_of = tg[-1].date + timedelta(days=2)
    adj = M.teammate_adjustment(tg, {"A": ag}, as_of, TM_PARAMS)
    assert not adj.quantified and adj.n_without == 2
    assert adj.minutes_delta == 0.0 and all(v == 1.0 for v in adj.rate_mult.values())   # neutral
    # med populationspriorn påslagen: priorn (1.5 min, +5 % takt) x andelen med-matcher
    pp = replace(TM_PARAMS, teammate=replace(TM, use_prior_unquantified=True))
    adj_p = M.teammate_adjustment(tg, {"A": ag}, as_of, pp)
    assert not adj_p.quantified
    assert 1.0 < adj_p.minutes_delta <= 1.5
    assert all(1.0 < v <= math.exp(0.05) + 1e-12 for v in adj_p.rate_mult.values())
    # skalorna verkar på hela effekten (även priorn)
    half = replace(pp, teammate=replace(pp.teammate, minutes_scale=0.5, rate_scale={s: 0.0 for s in M.STATS}))
    adj_h = M.teammate_adjustment(tg, {"A": ag}, as_of, half)
    assert adj_h.minutes_delta == pytest.approx(0.5 * adj_p.minutes_delta)
    assert all(v == 1.0 for v in adj_h.rate_mult.values())
    # för få med-matcher -> okvantifierad
    tg2, ag2 = _team_games(40, absent_idx=set(range(0, 37)))
    assert not M.teammate_adjustment(tg2, {"A": ag2}, tg2[-1].date + timedelta(days=2), pp).quantified
    # aldrig spelat med A -> ingen andel av prognosen bygger på honom -> ingen effekt
    none = M.teammate_adjustment(tg2, {"A": []}, tg2[-1].date + timedelta(days=2), pp)
    assert not none.quantified and none.minutes_delta == 0.0
    # ingen historik alls för målspelaren -> neutral, okvantifierad
    empty = M.teammate_adjustment([], {"A": ag}, as_of, pp)
    assert not empty.quantified and empty.minutes_delta == 0.0


def test_multiple_absent_additive_with_cap():
    ia, ib = {3, 11, 19, 27, 35}, {6, 14, 22, 30, 38}
    tg, _ = _team_games(40, absent_idx=ia | ib, seed=50, mins_without=31.0)
    _, a_src = _team_games(40, absent_idx=ia, seed=50)
    _, b_src = _team_games(40, absent_idx=ib, seed=50, a_minutes=30.0)
    as_of = tg[-1].date + timedelta(days=2)
    one_a = M.teammate_adjustment(tg, {"A": a_src}, as_of, TM_PARAMS)
    one_b = M.teammate_adjustment(tg, {"B": b_src}, as_of, TM_PARAMS)
    both = M.teammate_adjustment(tg, {"A": a_src, "B": b_src}, as_of, TM_PARAMS)
    assert one_a.quantified and one_b.quantified and both.quantified
    assert one_a.minutes_delta > 0 and one_b.minutes_delta > 0
    assert both.minutes_delta == pytest.approx(one_a.minutes_delta + one_b.minutes_delta, abs=1e-9)
    for s in M.STATS:
        assert both.rate_mult[s] == pytest.approx(one_a.rate_mult[s] * one_b.rate_mult[s], rel=1e-9)
    assert both.n_without == 0              # aldrig båda borta i samma match
    assert len(both.notes) == 2
    capped = M.teammate_adjustment(tg, {"A": a_src, "B": b_src}, as_of,
                                   replace(TM_PARAMS, teammate=replace(TM, max_total_minutes_delta=1.0)))
    assert capped.minutes_delta == pytest.approx(1.0) and any("begränsad" in n for n in capped.notes)
    # en okvantifierad frånvarande (bara 1 utan-match) gör hela justeringen okvantifierad
    _, c_src = _team_games(40, absent_idx={38}, seed=50)
    mixed = M.teammate_adjustment(tg, {"A": a_src, "C": c_src}, as_of, TM_PARAMS)
    assert not mixed.quantified
    assert mixed.minutes_delta == pytest.approx(one_a.minutes_delta, abs=1e-9)   # C neutral


def test_projection_adjustment_moves_minutes_and_rates(priors):
    hist = _games(40, seed=60)
    ctx = _ctx(T0 + timedelta(days=200))
    base = M.project_player(hist, ctx, priors)
    adj = M.TeammateAdjustment(minutes_delta=3.0, rate_mult={"pts": 1.1, "reb": 1.0, "ast": 1.0, "fg3m": 1.0},
                               n_without=5, quantified=True, notes=())
    p = M.project_player(hist, ctx, priors, adjustment=adj)
    assert p.minutes_mean > base.minutes_mean + 2.0
    assert p.rate["pts"] == pytest.approx(base.rate["pts"] * 1.1)
    assert p.rate["reb"] == base.rate["reb"]
    assert p.mean("pts") > base.mean("pts") * 1.1
    for x in np.arange(0.5, 60.5, 1.0):     # garantierna gäller fortfarande
        assert p.p_over("pra", x) >= p.p_over("pts", x)


def test_default_teammate_params_are_the_fitted_ones():
    tp = M.DEFAULT_PARAMS.teammate
    assert tp.minutes_tau2 > 0 and tp.min_without >= 1 and tp.use_prior_unquantified
    assert set(tp.rate_scale) == set(M.STATS) and tp.rate_scale["fg3m"] == 0.0
    assert M.MODEL_VERSION == "nba-props-pln-1.1"


def test_paule_mandel_recovers_heterogeneity():
    rng = np.random.default_rng(3)
    k = 4000
    v = rng.uniform(0.5, 2.0, k)
    X = np.column_stack([np.ones(k), rng.normal(0, 1, k)])
    y_hom = X @ np.array([1.0, 0.5]) + rng.normal(0, np.sqrt(v))
    b, t2 = B.paule_mandel(y_hom, v, X)
    assert t2 < 0.1 and b[0] == pytest.approx(1.0, abs=0.06) and b[1] == pytest.approx(0.5, abs=0.06)
    y_het = X @ np.array([1.0, 0.5]) + rng.normal(0, 1.0, k) + rng.normal(0, np.sqrt(v))
    assert B.paule_mandel(y_het, v, X)[1] == pytest.approx(1.0, abs=0.15)


def test_absence_index_only_within_tenure_and_rotation():
    tg, ag = _team_games(30, absent_idx={2, 15, 16})
    _, cg = _team_games(30, absent_idx={15}, seed=21)
    cg = [replace(g, minutes=10.0) for g in cg]            # C: 10 min i snitt -> ingen rotationsspelare
    late = [g for g in ag if _idx(g) >= 5]                  # D kom till laget först i match 5
    players = {"T": {"games": tg}, "A": {"games": ag}, "C": {"games": cg}, "D": {"games": late}}
    idx = B.absence_index(players)
    assert idx[("T", tg[15].game_id)] == ["A", "D"] and idx[("T", tg[16].game_id)] == ["A", "D"]
    assert idx[("T", tg[2].game_id)] == ["A"]               # D tillhörde inte laget än
    assert ("T", tg[20].game_id) not in idx
    assert all("C" not in v for v in idx.values())
