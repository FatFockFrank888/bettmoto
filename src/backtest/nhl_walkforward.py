"""Walk-forward-backtest för NHL-modellen (src/models/nhl_model.py).

Varje matchkväll (matcher grupperade på startdag i nordamerikansk tid, UTC-10 h) anpassas modellen
på matcher som startade FÖRE kvällens första match - inget läckage. Förutsägelsen jämförs mot
utfallet för samma marknader som Kambi erbjuder (moneyline inkl. förlängning/straffar, puckline
+-1.5, total 5.5/6.5) och mot naiva baslinjer (andelar ur all tidigare data). Inga historiska odds
finns gratis för NHL - beviset mot MARKNADEN kommer framåt i tiden via modell mot marknad
(line_snapshots), precis som för props.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Optional, Sequence

from src.models.nhl_model import FittedNhl, NhlParams, fit

EPS = 1e-6
MARKETS = ("home_win", "o5.5", "o6.5", "home-1.5", "away-1.5")


@dataclass
class Pred:
    game_id: int
    start: str
    probs: dict[str, float]
    outcome: dict[str, int]
    base: dict[str, float]          # naiv baslinje (andelar ur tidigare matcher)
    lam: tuple[float, float]


def _outcomes(r: dict) -> dict[str, int]:
    h, a = r["final"]
    return {"home_win": int(h > a), "o5.5": int(h + a > 5.5), "o6.5": int(h + a > 6.5),
            "home-1.5": int(h - a >= 2), "away-1.5": int(a - h >= 2)}


def _night(r: dict) -> str:
    return (datetime.fromisoformat(r["start_utc"]) - timedelta(hours=10)).date().isoformat()


def walk_forward(records: Sequence[dict], test_from: str, test_to: str, params: NhlParams = NhlParams(),
                 refit_every_days: int = 1, goalies: Literal["actual", "projected"] = "actual") -> list[Pred]:
    recs = sorted(records, key=lambda r: r["start_utc"])
    nights: dict[str, list[dict]] = {}
    for r in recs:
        if test_from <= r["start_utc"][:10] < test_to:
            nights.setdefault(_night(r), []).append(r)
    out: list[Pred] = []
    fitted: Optional[FittedNhl] = None
    for night in sorted(nights):
        games = nights[night]
        as_of = min(datetime.fromisoformat(g["start_utc"]) for g in games)
        if fitted is None or (as_of - fitted.as_of).days >= refit_every_days:
            fitted = fit(recs, as_of, params) or fitted
        if fitted is None:
            continue
        prior = [r for r in recs if r["start_utc"] < as_of.isoformat()]
        base = {k: (sum(_outcomes(r)[k] for r in prior) + 1.0) / (len(prior) + 2.0) for k in MARKETS}
        for g in games:
            if goalies == "actual":
                hg = [(g["starters"]["home"], 1.0)]
                ag = [(g["starters"]["away"], 1.0)]
            else:
                hg = fitted.goalie_mix(g["home"]) or [(None, 1.0)]
                ag = fitted.goalie_mix(g["away"]) or [(None, 1.0)]
            dist = fitted.distribution(g["home"], g["away"], hg, ag)
            probs = {"home_win": dist.h2h("a")[0], "o5.5": dist.total("over", 5.5)[0],
                     "o6.5": dist.total("over", 6.5)[0], "home-1.5": dist.spread("a", -1.5)[0],
                     "away-1.5": dist.spread("b", -1.5)[0]}
            out.append(Pred(game_id=g["game_id"], start=g["start_utc"], probs=probs, outcome=_outcomes(g),
                            base=base, lam=(dist.exp_base_home, dist.exp_base_away)))
    return out


def _ll(p: float, y: int) -> float:
    p = min(max(p, EPS), 1 - EPS)
    return -(y * math.log(p) + (1 - y) * math.log(1 - p))


def summarize(preds: Sequence[Pred]) -> dict[str, dict]:
    """Per marknad: log-loss och Brier för modell och baslinje, skillnaden med standardfel (parad),
    snittsannolikhet mot utfallsandel (kalibrering i stort)."""
    res: dict[str, dict] = {}
    n = len(preds)
    for k in MARKETS:
        d = [_ll(p.probs[k], p.outcome[k]) - _ll(p.base[k], p.outcome[k]) for p in preds]
        mean_d = sum(d) / n
        sd = math.sqrt(sum((x - mean_d) ** 2 for x in d) / max(n - 1, 1))
        res[k] = {
            "n": n,
            "ll_model": sum(_ll(p.probs[k], p.outcome[k]) for p in preds) / n,
            "ll_base": sum(_ll(p.base[k], p.outcome[k]) for p in preds) / n,
            "brier_model": sum((p.probs[k] - p.outcome[k]) ** 2 for p in preds) / n,
            "brier_base": sum((p.base[k] - p.outcome[k]) ** 2 for p in preds) / n,
            "diff": mean_d, "se": sd / math.sqrt(n),
            "mean_p": sum(p.probs[k] for p in preds) / n, "rate": sum(p.outcome[k] for p in preds) / n,
        }
    return res


def calibration(preds: Sequence[Pred], key: str = "home_win", bins: int = 8) -> list[tuple[float, float, int]]:
    """[(snitt modell, utfallsandel, antal)] i lika stora grupper sorterade på modellens sannolikhet."""
    s = sorted(preds, key=lambda p: p.probs[key])
    out = []
    for i in range(bins):
        chunk = s[i * len(s) // bins:(i + 1) * len(s) // bins]
        if chunk:
            out.append((sum(p.probs[key] for p in chunk) / len(chunk),
                        sum(p.outcome[key] for p in chunk) / len(chunk), len(chunk)))
    return out
