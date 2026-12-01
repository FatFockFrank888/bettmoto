"""NHL:s officiella, öppna API (api-web.nhle.com) - GRATIS, ingen nyckel (2026-12-01).

VERIFIERAT LIVE 2026-12-01 (riktiga svar, inget gissat):
  - `v1/schedule/{YYYY-MM-DD}` ger en vecka (`gameWeek[].games[]`) med id, gameType (2 = grundserie,
    3 = slutspel), gameState (OFF/FINAL = avslutad), startTimeUTC, homeTeam/awayTeam.abbrev.
  - `v1/gamecenter/{id}/play-by-play` ger alla händelser (`plays[]`): typeDescKey "goal" /
    "shot-on-goal", periodDescriptor (number, periodType REG/OT/SO), timeInPeriod "MM:SS",
    situationCode "abcd" (a = bortamålvakt i mål 1/0, b = bortautespelare, c = hemmautespelare,
    d = hemmamålvakt i mål), details.eventOwnerTeamId (skjutande lag), details.goalieInNetId
    (försvarande målvakt - SAKNAS vid mål i tom bur). Toppnivå homeTeam/awayTeam har id, abbrev,
    score (SLUTRESULTAT inkl. straffläggningens avgörande mål: UTA-NSH 2026-11-27 = 6-5 efter
    5-5, samma som ESPN och Kambis "Including Overtime and Penalty Shootout"), placeName,
    commonName. gameOutcome.lastPeriodType = REG/OT/SO.
  - Även äldre säsonger (t.ex. 2024-25) finns kvar med samma fält - backtestet bygger på dem.

En match sparas som ETT kompakt aggregat (nhl_games.record_json) - allt modellen och backtestet
behöver, hämtat en gång och aldrig igen (avslutade matcher ändras inte):
  base  = mål före CUT_SECONDS (55:00 spelad tid) per lag      - modellens Poisson-del
  late  = mål i ordinarie tid från 55:00 per lag                - tom bur/sena mål, empirisk tabell
  shots_base = skott på mål före CUT_SECONDS per lag (mål med målvakt i mål räknas som skott)
  stints = per försvarande målvakt före CUT_SECONDS: skott mot, insläppta mål (målvakt i mål)
  starters = målvakten i mål vid lagets första skott emot (= startmålvakten)
  reg / final / last_period / ot_winner
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

from src.utils.net_utils import FetchJson, http_get_json

log = logging.getLogger(__name__)

BASE = "https://api-web.nhle.com/v1"
SCHEDULE_URL = BASE + "/schedule/{ymd}"
PBP_URL = BASE + "/gamecenter/{game_id}/play-by-play"
ROSTER_URL = BASE + "/roster/{abbrev}/current"

CUT_SECONDS = 55 * 60        # före 55:00 = "vanligt spel"; därefter tom bur/sena mål (empiriskt)
REG_SECONDS = 60 * 60
REGULAR_SEASON = 2
FINISHED_STATES = ("OFF", "FINAL")


def _secs(clock: object) -> Optional[int]:
    if not isinstance(clock, str) or ":" not in clock:
        return None
    try:
        m, s = clock.split(":")
        return int(m) * 60 + int(s)
    except ValueError:
        return None


def _name(team: dict) -> str:
    place = (team.get("placeName") or {}).get("default") or ""
    common = (team.get("commonName") or {}).get("default") or ""
    return f"{place} {common}".strip()


def parse_play_by_play(pbp: dict) -> Optional[dict]:
    """Play-by-play -> matchaggregat (se moduldocstring). None om matchen inte är avslutad eller om
    något i datan inte går ihop (t.ex. målsumman stämmer inte med slutresultatet) - då sparas den
    inte, hellre en match mindre i underlaget än en felaktig."""
    if pbp.get("gameState") not in FINISHED_STATES:
        return None
    home, away = pbp.get("homeTeam") or {}, pbp.get("awayTeam") or {}
    hid, aid = home.get("id"), away.get("id")
    if hid is None or aid is None or home.get("score") is None or away.get("score") is None:
        return None
    side_of = {hid: 0, aid: 1}
    base, late, reg, shots, en = [0, 0], [0, 0], [0, 0], [0, 0], [0, 0]
    stints: dict[tuple[int, int], list[int]] = {}      # (försvarande sida, målvakt) -> [skott, mål]
    starters: dict[int, int] = {}
    for p in pbp.get("plays") or []:
        kind = p.get("typeDescKey")
        if kind not in ("goal", "shot-on-goal"):
            continue
        per = p.get("periodDescriptor") or {}
        ptype, pnum = per.get("periodType"), per.get("number")
        det = p.get("details") or {}
        shooter = side_of.get(det.get("eventOwnerTeamId"))
        if shooter is None:
            return None
        defender = 1 - shooter
        goalie = det.get("goalieInNetId")
        if ptype == "SO":
            continue                                    # straffläggningens skott/mål räknas inte som spel
        if goalie is not None and defender not in starters:
            starters[defender] = int(goalie)
        t_in = _secs(p.get("timeInPeriod"))
        if ptype == "REG":
            if t_in is None or not isinstance(pnum, int) or not 1 <= pnum <= 3:
                return None
            elapsed = (pnum - 1) * 1200 + t_in
        else:
            elapsed = None                              # förlängning
        if kind == "goal":
            if ptype == "REG":
                reg[shooter] += 1
                (base if elapsed < CUT_SECONDS else late)[shooter] += 1
            if goalie is None:
                en[shooter] += 1
        if elapsed is not None and elapsed < CUT_SECONDS and goalie is not None:
            shots[shooter] += 1
            st = stints.setdefault((defender, int(goalie)), [0, 0])
            st[0] += 1
            if kind == "goal":
                st[1] += 1
    final = [int(home["score"]), int(away["score"])]
    last = (pbp.get("gameOutcome") or {}).get("lastPeriodType")
    if last not in ("REG", "OT", "SO"):
        return None
    ot_winner = None
    if last == "REG":
        if reg != final or final[0] == final[1]:
            return None
    else:
        if reg[0] != reg[1] or abs(final[0] - final[1]) != 1 or min(final) != reg[0]:
            return None
        ot_winner = "home" if final[0] > final[1] else "away"
    if len(starters) != 2:
        return None
    try:
        start_utc = datetime.fromisoformat(str(pbp.get("startTimeUTC")).replace("Z", "+00:00")).astimezone(
            timezone.utc).isoformat()
    except ValueError:
        return None
    return {
        "game_id": int(pbp["id"]), "season": int(pbp.get("season") or 0), "game_type": int(pbp.get("gameType") or 0),
        "start_utc": start_utc, "home": home.get("abbrev"), "away": away.get("abbrev"),
        "home_name": _name(home), "away_name": _name(away),
        "base": base, "late": late, "reg": reg, "final": final, "shots_base": shots, "en": en,
        "last_period": last, "ot_winner": ot_winner,
        "starters": {"home": starters[0], "away": starters[1]},
        "stints": [{"side": "home" if d == 0 else "away", "goalie": g, "shots": v[0], "goals": v[1]}
                   for (d, g), v in sorted(stints.items())],
    }


def schedule_games(start: date, end: date, fetch: Optional[FetchJson] = None) -> list[dict]:
    """Alla matcher i [start, end] ur veckoschemat: {id, game_type, state, start_utc, home, away}."""
    fetch = fetch or http_get_json        # slås upp vid anrop (testerna stänger av nätet i conftest)
    out: dict[int, dict] = {}
    day = start
    while day <= end:
        data = fetch(SCHEDULE_URL.format(ymd=day.isoformat()))
        if data is None:
            log.warning("NHL-schema för veckan %s kunde inte hämtas.", day)
            day += timedelta(days=7)
            continue
        for wk in data.get("gameWeek") or []:
            for g in wk.get("games") or []:
                try:
                    st = datetime.fromisoformat(str(g["startTimeUTC"]).replace("Z", "+00:00"))
                except (KeyError, ValueError):
                    continue
                if not (start <= st.date() <= end + timedelta(days=1)):
                    continue
                out[int(g["id"])] = {"id": int(g["id"]), "game_type": g.get("gameType"), "state": g.get("gameState"),
                                     "start_utc": st.isoformat(), "home": (g.get("homeTeam") or {}).get("abbrev"),
                                     "away": (g.get("awayTeam") or {}).get("abbrev")}
        day += timedelta(days=7)
    return sorted(out.values(), key=lambda g: (g["start_utc"], g["id"]))


def update_nhl_games(db, start: date, end: date, fetch: Optional[FetchJson] = None, max_games: int = 2000,
                     pause: float = 0.15, sleep: Callable[[float], None] = time.sleep) -> dict[str, int]:
    """Hämtar play-by-play för avslutade grundseriematcher i [start, end] som inte redan finns i
    databasen. Varje match hämtas en gång, någonsin. `max_games` begränsar en körning (resten tas
    nästa gång) - NHL:s API har ingen publicerad gräns, men vi belastar det inte i onödan."""
    fetch = fetch or http_get_json
    counts = {"new": 0, "skipped_bad": 0, "failed": 0}
    have = db.nhl_game_ids()
    # Nyaste först: en avbruten/begränsad körning ger ändå modellen det mest relevanta underlaget.
    todo = [g for g in reversed(schedule_games(start, end, fetch))
            if g["game_type"] == REGULAR_SEASON and g["state"] in FINISHED_STATES and g["id"] not in have]
    for g in todo[:max_games]:
        pbp = fetch(PBP_URL.format(game_id=g["id"]))
        if pbp is None:
            counts["failed"] += 1
            continue
        rec = parse_play_by_play(pbp)
        if rec is None:
            log.warning("NHL-match %s kunde inte tolkas säkert - sparas inte.", g["id"])
            counts["skipped_bad"] += 1
            continue
        db.save_nhl_game(rec)
        counts["new"] += 1
        if pause:
            sleep(pause)
    counts["remaining"] = max(0, len(todo) - max_games)
    return counts


def fetch_goalies(abbrev: str, fetch: Optional[FetchJson] = None) -> list[dict]:
    """Lagets målvakter i nuvarande trupp: [{id, name}] (för att koppla ESPN:s troliga startmålvakt
    till NHL-id). Tom lista om truppen inte kan hämtas."""
    data = (fetch or http_get_json)(ROSTER_URL.format(abbrev=abbrev))
    out = []
    for p in (data or {}).get("goalies") or []:
        first = (p.get("firstName") or {}).get("default") or ""
        last = (p.get("lastName") or {}).get("default") or ""
        if p.get("id") and (first or last):
            out.append({"id": int(p["id"]), "name": f"{first} {last}".strip()})
    return out


def fetch_skaters(abbrev: str, fetch: Optional[FetchJson] = None) -> list[dict]:
    """Lagets utespelare i nuvarande trupp: [{id, name, pos}] (NHL-props: Kambis namn -> NHL-id)."""
    data = (fetch or http_get_json)(ROSTER_URL.format(abbrev=abbrev))
    out = []
    for group in ("forwards", "defensemen"):
        for p in (data or {}).get(group) or []:
            first = (p.get("firstName") or {}).get("default") or ""
            last = (p.get("lastName") or {}).get("default") or ""
            if p.get("id") and (first or last):
                out.append({"id": int(p["id"]), "name": f"{first} {last}".strip(), "pos": p.get("positionCode") or ""})
    return out


def nhl_season_of(day: date) -> int:
    """20262027 för en dag i säsongen 2026-27 (säsongen räknas från 1 september)."""
    y = day.year if day.month >= 9 else day.year - 1
    return y * 10000 + y + 1


def season_start(season: int) -> date:
    return date(season // 10000, 9, 1)


def utc_today() -> date:
    return datetime.now(timezone.utc).date()
