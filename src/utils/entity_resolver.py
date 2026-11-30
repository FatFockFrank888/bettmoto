"""Namnmatchning: tennisspelare (rapidfuzz >= 88) och NBA-lag (exakt alias + fuzzy)."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Mapping, Optional

from rapidfuzz import fuzz, process

MIN_SCORE: float = 88.0


def normalize_name(name: str) -> str:
    """Unicode-normalisera: NFKD, ta bort accenter, gemener, endast a-z/0-9 och enkla mellanslag."""
    if not name:
        return ""
    decomposed = unicodedata.normalize("NFKD", name)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    lowered = stripped.lower()
    for src, dst in (("ø", "o"), ("ß", "ss"), ("æ", "ae"), ("ł", "l"), ("đ", "d")):
        lowered = lowered.replace(src, dst)
    cleaned = re.sub(r"[^a-z0-9]+", " ", lowered)
    return re.sub(r"\s+", " ", cleaned).strip()


def resolve_tennis_player(
    name: str,
    candidates: Mapping[str, str],
    min_score: float = MIN_SCORE,
) -> Optional[tuple[str, float]]:
    """Matcha ett spelarnamn mot {normalized_name: player_id}.

    Returnerar (player_id, score) eller None om ingen kandidat når min_score.
    """
    query = normalize_name(name)
    if not query or not candidates:
        return None
    if query in candidates:
        return candidates[query], 100.0
    hit = process.extractOne(
        query,
        list(candidates.keys()),
        scorer=fuzz.token_sort_ratio,
        score_cutoff=min_score,
    )
    if hit is None:
        return None
    matched_name, score, _ = hit
    return candidates[matched_name], float(score)


@dataclass(frozen=True)
class NBATeam:
    abbr: str
    full_name: str
    nickname: str
    aliases: tuple[str, ...] = ()


NBA_TEAMS: tuple[NBATeam, ...] = (
    NBATeam("ATL", "Atlanta Hawks", "Hawks"),
    NBATeam("BOS", "Boston Celtics", "Celtics"),
    NBATeam("BKN", "Brooklyn Nets", "Nets", ("BRK",)),
    NBATeam("CHA", "Charlotte Hornets", "Hornets", ("CHO",)),
    NBATeam("CHI", "Chicago Bulls", "Bulls"),
    NBATeam("CLE", "Cleveland Cavaliers", "Cavaliers", ("Cavs",)),
    NBATeam("DAL", "Dallas Mavericks", "Mavericks", ("Mavs",)),
    NBATeam("DEN", "Denver Nuggets", "Nuggets"),
    NBATeam("DET", "Detroit Pistons", "Pistons"),
    NBATeam("GSW", "Golden State Warriors", "Warriors", ("GS",)),
    NBATeam("HOU", "Houston Rockets", "Rockets"),
    NBATeam("IND", "Indiana Pacers", "Pacers"),
    NBATeam("LAC", "Los Angeles Clippers", "Clippers", ("LA Clippers",)),
    NBATeam("LAL", "Los Angeles Lakers", "Lakers", ("LA Lakers",)),
    NBATeam("MEM", "Memphis Grizzlies", "Grizzlies"),
    NBATeam("MIA", "Miami Heat", "Heat"),
    NBATeam("MIL", "Milwaukee Bucks", "Bucks"),
    NBATeam("MIN", "Minnesota Timberwolves", "Timberwolves", ("Wolves",)),
    NBATeam("NOP", "New Orleans Pelicans", "Pelicans", ("NO", "NOR")),
    NBATeam("NYK", "New York Knicks", "Knicks", ("NY",)),
    NBATeam("OKC", "Oklahoma City Thunder", "Thunder"),
    NBATeam("ORL", "Orlando Magic", "Magic"),
    NBATeam("PHI", "Philadelphia 76ers", "76ers", ("Sixers",)),
    NBATeam("PHX", "Phoenix Suns", "Suns", ("PHO",)),
    NBATeam("POR", "Portland Trail Blazers", "Trail Blazers", ("Blazers",)),
    NBATeam("SAC", "Sacramento Kings", "Kings"),
    NBATeam("SAS", "San Antonio Spurs", "Spurs", ("SA",)),
    NBATeam("TOR", "Toronto Raptors", "Raptors"),
    NBATeam("UTA", "Utah Jazz", "Jazz", ("UTAH",)),
    NBATeam("WAS", "Washington Wizards", "Wizards", ("WSH",)),
)

assert len(NBA_TEAMS) == 30 and len({t.abbr for t in NBA_TEAMS}) == 30


def _build_alias_index() -> dict[str, str]:
    index: dict[str, str] = {}
    for team in NBA_TEAMS:
        for alias in (team.abbr, team.full_name, team.nickname, *team.aliases):
            key = normalize_name(alias)
            if key in index and index[key] != team.abbr:
                raise ValueError(f"Tvetydigt NBA-alias '{alias}': {index[key]} och {team.abbr}")
            index[key] = team.abbr
    return index


_NBA_ALIAS_INDEX: dict[str, str] = _build_alias_index()
_NBA_FUZZY_CHOICES: dict[str, str] = {
    normalize_name(t.full_name): t.abbr for t in NBA_TEAMS
}


def resolve_nba_team(name: str, min_score: float = MIN_SCORE) -> Optional[str]:
    """Returnera lagets förkortning (t.ex. 'LAL') eller None. Exakt alias först, därefter fuzzy mot fullnamn."""
    key = normalize_name(name)
    if not key:
        return None
    if key in _NBA_ALIAS_INDEX:
        return _NBA_ALIAS_INDEX[key]
    hit = process.extractOne(
        key, list(_NBA_FUZZY_CHOICES.keys()), scorer=fuzz.token_sort_ratio, score_cutoff=min_score
    )
    return _NBA_FUZZY_CHOICES[hit[0]] if hit else None
