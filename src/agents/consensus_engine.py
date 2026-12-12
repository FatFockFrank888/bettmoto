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
    cap = MAX_BANKROLL_PCT * bankroll
    raw = min(FRACTIONAL_KELLY * f * bankroll, cap)
    stake = round(raw / 50) * 50
    if stake > cap:                      # rounding up must not break the 2.5 % cap (2026-12-12): round down
        stake = math.floor(cap / 50) * 50
    return float(max(100, stake))


def eligible(value: float, p: float, is_main: bool, sport: str = "", odds: Optional[float] = None) -> bool:
    if not (VALUE_MIN <= value <= SPORT_VALUE_MAX.get(sport, VALUE_MAX)):
        return False
    rng = SPORT_ODDS_RANGE.get(sport)
    if rng and odds is not None and not (rng[0] <= odds <= rng[1]):
        return False
    return is_main or ALT_PROB_RANGE[0] <= p <= ALT_PROB_RANGE[1]


# STYRKEPOÄNG 1-10 (2026-12-05). Ett hjälpmedel för att värdera förslag - FILTRERAR INGET och rör inte insatsen.
# Poängen säger hur mycket som talar för spelet (källor, värde, referensens rörelse, prisbild, tid, odds), INTE
# hur troligt det är att vinna. Vikterna är handsatta tills CLV per poängnivå visar något annat (kalibreras mot
# engine_shadow/utfall när data finns) - ändra dem då, aldrig på känsla.
STRENGTH_WEIGHTS = {"sources": 0.30, "edge": 0.25, "move": 0.20, "price": 0.10, "time": 0.10, "odds": 0.05}
_EDGE_CURVE = ((0.0, 0.10), (0.02, 0.30), (0.03, 0.70), (0.045, 1.0), (0.06, 1.0), (0.08, 0.55), (0.10, 0.30))
# Sportprofiler (2026-12-05). Fotbollens värden är de ursprungliga. Övriga sporter har bredare värdetak (15 %) och
# oddsintervall (favoriter i tennis/NBA), annars samma form - ANTAGANDEN tills CLV per poängnivå kalibrerar dem.
STRENGTH_PROFILES = {
    "soccer": {"edge": _EDGE_CURVE, "odds": ((1.40, 0.6), (1.60, 1.0), (3.50, 1.0), (6.00, 0.3)),
               "time_full": 8.0, "time_min": 24.0},
    "default": {"edge": _EDGE_CURVE + ((0.15, 0.10),),
                "odds": ((1.15, 0.5), (1.40, 0.9), (1.60, 1.0), (3.50, 1.0), (6.00, 0.5), (10.0, 0.2)),
                "time_full": 6.0, "time_min": 24.0},
    "tennis": {"edge": _EDGE_CURVE + ((0.15, 0.10),),
               "odds": ((1.15, 0.5), (1.40, 0.9), (1.60, 1.0), (3.50, 1.0), (6.00, 0.5), (10.0, 0.2)),
               "time_full": 4.0, "time_min": 24.0},
}
LIQUIDITY_FULL = 3000.0         # Pinnacles insatstak som räknas som full likviditet
MOVE_FULL = 0.03                # referensens rörelse (sannolikhet) som ger yttersta poäng åt endera hållet
PRICE_GAP_BAD = 0.08            # bästa Kambi-priset så mycket över övriga bolag = ensamt avvikande pris


def _interp(x: float, pts: tuple) -> float:
    if x <= pts[0][0]:
        return pts[0][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return pts[-1][1]


def _clamp(x: float) -> float:
    return min(max(x, 0.0), 1.0)


def strength(value: float, odds: float, fairs: dict[str, float], pin_limit: Optional[float] = None,
             open_fairs: Optional[dict[str, Optional[float]]] = None,
             kambi_prices: Optional[list[float]] = None, hours_left: Optional[float] = None,
             sport: str = "soccer") -> dict:
    """Returnerar {"score": 1-10, "parts": {del: 1-10}}. Saknad uppgift ger neutral delpoäng (0.5), aldrig
    straff eller bonus - så ett spel inte får höga poäng på något som inte är mätt."""
    prof = STRENGTH_PROFILES.get(sport) or STRENGTH_PROFILES["default"]
    vals = [v for v in fairs.values() if v is not None]
    n = len(vals)
    spread = (max(vals) - min(vals)) if n >= 2 else 0.0
    count_s = 0.40 if n <= 1 else 0.70 if n == 2 else 0.85
    if n >= 2:
        count_s += 0.15 * (1.0 - min(spread / AGREE_MAX, 1.0))
    liq = 0.40 if pin_limit is None else _clamp(pin_limit / LIQUIDITY_FULL)
    c_sources = 0.75 * count_s + 0.25 * liq

    c_edge = _interp(value, prof["edge"])

    moves = [fairs[s] - o for s, o in (open_fairs or {}).items() if o is not None and fairs.get(s) is not None]
    # Referensen har rört sig MOT vårt spel (sannolikheten upp sedan öppning) = bekräftelse; bort = värdet smälter.
    c_move = 0.5 if not moves else _clamp(0.5 + 0.5 * (sum(moves) / len(moves)) / MOVE_FULL)

    ps = sorted(p for p in (kambi_prices or []) if p and p > 1)
    if len(ps) < 2:
        c_price = 0.5
    else:
        others = ps[:-1]
        mid = (others[len(others) // 2] + others[(len(others) - 1) // 2]) / 2
        gap = ps[-1] / mid - 1
        c_price = _clamp(1.0 - 0.7 * gap / PRICE_GAP_BAD)

    if hours_left is None:
        c_time = 0.5
    elif hours_left <= prof["time_full"]:
        c_time = 1.0
    else:
        c_time = _clamp(1.0 - 0.6 * (hours_left - prof["time_full"]) / (prof["time_min"] - prof["time_full"]))

    c_odds = _interp(odds, prof["odds"])

    parts = {"sources": c_sources, "edge": c_edge, "move": c_move, "price": c_price, "time": c_time, "odds": c_odds}
    total = sum(STRENGTH_WEIGHTS[k] * v for k, v in parts.items())
    to10 = lambda c: int(min(max(round(1 + 9 * c), 1), 10))
    return {"score": to10(total), "parts": {k: to10(v) for k, v in parts.items()}}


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
