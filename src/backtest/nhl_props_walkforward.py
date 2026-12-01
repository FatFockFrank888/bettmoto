"""Walk-forward-backtest för NHL-props (src/props/nhl_model.py) på riktiga spelarrader.

Varje matchdag prognostiseras med data från TIDIGARE dagar. Marknader som hos Kambi:
  * skott på mål över linjen L, där L = närmaste x.5 till spelarens naiva snitt (Kambi sätter sina
    linjer nära snittet; historiska Kambi-linjer finns inte gratis) - spelare med >= 14 min istid;
  * minst en powerplay-poäng - spelare med >= 1.5 min powerplay-istid per match.
Baslinje: spelarens egna senaste matcher (skott: snitt senaste 10, Poisson; PP-poäng: andel matcher
med PP-poäng senaste 20, utjämnad). Frånvaro: lagkamrater som spelat någon av lagets 3 senaste
matcher med en roll (>= 1 min PP-istid eller >= 15 min istid i snitt) men inte är med i matchen.
OBS: backtestet känner lagets faktiska uppställning; live känner bara skadelistan (ESPN) - en
"healthy scratch" av en ordinarie spelare upptäcks inte live.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date
from typing import Optional, Sequence

from src.props.nhl_model import (LeagueContext, NhlPropParams, absence_adjustment, league_context,
                                  pos_group, pp_tier, project)

EPS = 1e-6
SOG_MIN_TOI = 840.0
PPP_MIN_PP_TOI = 90.0
ROLE_PP_TOI = 60.0
ROLE_TOI = 900.0


@dataclass
class PropPred:
    market: str                  # "sog" / "ppp"
    player_id: int
    game_date: str
    line: float
    p_model: float
    p_noadj: float               # samma modell utan frånvarojustering
    p_naive: float
    outcome: int
    absence: bool                # ny frånvaro i laget
    quantified: bool


def _ll(p: float, y: int) -> float:
    p = min(max(p, EPS), 1 - EPS)
    return -(y * math.log(p) + (1 - y) * math.log(1 - p))


def walk_forward(rows: Sequence[dict], test_from: str, test_to: str, params: NhlPropParams = NhlPropParams(),
                 ctx_every_days: int = 7, collect: Optional[dict] = None) -> list[PropPred]:
    """collect (valfritt): {(PP-frånvaro i laget, PP-nivå): [faktiska PP-poäng, förväntade utan justering]}."""
    rows = sorted(rows, key=lambda r: (r["game_date"], r["game_id"], r["player_id"]))
    by_day: dict[str, list[dict]] = {}
    for r in rows:
        by_day.setdefault(r["game_date"], []).append(r)
    hist: dict[int, list[dict]] = {}
    team_games: dict[str, dict[int, dict]] = {}
    prior: list[dict] = []
    ctx: Optional[LeagueContext] = None
    ctx_day: Optional[date] = None
    out: list[PropPred] = []
    for day in sorted(by_day):
        todays = by_day[day]
        d = date.fromisoformat(day)
        if test_from <= day < test_to:
            if ctx is None or (d - ctx_day).days >= ctx_every_days:
                ctx, ctx_day = league_context(prior, d, params), d
            lineups: dict[tuple[int, str], dict[int, dict]] = {}
            for r in todays:
                lineups.setdefault((r["game_id"], r["team"]), {})[r["player_id"]] = r
            for (gid, team), lineup in lineups.items():
                tg = team_games.get(team, {})
                recent_games = sorted(tg.values(), key=lambda g: g["date"])[-3:]
                regulars = set()
                for g in recent_games:
                    for pid in g["players"]:
                        h = hist.get(pid, [])[-10:]
                        if h and (sum(x["pp_toi"] for x in h) / len(h) >= params.absent_min_pp_toi
                                  or sum(x["toi"] for x in h) / len(h) >= params.absent_min_toi):
                            regulars.add(pid)
                absent = sorted(pid for pid in regulars if pid not in lineup)
                pp_absence = any(sum(x["pp_toi"] for x in hist[a][-10:]) / len(hist[a][-10:]) >= params.absent_min_pp_toi
                                 for a in absent)
                for pid, r in lineup.items():
                    h = hist.get(pid, [])
                    if len(h) < 5:
                        continue
                    last10 = h[-10:]
                    adj, base = None, None
                    if absent:
                        mates_games = [g for g in tg.values() if pid in g["players"]]
                        both = [g["players"][pid] for g in sorted(mates_games, key=lambda g: g["date"])
                                if all(a in g["players"] for a in absent)]
                        if len(both) >= 3:
                            base = both if params.absence_base == "with_all" else None
                            adj = absence_adjustment(pid, team, absent, tg, d, params)
                    proj = project(h, ctx, r["opp"], r["home"], params, adj=adj, base_history=base,
                                   pp_absence=pp_absence)
                    proj0 = project(h, ctx, r["opp"], r["home"], replace(params, absence_mode="off"))
                    if proj0 is not None and collect is not None:
                        t = pp_tier(proj0.exp_pp_toi, params.tier_bounds)
                        c = collect.setdefault((pp_absence, t), [0.0, 0.0])
                        c[0] += r["pp_points"]
                        c[1] += proj0.mean_ppp
                    if proj is None or proj0 is None:
                        continue
                    avg_toi = sum(x["toi"] for x in last10) / len(last10)
                    avg_pp = sum(x["pp_toi"] for x in last10) / len(last10)
                    if avg_toi >= SOG_MIN_TOI:
                        naive = sum(x["sog"] for x in last10) / len(last10)
                        line = math.floor(naive) + 0.5
                        from scipy.stats import poisson
                        out.append(PropPred("sog", pid, day, line, proj.p_sog_over(line), proj0.p_sog_over(line),
                                            float(poisson.sf(math.floor(line), max(naive, 0.05))),
                                            int(r["sog"] > line), pp_absence, bool(adj and adj.quantified)))
                    if avg_pp >= PPP_MIN_PP_TOI:
                        last20 = h[-20:]
                        naive_p = (sum(1 for x in last20 if x["pp_points"] > 0) + 0.5) / (len(last20) + 1.0)
                        out.append(PropPred("ppp", pid, day, 0.5, proj.p_ppp(), proj0.p_ppp(), naive_p,
                                            int(r["pp_points"] > 0), pp_absence, bool(adj and adj.quantified)))
        for r in todays:
            hist.setdefault(r["player_id"], []).append(r)
            g = team_games.setdefault(r["team"], {}).setdefault(r["game_id"], {"date": day, "players": {}})
            g["players"][r["player_id"]] = r
            prior.append(r)
    return out


def tier_factors(collect: dict, n_tiers: int = 4) -> tuple[float, ...]:
    """PP-poängfaktor per nivå vid frånvaro = (faktiskt/förväntat vid frånvaro) / (faktiskt/förväntat utan) -
    den allmänna snedvridningen tas bort, bara frånvaroeffekten blir kvar."""
    out = []
    for t in range(n_tiers):
        a, n = collect.get((True, t), [0.0, 0.0]), collect.get((False, t), [0.0, 0.0])
        out.append(round((a[0] / a[1]) / (n[0] / n[1]), 3) if a[1] > 0 and n[1] > 0 and n[0] > 0 else 1.0)
    return tuple(out)


def summarize(preds: Sequence[PropPred], market: str, subset: Optional[str] = None) -> dict:
    """log-loss modell mot naiv (och mot utan frånvarojustering), parad skillnad med standardfel."""
    ps = [p for p in preds if p.market == market]
    if subset == "absence":
        ps = [p for p in ps if p.absence]
    elif subset == "quantified":
        ps = [p for p in ps if p.quantified]
    n = len(ps)
    if n < 2:
        return {"n": n}

    def paired(a, b):
        d = [_ll(getattr(p, a), p.outcome) - _ll(getattr(p, b), p.outcome) for p in ps]
        m = sum(d) / n
        sd = math.sqrt(sum((x - m) ** 2 for x in d) / (n - 1))
        return m, sd / math.sqrt(n)

    vs_naive, se_naive = paired("p_model", "p_naive")
    vs_noadj, se_noadj = paired("p_model", "p_noadj")
    return {"n": n, "ll_model": sum(_ll(p.p_model, p.outcome) for p in ps) / n,
            "ll_naive": sum(_ll(p.p_naive, p.outcome) for p in ps) / n,
            "vs_naive": vs_naive, "se_naive": se_naive, "vs_noadj": vs_noadj, "se_noadj": se_noadj,
            "mean_p": sum(p.p_model for p in ps) / n, "rate": sum(p.outcome for p in ps) / n}


def calibration(preds: Sequence[PropPred], market: str, bins: int = 6) -> list[tuple[float, float, int]]:
    s = sorted((p for p in preds if p.market == market), key=lambda p: p.p_model)
    out = []
    for i in range(bins):
        c = s[i * len(s) // bins:(i + 1) * len(s) // bins]
        if c:
            out.append((sum(p.p_model for p in c) / len(c), sum(p.outcome for p in c) / len(c), len(c)))
    return out
