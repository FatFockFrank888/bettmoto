"""NHL:s öppna statistik-API (api.nhle.com/stats/rest) - spelarrader PER MATCH (2026-12-01, NHL-props).

VERIFIERAT LIVE 2026-12-01: `skater/summary` och `skater/timeonice` med isGame=true och
cayenneExp `gameDate>="D" and gameDate<="D" and gameTypeId=2` ger en rad per utespelare och match
(en matchdag med 14 matcher = 504 rader). Högst 100 rader per anrop (större `limit` ignoreras) -
sidor hämtas med `start`, stabil ordning via sortering på playerId + gameId. Fält:
  summary:   playerId, skaterFullName, gameId, gameDate, teamAbbrev, opponentTeamAbbrev, homeRoad (H/R),
             positionCode, goals, assists, points, ppGoals, ppPoints, shots, timeOnIcePerGame (sek)
  timeonice: ppTimeOnIce, timeOnIce, evTimeOnIce, shTimeOnIce (sek)
Rapporterna slås ihop per (spelare, match); skiljer sig antalet rader mellan dem sparas INGET för
dagen (ofullständigt svar - försöks igen nästa körning). En dag hämtas först när dess matcher är klara
(dagen efter, 12:00 UTC) och sparas sedan permanent (nhl_player_days).
"""
from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from src.utils.net_utils import FetchJson, http_get_json

log = logging.getLogger(__name__)

STATS_URL = "https://api.nhle.com/stats/rest/en/skater/{report}?{query}"
PAGE = 100
_ET = ZoneInfo("America/New_York")
_SORT = json.dumps([{"property": "playerId", "direction": "ASC"}, {"property": "gameId", "direction": "ASC"}])


def _pages(report: str, day: date, fetch: FetchJson) -> Optional[list[dict]]:
    cay = f'gameDate>="{day.isoformat()}" and gameDate<="{day.isoformat()}" and gameTypeId=2'
    rows: list[dict] = []
    total = None
    start = 0
    while total is None or start < total:
        q = urlencode({"isAggregate": "false", "isGame": "true", "start": start, "limit": PAGE, "sort": _SORT,
                       "cayenneExp": cay})
        data = fetch(STATS_URL.format(report=report, query=q))
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            return None
        total = int(data.get("total") or 0)
        rows.extend(data["data"])
        if not data["data"]:
            break
        start += PAGE
    return rows if len(rows) == total else None


def fetch_day(day: date, fetch: Optional[FetchJson] = None,
              expected_games: Optional[set[int]] = None) -> Optional[list[dict]]:
    """Alla utespelares rader för grundseriematcher på `day` (NHL:s matchdatum), eller None om svaret
    är ofullständigt/inkonsekvent - bl.a. om raderna inte täcker EXAKT expected_games (matcherna som
    nhl_games har den dagen; granskningsfynd: ett tomt/halvfärdigt svar efter 12:00 UTC hade annars
    sparats permanent och gett VOID på dagens alla spel)."""
    fetch = fetch or http_get_json
    summ = _pages("summary", day, fetch)
    toi = _pages("timeonice", day, fetch)
    if summ is None or toi is None or len(summ) != len(toi):
        return None
    toi_by = {(r.get("playerId"), r.get("gameId")): r for r in toi}
    out = []
    for r in summ:
        key = (r.get("playerId"), r.get("gameId"))
        t = toi_by.get(key)
        if t is None or None in key:
            return None
        try:
            out.append({
                "player_id": int(r["playerId"]), "game_id": int(r["gameId"]), "game_date": str(r["gameDate"])[:10],
                "name": r.get("skaterFullName") or "", "team": r.get("teamAbbrev") or "",
                "opp": r.get("opponentTeamAbbrev") or "", "home": r.get("homeRoad") == "H",
                "pos": r.get("positionCode") or "", "toi": int(t.get("timeOnIce") or 0),
                "pp_toi": int(t.get("ppTimeOnIce") or 0), "sog": int(r.get("shots") or 0),
                "goals": int(r.get("goals") or 0), "assists": int(r.get("assists") or 0),
                "points": int(r.get("points") or 0), "pp_points": int(r.get("ppPoints") or 0),
                "pp_goals": int(r.get("ppGoals") or 0),
            })
        except (KeyError, TypeError, ValueError):
            return None
    if not out:
        return None
    if expected_games is not None and {r["game_id"] for r in out} != set(expected_games):
        return None
    return out


def game_day_et(start_utc: str) -> date:
    return datetime.fromisoformat(start_utc).astimezone(_ET).date()


def day_ready(day: date, now: datetime) -> bool:
    """Dagens matcher är klara och statistiken slutgiltig: tidigast dagen efter, 12:00 UTC."""
    return now >= datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc) + timedelta(days=1)


def update_player_days(db, now: Optional[datetime] = None, since: Optional[date] = None, max_days: int = 60,
                       fetch: Optional[FetchJson] = None, pause: float = 0.1,
                       sleep: Callable[[float], None] = time.sleep) -> dict[str, int]:
    """Hämtar spelarrader för varje matchdag i nhl_games (sedan `since`) som är klar men inte sparad.
    Nyaste först, högst `max_days` per körning."""
    now = now or datetime.now(timezone.utc)
    have = db.nhl_player_days()
    games_by_day: dict[date, set[int]] = {}
    for r in db.get_nhl_games(since_utc=since.isoformat() if since else None):
        games_by_day.setdefault(game_day_et(r["start_utc"]), set()).add(int(r["game_id"]))
    days = sorted(games_by_day, reverse=True)
    todo = [d for d in days if d.isoformat() not in have and day_ready(d, now)]
    counts = {"days": 0, "rows": 0, "failed": 0, "remaining": max(0, len(todo) - max_days)}
    for d in todo[:max_days]:
        rows = fetch_day(d, fetch, expected_games=games_by_day[d])
        if rows is None:
            counts["failed"] += 1
            log.warning("NHL-spelarstatistik för %s ofullständig - försöker igen nästa körning.", d)
            continue
        db.save_nhl_player_day(d.isoformat(), rows)
        counts["days"] += 1
        counts["rows"] += len(rows)
        if pause:
            sleep(pause)
    return counts
