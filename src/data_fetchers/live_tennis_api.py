"""Live Tennis API (livetennisapi.com) - FAS 5 uppföljning: löser tennis-underlags-luckan direkt,
istället för att härleda den ur historisk data (src/utils/tournament_surface.py, kvar som reserv).

VERIFIERAT LIVE 2026-11-30 (riktig nyckel, riktiga svar - inget gissat):
  - Free-nivå: 100 anrop/dag, 30/min, inget kreditkort krävs (pricing-sidan + X-RateLimit-headers).
  - Bas-URL https://api.livetennisapi.com/api/public/v1, auth: `Authorization: Bearer <nyckel>`.
  - GET /matches?status=upcoming&tour=atp|wta ger kommande singel-/dubbelmatcher MED fälten
    `surface` ("hard"/"clay"/"grass", t.ex. en ATP Davis Cup-match gav "hard") och `format`
    ("BO3"/"BO5") redan ifyllda - något varken ESPN eller Sackmanns historiska data kan ge för
    KOMMANDE matcher. `is_doubles` måste filtreras klientsidan (query-parametern filtrerar inte
    server-side, verifierat).
  - GET /matches?status=live ger samma fält för pågående matcher.
  - 401 vid ogiltig nyckel, 429 vid rate limit (båda hanterade i src/utils/net_utils.http_get_json_bearer,
    delad med stat_api_nba.py - loggar och försöker igen vid 429, kraschar aldrig).

Används i main.py som FÖRSTA källa för underlag/best-of per match (namnmatchad mot ESPN-upptäckta
matcher, samma mönster som odds-matchningen) - ESPN förblir den auktoritativa käll för match-id/
gradering (grader.py:s id-baserade uppslag ändras INTE). Om nyckeln saknas eller en specifik match
inte hittas här: fall tillbaka till tournament_surface.py:s Sackmann-härledning.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Optional

from src.utils.net_utils import FetchJsonAuth, http_get_json_bearer

log = logging.getLogger(__name__)

BASE_URL = "https://api.livetennisapi.com/api/public/v1"
Tour = Literal["atp", "wta"]
Status = Literal["live", "upcoming", "completed", "cancelled"]

__all__ = ["http_get_json_bearer", "FetchJsonAuth"]  # re-exporterade för bakåtkompatibilitet


@dataclass(frozen=True)
class LiveTennisMatch:
    match_id: str
    tour: Tour
    tournament: str
    surface: Optional[Literal["hard", "clay", "grass"]]
    best_of: Optional[int]
    scheduled_time: Optional[datetime]
    player1_name: str
    player2_name: str


def fetch_matches(
    tour: Tour, api_key: str, status: Status = "upcoming", fetch: FetchJsonAuth = http_get_json_bearer,
) -> list[LiveTennisMatch]:
    """Singelmatcher (is_doubles filtreras här, inte av API:et) för given tour/status, MED
    surface/best-of direkt från API:et - ingen härledning eller gissning behövs.

    Kraschar ALDRIG på ett oväntat API-svar (fel typ, saknade fält) - en trasig post hoppas över,
    och om HELA svaret har fel form (inte en dict, "data" inte en lista) loggas det och [] ges
    tillbaka. En enskild tours trasiga svar ska inte stoppa resten av en live-körning."""
    url = f"{BASE_URL}/matches?status={status}&tour={tour}"
    try:
        data = fetch(url, api_key)
        if not isinstance(data, dict):
            if data is not None:
                log.warning("Live Tennis API: oväntat svarsformat (%s) för %s.", type(data).__name__, url)
            return []
        out: list[LiveTennisMatch] = []
        for m in data.get("data") or []:
            if not isinstance(m, dict) or m.get("is_doubles"):
                continue
            players = m.get("players") or {}
            if not isinstance(players, dict):
                continue
            p1, p2 = players.get("p1") or {}, players.get("p2") or {}
            if not isinstance(p1, dict) or not isinstance(p2, dict):
                continue
            name1, name2 = p1.get("name"), p2.get("name")
            mid = m.get("id")
            if not isinstance(name1, str) or not isinstance(name2, str) or not name1 or not name2 or mid is None:
                continue
            surface = m.get("surface")
            if surface not in ("hard", "clay", "grass"):
                surface = None
            fmt = str(m.get("format") or "")
            best_of = 5 if fmt == "BO5" else 3 if fmt == "BO3" else None
            when = None
            raw_time = m.get("scheduled_time")
            if raw_time:
                try:
                    when = datetime.fromisoformat(str(raw_time).replace("Z", "+00:00"))
                except (ValueError, TypeError):
                    when = None
                if when is not None and (when.tzinfo is None or when.utcoffset() is None):
                    # Gissar ALDRIG tidszon (samma princip som espn_fetcher) - en naiv tid dög inte.
                    log.warning("Live Tennis API: naiv scheduled_time (%r) för match %s - ignorerad.", raw_time, mid)
                    when = None
            out.append(LiveTennisMatch(
                match_id=str(mid), tour=tour, tournament=str(m.get("tournament") or ""),
                surface=surface, best_of=best_of, scheduled_time=when,
                player1_name=name1, player2_name=name2,
            ))
        return out
    except Exception:
        log.exception("Live Tennis API: oväntat fel vid tolkning av svar för %s - hoppar över.", url)
        return []


def find_match_by_names(
    matches: list[LiveTennisMatch], name_a: str, name_b: str, near_time: Optional[datetime] = None,
) -> Optional[LiveTennisMatch]:
    """Namnmatchning (oberoende av ordning) - samma princip som main.py:s _find_odds_event.
    Kräver BÅDA namnen, gissar aldrig vilken match som avses.

    Om FLERA matcher i listan råkar ha samma spelarpar (t.ex. samma par möts i två olika
    turneringar samma dag - ovanligt men inte omöjligt) och `near_time` ges: välj den vars
    scheduled_time ligger närmast `near_time`, istället för att alltid ta den första träffen
    (hittat av ett kontrollpass 2026-11-30 som en risk, inte en bekräftad bugg i praktiken)."""
    from src.utils.entity_resolver import normalize_name

    na, nb = normalize_name(name_a), normalize_name(name_b)
    if not na or not nb:
        return None
    candidates = [m for m in matches if {normalize_name(m.player1_name), normalize_name(m.player2_name)} == {na, nb}]
    if not candidates:
        return None
    if len(candidates) == 1 or near_time is None:
        return candidates[0]
    with_time = [c for c in candidates if c.scheduled_time is not None]
    if not with_time:
        return candidates[0]
    return min(with_time, key=lambda c: abs((c.scheduled_time - near_time).total_seconds()))
