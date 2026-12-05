"""DraftKings spelarprops via ESPN:s core-API (2026-12-05, verifierat live mot Kambi):

  https://sports.core.api.espn.com/v2/sports/{sport}/leagues/{league}/events/{id}/competitions/{id}/odds/100/propBets?limit=25&page=N

  * en rad per utfall; sidstorleken är fast 25 rader (pageCount i första svaret) - alla sidor hämtas parallellt;
  * "Total <statistik>" = tvåsidig över/under på EN linje: exakt två rader per (spelare, typ), FÖRSTA raden = över
    (verifierat: antagandet gav 1.8 pe snittavvikelse mot Kambis deviggade pris, omvänt 7.1 pe);
  * "... Milestones" (X+-stegar), förstabasket, dubbel-dubbel m.fl. är ensidiga och läses INTE;
  * athlete = ESPN:s spelar-id (samma id som lagtrupperna), spelarnamn finns inte i raden -> lagens trupp
    (`roster_names`) översätter id till namn;
  * lastUpdated är opålitlig (ibland senare än klockan) - färskhet mäts inte härifrån utan av utfallsjämförelsen
    (src/agents/props_reference.py: DraftKings mot Kambi på rättade linjer).
Ett fel (avbrott, saknad match) ger ett tomt resultat - aldrig en gissning.
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Optional

from src.utils.math_utils import devig_multiplicative
from src.utils.net_utils import http_get_json

log = logging.getLogger(__name__)

CORE = "https://sports.core.api.espn.com/v2/sports/{sport}/leagues/{league}/events/{eid}/competitions/{eid}/odds/100/propBets"
SITE_ROSTER = "https://site.api.espn.com/apis/site/v2/sports/{path}/teams/{team_id}/roster"
PAGE_SIZE = 25
MAX_PAGES = 120
WORKERS = 8

# DraftKings typnamn -> vår marknadsnyckel (samma nycklar som Kambi-props, src/props/kambi_props.py)
NBA_TYPES: dict[str, str] = {
    "Total Points": "pts", "Total Rebounds": "reb", "Total Assists": "ast", "Total 3-Point Field Goals": "fg3m",
    "Total Points and Rebounds": "pr", "Total Points and Assists": "pa", "Total Assists and Rebounds": "ra",
    "Total Points, Rebounds, and Assists": "pra",
}
NHL_TYPES: dict[str, str] = {"Total Shots on Goal": "sog"}
TYPES = {"basketball/nba": NBA_TYPES, "hockey/nhl": NHL_TYPES}

Fetch = Callable[[str], Optional[dict]]


def _get(url: str) -> Optional[dict]:
    """Slås upp vid anrop (inte vid import) så att testerna kan stänga av nätverket via http_get_json."""
    return http_get_json(url)


@dataclass(frozen=True)
class DkProp:
    athlete_id: str
    market: str
    line: float
    over_odds: float
    under_odds: float
    p_over: float                  # deviggad (multiplikativ, som Kambi-sidan)
    open_over: Optional[float]
    open_under: Optional[float]


def _dec(row: dict, key: str = "value") -> Optional[float]:
    try:
        v = float(((row.get("odds") or {}).get("decimal") or {}).get(key))
    except (TypeError, ValueError):
        return None
    return v if v > 1.0 else None


def parse_props(items: list[dict], types: dict[str, str]) -> list[DkProp]:
    """Tvåradiga 'Total'-marknader per spelare -> DkProp. Ofullständiga par, olika linje på raderna eller
    fler än två rader för samma spelare och typ (osäkert vilken som gäller) hoppas över."""
    groups: dict[tuple[str, str], list[dict]] = {}
    for it in items:
        mk = types.get((it.get("type") or {}).get("name", ""))
        ref = ((it.get("athlete") or {}).get("$ref")) or ""
        if mk is None or "/athletes/" not in ref:
            continue
        aid = ref.split("/athletes/")[1].split("?")[0].split("/")[0]
        groups.setdefault((aid, mk), []).append(it)
    out: list[DkProp] = []
    for (aid, mk), rows in groups.items():
        if len(rows) != 2:
            continue
        lines = {str(((r.get("odds") or {}).get("total") or {}).get("value")) for r in rows}
        if len(lines) != 1:
            continue
        try:
            line = float(lines.pop())
        except ValueError:
            continue
        o, u = _dec(rows[0]), _dec(rows[1])
        if o is None or u is None:
            continue
        out.append(DkProp(aid, mk, line, o, u, devig_multiplicative([o, u])[0],
                          _dec(rows[0], "open"), _dec(rows[1], "open")))
    return out


def fetch_items(path: str, event_id: str, fetch: Fetch = _get) -> Optional[list[dict]]:
    """Alla propBets-rader för matchen (None = DraftKings har inga props för matchen / avbrott)."""
    sport, _, league = path.partition("/")
    base = CORE.format(sport=sport, league=league, eid=event_id)
    first = fetch(f"{base}?limit={PAGE_SIZE}&page=1")
    if not first or not first.get("items"):
        return None
    pages = min(int(first.get("pageCount") or 1), MAX_PAGES)
    items = list(first["items"])
    if pages > 1:
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            for d in ex.map(lambda p: fetch(f"{base}?limit={PAGE_SIZE}&page={p}"), range(2, pages + 1)):
                if d:
                    items += d.get("items") or []
    return items


def fetch_dk_props(path: str, event_id: str, fetch: Fetch = _get) -> list[DkProp]:
    types = TYPES.get(path)
    if types is None:
        return []
    items = fetch_items(path, event_id, fetch)
    return parse_props(items, types) if items else []


def roster_names(path: str, team_id: str, fetch: Fetch = _get) -> dict[str, str]:
    """{ESPN-spelar-id: namn} för ett lag. Både plana trupper (NBA) och positionsgrupperade (NHL)."""
    data = fetch(SITE_ROSTER.format(path=path, team_id=team_id))
    out: dict[str, str] = {}
    for a in (data or {}).get("athletes") or []:
        members = a.get("items") if isinstance(a, dict) and "items" in a else [a]
        for m in members or []:
            if isinstance(m, dict) and m.get("id") and (m.get("fullName") or m.get("displayName")):
                out[str(m["id"])] = m.get("fullName") or m.get("displayName")
    return out
