"""Kambis öppna oddsflöde - ny oddskälla som ERSÄTTER The Odds API (odds_fetcher.py) helt för
h2h/spreads/totals. Beslutat 2026-11-30: användarens tre bokmakare (Paf, Svenska Spel, ATG) körs
ALLA på Kambis plattform (verifierat mot oberoende branschkällor, inte gissat) - och The Odds API
innehåller INGEN av dem (verifierat live: 25 bokmakare i ett riktigt NBA-svar, ingen av de tre).
Det gamla odds_fetcher.py devoggade alltså mot bolag användaren faktiskt inte spelar hos.

Ingen nyckel, inga krediter - samma öppna JSON-flöde som bolagens egna sajter använder. Bas-URL:er
och "offering"-koder återanvända från användarens andra, redan fungerande projekt
(propsbot/sources/kambi_public.py, propsbot/settings.json:kambi_offerings) - paf="paf",
atg="atg", svenskaspel="svenskaspel".

VERIFIERAT LIVE 2026-11-30 (riktiga svar mot paf, inget gissat):
  - `listView/{sport}/all/all/all/matches.json` där {sport}="basketball" eller "tennis" - OBS:
    "nba" hör INTE till URL:en (`basketball/nba/...` ger 404) - NBA-matcher identifieras istället
    via path-strängen i svaret, exakt "Basketball / NBA".
  - NBA h2h-kriteriet heter "Moneyline - Including Overtime" (betOfferType "Match", två utfall,
    inga alternativa linjer - bara EN sådan betOffer per match).
  - Tennis h2h-kriteriet heter "Match Odds" (betOfferType "Match").
  - NBA spread/total ("Point Spread - Including Overtime" / "Total Points - Including Overtime")
    förekommer i MÅNGA kopior per match, en per alternativ linje - bara den med taggen
    "MAIN_LINE" i `tags` är huvudlinjen (resten är alt-lines och ska INTE användas). Moneyline
    hade ingen sådan tagg (behövs inte - bara en betOffer finns).
  - odds och line anges i tusendelar (2700 = 2.70 i decimalodds; -2500 = -2.5 poäng; 220500 =
    220.5 poäng).
  - Tennis-huvudtur (ATP/WTA) path-strängar inte ännu sedda live (lågsäsong/gap vid verifiering -
    bara Challenger/ITF/UTR fanns) - filtreras generellt på "ATP"/"WTA" i path-strängen, inte en
    hårdkodad exakt sträng, så det fungerar oavsett turneringsnivås exakta Kambi-namn.

Devigging: en match kan finnas hos 1-3 av bolagen (aldrig gissat vilka) - multiplikativ devigging
(math_utils.devig_multiplicative) görs ENDAST över de bolag som faktiskt har matchen, och
best_price är det bästa priset bland just dem (aldrig ett pris från ett bolag som inte erbjuder
matchen)."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal, Optional
from urllib.parse import urlencode

from src.utils.entity_resolver import normalize_name
from src.utils.math_utils import devig_multiplicative
from src.utils.net_utils import FetchJson, http_get_json

log = logging.getLogger(__name__)

BASES: tuple[str, ...] = (
    "https://eu-offering-api.kambicdn.com/offering/v2018",
    "https://eu-offering.kambicdn.org/offering/v2018",
)
OFFERINGS: tuple[str, ...] = ("paf", "svenskaspel", "atg")
ALLOWED_MARKETS: tuple[str, ...] = ("h2h", "spreads", "totals")

SportKey = Literal["nba", "atp", "wta"]

_SPORT_PATH: dict[str, str] = {"nba": "basketball", "atp": "tennis", "wta": "tennis"}
_LEAGUE_WORDS: dict[str, tuple[str, ...]] = {"nba": ("NBA",), "atp": ("ATP",), "wta": ("WTA",)}
_H2H_LABEL: dict[str, str] = {"nba": "Moneyline - Including Overtime", "atp": "Match Odds", "wta": "Match Odds"}
# Spread/total-kriterier är bara verifierade för NBA (tennis används inte av main.py idag, se
# moduldocstring) - saknas en sport här innebär det att marknaden hoppas över, inte gissas.
_SPREAD_LABEL: dict[str, str] = {"nba": "Point Spread - Including Overtime"}
_TOTAL_LABEL: dict[str, str] = {"nba": "Total Points - Including Overtime"}


def _get(offering: str, path: str, params: dict, fetch: FetchJson) -> Optional[dict]:
    query = urlencode({"lang": "en_GB", "market": "SE", **params})
    for base in BASES:
        data = fetch(f"{base}/{offering}/{path}?{query}")
        if data is not None:
            return data
    return None


@dataclass(frozen=True)
class KambiMatch:
    event_id: int
    offering: str
    home: str
    away: str
    start: datetime


def _parse_start(raw: object) -> Optional[datetime]:
    if not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def fetch_matches(
    sport: SportKey, fetch: FetchJson = http_get_json, offerings: tuple[str, ...] = OFFERINGS,
) -> dict[str, list[KambiMatch]]:
    """{offering: [KambiMatch, ...]} - EN lista per bolag. Kambis event-id:n är INTE delade
    mellan bolag även för samma verkliga match - namnmatchning (find_h2h_line) krävs för att
    koppla ihop dem. Ett bolag som inte svarar ger en tom lista för just det bolaget, stoppar
    inte de andra."""
    sport_path = _SPORT_PATH[sport]
    words = _LEAGUE_WORDS[sport]
    out: dict[str, list[KambiMatch]] = {}
    for offering in offerings:
        data = _get(offering, f"listView/{sport_path}/all/all/all/matches.json", {"useCombined": "true"}, fetch)
        matches: list[KambiMatch] = []
        if isinstance(data, dict):
            for item in data.get("events") or []:
                if not isinstance(item, dict):
                    continue
                ev = item.get("event", item)
                if not isinstance(ev, dict):
                    continue
                path = " / ".join(p.get("englishName", p.get("name", "")) for p in ev.get("path") or [] if isinstance(p, dict))
                if not any(w in path for w in words):
                    continue
                eid = ev.get("id")
                start = _parse_start(ev.get("start"))
                home, away = ev.get("homeName"), ev.get("awayName")
                if eid is None or start is None or not home or not away:
                    continue
                matches.append(KambiMatch(event_id=int(eid), offering=offering, home=home, away=away, start=start))
        out[offering] = matches
    return out


def _find_event(matches: list[KambiMatch], home_name: str, away_name: str) -> Optional[KambiMatch]:
    target = {normalize_name(home_name), normalize_name(away_name)}
    for m in matches:
        if {normalize_name(m.home), normalize_name(m.away)} == target:
            return m
    return None


@dataclass(frozen=True)
class DeviggedLine:
    outcome_name: str
    true_prob: float
    best_price: float
    best_bookmaker: str
    n_bookmakers: int


def _fetch_betoffers(offering: str, event_id: int, fetch: FetchJson) -> list[dict]:
    data = _get(offering, f"betoffer/event/{event_id}.json", {"includeParticipants": "true"}, fetch)
    if not isinstance(data, dict):
        return []
    offers = data.get("betOffers")
    return offers if isinstance(offers, list) else []


def _extract_outcomes(offers: list[dict], label: str, require_main_line: bool) -> Optional[list[dict]]:
    """Den ENA betOffer vars kriterium matchar `label`. Om `require_main_line` (spread/total, som
    har flera alternativa linjer) väljs ENDAST den taggad "MAIN_LINE" - annars (h2h, bara en
    betOffer finns) tas den direkt. None om ingen/flera kandidater hittas (gissar aldrig vilken)."""
    candidates = []
    for bo in offers:
        if not isinstance(bo, dict):
            continue
        crit = bo.get("criterion") or {}
        if (crit.get("englishLabel") or crit.get("label")) != label:
            continue
        if require_main_line and "MAIN_LINE" not in (bo.get("tags") or []):
            continue
        candidates.append(bo)
    if len(candidates) != 1:
        return None
    outcomes = candidates[0].get("outcomes")
    return outcomes if isinstance(outcomes, list) else None


def _devig_outcomes(per_offering_outcomes: list[tuple[str, list[dict]]]) -> list[DeviggedLine]:
    """per_offering_outcomes: [(offering, outcomes), ...] - samma utfallsordning förväntas INTE;
    matchas på outcome-namn. Deviggar varje bolags EGNA marknad separat (korrekt, eftersom
    marginalen är bolagsspecifik), medelvärdesbildar sedan devigged-sannolikheten per utfallsnamn
    över de bolag som hade den, och surfacar bästa pris bland just dem."""
    groups: dict[str, list[tuple[float, float, str]]] = {}
    for offering, outcomes in per_offering_outcomes:
        try:
            prices = [float(o["odds"]) / 1000.0 for o in outcomes]
        except (KeyError, TypeError, ValueError):
            log.warning("Kambi (%s): ogiltigt/saknat odds-fält i en marknad - hoppar över bolaget för denna match.", offering)
            continue
        if len(prices) < 2 or any(p <= 1.0 for p in prices):
            continue
        true_probs = devig_multiplicative(prices)
        for outcome, price, p_true in zip(outcomes, prices, true_probs):
            name = outcome.get("participant") or outcome.get("englishLabel") or outcome.get("label")
            if not name:
                continue
            groups.setdefault(name, []).append((price, p_true, offering))
    out = []
    for name, entries in groups.items():
        avg_true_prob = sum(p for _, p, _ in entries) / len(entries)
        best_price, _, best_bm = max(entries, key=lambda t: t[0])
        out.append(DeviggedLine(outcome_name=name, true_prob=avg_true_prob, best_price=best_price,
                                best_bookmaker=best_bm, n_bookmakers=len(entries)))
    return out


def find_h2h_line(
    matches_by_offering: dict[str, list[KambiMatch]], home_name: str, away_name: str,
    sport: SportKey, fetch: FetchJson = http_get_json,
) -> Optional[list[DeviggedLine]]:
    """Hittar matchen (namnmatchning) hos VARJE bolag som har den, hämtar h2h-odds, deviggar
    över just de bolagen. None om INGET av de tre bolagen har matchen - hoppas över, gissar
    aldrig ett pris mot ett bolag som inte erbjuder spelet."""
    label = _H2H_LABEL[sport]
    per_offering: list[tuple[str, list[dict]]] = []
    for offering, matches in matches_by_offering.items():
        ev = _find_event(matches, home_name, away_name)
        if ev is None:
            continue
        offers = _fetch_betoffers(offering, ev.event_id, fetch)
        outcomes = _extract_outcomes(offers, label, require_main_line=False)
        if outcomes:
            per_offering.append((offering, outcomes))
    if not per_offering:
        return None
    lines = _devig_outcomes(per_offering)
    return lines or None
