"""Sena NBA-skadebesked ur @UnderdogNBA (via Google News-bryggan, src/data_fetchers/news_aggregator.py),
2026-11-30. Verifierat live samma dag: Underdog skriver "Namn (orsak) status ..." - t.ex.
"Aaron Gordon (injury management) listed questionable Monday. - X" - ofta före ESPN:s skadelista
(Denvers rapport var "Yet to submit" när Gordon/Murray redan var listade). Den gamla klassificeraren
krävde "Namn: status" och fångade inte en enda sådan rad.

Regler (hellre missa ett besked än läsa fel):
  * bara rader som BÖRJAR med "Namn (orsak)" - "Nurse: Sixers expect Joel Embiid ..." tolkas inte;
  * status ur FÖRSTA meningen: OUT ("ruled out", "will miss", "to miss", "out Monday" ...),
    DOUBTFUL, QUESTIONABLE ("questionable", "game-time decision"). Positiva besked ("available",
    "will play", "cleared") används ALDRIG - nyheter får bara skärpa en status, aldrig mildra den;
  * färskhet: nämns en veckodag måste den vara matchens dag (amerikansk tid) och inlägget högst 48 h
    gammalt; "tonight/today" = publicerat samma amerikanska dag; långtidsbesked ("weeks", "season")
    högst 7 dagar; annars högst 18 h före start;
  * spelaren måste hittas i en av matchens två ESPN-trupper (rapidfuzz >= 88 %) - annars ignoreras
    beskedet. Träff i båda trupperna = tvetydigt -> ignoreras.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

from rapidfuzz import fuzz, process

from src.models.nba_injuries import ABSENT_STATUSES, InjuredPlayer
from src.utils.entity_resolver import normalize_name

_ET = ZoneInfo("America/New_York")
SOURCE_LABEL = "@UnderdogNBA"
MIN_NAME_SCORE = 88.0
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

_LINE_RE = re.compile(r"^(?P<name>[A-ZÀ-Þ][\w.'’-]+(?: [A-ZÀ-Þ][\w.'’-]+){1,3}) \((?P<reason>[^()]{2,40})\) (?P<rest>.+)$")
_OUT_RE = re.compile(
    r"\b(ruled out|will not play|won'?t play|will miss|to miss|not expected to play|will sit|"
    r"sidelined|out indefinitely|out for|listed out|is out|remains out|without (a )?timetable|no timetable|"
    r"out (tonight|today|monday|tuesday|wednesday|thursday|friday|saturday|sunday))\b", re.I)
_DOUBTFUL_RE = re.compile(r"\bdoubtful\b", re.I)
_QUESTIONABLE_RE = re.compile(r"\b(questionable|game-time decision|gtd)\b", re.I)
_POSITIVE_RE = re.compile(r"\b(available|will play|expected to play|cleared to play|probable|upgraded)\b", re.I)
_LONG_RE = re.compile(r"\b(weeks?|months?|season|indefinitely|timetable)\b", re.I)
_TODAY_RE = re.compile(r"\b(tonight|today)\b", re.I)


@dataclass(frozen=True)
class NewsInjury:
    name: str
    status: str                 # "Out" | "Doubtful" | "Questionable"
    text: str                   # första meningen, för riskflaggan
    published_at: datetime
    weekday: Optional[int]      # 0 = måndag, om inlägget nämner en dag
    today: bool                 # "tonight"/"today"
    long_term: bool


def parse_headline(headline: str, published_at: Optional[datetime]) -> Optional[NewsInjury]:
    if published_at is None or published_at.tzinfo is None:
        return None
    text = re.sub(r"\s+-\s+X\s*$", "", headline.strip())
    m = _LINE_RE.match(text)
    if not m:
        return None
    first = re.split(r"(?<=[.!?])\s", m.group("rest"), maxsplit=1)[0]
    if _OUT_RE.search(first):
        status = "Out"
    elif _DOUBTFUL_RE.search(first):
        status = "Doubtful"
    elif _QUESTIONABLE_RE.search(first):
        status = "Questionable"
    else:
        return None        # positiva eller otolkbara besked används aldrig
    if status != "Out" and _POSITIVE_RE.search(first):
        return None        # "questionable, expected to play" - blandat besked, tolkas inte
    wd = next((i for i, d in enumerate(_WEEKDAYS) if re.search(rf"\b{d}\b", first, re.I)), None)
    return NewsInjury(name=m.group("name"), status=status, text=f"{m.group('name')} ({m.group('reason')}) {first}",
                      published_at=published_at, weekday=wd, today=bool(_TODAY_RE.search(first)),
                      long_term=bool(_LONG_RE.search(first)))


def parse_news(items: Iterable) -> list[NewsInjury]:
    out = []
    for it in items:
        if getattr(it, "source", "") != "RSS:google_news_x":
            continue
        n = parse_headline(getattr(it, "headline", "") or "", getattr(it, "published_at", None))
        if n is not None:
            out.append(n)
    return out


def applies_to_game(n: NewsInjury, start: datetime) -> bool:
    if n.published_at > start:
        return False
    age = start - n.published_at
    game_day = start.astimezone(_ET).date()
    if n.weekday is not None:
        return n.weekday == game_day.weekday() and age <= timedelta(hours=48)
    if n.today:
        return n.published_at.astimezone(_ET).date() == game_day
    if n.long_term:
        return age <= timedelta(days=7)
    return age <= timedelta(hours=18)


def _match_roster(name: str, roster: dict[str, str]) -> Optional[tuple[str, float]]:
    """{normaliserat_namn: espn_id} -> (espn_id, score)."""
    q = normalize_name(name)
    if q in roster:
        return roster[q], 100.0
    hit = process.extractOne(q, list(roster), scorer=fuzz.token_sort_ratio, score_cutoff=MIN_NAME_SCORE)
    return (roster[hit[0]], float(hit[1])) if hit else None


def apply_news(
    injuries_by_team: dict[str, list[InjuredPlayer]], news: list[NewsInjury],
    rosters: dict[str, list], start: datetime,
) -> tuple[dict[str, list[InjuredPlayer]], dict[str, list[str]]]:
    """(skadelistor för matchens två lag med nyheterna inlagda, riskflaggor per lag). `rosters` =
    {lag: [NbaRosterPlayer]} för matchens två lag. Ändrar aldrig indata."""
    out = {abbr: list(injuries_by_team.get(abbr, [])) for abbr in rosters}
    flags: dict[str, list[str]] = {abbr: [] for abbr in rosters}
    idx = {abbr: {normalize_name(r.full_name): r.player_id for r in rs} for abbr, rs in rosters.items()}
    for n in news:
        if not applies_to_game(n, start):
            continue
        hits = {abbr: h for abbr, ix in idx.items() if (h := _match_roster(n.name, ix)) is not None}
        if len(hits) != 1:
            continue                    # inte i någon trupp, eller tvetydigt
        abbr, (espn_id, _) = next(iter(hits.items()))
        players = out[abbr]
        pos = next((i for i, p in enumerate(players) if (p.espn_id and p.espn_id == espn_id)
                    or normalize_name(p.name) == normalize_name(n.name)), None)
        label = f"{n.status.upper()} enligt {SOURCE_LABEL}: {n.text}"
        if pos is None:
            players.append(InjuredPlayer(name=n.name, espn_id=espn_id, status=n.status if n.status == "Out"
                                         else f"{n.status} ({SOURCE_LABEL})", return_date=None))
            flags[abbr].append(label)
            continue
        cur = players[pos]
        already_absent = cur.status.strip().lower() in ABSENT_STATUSES and (
            cur.return_date is None or cur.return_date[:10] > start.astimezone(_ET).date().isoformat())
        if n.status == "Out" and not already_absent:
            players[pos] = replace(cur, espn_id=cur.espn_id or espn_id, status="Out", return_date=None)
            flags[abbr].append(label)
        # Doubtful/Questionable när ESPN redan har honom (osäker eller borta): ESPN:s rad behålls -
        # nyheten är inte strängare.
    return out, flags
