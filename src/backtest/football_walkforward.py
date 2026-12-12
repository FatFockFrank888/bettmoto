"""Walk-forward-studie för fotbollsmodellen (src/models/football_model.py) MOT STÄNGNINGSODDSEN.

Varje liga för sig: modellen anpassas en gång i veckan på matcher FÖRE veckan och förutsäger veckans
matcher. Jämförelserna (samma utfall för alla):
  1. log-loss mot marknaden: 1X2 (tre utfall) och Över/Under 2.5, marknad = Pinnacles stängning
     deviggad (skarpast) där den finns, annars snittstängningen;
  2. blandning: p ~ modell^w x marknad^(1-w) - w väljs på valideringen; ett w > 0 som förbättrar
     testet betyder att modellen tillför information som marknaden saknar (även om den ensam är sämre);
  3. spelsimulering med BettMotos regler: edge 3.2-11 % mot SNITTPRISET (proxy för Kambi), platt
     insats. Varje spel värderas dessutom mot Pinnacles deviggade stängning ("värde mot skarp
     stängning") - är den negativ är edgen en illusion, oavsett resultat.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional, Sequence

from src.models.football_model import FootballParams, ah_settle, fit

EPS = 1e-9


def devig(odds: Optional[Sequence[float]]) -> Optional[tuple[float, ...]]:
    """Same rule as live (grundregler.md): power for three-way (1X2, as kambi_football/references do),
    multiplicative for two-way. Before 2026-12-12 the backtest used multiplicative for 1X2 too."""
    if not odds:
        return None
    if len(odds) == 3:
        from src.data_fetchers.references import devig_power
        return tuple(devig_power(list(odds)))
    inv = [1.0 / o for o in odds]
    s = sum(inv)
    return tuple(v / s for v in inv)


@dataclass
class FPred:
    league: str
    season: str
    date: str
    home: str
    away: str
    p_x: tuple[float, float, float]
    p_over: float
    ah: Optional[tuple[float, float, float]]       # (vinst, push, förlust) för hemmalagets linje
    rec: dict


def walk_forward(records: Sequence[dict], test_from: str, test_to: str, params: FootballParams = FootballParams(),
                 leagues: Optional[Sequence[str]] = None, refit_days: int = 7) -> list[FPred]:
    out: list[FPred] = []
    for lg in leagues or sorted({r["league"] for r in records}):
        recs = [r for r in records if r["league"] == lg]
        test = [r for r in recs if test_from <= r["date"] < test_to]
        if not test:
            continue
        start = date.fromisoformat(test[0]["date"])
        end = date.fromisoformat(test_to)
        d = start
        while d < end:
            nxt = d + timedelta(days=refit_days)
            week = [r for r in test if d.isoformat() <= r["date"] < nxt.isoformat()]
            if week:
                f = fit(recs, d, params, current_season=week[0]["season"])
                if f is not None:
                    for r in week:
                        dist = f.distribution(r["home"], r["away"])
                        out.append(FPred(lg, r["season"], r["date"], r["home"], r["away"], dist.x12(), dist.over(2.5),
                                         dist.ah_home(r["ah_line"]) if r["ah_line"] is not None else None, r))
            d = nxt
    return out


def _outcome(r: dict) -> int:
    return 0 if r["hg"] > r["ag"] else 1 if r["hg"] == r["ag"] else 2


def _market_x(r: dict, source: str) -> Optional[tuple[float, ...]]:
    return devig(r["x_pin"]) if source == "pin" else devig(r["x_avg"]) if source == "avg" else (
        devig(r["x_pin"]) or devig(r["x_avg"]))


def _market_ou(r: dict, source: str) -> Optional[float]:
    v = devig(r["ou_pin"]) if source == "pin" else devig(r["ou_avg"]) if source == "avg" else (
        devig(r["ou_pin"]) or devig(r["ou_avg"]))
    return v[0] if v else None


def _blend(pm: Sequence[float], pk: Sequence[float], w: float) -> list[float]:
    v = [max(a, EPS) ** w * max(b, EPS) ** (1 - w) for a, b in zip(pm, pk)]
    s = sum(v)
    return [x / s for x in v]


def _paired(d: list[float]) -> tuple[float, float, int]:
    n = len(d)
    if n < 2:
        return float("nan"), float("nan"), n
    m = sum(d) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in d) / (n - 1))
    return m, sd / math.sqrt(n), n


def logloss_vs_market(preds: Sequence[FPred], source: str = "best", w: float = 1.0) -> dict:
    """Parad skillnad i log-loss: marknad minus modell (positivt = modellen/blandningen bättre)."""
    dx, dou = [], []
    llm_x = llk_x = 0.0
    for p in preds:
        mk = _market_x(p.rec, source)
        if mk:
            pm = _blend(p.p_x, mk, w)
            o = _outcome(p.rec)
            a, b = -math.log(max(pm[o], EPS)), -math.log(max(mk[o], EPS))
            dx.append(b - a)
            llm_x += a
            llk_x += b
        mo = _market_ou(p.rec, source)
        if mo is not None:
            pm = _blend((p.p_over, 1 - p.p_over), (mo, 1 - mo), w)
            y = 0 if p.rec["hg"] + p.rec["ag"] > 2.5 else 1
            dou.append(-math.log(max((mo, 1 - mo)[y], EPS)) + math.log(max(pm[y], EPS)))
    mx, sx, nx = _paired(dx)
    mo_, so_, no_ = _paired(dou)
    return {"x12": {"edge": mx, "se": sx, "n": nx, "ll_model": llm_x / max(nx, 1), "ll_market": llk_x / max(nx, 1)},
            "ou25": {"edge": mo_, "se": so_, "n": no_}}


def best_blend(preds: Sequence[FPred], source: str = "best") -> float:
    grid = [i / 20 for i in range(21)]
    return max(grid, key=lambda w: logloss_vs_market(preds, source, w)["x12"]["edge"]
               + logloss_vs_market(preds, source, w)["ou25"]["edge"])


def bet_sim(preds: Sequence[FPred], edge_lo: float = 3.2, edge_hi: float = 11.0, w: float = 1.0) -> dict:
    """Platta spel (1 enhet) där modellens edge mot SNITTPRISET ligger i fönstret. Per marknad: antal, ROI,
    standardfel och värde mot Pinnacles deviggade stängning (där den finns)."""
    res: dict[str, dict] = {}

    def add(market, pnl, ev_pin):
        s = res.setdefault(market, {"n": 0, "pnl": [], "ev_pin": []})
        s["n"] += 1
        s["pnl"].append(pnl)
        if ev_pin is not None:
            s["ev_pin"].append(ev_pin)

    for p in preds:
        r = p.rec
        mk = _market_x(r, "best")
        if r["x_avg"] and mk:
            pm = _blend(p.p_x, mk, w)
            pin = devig(r["x_pin"])
            o = _outcome(r)
            for k in range(3):
                odds = r["x_avg"][k]
                edge = (pm[k] * odds - 1) * 100
                if edge_lo <= edge <= edge_hi:
                    add("1X2", (odds - 1) if o == k else -1.0, (odds * pin[k] - 1) if pin else None)
        mo = _market_ou(r, "best")
        if r["ou_avg"] and mo is not None:
            pm = _blend((p.p_over, 1 - p.p_over), (mo, 1 - mo), w)
            pin = devig(r["ou_pin"])
            y = 0 if r["hg"] + r["ag"] > 2.5 else 1
            for k in range(2):
                odds = r["ou_avg"][k]
                edge = (pm[k] * odds - 1) * 100
                if edge_lo <= edge <= edge_hi:
                    add("Ö/U 2.5", (odds - 1) if y == k else -1.0, (odds * pin[k] - 1) if pin else None)
        if p.ah and r["ah_avg"] and r["ah_line"] is not None and w >= 1.0:
            win, push, loss = p.ah
            for side, odds in (("home", r["ah_avg"][0]), ("away", r["ah_avg"][1])):
                pw, pl = (win, loss) if side == "home" else (loss, win)
                ev = pw * (odds - 1) - pl
                if edge_lo <= ev * 100 <= edge_hi:
                    s = ah_settle(r["hg"], r["ag"], r["ah_line"]) * (1 if side == "home" else -1)
                    pnl = s * (odds - 1) if s > 0 else s
                    add("AH", pnl, None)
    out = {}
    for m, s in res.items():
        n = s["n"]
        mean = sum(s["pnl"]) / n
        sd = math.sqrt(sum((x - mean) ** 2 for x in s["pnl"]) / max(n - 1, 1))
        out[m] = {"n": n, "roi_pct": mean * 100, "se_pct": sd / math.sqrt(n) * 100,
                  "ev_pin_pct": (sum(s["ev_pin"]) / len(s["ev_pin"]) * 100) if s["ev_pin"] else None,
                  "n_pin": len(s["ev_pin"])}
    return out
