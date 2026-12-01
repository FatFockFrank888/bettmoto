"""Kambis öppna oddsflöde - ENDA oddskällan (ersatte The Odds API helt 2026-11-30). Användarens tre
bokmakare (Paf, Svenska Spel, ATG) körs ALLA på Kambis plattform (verifierat mot oberoende
branschkällor) - The Odds API innehöll INGEN av dem (verifierat live).

Ingen nyckel, inga krediter - samma öppna JSON-flöde som bolagens egna sajter använder. Bas-URL:er
och "offering"-koder återanvända från användarens andra, redan fungerande projekt (propsbot):
paf="paf", atg="atg", svenskaspel="svenskaspel".

ETAPP 3 (2026-11-30): ALLA tre likvida huvudmarknader (h2h, spreads, totals) och ALLA linjer
(huvudlinje + alternativa linjer) - inte bara h2h. Fortfarande ALDRIG player props eller udda
sidomarknader (STEALTH-PROTOKOLL): bara de tre exakta kriterierna nedan läses, allt annat ignoreras.

VERIFIERAT LIVE 2026-11-30 (riktiga svar från paf/svenskaspel/atg, inget gissat):
  - `listView/{sport}/all/all/all/matches.json`, {sport}="basketball"/"tennis" ("nba" hör INTE
    till URL:en - NBA identifieras via path-strängen "Basketball / NBA").
  - `betoffer/event/{id}.json` ger alla betOffers för matchen.
  - Kriterier (criterion.englishLabel) per sport och marknad:
        NBA    h2h "Moneyline - Including Overtime"   (betOfferType Match,      OT_ONE/OT_TWO)
               spreads "Point Spread - Including Overtime" (Handicap,      OT_ONE/OT_TWO, line ±)
               totals "Total Points - Including Overtime"  (Over/Under,    OT_OVER/OT_UNDER)
        tennis h2h "Match Odds"                         (Match,           OT_ONE/OT_TWO)
               spreads "Game Handicap"                  (Handicap,        OT_ONE/OT_TWO, line ±)
               totals "Total Games"                     (Over/Under,      OT_OVER/OT_UNDER)
    Tennis "Set Handicap", "Total Sets", "Total Games - Set 1", "Total games won by X" och NBA:s
    eventuella övriga kriterier är sido-/specialmarknader och läses MEDVETET inte.
  - En marknad med alternativa linjer förekommer som FLERA betOffers med SAMMA kriterium, en per
    linje; exakt en är taggad "MAIN_LINE" (sett live: tennis "Game Handicap" 4 linjer, "Total
    Games" 3 linjer). OBS: NBA-matcher > ~12 h bort hade vid verifieringen bara huvudlinjen
    publicerad (1 betOffer per kriterium) - alt-linjerna publiceras närmare matchstart. Koden
    läser därför ALLA betOffers med rätt kriterium, oavsett hur många som finns just då.
  - odds och line i tusendelar (1900 = 1.90; -1500 = -1.5; 216500 = 216.5). Ett utfall kan ha
    status != "OPEN" eller sakna odds (avstängd linje) - då hoppas HELA den betOffern över för
    just det bolaget (ett halvt par kan inte deviggas).
  - Spread-utfallens linjer är varandras motsats (-1500 / +1500); total-utfallen har samma linje.

Devigging (CLAUDE.md): multiplikativ, per bolag OCH per linje (marginalen är bolags- och
linjespecifik), därefter snitt av den deviggade sannolikheten över de bolag som har EXAKT samma
linje. best_price = bästa priset bland just dem - aldrig ett pris från ett bolag som inte
erbjuder linjen.

Namnmatchning: Kambis lag/spelar-namn kopplas till anroparens (ESPN-baserade) namn med samma
resolvrar som resten av motorn - NBA via entity_resolver.resolve_nba_team (alias + rapidfuzz),
tennis via rapidfuzz >= 88 % (resolve_tennis_player mot just de två spelarna). Matchen måste
dessutom starta inom MAX_START_DIFF av ESPN:s starttid (samma lagpar kan spelas två gånger inom
listView-fönstret).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional
from urllib.parse import urlencode

from src.utils.entity_resolver import normalize_name, resolve_nba_team, resolve_tennis_player
from src.utils.math_utils import devig_multiplicative
from src.utils.net_utils import FetchJson, http_get_json

log = logging.getLogger(__name__)

BASES: tuple[str, ...] = (
    "https://eu-offering-api.kambicdn.com/offering/v2018",
    "https://eu-offering.kambicdn.org/offering/v2018",
)
OFFERINGS: tuple[str, ...] = ("paf", "svenskaspel", "atg")
ALLOWED_MARKETS: tuple[str, ...] = ("h2h", "spreads", "totals")
MAX_START_DIFF: timedelta = timedelta(hours=6)

SportKey = Literal["nba", "atp", "wta", "nhl"]
Market = Literal["h2h", "spreads", "totals"]
Side = Literal["a", "b", "over", "under"]

_SPORT_PATH: dict[str, str] = {"nba": "basketball", "atp": "tennis", "wta": "tennis", "nhl": "ice_hockey"}
# listView-sökväg när sportens "all/all/all" inte räcker (NHL verifierat live 2026-12-01: 14 matcher).
_LIST_PATH: dict[str, str] = {"nhl": "ice_hockey/nhl/all/all"}
_LEAGUE_WORDS: dict[str, tuple[str, ...]] = {"nba": ("NBA",), "atp": ("ATP",), "wta": ("WTA",), "nhl": ("NHL",)}
CRITERIA: dict[str, dict[str, str]] = {
    "nba": {"h2h": "Moneyline - Including Overtime", "spreads": "Point Spread - Including Overtime",
            "totals": "Total Points - Including Overtime"},
    "atp": {"h2h": "Match Odds", "spreads": "Game Handicap", "totals": "Total Games"},
    "wta": {"h2h": "Match Odds", "spreads": "Game Handicap", "totals": "Total Games"},
    # NHL (verifierat live 2026-12-01, paf): marknaderna INKL. förlängning och straffläggning - samma
    # slutresultat som NHL/ESPN redovisar (straffvinnaren +1 mål). "Regular Time"-varianterna, lag-
    # totaler och periodmarknader är sidomarknader och läses inte.
    "nhl": {"h2h": "Moneyline - Including Overtime and Penalty Shootout",
            "spreads": "Puck Line - Including Overtime and Penalty Shootout",
            "totals": "Total Goals - Including Overtime and Penalty Shootout"},
}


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
    """{offering: [KambiMatch, ...]} - EN lista per bolag. Kambis event-id:n delas INTE mellan
    bolag ens för samma verkliga match - namnmatchning (find_lines) kopplar ihop dem. Ett bolag
    som inte svarar ger en tom lista för just det bolaget, stoppar inte de andra."""
    list_path = _LIST_PATH.get(sport, f"{_SPORT_PATH[sport]}/all/all/all")
    words = _LEAGUE_WORDS[sport]
    out: dict[str, list[KambiMatch]] = {}
    for offering in offerings:
        data = _get(offering, f"listView/{list_path}/matches.json", {"useCombined": "true"}, fetch)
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


# ------------------------------------------------------------------ namn -> sida
def side_of(sport: SportKey, name: str, name_a: str, name_b: str) -> Optional[Literal["a", "b"]]:
    """Vilken av anroparens två deltagare (a/b) är Kambis `name`? None om ingen säker träff.
    NBA via lagresolvern; tennis OCH NHL via namnmatchning mot just de två (exakt normaliserat namn,
    annars rapidfuzz >= 88 %) - NHL-lagens fullständiga namn är desamma hos Kambi och ESPN."""
    if sport == "nba":
        abbr = resolve_nba_team(name)
        if abbr is None:
            return None
        hits = [s for s, n in (("a", name_a), ("b", name_b)) if resolve_nba_team(n) == abbr]
        return hits[0] if len(hits) == 1 else None   # type: ignore[return-value]
    candidates = {normalize_name(name_a): "a", normalize_name(name_b): "b"}
    if len(candidates) != 2:
        return None
    hit = resolve_tennis_player(name, candidates)
    return hit[0] if hit else None   # type: ignore[return-value]


def _find_event(
    sport: SportKey, matches: list[KambiMatch], name_a: str, name_b: str, near_time: Optional[datetime],
) -> Optional[KambiMatch]:
    best: Optional[KambiMatch] = None
    for m in matches:
        if {side_of(sport, m.home, name_a, name_b), side_of(sport, m.away, name_a, name_b)} != {"a", "b"}:
            continue
        if near_time is not None and abs(m.start - near_time) > MAX_START_DIFF:
            continue
        if best is None or (near_time is not None and abs(m.start - near_time) < abs(best.start - near_time)):
            best = m
    return best


def _fetch_betoffers(offering: str, event_id: int, fetch: FetchJson) -> list[dict]:
    data = _get(offering, f"betoffer/event/{event_id}.json", {"includeParticipants": "true"}, fetch)
    if not isinstance(data, dict):
        return []
    offers = data.get("betOffers")
    return offers if isinstance(offers, list) else []


# --------------------------------------------------------------- tolka en betOffer
@dataclass(frozen=True)
class _ParsedOffer:
    market: Market
    is_main_line: bool
    # två (side, line, price) - line är None för h2h, sett från just den sidan för spreads
    outcomes: tuple[tuple[str, Optional[float], float], tuple[str, Optional[float], float]]


def _parse_offer(
    bo: dict, market: Market, sport: SportKey, name_a: str, name_b: str,
) -> Optional[_ParsedOffer]:
    """En betOffer -> två validerade utfall, eller None (hoppas över, gissas aldrig) om något är
    avstängt, saknar odds, har fel antal utfall, motsägelsefulla linjer eller okänd deltagare."""
    if bo.get("suspended") or bo.get("closed"):
        return None
    outcomes = bo.get("outcomes")
    if not isinstance(outcomes, list) or len(outcomes) != 2:
        return None
    parsed: list[tuple[str, Optional[float], float]] = []
    for o in outcomes:
        if not isinstance(o, dict):
            return None
        if o.get("status", "OPEN") != "OPEN":
            return None
        raw_odds = o.get("odds")
        if not isinstance(raw_odds, (int, float)) or isinstance(raw_odds, bool) or raw_odds <= 1000:
            return None
        price = float(raw_odds) / 1000.0
        otype = o.get("type")
        raw_line = o.get("line")
        line = float(raw_line) / 1000.0 if isinstance(raw_line, (int, float)) and not isinstance(raw_line, bool) else None
        if market == "totals":
            side = {"OT_OVER": "over", "OT_UNDER": "under"}.get(otype or "")
            if side is None or line is None:
                return None
        else:
            name = o.get("participant") or o.get("englishLabel") or o.get("label")
            side = side_of(sport, name, name_a, name_b) if isinstance(name, str) else None
            if side is None:
                return None
            if market == "spreads" and line is None:
                return None
            if market == "h2h":
                line = None
        parsed.append((side, line, price))
    (s1, l1, _), (s2, l2, _) = parsed
    if s1 == s2:
        return None
    if market == "spreads" and abs(l1 + l2) > 1e-9:          # type: ignore[operator]
        return None
    if market == "totals" and abs(l1 - l2) > 1e-9:           # type: ignore[operator]
        return None
    return _ParsedOffer(market=market, is_main_line=(market == "h2h" or "MAIN_LINE" in (bo.get("tags") or [])),
                        outcomes=(parsed[0], parsed[1]))


@dataclass(frozen=True)
class MarketLine:
    """Ett spelbart utfall på en specifik linje, deviggat över de bolag som har EXAKT den linjen."""
    market: Market
    side: Side                       # "a"/"b" (h2h/spreads) eller "over"/"under" (totals)
    line: Optional[float]            # h2h: None; spreads: handikapp sett från `side`; totals: totalen
    true_prob: float                 # snitt av per-bolag-deviggad sannolikhet
    best_price: float
    best_bookmaker: str
    n_bookmakers: int
    is_main_line: bool               # någon av bolagen taggar linjen MAIN_LINE (h2h: alltid True)
    prices: tuple[tuple[str, float], ...]   # ((bolag, pris), ...) för analysvyn


def _line_key(line: Optional[float]) -> Optional[int]:
    return None if line is None else round(line * 1000)


def find_lines(
    matches_by_offering: dict[str, list[KambiMatch]], name_a: str, name_b: str, sport: SportKey,
    fetch: FetchJson = http_get_json, near_time: Optional[datetime] = None,
    markets: tuple[str, ...] = ALLOWED_MARKETS,
) -> Optional[list[MarketLine]]:
    """ALLA linjer för h2h/spreads/totals för matchen name_a vs name_b (a/b = anroparens ordning,
    för NBA hemma/borta, för tennis spelare A/B). None om INGET av bolagen har matchen."""
    criteria = CRITERIA[sport]
    # Skiftlägesokänsligt: Kambi skriver t.ex. "penalty shootout" med litet p i NHL:s moneyline.
    label_to_market = {criteria[m].lower(): m for m in markets if m in criteria}
    # (market, side, line_key) -> {bolag: (pris, deviggad p, main)}
    groups: dict[tuple[str, str, Optional[int]], dict[str, tuple[float, float, bool]]] = {}
    found_any = False
    for offering, matches in matches_by_offering.items():
        ev = _find_event(sport, matches, name_a, name_b, near_time)
        if ev is None:
            continue
        found_any = True
        seen_here: set[tuple[str, str, Optional[int]]] = set()
        duplicates: set[tuple[str, str, Optional[int]]] = set()
        per_bm: dict[tuple[str, str, Optional[int]], tuple[float, float, bool]] = {}
        for bo in _fetch_betoffers(offering, ev.event_id, fetch):
            if not isinstance(bo, dict):
                continue
            crit = bo.get("criterion") or {}
            market = label_to_market.get((crit.get("englishLabel") or crit.get("label") or "").lower())
            if market is None:
                continue
            parsed = _parse_offer(bo, market, sport, name_a, name_b)   # type: ignore[arg-type]
            if parsed is None:
                continue
            probs = devig_multiplicative([parsed.outcomes[0][2], parsed.outcomes[1][2]])
            for (side, line, price), p_true in zip(parsed.outcomes, probs):
                key = (market, side, _line_key(line))
                if key in seen_here:
                    duplicates.add(key)
                seen_here.add(key)
                per_bm[key] = (price, p_true, parsed.is_main_line)
        for key, val in per_bm.items():
            if key in duplicates:
                # Samma linje två gånger hos samma bolag - vi vet inte vilken som gäller: hoppa över.
                log.warning("Kambi (%s): dubbel betOffer för %s - hoppar över den linjen.", offering, key)
                continue
            groups.setdefault(key, {})[offering] = val
    if not found_any:
        return None
    out: list[MarketLine] = []
    for (market, side, lk), per in groups.items():
        best_bm, (best_price, _, _) = max(per.items(), key=lambda kv: kv[1][0])
        out.append(MarketLine(
            market=market, side=side, line=None if lk is None else lk / 1000.0,   # type: ignore[arg-type]
            true_prob=sum(v[1] for v in per.values()) / len(per), best_price=best_price,
            best_bookmaker=best_bm, n_bookmakers=len(per), is_main_line=any(v[2] for v in per.values()),
            prices=tuple(sorted((bm, v[0]) for bm, v in per.items())),
        ))
    out.sort(key=lambda m: (ALLOWED_MARKETS.index(m.market), m.side, m.line if m.line is not None else 0.0))
    return out
