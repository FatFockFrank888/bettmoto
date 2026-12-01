"""Bet-selektor (Agent 3, etapp 3 - alla marknader och alt-linjer). GRATIS, deterministisk Python.

Varje match ger nu MÅNGA prisade utfall (h2h för båda sidor, varje spread-/handikapplinje för båda
sidor, varje total-linje över/under). Den här modulen:
  1. räknar modellens sannolikhet för VARJE utfall (anroparen ger en sportspecifik ProbFn),
  2. kör samma stealth-Kelly-bedömning (decision_engine.evaluate_bet) på varje,
  3. väljer HÖGST ETT spel per match och "dimension":
        sida  = h2h ELLER spreads (de är samma fråga - vem är bättre och med hur mycket - och ett
                spel på båda vore i praktiken dubbel exponering mot samma utfall),
        total = totals (oberoende av vem som vinner).

Regler (alla dokumenterade, inga dolda vikter):
  * PASS-kandidat med högst edge vinner dimensionen (lika edge -> huvudlinjen före alt-linje).
  * Alt-linje-spärr: spreads/totals används bara om modellens (villkorade) sannolikhet ligger i
    [0.20, 0.80]. Längre ut i svansarna är både normalfördelningen (NBA) och i.i.d.-Markov-
    antagandet (tennis) som minst tillförlitliga, och Kambis alt-linjer där är tunna - en "edge"
    där är oftare modellfel än marknadsfel.
  * Anomali-spärr (MATCHNIVÅ): om NÅGON huvudlinje (h2h, huvud-spread eller huvud-total) ger
    REJECT_ANOMALY (> 11 % edge) tas INGET riktigt spel i hela matchen - samma skydd mot missad
    skada/felaktiga odds som tidigare, utsträckt till alla marknader. Skärpt efter live-
    torrkörning 2026-11-30: Wizards-Hornets gav 35.7 % "edge" på sidan (modellen missade
    uppenbart något) men hade ändå föreslagit en total i samma match - en missad skada påverkar
    både marginal och total. Skuggspel i en dimension UTAN anomali sparas fortfarande (aldrig live);
    en PASS-kandidat där som spärren stoppar blir skuggspel med skälet "match_block" (etapp 4).
  * Skuggspel: finns ingen PASS i en dimension sparas den bästa REJECT_LOW_EDGE-kandidaten med
    POSITIV edge som skuggspel (aldrig live, graderas lokalt för jämförelse - användarens beslut),
    skäl "low_edge". main.py lägger till "questionable" (osäker rotationsspelare) och "totals_off".
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Literal, Optional

from src.agents.decision_engine import DecisionResult, KeyFactor, Sport, evaluate_bet
from src.agents.injury_classifier import InjuryFact
from src.data_fetchers.kambi_odds import MarketLine

log = logging.getLogger(__name__)

Dimension = Literal["side", "total"]
ProbFn = Callable[[MarketLine], Optional[tuple[float, float]]]   # -> (P(vinst), P(push)) eller None

ALT_LINE_PROB_MIN: float = 0.20
ALT_LINE_PROB_MAX: float = 0.80


def dimension_of(market: str) -> Dimension:
    return "total" if market == "totals" else "side"


def format_line(line: float, signed: bool) -> str:
    """-5.5 -> '-5.5', 5.0 -> '+5', 220.5 -> '220.5' (signed=False för totals)."""
    # Två decimaler: fotbollens kvartslinjer (2.25) får aldrig avrundas till 2.2.
    txt = f"{line:.2f}".rstrip("0").rstrip(".") if abs(line - round(line)) > 1e-9 else str(int(round(line)))
    if signed and line > 0:
        txt = "+" + txt
    return txt


def selection_label(line: MarketLine, names: dict[str, str]) -> tuple[str, str]:
    """(selection, pick): selection är den unika, läsbara etiketten ('Boston Celtics -5.5',
    'Over 220.5'); pick är det graderingen behöver (deltagarnamnet eller 'Over'/'Under')."""
    if line.market == "totals":
        pick = "Over" if line.side == "over" else "Under"
        return f"{pick} {format_line(line.line, signed=False)}", pick   # type: ignore[arg-type]
    if line.market == "x12" and line.side == "draw":
        return "Oavgjort", "Oavgjort"
    name = names[line.side]
    if line.market == "spreads":
        return f"{name} {format_line(line.line, signed=True)}", name   # type: ignore[arg-type]
    return name, name


@dataclass
class MatchContext:
    match_id: str
    sport: Sport
    match_name: str
    names: dict[str, str]                     # {"a": ..., "b": ...}
    start_time: Optional[str]                 # UTC ISO
    bankroll_sek: float
    key_diagnostics: dict[str, dict[str, KeyFactor]]   # per marknad: h2h/spreads/totals
    injury_facts: list[InjuryFact] = field(default_factory=list)
    sport_fatigue_note: Optional[str] = None
    analysis_for: Optional[Callable[[MarketLine], dict]] = None   # bygger analysvyns underlag
    extra_risk_flags: list[str] = field(default_factory=list)     # t.ex. NBA-skadejusteringens noter


def evaluate_lines(lines: list[MarketLine], prob_fn: ProbFn, ctx: MatchContext) -> list[DecisionResult]:
    """Ett DecisionResult per prisat utfall som modellen kan prissätta (prob_fn None -> hoppas över)."""
    out: list[DecisionResult] = []
    for ln in lines:
        probs = prob_fn(ln)
        if probs is None:
            continue
        p_win, p_push = probs
        if not (0.0 <= p_push < 1.0) or not (0.0 <= p_win <= 1.0 - p_push + 1e-12):
            log.warning("Ogiltig modellsannolikhet för %s %s %s: p_win=%s p_push=%s - hoppar över.",
                        ctx.match_id, ln.market, ln.line, p_win, p_push)
            continue
        model_prob = min(1.0, p_win / (1.0 - p_push))
        selection, pick = selection_label(ln, ctx.names)
        out.append(evaluate_bet(
            match_id=ctx.match_id, sport=ctx.sport, match_name=ctx.match_name, market=ln.market,
            selection=selection, best_price=ln.best_price, no_vig_prob=ln.true_prob, model_prob=model_prob,
            bankroll_sek=ctx.bankroll_sek, key_diagnostics=ctx.key_diagnostics.get(ln.market, {}),
            injury_facts=ctx.injury_facts, sport_fatigue_note=ctx.sport_fatigue_note,
            line=ln.line, pick=pick, bookmaker=ln.best_bookmaker, p_push=p_push, start_time=ctx.start_time,
            is_main_line=ln.is_main_line, extra_risk_flags=ctx.extra_risk_flags,
            analysis=(ctx.analysis_for(ln) if ctx.analysis_for else {}) | {
                "prices": [{"bookmaker": bm, "odds": price} for bm, price in ln.prices],
                "n_bookmakers": ln.n_bookmakers,
            },
        ))
    return out


def _within_alt_guard(d: DecisionResult) -> bool:
    return d.market == "h2h" or ALT_LINE_PROB_MIN <= d.model_prob <= ALT_LINE_PROB_MAX


@dataclass
class Selection:
    picks: list[DecisionResult] = field(default_factory=list)     # PASS - föreslås live
    shadows: list[DecisionResult] = field(default_factory=list)   # REJECT_LOW_EDGE med edge > 0
    notes: list[str] = field(default_factory=list)


def select_bets(decisions: list[DecisionResult]) -> Selection:
    sel = Selection()
    anomalous = {dimension_of(d.market) for d in decisions if d.stealth_status == "REJECT_ANOMALY" and d.is_main_line}
    if anomalous:
        sel.notes.append(f"Huvudlinje med REJECT_ANOMALY (> 11 % edge) i {sorted(anomalous)} - INGET riktigt spel "
                         "i matchen (en missad skada/felaktig data påverkar både sida och total).")
    for dim in ("side", "total"):
        in_dim = [d for d in decisions if dimension_of(d.market) == dim]
        if not in_dim or dim in anomalous:
            continue
        eligible = [d for d in in_dim if _within_alt_guard(d)]
        passes = [d for d in eligible if d.stealth_status == "PASS"]
        if passes:
            best = max(passes, key=lambda d: (d.edge_pct, d.is_main_line))
            if anomalous:
                # Matchspärren stoppar spelet, men kandidaten spåras som skuggspel - annars går det inte
                # att utvärdera om spärren kostar eller sparar pengar (etapp 4).
                sel.shadows.append(best.model_copy(update={"stealth_status": "REJECT_LOW_EDGE",
                                                           "shadow_reason": "match_block"}))
            else:
                sel.picks.append(best)
            continue
        near = [d for d in eligible if d.stealth_status == "REJECT_LOW_EDGE" and d.edge_pct > 0.0]
        if near:
            sel.shadows.append(max(near, key=lambda d: (d.edge_pct, d.is_main_line)).model_copy(
                update={"shadow_reason": "low_edge"}))
    return sel
