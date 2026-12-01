"""Spelarmarknader hos Paf / Svenska Spel / ATG (Kambi), verifierat live 2026-11-30:
  * NBA-props är TVÅSIDIGA (OT_OVER/OT_UNDER) med EN linje per spelare och marknad, t.ex.
    "Points scored by the player - Including Overtime", Ausar Thompson 12.5: 1.86 / 1.87;
  * marginalen är hög (~7 %, 1/1.86 + 1/1.87 = 1.072) - edge mäts mot det spelbara priset;
  * "X+"-stegar ("14+ Points Scored ...") och kvarts-/halvleksmarknader används INTE (stealth:
    bara huvudlinjen per spelare, och de ensidiga stegarna går inte att devigga korrekt).
Devig: multiplikativ per bolag, sannolikheten = snittet över de bolag som har linjen (samma princip
som kambi_odds.find_lines); bästa pris = högsta odds bland bolagen.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from src.data_fetchers import kambi_odds as kambi
from src.utils.math_utils import devig_multiplicative
from src.utils.net_utils import FetchJson, http_get_json

log = logging.getLogger(__name__)

# Kambis engelska etikett -> vår marknadsnyckel. Kombinationsmarknaderna har egna etiketter.
NBA_PROP_CRITERIA: dict[str, str] = {
    "Points scored by the player - Including Overtime": "pts",
    "Rebounds by the player - Including Overtime": "reb",
    "Assists by the player - Including Overtime": "ast",
    "3-point field goals made by the player - Including Overtime": "fg3m",
    "Points & Rebounds by the player - Including Overtime": "pr",
    "Points & Assists by the player - Including Overtime": "pa",
    "Rebounds & Assists by the player - Including Overtime": "ra",
    "Points, Rebounds & Assists by the player - Including Overtime": "pra",
}
# NHL (verifierat live 2026-12-01, paf): EN linje per spelare, betOfferType "Player Occurrence Line".
#   skott: OT_OVER/OT_UNDER (t.ex. 1.5 / 2.5); powerplay-poäng: OT_YES/OT_NO "at least 1" (line 1000) =
#   över/under 0.5. Etiketten för PP har dubbla mellanslag hos Kambi - jämförs normaliserat.
#   Skott utan spelare (lag-/matchtotaler) och "To score"/"at least 2 points" m.fl. läses inte.
NHL_PROP_CRITERIA: dict[str, str] = {
    "Player's shots on goal - Including Overtime": "sog",
    "Player To score at least 1 Power Play Points - Including Overtime": "ppp",
}
MARKET_LABELS_SV: dict[str, str] = {"pts": "Poäng", "reb": "Returer", "ast": "Assist", "fg3m": "Trepoängare",
                                    "pr": "Poäng + returer", "pa": "Poäng + assist", "ra": "Returer + assist",
                                    "pra": "Poäng + returer + assist", "sog": "Skott på mål",
                                    "ppp": "Powerplay-poäng"}


def _norm_label(label: str) -> str:
    return " ".join(str(label).lower().split())


@dataclass(frozen=True)
class PropLine:
    player: str                     # Kambis namn ("Ausar Thompson")
    market: str                     # pts/reb/ast/fg3m/pr/pa/ra/pra
    line: float
    over_price: float               # bästa pris bland bolagen
    under_price: float
    over_book: str
    under_book: str
    p_over: float                   # deviggad marknadssannolikhet (snitt över bolagen)
    n_books: int
    prices: tuple[tuple[str, float, float], ...]   # (bolag, över, under)


def _kambi_name(raw: str) -> str:
    """Kambi skriver ibland "Efternamn, Förnamn" - vänd till "Förnamn Efternamn"."""
    if "," in raw:
        last, first = [p.strip() for p in raw.split(",", 1)]
        return f"{first} {last}".strip()
    return raw.strip()


def parse_props(betoffers: list[dict], criteria: Optional[dict[str, str]] = None
                ) -> dict[tuple[str, str], tuple[float, float, float]]:
    """{(spelare, marknad): (linje, överpris, underpris)} för ETT bolag. En spelare/marknad med mer
    än en linje, ett avstängt utfall eller bara en sida hoppas över (vi vet inte vilken som gäller).
    Ja/Nej-marknader ("minst 1") tolkas som över/under 0.5."""
    lookup = {_norm_label(k): v for k, v in (criteria or NBA_PROP_CRITERIA).items()}
    raw: dict[tuple[str, str], dict[float, dict[str, float]]] = {}
    for bo in betoffers:
        if not isinstance(bo, dict):
            continue
        crit = bo.get("criterion") or {}
        market = lookup.get(_norm_label(crit.get("englishLabel") or ""))
        if market is None:
            continue
        for oc in bo.get("outcomes") or []:
            if not isinstance(oc, dict) or oc.get("status", "OPEN") != "OPEN":
                continue
            name, typ, line, odds = oc.get("participant"), oc.get("type"), oc.get("line"), oc.get("odds")
            if typ in ("OT_YES", "OT_NO") and line == 1000:
                typ, line = ("OT_OVER" if typ == "OT_YES" else "OT_UNDER"), 500
            if not name or typ not in ("OT_OVER", "OT_UNDER") or line is None or not odds:
                continue
            side = "over" if typ == "OT_OVER" else "under"
            raw.setdefault((_kambi_name(str(name)), market), {}).setdefault(line / 1000.0, {})[side] = odds / 1000.0
    out: dict[tuple[str, str], tuple[float, float, float]] = {}
    for key, by_line in raw.items():
        full = {ln: s for ln, s in by_line.items() if "over" in s and "under" in s}
        if len(full) != 1:
            if len(full) > 1:
                log.info("Kambi-props: %s har %d linjer - hoppar över (inte entydig huvudlinje).", key, len(full))
            continue
        (ln, s), = full.items()
        if s["over"] > 1.0 and s["under"] > 1.0:
            out[key] = (ln, s["over"], s["under"])
    return out


def fetch_game_props(matches_by_offering: dict[str, list], home: str, away: str, near_time: datetime,
                     fetch: FetchJson = http_get_json, sport: str = "nba",
                     criteria: Optional[dict[str, str]] = None) -> Optional[list[PropLine]]:
    """Alla huvudlinjer för matchen hos de bolag som har den. None = inget bolag har matchen.
    Ett bolag vars linje skiljer sig från de andras räknas för sig (olika linje = olika marknad)."""
    per_book: dict[str, dict[tuple[str, str], tuple[float, float, float]]] = {}
    for offering, matches in matches_by_offering.items():
        ev = kambi._find_event(sport, matches, home, away, near_time)   # type: ignore[arg-type]
        if ev is None:
            continue
        per_book[offering] = parse_props(kambi._fetch_betoffers(offering, ev.event_id, fetch), criteria)
    if not per_book:
        return None
    grouped: dict[tuple[str, str, float], list[tuple[str, float, float]]] = {}
    for book, props in per_book.items():
        for (player, market), (ln, over, under) in props.items():
            grouped.setdefault((player, market, ln), []).append((book, over, under))
    lines: list[PropLine] = []
    for (player, market, ln), quotes in grouped.items():
        p_overs = [devig_multiplicative([o, u])[0] for _, o, u in quotes]
        best_over = max(quotes, key=lambda q: q[1])
        best_under = max(quotes, key=lambda q: q[2])
        lines.append(PropLine(player=player, market=market, line=ln, over_price=best_over[1], under_price=best_under[2],
                              over_book=best_over[0], under_book=best_under[0], p_over=sum(p_overs) / len(p_overs),
                              n_books=len(quotes), prices=tuple(quotes)))
    return lines
