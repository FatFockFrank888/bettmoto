"""Prövning av öppna förslag (2026-11-30). Ett förslag (status SUGGESTED) kan tas ända till matchstart -
men marknaden och modellen rör sig: en sen strykning, ett rasande odds. Varje live-körning prövar
därför matchens öppna förslag mot den NYA analysen och drar tillbaka det som inte längre håller
(status WITHDRAWN, Telegram-besked). Tagna spel (PENDING) rörs aldrig.

Skäl att dra tillbaka (det första som gäller):
  * matchen är spärrad (anomali > 11 % på en huvudlinje, osäker rotationsspelare, rotationsspelare
    borta utan mätbar data) - samma spärrar som stoppar nya förslag;
  * linjen finns inte längre hos något bolag (bolagen drar ofta marknaden vid nyheter);
  * edgen till dagens bästa pris är under WITHDRAW_EDGE_PCT. Golvet för NYA förslag är 3.2 % - den
    lägre gränsen ger hysteres, så att ett förslag inte dras tillbaka och skickas om vartannat.
Ett dataavbrott (ingen odds-hämtning alls, STAT-API nere) är inget bevis mot spelet - då görs ingen
prövning alls (anroparen anropar inte den här modulen).
"""
from __future__ import annotations

from typing import Iterable, Optional

from src.agents.decision_engine import DecisionResult

WITHDRAW_EDGE_PCT = 1.5


def anomaly_block(decisions: Iterable[DecisionResult]) -> Optional[str]:
    """Samma matchspärr som bet_selector: REJECT_ANOMALY på någon huvudlinje."""
    for d in decisions:
        if d.stealth_status == "REJECT_ANOMALY" and d.is_main_line:
            return f"anomali i matchen ({d.selection}: edge {d.edge_pct:.1f} %, över 11 %-spärren)"
    return None


def withdraw_reason(row: dict, decisions: list[DecisionResult], blocked: Optional[str],
                    offered: Optional[set[tuple[str, str]]] = None) -> Optional[str]:
    """None = förslaget håller fortfarande. `offered` = {(market, selection)} som bolagen faktiskt
    erbjuder just nu: en linje som erbjuds men som modellen inte kunde prissätta (saknas därför i
    `decisions`) är ett modellbortfall, inget bevis mot spelet - förslaget behålls (granskningsfynd)."""
    if blocked:
        return blocked
    d = next((x for x in decisions if x.market == row["market"] and x.selection == row["selection"]), None)
    if d is None:
        if offered is not None and (row["market"], row["selection"]) in offered:
            return None
        return "linjen finns inte längre hos Paf, Svenska Spel eller ATG"
    if d.stealth_status == "REJECT_ANOMALY":
        return f"edge nu {d.edge_pct:.1f} % – över 11 %-spärren (misstänkt data eller missad nyhet)"
    if d.edge_pct < WITHDRAW_EDGE_PCT:
        return f"edge nu {d.edge_pct:.1f} % vid odds {d.odds:.2f} (var {row['edge_pct']:.1f} % vid {row['odds']:.2f})"
    return None
