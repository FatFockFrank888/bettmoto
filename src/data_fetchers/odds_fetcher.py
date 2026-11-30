"""Odds-hämtning (FAS 4): The Odds API v4 - dynamisk upptäckt av aktiva sport-nycklar (0 credits),
h2h/spreads/totals-odds för tennis_atp_*/tennis_wta_*/basketball_nba, SQLite-cache (60 min TTL,
återanvänder Fas 2:s db_manager.odds_cache) och multiplikativ devigging (math_utils).

STEALTH-PROTOKOLL (CLAUDE.md): ENDAST likvida huvudmarknader (h2h, spreads, totals). ALDRIG player
props eller udda sidomarknader, även om API:et skulle erbjuda dem - ALLOWED_MARKETS är en hård lista,
inte en konfigurerbar vem-som-helst-marknad.

OBS om verifiering: The Odds API kräver en riktig API-nyckel (THE_ODDS_API_KEY) som INTE är
konfigurerad i den här miljön. Implementationen följer API:ets offentligt dokumenterade, stabila
v4-schema (the-odds-api.com/liveapi/guides/v4) men är - till skillnad från Fas 4:s ESPN/RSS-källor,
som verifierades mot riktiga svar - INTE empiriskt testad mot ett live-svar. Parsningen är därför
defensiv: ett oväntat svarsformat ger ett tydligt ValueError istället för att tyst misstolkas.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from src.database.db_manager import DatabaseManager
from src.utils.math_utils import devig_multiplicative
from src.utils.net_utils import FetchJson, http_get_json

log = logging.getLogger(__name__)

ODDS_API_BASE = "https://api.the-odds-api.com/v4"
REGIONS = "eu,us"
ALLOWED_MARKETS: tuple[str, ...] = ("h2h", "spreads", "totals")
ODDS_FORMAT = "decimal"
CACHE_TTL_MINUTES = 60

TENNIS_SPORT_PREFIXES: tuple[str, ...] = ("tennis_atp_", "tennis_wta_")
NBA_SPORT_KEY = "basketball_nba"


def fetch_active_sport_keys(api_key: str, fetch: FetchJson = http_get_json) -> list[str]:
    """/v4/sports/ (0 credits per Fas 1). Returnerar aktiva sport-nycklar som matchar
    tennis_atp_*/tennis_wta_* eller exakt basketball_nba - inget annat."""
    url = f"{ODDS_API_BASE}/sports/?apiKey={api_key}"
    data = fetch(url)
    if data is None:
        log.warning("The Odds API /sports ej nåbar.")
        return []
    if not isinstance(data, list):
        raise ValueError(f"Oväntat svar från /sports (förväntade en lista): {type(data).__name__}")
    out = []
    for sport in data:
        key = sport.get("key")
        if key is None or not sport.get("active", False):
            continue
        if key.startswith(TENNIS_SPORT_PREFIXES) or key == NBA_SPORT_KEY:
            out.append(key)
    return sorted(out)


def fetch_odds_for_sport(
    sport_key: str, api_key: str, db: DatabaseManager, fetch: FetchJson = http_get_json,
    ttl_minutes: int = CACHE_TTL_MINUTES,
) -> list[dict]:
    """Hämtar h2h/spreads/totals för sport_key (regions=eu,us). Cachar den RÅA payloaden i SQLite
    (odds_cache, TTL >= 60 min enligt CLAUDE.md för att spara krediter på The Odds API, 500 req/mån)."""
    cache_key = f"odds:{sport_key}"
    cached = db.get_cached_odds(cache_key, ttl_minutes=ttl_minutes)
    if cached is not None:
        return cached
    url = (
        f"{ODDS_API_BASE}/sports/{sport_key}/odds/?apiKey={api_key}&regions={REGIONS}"
        f"&markets={','.join(ALLOWED_MARKETS)}&oddsFormat={ODDS_FORMAT}"
    )
    data = fetch(url)
    if data is None:
        log.warning("The Odds API /sports/%s/odds ej nåbar.", sport_key)
        return []
    if not isinstance(data, list):
        raise ValueError(f"Oväntat svar från /odds för {sport_key} (förväntade en lista): {type(data).__name__}")
    db.set_cached_odds(cache_key, data)
    return data


@dataclass(frozen=True)
class DeviggedLine:
    outcome_name: str
    point: Optional[float]
    true_prob: float        # medel av devigged sannolikhet, över bookmakers med EXAKT (namn, point)
    best_price: float
    best_bookmaker: str
    n_bookmakers: int


def devig_event_market(event: dict, market_key: str) -> list[DeviggedLine]:
    """Deviggar varje bookmakers EGEN marknad separat (deras egna utfall delar per definition samma
    point/linje), grupperar sedan per (outcome_name, point) och medelvärdesbildar devigged-sannolikheten
    över de bookmakers som har EXAKT den kombinationen. Olika points för samma utfall (t.ex. en bookmaker
    med spread -5.5 och en annan med -6.0) blandas ALDRIG ihop i samma medelvärde - de är olika linjer.
    Surfacar även bästa pris per (namn, point) för insatsplacering (konsensus-sannolikhet och bästa
    pris kan komma från olika bookmakers, det är avsiktligt: bäst-pris-shopping + robust konsensus)."""
    if market_key not in ALLOWED_MARKETS:
        raise ValueError(f"Otillåten marknad enligt STEALTH-PROTOKOLL: {market_key!r}")
    groups: dict[tuple[str, Optional[float]], list[tuple[float, float, str]]] = {}
    for bm in event.get("bookmakers") or []:
        if not isinstance(bm, dict):
            continue
        bm_key = bm.get("key", "okänd")
        for market in bm.get("markets") or []:
            if not isinstance(market, dict) or market.get("key") != market_key:
                continue
            outcomes = market.get("outcomes") or []
            try:
                prices = [float(o.get("price")) for o in outcomes]
            except (TypeError, ValueError):
                log.warning("Hoppar över %s-marknad hos %s (event %s): ogiltigt/icke-numeriskt pris.",
                           market_key, bm_key, event.get("id"))
                continue
            if len(outcomes) < 2 or any(p <= 1.0 for p in prices):
                log.warning("Hoppar över ogiltig %s-marknad hos %s (event %s).",
                           market_key, bm_key, event.get("id"))
                continue
            true_probs = devig_multiplicative(prices)
            for outcome, price, p_true in zip(outcomes, prices, true_probs):
                key = (outcome.get("name"), outcome.get("point"))
                groups.setdefault(key, []).append((price, p_true, bm_key))

    out = []
    for (name, point), entries in groups.items():
        avg_true_prob = sum(p_true for _, p_true, _ in entries) / len(entries)
        best_price, _, best_bm = max(entries, key=lambda t: t[0])
        out.append(DeviggedLine(outcome_name=name, point=point, true_prob=avg_true_prob,
                                best_price=best_price, best_bookmaker=best_bm, n_bookmakers=len(entries)))
    return out
