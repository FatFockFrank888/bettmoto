"""Matematiska kärnfunktioner: devigging och stealth-Kelly insatsstorlek (CLAUDE.md STEALTH-PROTOKOLL).

Inga gissningar: ogiltig indata (odds <= 1.0, tom lista, orimliga sannolikheter) ger ValueError
istället för ett tyst felaktigt resultat.
"""
from __future__ import annotations

from typing import TypedDict

EDGE_LOW: float = 0.032   # under detta: REJECT_LOW_EDGE
EDGE_HIGH: float = 0.110  # över detta: REJECT_ANOMALY (skydd mot felaktiga odds/limitering/missad skada)
FRACTIONAL_KELLY: float = 0.20
MAX_BANKROLL_PCT: float = 0.025
MIN_STAKE_SEK: float = 100.0
STAKE_ROUND_SEK: float = 50.0


class KellyResult(TypedDict):
    status: str                 # "PASS" | "REJECT_LOW_EDGE" | "REJECT_ANOMALY"
    edge_pct: float              # procent, kan vara negativ
    full_kelly_fraction: float   # f* = (p*O - 1) / (O - 1), före fractional/cap
    applied_fraction: float      # andel av bankrulle som faktiskt satsas (0.0 vid REJECT)
    stake_sek: float             # 0.0 vid REJECT, annars avrundat till närmaste 50-tal, min 100


def devig_multiplicative(odds: list[float]) -> list[float]:
    """Multiplicative devigging: p_i = 1/O_i, p_true_i = p_i / sum(p).

    Tar en lista decimalodds (>= 2 utfall, t.ex. [h2h_A, h2h_B]) och returnerar sanna
    sannolikheter (summerar till 1.0) utan spelbolagets marginal.
    """
    if len(odds) < 2:
        raise ValueError("devig_multiplicative kräver minst två odds (minst två utfall).")
    for o in odds:
        if o <= 1.0:
            raise ValueError(f"Ogiltiga decimalodds: {o} (måste vara > 1.0).")
    implied = [1.0 / o for o in odds]
    total = sum(implied)
    return [p / total for p in implied]


def calculate_stealth_kelly(true_prob: float, decimal_odds: float, bankroll: float) -> KellyResult:
    """Edge E = (p_true * O) - 1. REJECT_LOW_EDGE om E < 3.2%, REJECT_ANOMALY om E > 11.0%.
    Annars 0.20 Fractional Kelly, max 2.5% av bankrulle, avrundat till närmaste 50-tal SEK (min 100).
    """
    if not (0.0 <= true_prob <= 1.0):
        raise ValueError(f"true_prob måste vara mellan 0 och 1, fick {true_prob}.")
    if decimal_odds <= 1.0:
        raise ValueError(f"decimal_odds måste vara > 1.0, fick {decimal_odds}.")
    if bankroll <= 0:
        raise ValueError(f"bankroll måste vara > 0, fick {bankroll}.")

    edge = (true_prob * decimal_odds) - 1.0
    edge_pct = edge * 100.0
    b = decimal_odds - 1.0  # netto-odds (vinst per satsad krona)
    full_kelly_fraction = edge / b  # härlett: f* = (b*p - q) / b = (p*O - 1) / (O - 1) = E / b

    if edge < EDGE_LOW:
        return KellyResult(status="REJECT_LOW_EDGE", edge_pct=edge_pct,
                            full_kelly_fraction=full_kelly_fraction, applied_fraction=0.0, stake_sek=0.0)
    if edge > EDGE_HIGH:
        return KellyResult(status="REJECT_ANOMALY", edge_pct=edge_pct,
                            full_kelly_fraction=full_kelly_fraction, applied_fraction=0.0, stake_sek=0.0)

    applied_fraction = min(FRACTIONAL_KELLY * full_kelly_fraction, MAX_BANKROLL_PCT)
    raw_stake = applied_fraction * bankroll
    stake_sek = max(MIN_STAKE_SEK, round(raw_stake / STAKE_ROUND_SEK) * STAKE_ROUND_SEK)
    return KellyResult(status="PASS", edge_pct=edge_pct, full_kelly_fraction=full_kelly_fraction,
                        applied_fraction=applied_fraction, stake_sek=stake_sek)
