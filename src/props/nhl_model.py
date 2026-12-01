"""NHL-props (2026-12-01): skott på mål (över/under) och minst en powerplay-poäng (ja/nej).

STATISTISK modell, gratis och deterministisk - samma grundidé som NBA-propsen (istid x takt,
empirisk Bayes), med hockeyns egna storheter ur NHL:s statistik-API (src/data_fetchers/nhl_stats.py):

  E[skott]  = förväntad istid / 60 min x skottakt (per 60, krympt mot positionens ligasnitt)
              x motståndarens släppta skott (krympt mot ligasnittet) x hemma/borta
  E[PP-poäng] = förväntad powerplay-istid / 60 x PP-poäng per 60 PP-minuter (krympt)
              x motståndarens utvisningsbenägenhet (PP-tid den ger bort) x dess boxplay (PP-mål släppta
              per PP-minut)
Skott ~ negativ binomial (storleken skattas i backtestet), PP-poäng ~ Poisson -> P(minst en).

FRÅNVARO (användarens idé, 2026-12-01: "spelare saknas -> någon flyttas upp i PP1"): för varje ny
frånvaro Y i laget mäts spelarens istid och powerplay-istid i lagets matcher UTAN Y mot MED Y (bara
under Y:s tid i laget), krympt mot en proportionell omfördelning av Y:s minuter. Grunden räknas då på
matcher där Y spelade. Kvantifierad = minst MIN_GAMES_EACH_SIDE matcher åt båda hållen; annars bara
den proportionella skattningen och pipeline gör spelet till ett skuggspel ("teammate_out").
Kända förenklingar (dokumenterade): takten per minut antas oförändrad vid uppflyttning (bara tiden
ändras); flera samtidiga frånvaron adderas.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional, Sequence

from scipy.stats import nbinom, poisson

FORWARD = ("C", "L", "R")
MIN_GAMES_EACH_SIDE = 4
WINDOW_DAYS = 450


def pos_group(pos: str) -> str:
    return "D" if pos == "D" else "F"


@dataclass(frozen=True)
class NhlPropParams:
    toi_half_life: float = 8.0          # matcher - istid ändras med roll/linje
    rate_half_life: float = 40.0        # matcher - takten är stabilare
    k_sog_hours: float = 3.0            # pseudotimmar istid mot positionens skottakt
    k_ppp_hours: float = 1.0            # pseudotimmar PP-istid mot positionens PP-poängtakt
    sog_size: float = 12.0              # negativ binomial (inf = Poisson)
    team_half_life_days: float = 60.0
    k_team_games: float = 15.0
    use_opp_sog: bool = True
    use_opp_pp: bool = True
    absence_k: float = 4.0              # pseudomatcher mot prioren
    use_absence: bool = True
    absence_prior: str = "proportional"  # "proportional" (Y:s minuter efter andel) eller "zero"
    absence_base: str = "with_all"       # grundistid ur matcher där de frånvarande spelade, eller "all"
    absent_min_pp_toi: float = 60.0      # frånvarande räknas om hans PP-istid (snitt senaste 10) >= detta
    absent_min_toi: float = 900.0        # ... eller istid >= detta (sek); inf = bara PP-spelare
    # "tier" (2026-12-01, efter backtestet): när en ordinarie PP-spelare saknas skalas spelarens förväntade
    # PP-poäng med en faktor per PP-nivå (spelarens förväntade PP-istid utan justering, sek):
    # (gränser, faktorer) - skattade på en tidigare säsong (scripts/nhl_props_backtest.py). "pairwise" =
    # den spelarspecifika med/utan-mätningen (absence_adjustment); "off" = ingen justering.
    absence_mode: str = "pairwise"
    tier_bounds: tuple = (30.0, 90.0, 150.0)
    tier_ppp_mult: tuple = (1.0, 1.0, 1.0, 1.0)


@dataclass
class LeagueContext:
    """Ligans nivåer och lagfaktorer ur spelarrader FÖRE analystillfället."""
    sog_rate: dict                      # {"F"/"D": skott per 60 min}
    ppp_rate: dict                      # {"F"/"D": PP-poäng per 60 PP-min}
    toi: dict                           # {"F"/"D": snittistid (sek)}
    opp_sog: dict = field(default_factory=dict)       # lag -> släppta skott / ligasnitt
    opp_ppt: dict = field(default_factory=dict)       # lag -> PP-tid som ges bort / ligasnitt
    opp_pk: dict = field(default_factory=dict)        # lag -> PP-mål släppta per PP-minut / ligasnitt
    home_sog: tuple = (1.0, 1.0)                       # (hemma, borta) skottfaktor


def league_context(rows: Sequence[dict], as_of_day: date, p: NhlPropParams = NhlPropParams()) -> LeagueContext:
    """rows = spelarrader (nhl_player_games) som spelades FÖRE as_of_day."""
    lo = (as_of_day - timedelta(days=WINDOW_DAYS)).isoformat()
    hi = as_of_day.isoformat()
    rows = [r for r in rows if lo <= r["game_date"] < hi]
    sums = {g: [0.0, 0.0, 0.0, 0.0, 0] for g in ("F", "D")}    # sog, toi, ppp, pp_toi, n
    games: dict[tuple[int, str], dict] = {}
    for r in rows:
        s = sums[pos_group(r["pos"])]
        s[0] += r["sog"]; s[1] += r["toi"]; s[2] += r["pp_points"]; s[3] += r["pp_toi"]; s[4] += 1
        g = games.setdefault((r["game_id"], r["team"]), {"date": r["game_date"], "opp": r["opp"], "home": r["home"],
                                                         "sog": 0, "pp_toi": 0, "pp_goals": 0})
        g["sog"] += r["sog"]; g["pp_toi"] += r["pp_toi"]; g["pp_goals"] += r["pp_goals"]
    ctx = LeagueContext(
        sog_rate={k: 3600.0 * v[0] / v[1] if v[1] else 0.0 for k, v in sums.items()},
        ppp_rate={k: 3600.0 * v[2] / v[3] if v[3] else 0.0 for k, v in sums.items()},
        toi={k: v[1] / v[4] if v[4] else 0.0 for k, v in sums.items()})
    if not games:
        return ctx
    # Lag-nivå: varje lagmatch ger motståndaren (opp) "släppta" skott, PP-tid (5 utespelare på isen ->
    # summan / 5) och PP-mål. Tidsviktat, krympt mot ligasnittet med k_team_games pseudomatcher.
    agg: dict[str, list[float]] = {}
    tot = [0.0, 0.0, 0.0, 0.0]          # vikt, skott, pp-tid, pp-mål
    hs = [0.0, 0.0, 0.0, 0.0]           # hemma: vikt, skott; borta: vikt, skott
    for g in games.values():
        age = (as_of_day - date.fromisoformat(g["date"])).days
        w = 0.5 ** (age / p.team_half_life_days)
        ppt = g["pp_toi"] / 5.0
        a = agg.setdefault(g["opp"], [0.0, 0.0, 0.0, 0.0])
        a[0] += w; a[1] += w * g["sog"]; a[2] += w * ppt; a[3] += w * g["pp_goals"]
        tot[0] += w; tot[1] += w * g["sog"]; tot[2] += w * ppt; tot[3] += w * g["pp_goals"]
        if g["home"]:
            hs[0] += w; hs[1] += w * g["sog"]
        else:
            hs[2] += w; hs[3] += w * g["sog"]
    lg_sog, lg_ppt = tot[1] / tot[0], tot[2] / tot[0]
    lg_pk = tot[3] / tot[2] if tot[2] else 0.0
    k = p.k_team_games
    for team, a in agg.items():
        ctx.opp_sog[team] = ((a[1] + k * lg_sog) / (a[0] + k)) / lg_sog
        ctx.opp_ppt[team] = ((a[2] + k * lg_ppt) / (a[0] + k)) / lg_ppt if lg_ppt else 1.0
        # boxplay: PP-mål per PP-minut, krympt med k lagmatchers PP-tid
        ctx.opp_pk[team] = (((a[3] + k * lg_ppt * lg_pk) / (a[2] + k * lg_ppt)) / lg_pk) if lg_pk else 1.0
    if hs[0] and hs[2]:
        avg = (hs[1] + hs[3]) / (hs[0] + hs[2])
        ctx.home_sog = ((hs[1] / hs[0]) / avg, (hs[3] / hs[2]) / avg)
    return ctx


@dataclass
class AbsenceAdj:
    d_toi: float                        # sek
    d_pp_toi: float                     # sek
    n_with: int
    n_without: int
    quantified: bool
    names: list[str] = field(default_factory=list)


def absence_adjustment(player_id: int, team: str, absent: Sequence[int], team_games: dict[int, dict],
                       as_of_day: date, p: NhlPropParams = NhlPropParams()) -> AbsenceAdj:
    """Spelarens istid/PP-istid i lagets matcher UTAN resp. MED varje frånvarande lagkamrat.

    team_games: {game_id: {"date": "YYYY-MM-DD", "players": {pid: rad}}} för laget (före as_of_day).
    Bara matcher där spelaren själv spelade och som ligger inom den frånvarandes tid i laget (första
    till sista match för laget, därefter fram till idag = hans frånvaro)."""
    d_toi = d_pp = 0.0
    n_with_min, n_wo_min = 10 ** 6, 10 ** 6
    quantified = True
    games = sorted((g for g in team_games.values() if g["date"] < as_of_day.isoformat()), key=lambda g: g["date"])
    mine = [g for g in games if player_id in g["players"]]
    for y in absent:
        y_games = [g for g in games if y in g["players"]]
        if not y_games:
            continue
        first = y_games[0]["date"]
        span = [g for g in mine if g["date"] >= first]
        with_y = [g["players"][player_id] for g in span if y in g["players"]]
        wo_y = [g["players"][player_id] for g in span if y not in g["players"]]
        # Proportionell omfördelning (prior): Y:s minuter fördelas på lagkamraterna efter deras andel.
        y_recent = [g["players"][y] for g in y_games[-10:]]
        y_toi = sum(r["toi"] for r in y_recent) / len(y_recent)
        y_pp = sum(r["pp_toi"] for r in y_recent) / len(y_recent)
        recent = games[-10:]
        mates_toi: dict[int, list[int]] = {}
        mates_pp: dict[int, list[int]] = {}
        y_grp = pos_group(y_recent[-1]["pos"])
        for g in recent:
            for pid, r in g["players"].items():
                if pid == y:
                    continue
                if pos_group(r["pos"]) == y_grp:
                    mates_toi.setdefault(pid, []).append(r["toi"])
                mates_pp.setdefault(pid, []).append(r["pp_toi"])
        mean = lambda xs: sum(xs) / len(xs) if xs else 0.0
        tot_toi = sum(mean(v) for v in mates_toi.values())
        tot_pp = sum(mean(v) for v in mates_pp.values())
        prop = 1.0 if p.absence_prior == "proportional" else 0.0
        prior_toi = prop * y_toi * mean(mates_toi.get(player_id, [])) / tot_toi if tot_toi else 0.0
        prior_pp = prop * y_pp * mean(mates_pp.get(player_id, [])) / tot_pp if tot_pp else 0.0
        n_w, n_wo = len(with_y), len(wo_y)
        if n_w and n_wo:
            emp_toi = mean([r["toi"] for r in wo_y]) - mean([r["toi"] for r in with_y])
            emp_pp = mean([r["pp_toi"] for r in wo_y]) - mean([r["pp_toi"] for r in with_y])
            d_toi += (n_wo * emp_toi + p.absence_k * prior_toi) / (n_wo + p.absence_k)
            d_pp += (n_wo * emp_pp + p.absence_k * prior_pp) / (n_wo + p.absence_k)
        else:
            d_toi += prior_toi
            d_pp += prior_pp
        n_with_min, n_wo_min = min(n_with_min, n_w), min(n_wo_min, n_wo)
        quantified = quantified and n_w >= MIN_GAMES_EACH_SIDE and n_wo >= MIN_GAMES_EACH_SIDE
    if n_with_min == 10 ** 6:
        n_with_min = n_wo_min = 0
    return AbsenceAdj(d_toi=d_toi, d_pp_toi=d_pp, n_with=n_with_min, n_without=n_wo_min, quantified=quantified)


def pp_tier(exp_pp_toi: float, bounds: Sequence[float]) -> int:
    return sum(1 for b in bounds if exp_pp_toi >= b)


@dataclass
class PropProjection:
    mean_sog: float
    mean_ppp: float
    exp_toi: float                      # sek
    exp_pp_toi: float                   # sek
    sog_size: float

    def p_sog_over(self, line: float) -> float:
        k = math.floor(line)            # över 2.5 = minst 3
        if math.isinf(self.sog_size):
            return float(poisson.sf(k, self.mean_sog))
        r = self.sog_size
        return float(nbinom.sf(k, r, r / (r + self.mean_sog)))

    def p_ppp(self) -> float:
        return 1.0 - math.exp(-self.mean_ppp)

    def p_over(self, market: str, line: float) -> float:
        return self.p_sog_over(line) if market == "sog" else self.p_ppp()


def _weighted(values: Sequence[float], half_life: float) -> tuple[float, float]:
    """(viktad summa, viktsumma) med nyaste sist i listan."""
    n = len(values)
    ws = [0.5 ** ((n - 1 - i) / half_life) for i in range(n)]
    return sum(w * v for w, v in zip(ws, values)), sum(ws)


def project(history: Sequence[dict], ctx: LeagueContext, opp: str, home: bool,
            p: NhlPropParams = NhlPropParams(), adj: Optional[AbsenceAdj] = None,
            base_history: Optional[Sequence[dict]] = None, pp_absence: bool = False) -> Optional[PropProjection]:
    """history = spelarens rader före matchen (äldst först). base_history = de matcher istiden ska
    räknas på (vid frånvaro: matcherna där de frånvarande spelade), default history."""
    if not history:
        return None
    grp = pos_group(history[-1]["pos"])
    recent = list(history[-60:])
    base = list(base_history if base_history else history)[-20:]
    toi_s, toi_w = _weighted([r["toi"] for r in base], p.toi_half_life)
    pp_s, pp_w = _weighted([r["pp_toi"] for r in base], p.toi_half_life)
    exp_toi = toi_s / toi_w
    exp_pp = pp_s / pp_w
    tier_mult = 1.0
    if p.absence_mode == "tier" and pp_absence:
        tier_mult = p.tier_ppp_mult[pp_tier(exp_pp, p.tier_bounds)]
    elif adj is not None and p.use_absence and p.absence_mode == "pairwise":
        exp_toi = max(0.0, exp_toi + adj.d_toi)
        exp_pp = max(0.0, exp_pp + adj.d_pp_toi)
    sog_s, w1 = _weighted([r["sog"] for r in recent], p.rate_half_life)
    toi_all, _ = _weighted([r["toi"] / 3600.0 for r in recent], p.rate_half_life)
    rate_sog = (sog_s + p.k_sog_hours * ctx.sog_rate.get(grp, 0.0)) / (toi_all + p.k_sog_hours)
    ppp_s, _ = _weighted([r["pp_points"] for r in recent], p.rate_half_life)
    pp_all, _ = _weighted([r["pp_toi"] / 3600.0 for r in recent], p.rate_half_life)
    rate_ppp = (ppp_s + p.k_ppp_hours * ctx.ppp_rate.get(grp, 0.0)) / (pp_all + p.k_ppp_hours)
    f_sog = (ctx.opp_sog.get(opp, 1.0) if p.use_opp_sog else 1.0) * (ctx.home_sog[0] if home else ctx.home_sog[1])
    f_ppt = ctx.opp_ppt.get(opp, 1.0) if p.use_opp_pp else 1.0
    f_pk = ctx.opp_pk.get(opp, 1.0) if p.use_opp_pp else 1.0
    return PropProjection(mean_sog=max(1e-6, exp_toi / 3600.0 * rate_sog * f_sog),
                          mean_ppp=max(1e-9, exp_pp * f_ppt / 3600.0 * rate_ppp * f_pk * tier_mult),
                          exp_toi=exp_toi, exp_pp_toi=exp_pp * f_ppt, sog_size=p.sog_size)
