"""Agent 3 (FAS 1/5) - GRATIS, deterministisk ersättning för en Anthropic Opus-baserad syntes.

BESLUT 2026-11-30 (användarens uttryckliga val, se CLAUDE.md p.3 och Claudes minne
feedback_no_api_cost): ingen löpande Anthropic API-kostnad accepteras. Den här modulen väger
modellens matematiska utfall (Fas 3) mot deviggade marknadsodds (Fas 4) och kvalitativa
skadefaktorer (src/agents/injury_classifier.py, Fas 4) med RENA REGLER - ingen LLM.

Ren funktion: inga nätverks- eller databasanrop (persistering sker i src/sheets_sync/webhook_sender.py,
som bara skriver PASS-beslut till databasen - se dess moduldocstring för varför REJECT-beslut
medvetet INTE skrivs till analyzed_matches).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Optional

from pydantic import BaseModel, Field

from src.agents.injury_classifier import InjuryFact
from src.utils.math_utils import calculate_stealth_kelly

Market = Literal["h2h", "spreads", "totals"]
Sport = Literal["tennis", "nba"]


@dataclass(frozen=True)
class KeyFactor:
    """En (etikett, siffra)-post för besluts-JSON:ens 'nyckelfaktorer' (master-specen kräver
    siffror, inte bara text) - t.ex. KeyFactor('Elo-skillnad', 145.3, '')."""
    label: str
    value: float
    unit: str = ""

    def as_text(self) -> str:
        return f"{self.label}: {self.value:+.1f}{self.unit}"


class DecisionResult(BaseModel):
    """Fältnamn matchar src/database/db_manager.py:s analyzed_matches-kolumner rakt av, så
    webhook_sender.py kan skicka dem vidare utan omskrivning."""
    match_id: str
    sport: Sport
    match_name: str
    market: Market
    selection: str
    odds: float
    no_vig_prob: float
    model_prob: float
    edge_pct: float
    stake_sek: float
    stealth_status: Literal["PASS", "REJECT_LOW_EDGE", "REJECT_ANOMALY"]
    key_factors: list[str] = Field(default_factory=list)   # alltid siffersatta, se KeyFactor.as_text
    risk_flags: list[str] = Field(default_factory=list)


def _build_key_factors(diagnostics: dict[str, KeyFactor]) -> list[str]:
    """Tar upp till 3 diagnostikvärden (anroparen väljer vilka - modellspecifika, se Fas 3) och
    formaterar dem som siffersatta textrader. Tomt diagnostics-dict ger en tom lista (bättre än
    att hitta på en förklaring vi inte har underlag för)."""
    return [kf.as_text() for kf in list(diagnostics.values())[:3]]


def _build_risk_flags(
    stealth_status: str, edge_pct: float, injury_facts: list[InjuryFact], sport_fatigue_note: Optional[str],
) -> list[str]:
    flags: list[str] = []
    if stealth_status == "REJECT_ANOMALY":
        flags.append(
            f"Edge {edge_pct:.1f}% överstiger 11.0% - flaggat REJECT_ANOMALY (skydd mot felaktiga "
            "odds, limitering eller en missad skada). Kontrollera manuellt innan ev. undantag."
        )
    for fact in injury_facts:
        if fact.status in ("CONFIRMED_OUT", "DOUBTFUL", "MTO_WARNING"):
            flags.append(f"{fact.entity_name}: {fact.status} - {fact.impact_summary} (källa: {fact.source})")
        if fact.fatigue_flag:
            flags.append(f"{fact.entity_name}: trötthetsfaktor flaggad i nyhetstext ({fact.source}).")
    if sport_fatigue_note:
        flags.append(sport_fatigue_note)
    return flags


def evaluate_bet(
    *,
    match_id: str,
    sport: Sport,
    match_name: str,
    market: Market,
    selection: str,
    best_price: float,
    no_vig_prob: float,
    model_prob: float,
    bankroll_sek: float,
    key_diagnostics: dict[str, KeyFactor],
    injury_facts: Optional[list[InjuryFact]] = None,
    sport_fatigue_note: Optional[str] = None,
) -> DecisionResult:
    """Väger modellens sannolikhet (Fas 3) mot marknadens deviggade pris (Fas 4) via stealth-Kelly
    (math_utils), lägger på kvalitativa riskflaggor från redan klassificerade skadefakta (Fas 4),
    och returnerar ett fullständigt, validerat beslut - PASS eller REJECT_*, aldrig ett gissat tal.

    `key_diagnostics`: anroparen (tennis- eller NBA-specifik kod) väljer vilka 1-3 numeriska
    modellinterna värden som är mest relevanta att visa (t.ex. Elo-skillnad, SPW/RPW-edge för
    tennis; pace-/ORtg-differential för NBA) - decision_engine är sportagnostisk och hittar inte
    på egna siffror.
    """
    kelly = calculate_stealth_kelly(model_prob, best_price, bankroll_sek)
    risk_flags = _build_risk_flags(kelly["status"], kelly["edge_pct"], injury_facts or [], sport_fatigue_note)
    return DecisionResult(
        match_id=match_id, sport=sport, match_name=match_name, market=market, selection=selection,
        odds=best_price, no_vig_prob=no_vig_prob, model_prob=model_prob,
        edge_pct=kelly["edge_pct"], stake_sek=kelly["stake_sek"], stealth_status=kelly["status"],
        key_factors=_build_key_factors(key_diagnostics), risk_flags=risk_flags,
    )
