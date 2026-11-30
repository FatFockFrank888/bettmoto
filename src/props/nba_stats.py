"""Spelarstatistik per match ur ESPN:s gamelog (gratis, verifierad live 2026-11-30).

`site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{id}/gamelog[?season=YYYY]`:
  * `names` = kolumnordningen, t.ex. minutes, fieldGoalsMade-fieldGoalsAttempted, totalRebounds,
    assists, points ... ("X-Y"-kolumner = gjorda-försök);
  * `events[eventId]` = gameDate, homeTeamId/awayTeamId, opponent.id, team.id;
  * `seasonTypes[].categories[].events[]` = {eventId, stats} per match. Bara "Regular Season" och
    "Postseason" används - försäsong säger lite om riktiga minuter.
Ingen rad gissas: en match där en kolumn saknas eller inte går att tolka hoppas över.

Cachning (ESPN är gratis men inofficiellt - skona det): hela gamelogen sparas per spelare och
säsong i `props_gamelog_cache` och hämtas om högst var GAMELOG_TTL (en spelare spelar högst en
match per dygn).
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from src.database.db_manager import DatabaseManager, parse_utc
from src.utils.net_utils import FetchJson, http_get_json

log = logging.getLogger(__name__)

GAMELOG_URL = "https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{pid}/gamelog"
GAMELOG_TTL = timedelta(hours=6)
_SEASON_TYPES = ("regular season", "postseason")

# ESPN-kolumn -> vårt fält. "X-Y"-kolumner ger två fält (gjorda, försök).
_SINGLE = {"minutes": "minutes", "totalRebounds": "reb", "assists": "ast", "points": "pts",
           "steals": "stl", "blocks": "blk", "turnovers": "tov", "fouls": "pf"}
_PAIRS = {"fieldGoalsMade-fieldGoalsAttempted": ("fgm", "fga"),
          "threePointFieldGoalsMade-threePointFieldGoalsAttempted": ("fg3m", "fg3a"),
          "freeThrowsMade-freeThrowsAttempted": ("ftm", "fta")}
REQUIRED = ("minutes", "pts", "reb", "ast", "fg3m", "fga", "fg3a", "fta")


@dataclass(frozen=True)
class PlayerGame:
    game_id: str
    date: datetime          # UTC
    season_type: str        # "regular season" | "postseason"
    team_id: str            # laget han spelade FÖR i matchen
    opp_id: str
    home: bool
    minutes: float
    pts: int
    reb: int
    ast: int
    fg3m: int
    fgm: int
    fga: int
    fg3a: int
    ftm: int
    fta: int
    stl: int
    blk: int
    tov: int
    pf: int


def _num(raw: object) -> Optional[float]:
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return None


def parse_gamelog(data: object) -> Optional[list[PlayerGame]]:
    """None = gamelogen gick inte att tolka (skiljs från [] = inga matcher)."""
    if not isinstance(data, dict) or not isinstance(data.get("names"), list):
        return None
    names: list = data["names"]
    events: dict = data.get("events") or {}
    out: list[PlayerGame] = []
    for st in data.get("seasonTypes") or []:
        stype = str((st or {}).get("displayName") or "").lower()
        kind = next((k for k in _SEASON_TYPES if k in stype), None)
        if kind is None:
            continue
        for cat in st.get("categories") or []:
            for row in cat.get("events") or []:
                g = _parse_row(row, names, events, kind)
                if g is not None:
                    out.append(g)
    out.sort(key=lambda g: g.date)
    seen: set[str] = set()
    return [g for g in out if not (g.game_id in seen or seen.add(g.game_id))]


def _parse_row(row: dict, names: list, events: dict, kind: str) -> Optional[PlayerGame]:
    stats = row.get("stats") if isinstance(row, dict) else None
    eid = str(row.get("eventId")) if isinstance(row, dict) and row.get("eventId") is not None else None
    ev = events.get(eid) if eid else None
    if not isinstance(stats, list) or len(stats) != len(names) or not isinstance(ev, dict):
        return None
    vals: dict[str, float] = {}
    for name, raw in zip(names, stats):
        if name in _SINGLE:
            v = _num(raw)
            if v is not None:
                vals[_SINGLE[name]] = v
        elif name in _PAIRS:
            parts = str(raw).split("-")
            if len(parts) == 2 and (a := _num(parts[0])) is not None and (b := _num(parts[1])) is not None:
                vals[_PAIRS[name][0]], vals[_PAIRS[name][1]] = a, b
    if any(k not in vals for k in REQUIRED):
        return None
    date = parse_utc(str(ev.get("gameDate") or "").replace(".000", ""))
    team_id = str((ev.get("team") or {}).get("id") or "")
    opp_id = str((ev.get("opponent") or {}).get("id") or "")
    if date is None or not team_id or not opp_id:
        return None
    ints = {k: int(round(vals.get(k, 0.0))) for k in ("pts", "reb", "ast", "fg3m", "fgm", "fga", "fg3a",
                                                      "ftm", "fta", "stl", "blk", "tov", "pf")}
    return PlayerGame(game_id=eid, date=date, season_type=kind, team_id=team_id, opp_id=opp_id,
                      home=str(ev.get("homeTeamId")) == team_id, minutes=vals["minutes"], **ints)


def fetch_player_games(espn_id: str, season: Optional[int] = None, fetch: FetchJson = http_get_json
                       ) -> Optional[list[PlayerGame]]:
    url = GAMELOG_URL.format(pid=espn_id) + (f"?season={season}" if season else "")
    return parse_gamelog(fetch(url))


def _to_json(games: list[PlayerGame]) -> str:
    return json.dumps([{**asdict(g), "date": g.date.isoformat()} for g in games])


def _from_json(raw: str) -> list[PlayerGame]:
    return [PlayerGame(**{**d, "date": datetime.fromisoformat(d["date"])}) for d in json.loads(raw)]


def cached_player_games(db: DatabaseManager, espn_id: str, season: Optional[int] = None,
                        fetch: FetchJson = http_get_json, now: Optional[datetime] = None,
                        ttl: timedelta = GAMELOG_TTL) -> Optional[list[PlayerGame]]:
    """Gamelogen ur cachen om den är färskare än `ttl`, annars ny hämtning (som sparas). Misslyckas
    hämtningen används en äldre cache hellre än ingenting - den är riktig data, bara mindre färsk."""
    now = now or datetime.now(timezone.utc)
    key = f"{espn_id}|{season or 'current'}"
    row = db.get_props_gamelog(key)
    if row is not None and (t := parse_utc(row["fetched_at"])) is not None and now - t < ttl:
        return _from_json(row["games_json"])
    games = fetch_player_games(espn_id, season, fetch)
    if games is None:
        return _from_json(row["games_json"]) if row is not None else None
    db.save_props_gamelog(key, _to_json(games), now.isoformat())
    return games
