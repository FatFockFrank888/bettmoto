"""Prövning av öppna förslag (2026-11-30). Ett förslag (status SUGGESTED) kan tas ända till matchstart -
men marknaden och modellen rör sig: en sen strykning, ett rasande odds. Varje live-körning prövar
därför matchens öppna förslag mot den NYA analysen och drar tillbaka det som inte längre håller
(status WITHDRAWN, Telegram-besked). Tagna spel (PENDING) rörs aldrig.

Skäl att dra tillbaka (användarens regel 2026-12-08 - bara dessa två):
  * oddset har sjunkit under förslagets "spelbar till" (min_odds) - spelet går inte längre att ta med värde;
  * linjen finns inte längre hos något bolag (bolagen drar ofta marknaden vid nyheter).
Matchspärrar och edge < golvet stoppar bara NYA förslag, de drar inte längre tillbaka öppna.
Ett dataavbrott (ingen odds-hämtning alls, STAT-API nere) är inget bevis mot spelet - då görs ingen
prövning alls (anroparen anropar inte den här modulen).
"""
from __future__ import annotations

from typing import Iterable, Optional

from src.agents.decision_engine import DecisionResult

def anomaly_block(decisions: Iterable[DecisionResult]) -> Optional[str]:
    """Samma matchspärr som bet_selector: REJECT_ANOMALY på någon huvudlinje."""
    for d in decisions:
        if d.stealth_status == "REJECT_ANOMALY" and d.is_main_line:
            return f"anomali i matchen ({d.selection}: edge {d.edge_pct:.1f} %, över 11 %-spärren)"
    return None


def withdraw_reason(row: dict, decisions: list[DecisionResult], blocked: Optional[str],
                    offered: Optional[set[tuple[str, str]]] = None) -> Optional[str]:
    """None = förslaget håller fortfarande. Användarens regel (2026-12-08): dra bara tillbaka när oddset
    sjunkit under förslagets "spelbar till" (min_odds) eller spellinan är borta. `blocked` (matchspärr) och
    edge/anomali ger ingen indragning längre - de stoppar bara NYA förslag.
    `offered` = {(market, selection)} som bolagen faktiskt erbjuder nu: en linje som erbjuds men som modellen
    inte kunde prissätta (saknas därför i `decisions`) är ett modellbortfall, inget bevis mot spelet."""
    d = next((x for x in decisions if x.market == row["market"] and x.selection == row["selection"]), None)
    if d is None:
        if offered is not None and (row["market"], row["selection"]) in offered:
            return None
        return "linjen finns inte längre hos Paf, Svenska Spel eller ATG"
    min_odds = row.get("min_odds")
    if min_odds and d.odds < min_odds - 1e-9:
        return f"oddset {d.odds:.2f} är under spelbar till {min_odds:.2f} (var {row['odds']:.2f})"
    return None
