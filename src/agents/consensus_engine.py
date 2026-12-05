"""KONSENSUSMOTORN fas B (2026-12-01): rättvis sannolikhet ur skarpa källor -> spel på Kambi.

Rena funktioner (inga nätverksanrop, ingen databas) - orkestreringen ligger i reference_shadow.py.

RÄTTVIS SANNOLIKHET (fair_prob)
  Viktat medel i logit-rum av källornas deviggade sannolikheter för EXAKT samma linje.
  Källkontroll: minst två källor och högst AGREE_MAX isär. En linje som bara Pinnacle har (alt-linjer)
  godtas bara om marknadens huvudlinje har minst två eniga källor inklusive Pinnacle - då är matchen
  och reglerna bevisat rätt kopplade.

VIKTER (estimate_weights) - skattade ur data, inga handpåläggningar
  För avgjorda linjer: hur långt varje källas TIDIGA pris (först sett >= 3 h före start) låg från de ANDRA
  källornas färska stängning (logit-fel, lämna-en-utanför). Vikt = 1 / medelkvadratfel, krympt mot SOURCE_PRIOR med
  PRIOR_N linjers tyngd - en ny källa börjar på priorn och tar över när data finns.

BESLUT
  värde = Kambi-odds x rättvis sannolikhet - 1. Spel när VALUE_MIN <= värde <= VALUE_MAX och marknaden är
  släppt (gate_transition). Alt-linjer bara med sannolikhet i [0.20, 0.80]. Högst ett spel per match och
  dimension (sida/total), högst värde vinner. Insats: 0.20 Kelly, max 2.5 % av bankrullen,
  max(100, round(insats / 50) x 50) - CLAUDE.md avsnitt 2.

SLÄPP/STÄNG PER MARKNAD (sport:marknad) efter CLV mot Pinnacles stängning (användarens val 2026-12-01:
  "snabbt bevis"): släpps när >= GATE_MIN_N av motorns skuggbeslut (engine_shadow: en per match och
  marknad, oddset när beslutet hade fattats) har snitt-CLV minst GATE_T standardfel över 0; stängs när
  snittet för de senaste GATE_OFF_WINDOW är negativt. En stängd marknad prövas sedan bara på nya beslut.
"""
from __future__ import annotations

import math
from typing import Optional

VALUE_MIN = 0.02
VALUE_MAX = 0.15
WITHDRAW_VALUE = 0.005          # hysteres: ett förslag dras tillbaka först under 0.5 %
AGREE_MAX = 0.04
ALT_PROB_RANGE = (0.20, 0.80)
SOURCE_PRIOR = {"pinnacle": 0.6, "draftkings": 0.2, "smarkets": 0.2}
PRIOR_N = 100
EARLY_HOURS = 3.0
GATE_MIN_N = 50
GATE_T = 2.0
GATE_OFF_WINDOW = 100
FRACTIONAL_KELLY = 0.20
MAX_BANKROLL_PCT = 0.025
DIMENSION = {"h2h": "side", "spreads": "side", "totals": "total"}
# Fotboll (fas C, propsbotens beprövade regler): 1X2, handikapp och total hänger ihop -> ETT spel per match;
# värde över 10 % = gammal linje/fel match/nyhet; odds 1.40-6.00; Pinnacles insatstak >= 500 (lägre = svag
# liga, linjen inte skarp) - och då räcker Pinnacle ensam som referens (mindre ligor saknar oftast andra).
SPORT_VALUE_MAX = {"soccer": 0.10}
SPORT_ODDS_RANGE = {"soccer": (1.40, 6.00)}
PIN_MIN_LIMIT = {"soccer": 500.0}


def dimension(sport: str, market: str) -> str:
    return "match" if sport == "soccer" else DIMENSION.get(market, market)


