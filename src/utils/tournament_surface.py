"""Turnerings-underlag (FAS 5 uppföljning): härleder en turnerings underlag (hard/clay/grass) ur
Sackmanns EGEN historiska matchdata (samma källa Fas 2 redan litar på) - INTE en hårdkodad lista
vi riskerar att ha fel eller som blir inaktuell år till år.

Bakgrund: ESPN:s API ger inget underlagsfält för KOMMANDE tennismatcher (verifierat 2026-11-29/30,
varken på competition- eller event-nivå). En turnerings underlag ändras i praktiken aldrig år till
år (samma anläggning spelas på samma typ av bana), så den SENAST kända ytan för en turnering i
Sackmanns historiska data är ett tillförlitligt facit - härlett ur verklig data, inte gissat.

Namnmatchning mellan ESPN:s turneringsnamn (t.ex. "Open Angers Loire Trélazé") och Sackmanns
tourney_name (kan skilja något i formattering/sponsornamn år till år) sker med rapidfuzz, samma
tröskelprincip som entity_resolver.py använder för spelarnamn. Inget tillräckligt säkert facit ->
returnera None, gissa aldrig.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Optional

import pandas as pd
from rapidfuzz import fuzz, process

from src.data_fetchers.tennis_biometrics_loader import SURFACES, load_sackmann
from src.database.db_manager import DatabaseManager
from src.utils.entity_resolver import normalize_name
from src.utils.net_utils import FetchText, http_get_text

log = logging.getLogger(__name__)

# OBS om tröskeln: CLAUDE.md p.4 anger rapidfuzz >= 88% som projektstandard för SPELARnamn
# (entity_resolver.MIN_SCORE) - ett annat matchningsproblem (unika, fullständiga personnamn).
# Turneringsnamn är kortare och mer generiska (sponsorprefix varierar år till år), så 85% används
# här medvetet - men ENDAST tillsammans med _conflicting_digits-spärren nedan, som blockerar den
# konkreta risk ett kontrollpass 2026-11-30 hittade: "Open 13" mot "Open 12" skulle annars ge 85.7%
# och en FELAKTIG träff (olika turneringar, inte samma turnering olika år).
MIN_SURFACE_MATCH_SCORE: float = 85.0
_DIGITS_RE = re.compile(r"\d+")


def _conflicting_digits(a: str, b: str) -> bool:
    """True om BÅDA strängarna innehåller siffror och de skiljer sig åt - ett starkt tecken på att
    det är olika turneringar (t.ex. olika nummer/år), inte bara olika sponsorformattering av samma
    turnering. Sponsornamn innehåller sällan siffror, så det här stör inte den legitima
    användningen (t.ex. "Rolex Monte Carlo Masters" mot "Monte Carlo Masters")."""
    da, db = set(_DIGITS_RE.findall(a)), set(_DIGITS_RE.findall(b))
    return bool(da) and bool(db) and da != db


def build_tournament_surface_index(matches: pd.DataFrame) -> dict[str, str]:
    """{normaliserat_turneringsnamn: "hard"/"clay"/"grass"}, härlett ur Sackmanns historiska
    matchdata. Tar den SENASTE kända ytan per turnering (sorterat på tourney_date) - skulle en
    anläggning mot förmodan byta yta mellan säsonger vinner den senaste observationen.

    Kräver kolumnerna tourney_name, surface, tourney_date (garanterade av
    tennis_biometrics_loader.prepare_matches). `surface` är RÅ Sackmann-text ("Hard"/"Clay"/"Grass"/
    "Carpet"/saknat) - mappas här via samma SURFACES-tabell som Fas 2:s Elo-uppdelning använder.
    Rader med ett underlag utanför hard/clay/grass (t.ex. "Carpet") utelämnas, gissas inte."""
    required = {"tourney_name", "surface", "tourney_date"}
    missing = required - set(matches.columns)
    if missing:
        raise RuntimeError(f"Sackmann-matchdata saknar kolumner {sorted(missing)} - kan inte härleda underlag.")
    df = matches.copy()
    df["_surface_norm"] = df["surface"].map(SURFACES)
    # tourney_date måste vara giltig (notna) - annars sorteras NaT-rader SIST av pandas (default
    # na_position="last") och skulle felaktigt "vinna" som den senaste observationen i groupby/last()
    # (hittat av ett kontrollpass 2026-11-30: en semantisk bugg, inte en krasch).
    df = df[df["_surface_norm"].notna() & df["tourney_name"].notna() & df["tourney_date"].notna()]
    if df.empty:
        return {}
    df = df.sort_values("tourney_date")
    normalized = df["tourney_name"].map(normalize_name)
    latest = df.assign(_norm=normalized).groupby("_norm")["_surface_norm"].last()
    return latest.to_dict()


def resolve_tournament_surface(tournament_name: str, index: dict[str, str]) -> Optional[str]:
    """Fuzzy-matchar `tournament_name` (t.ex. ESPN:s eventnamn) mot `index`
    (se build_tournament_surface_index). None om ingen träff når tröskeln - gissar aldrig."""
    if not index or not tournament_name:
        return None
    query = normalize_name(tournament_name)
    if query in index:
        return index[query]
    hit = process.extractOne(query, list(index.keys()), scorer=fuzz.token_sort_ratio,
                             score_cutoff=MIN_SURFACE_MATCH_SCORE)
    if hit is None:
        log.info("Ingen turnerings-underlagsträff (>= %.0f%%) för %r.", MIN_SURFACE_MATCH_SCORE, tournament_name)
        return None
    if _conflicting_digits(query, hit[0]):
        log.info("Turnerings-underlagsträff %r ~ %r avvisad: olika siffror (troligen olika turneringar).",
                 tournament_name, hit[0])
        return None
    return index[hit[0]]


def update_tournament_surfaces(
    db: DatabaseManager, tour: str, fetch_text: FetchText = http_get_text,
    seasons_back: int = 5, now: Optional[datetime] = None,
) -> int:
    """Hämtar Sackmann-historik (samma källa/cache som Fas 2), härleder turnerings-underlag och
    sparar i databasen (tournament_surfaces). Körs från --mode update-db (se main.py) - `--mode live`
    läser bara från databasen (billigt, inget nytt nätverksanrop per live-körning).

    seasons_back=5 (högre än produktionens Elo-uppbyggnad på 5 år av samma skäl: fler säsonger ger
    bättre täckning av turneringar som inte spelades alla år, t.ex. vartannat-år-event)."""
    now = now or datetime.now(timezone.utc)
    _players, matches = load_sackmann(tour, fetch_text, seasons_back=seasons_back, now=now)
    index = build_tournament_surface_index(matches)
    # Per tur (2026-11-30): samma stad kan ha olika underlag för herrar och damer (Stuttgart: ATP gräs,
    # WTA grus) - en gemensam nyckel lät den senast uppdaterade turen skriva över den andra.
    return db.upsert_tournament_surfaces({f"{tour.lower()}{TOUR_KEY_SEP}{name}": s for name, s in index.items()})


TOUR_KEY_SEP = "|"


def tour_index(full_index: dict[str, str], tour: str) -> dict[str, str]:
    """Turens egna nycklar (prefix borttaget). Äldre rader utan prefix (före 2026-11-30) används bara
    om turen ännu saknar egna - nästa update-db skriver de nya."""
    prefix = f"{tour.lower()}{TOUR_KEY_SEP}"
    own = {k[len(prefix):]: v for k, v in full_index.items() if k.startswith(prefix)}
    if own:
        return own
    return {k: v for k, v in full_index.items() if TOUR_KEY_SEP not in k}


def resolve_by_city(city: Optional[str], index: dict[str, str]) -> Optional[str]:
    """Reserv när turneringsnamnet (ESPN:s sponsornamn, "ASB Classic") inte hittas: matchens stad mot
    Sackmanns turneringsnamn ("Auckland"). Bara EXAKT träff efter normalisering - en stad får aldrig
    fuzzy-matchas (för många städer liknar varandra)."""
    if not city or not index:
        return None
    return index.get(normalize_name(city))
