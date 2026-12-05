"""KONSENSUSMOTORN PÅ PROPS (2026-12-05): Kambis spelarprops mot DraftKings (USA:s stora bok), skuggläge.

Samma mått som sidmarknaderna - Kambis pris mot en skarp referens - men referensen är DraftKings
(src/data_fetchers/dk_props.py), eftersom Pinnacle har få props. Pinnacle läggs till som andra källa först när
vi sett att de har linjerna (de skulle då hamna i samma ref_quotes-rader).

Per match och Kambi-linje med en DraftKings-linje på EXAKT samma linje (olika linje = olika marknad):
  * ref_quotes: Kambi (bästa pris, deviggad sannolikhet) och DraftKings (deviggad) per sida - ger stängningen;
  * ref_candidates / engine_shadow: motorns beslut (värde = Kambi-odds x DraftKings-sannolikhet - 1, 2-15 %),
    en per spelare och marknad - underlaget för grinden `props:<marknad>` / `nhlprops:<marknad>`;
  * line_snapshots med sport '<props>_dk': DraftKings sannolikhet mot Kambis, rättas mot FAKTISKT utfall
    av de vanliga props-rättarna. Det är det OBEROENDE beviset: CLV mot en stängning från samma källa som
    beslutet kan bli positiv bara av att källan är sen, utfallen kan inte det.
Match-id = samma som props-pipelinerna använder (ESPN-match:spelare[:NHL-match]) så rättningen återanvänds.
Inga pengar, inga förslag - riktiga förslag byggs först när en marknad släppts av grinden.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Callable, Optional

from rapidfuzz import fuzz, process

from src.agents import consensus_engine as ce
from src.data_fetchers import dk_props
from src.database.db_manager import DatabaseManager
from src.props.kambi_props import MARKET_LABELS_SV, PropLine
from src.utils.entity_resolver import normalize_name

log = logging.getLogger(__name__)

NAME_SCORE = 88.0
PATHS = {"props": "basketball/nba", "nhlprops": "hockey/nhl"}
SNAP_SUFFIX = " [DK]"
PROPS_SPORTS = tuple(PATHS)


def snap_sport(sport: str) -> str:
    return f"{sport}_dk"


def _match_dk(name: str, dk_names: dict[str, str]) -> Optional[str]:
    """ESPN-id för Kambis spelarnamn bland DraftKings spelare; exakt träff eller EN entydig fuzzy-träff >= 88."""
    q = normalize_name(name)
    idx = {aid: normalize_name(n) for aid, n in dk_names.items()}
    exact = [aid for aid, n in idx.items() if n == q]
    if len(exact) == 1:
        return exact[0]
    if exact:
        return None
    hits = process.extract(q, idx, scorer=fuzz.token_sort_ratio, score_cutoff=NAME_SCORE, limit=2)
    if len(hits) == 1 or (len(hits) == 2 and hits[0][1] - hits[1][1] >= 4):
        return hits[0][2]
    return None


def record_game(db: DatabaseManager, sport: str, event_id: str, start: datetime, lines: list[PropLine],
                team_ids: list[str], resolve_mid: Callable[[str], Optional[str]], now: datetime,
                fetch: Callable = dk_props._get) -> dict[str, int]:
    """Sparar Kambi + DraftKings för en match. `resolve_mid(spelarnamn)` ger props-pipelinens match-id för
    spelaren (None = spelaren kan inte placeras -> hoppas över). Returnerar räknare."""
    counts = {"kambi_lines": len(lines), "dk_props": 0, "paired": 0, "other_line": 0, "no_dk": 0,
              "unmatched": 0, "decisions": 0}
    path = PATHS[sport]
    dk = {(p.athlete_id, p.market): p for p in dk_props.fetch_dk_props(path, event_id, fetch)}
    counts["dk_props"] = len(dk)
    if not dk:
        return counts
    names: dict[str, str] = {}
    for tid in team_ids:
        names.update(dk_props.roster_names(path, str(tid), fetch))
    st = start.isoformat()
    rows: list[dict] = []
    snaps: list[dict] = []
    dk_markets = {k[1] for k in dk}
    for ln in lines:
        if ln.market not in dk_markets:
            counts["no_dk"] += 1             # t.ex. NHL powerplay-poäng: DraftKings har ingen sådan marknad
            continue
        mid = resolve_mid(ln.player)
        aid = _match_dk(ln.player, {a: n for a, n in names.items() if any(k[0] == a for k in dk)})
        if mid is None or aid is None:
            counts["unmatched"] += 1
            continue
        p = dk.get((aid, ln.market))
        if p is None:
            counts["no_dk"] += 1
            continue
        if abs(p.line - ln.line) > 1e-9:
            counts["other_line"] += 1
            continue
        counts["paired"] += 1
        label = MARKET_LABELS_SV[ln.market].lower()
        sides = (("over", ln.over_price, ln.p_over, ln.over_book, p.over_odds, p.p_over, p.open_over),
                 ("under", ln.under_price, 1 - ln.p_over, ln.under_book, p.under_odds, 1 - p.p_over, p.open_under))
        best = None
        for side, k_odds, k_fair, k_book, d_odds, d_fair, d_open in sides:
            rows.append({"match_id": mid, "sport": sport, "source": "kambi", "market": ln.market, "side": side,
                         "line": ln.line, "is_main": True, "odds": k_odds, "fair_prob": k_fair, "book": k_book,
                         "start_time": st})
            rows.append({"match_id": mid, "sport": sport, "source": "draftkings", "market": ln.market, "side": side,
                         "line": ln.line, "is_main": True, "odds": d_odds, "fair_prob": d_fair,
                         "src_open_odds": d_open, "start_time": st})
            value = k_odds * d_fair - 1
            if ce.eligible(value, d_fair, True, sport, k_odds) and (best is None or value > best[0]):
                best = (value, side, k_odds, d_fair, k_book)
        snaps.append({"match_id": mid, "sport": snap_sport(sport), "market": f"prop_{ln.market}",
                      "selection": f"{ln.player} över {ln.line:g} {label}{SNAP_SUFFIX}", "pick": "Over",
                      "line": ln.line, "model_prob": p.p_over, "no_vig_prob": ln.p_over, "odds": ln.over_price,
                      "start_time": st})
        if best is not None:
            value, side, k_odds, d_fair, k_book = best
            counts["decisions"] += 1
            db.insert_engine_shadow({"match_id": mid, "sport": sport, "market": ln.market, "side": side,
                                     "line": ln.line, "odds": k_odds, "fair_prob": d_fair,
                                     "value_pct": round(100 * value, 3), "is_main": True, "start_time": st}, now=now)
            db.upsert_ref_candidate({"match_id": mid, "sport": sport, "market": ln.market, "side": side,
                                     "line": ln.line, "match_name": ln.player, "is_main": True, "odds": k_odds,
                                     "book": k_book, "ref_fair": d_fair,
                                     "sources_json": '{"draftkings": %.5f}' % d_fair,
                                     "value_pct": round(100 * value, 3), "start_time": st}, now=now)
    db.upsert_ref_quotes(rows, now=now)
    if snaps:
        db.upsert_line_snapshots(snaps, now=now)
    return counts