def _logit(p: float) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def _sig(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def estimate_weights(errors: dict[str, list[float]]) -> dict[str, float]:
    """errors[källa] = logit-fel mot Pinnacles stängning. Returnerar normerade vikter (summa 1)."""
    data: dict[str, float] = {}
    for s, es in errors.items():
        if es:
            mse = max(sum(e * e for e in es) / len(es), 1e-4)
            data[s] = 1.0 / mse
    tot = sum(data.values())
    srcs = set(SOURCE_PRIOR) | set(errors)
    w = {}
    for s in srcs:
        n = len(errors.get(s, []))
        wd = data[s] / tot if s in data and tot > 0 else 0.0
        w[s] = (n * wd + PRIOR_N * SOURCE_PRIOR.get(s, 0.1)) / (n + PRIOR_N)
    t = sum(w.values())
    return {s: v / t for s, v in w.items()}


def agree(fairs: dict[str, float]) -> bool:
    vals = list(fairs.values())
    return len(vals) >= 2 and max(vals) - min(vals) <= AGREE_MAX


def fair_prob(fairs: dict[str, float], weights: dict[str, float], main_ok: bool,
              solo_ok: bool = False) -> Optional[float]:
    """solo_ok: Pinnacle ensam godtas även utan bekräftad huvudlinje (fotboll med tillräckligt insatstak)."""
    fairs = {s: v for s, v in fairs.items() if v is not None and 0 < v < 1}
    if len(fairs) >= 2:
        if not agree(fairs):
            return None
    elif not (len(fairs) == 1 and "pinnacle" in fairs and (main_ok or solo_ok)):
        return None
    ws = {s: weights.get(s, 0.1) for s in fairs}
    tot = sum(ws.values())
    return _sig(sum(ws[s] * _logit(v) for s, v in fairs.items()) / tot)


def kelly_stake(p: float, odds: float, bankroll: float) -> float:
    if odds <= 1 or bankroll <= 0:
        return 0.0
    f = (p * odds - 1) / (odds - 1)
    if f <= 0:
        return 0.0
    raw = min(FRACTIONAL_KELLY * f, MAX_BANKROLL_PCT) * bankroll
    return float(max(100, round(raw / 50) * 50))


def eligible(value: float, p: float, is_main: bool, sport: str = "", odds: Optional[float] = None) -> bool:
    if not (VALUE_MIN <= value <= SPORT_VALUE_MAX.get(sport, VALUE_MAX)):
        return False
    rng = SPORT_ODDS_RANGE.get(sport)
    if rng and odds is not None and not (rng[0] <= odds <= rng[1]):
        return False
    return is_main or ALT_PROB_RANGE[0] <= p <= ALT_PROB_RANGE[1]


def _mean_se(xs: list[float]) -> tuple[float, float]:
    n = len(xs)
    m = sum(xs) / n
    if n < 2:
        return m, float("inf")
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))
    return m, sd / math.sqrt(n)


PROPS_OUTCOME_MIN_N = 150
PROPS_OUTCOME_T = 2.0


def outcome_gate(edges: list[float]) -> tuple[bool, str]:
    """Props (2026-12-05): CLV mot en stängning från SAMMA källa som beslutet kan bli positiv bara av att källan är
    sen - därför krävs även att referensens sannolikheter förutsäger de faktiska utfallen bättre än Kambis.
    `edges` = Kambis log-loss minus referensens, per rättad linje (positivt = referensen bättre)."""
    n = len(edges)
    if n < PROPS_OUTCOME_MIN_N:
        return False, f"utfallsbevis {n}/{PROPS_OUTCOME_MIN_N} rättade linjer"
    m, se = _mean_se(edges)
    if se > 0 and m / se >= PROPS_OUTCOME_T:
        return True, f"utfall: referensen bättre än Kambi med {m:+.4f} ± {se:.4f} log-loss på {n} linjer"
    return False, f"utfall: {m:+.4f} ± {se:.4f} på {n} linjer (kräver {PROPS_OUTCOME_T:g} SE)"


def gate_transition(clvs: list[float], was_live: bool, outcome: Optional[tuple[bool, str]] = None
                    ) -> tuple[bool, str]:
    """clvs i tidsordning (äldst först). Returnerar (live, skäl). `outcome` (bara props) = resultatet av
    outcome_gate: utan det släpps ingen props-marknad. Stängning sker enbart på CLV (som övriga marknader)."""
    if was_live:
        recent = clvs[-GATE_OFF_WINDOW:]
        if recent and sum(recent) / len(recent) < 0:
            return False, f"snitt-CLV {100 * sum(recent) / len(recent):+.2f} % på de senaste {len(recent)}"
        return True, ""
    if len(clvs) >= GATE_MIN_N:
        m, se = _mean_se(clvs)
        if se > 0 and m / se >= GATE_T:
            if outcome is not None and not outcome[0]:
                return False, ""
            why = f"snitt-CLV {100 * m:+.2f} % ± {100 * se:.2f} på {len(clvs)} skuggspel"
            return True, why + (f"; {outcome[1]}" if outcome else "")
    return False, ""
