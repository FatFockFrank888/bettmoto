"""ESPN-datahämtning (FAS 4): kommande matcher i ett rullande 36-timmarsfönster, NBA-trupper,
NBA:s skaderapport, en NBA-spelares senaste matchers speltid, samt "senaste matcher" för tennis.

Rena hämtningsfunktioner (injicerad fetch-funktion, samma mönster som Fas 2:s tennis_biometrics_loader)
mot ESPN:s publika API. Alla endpoints nedan är EMPIRISKT VERIFIERADE mot riktig data 2026-11-29/30
(se kommentarer vid varje URL) - inga gissade fältnamn. ESPN har INGEN gamelog-endpoint för tennis
(testat: 404 på samma mönster som NBA:s), så tennisdelen återanvänder Fas 2:s verifierade
scoreboard-skanning (fetch_espn_results) istället för att duplicera eller gissa en ny endpoint.

Normalisering av råa ESPN-statusar (t.ex. "Out", "Day-To-Day") till projektets kanoniska enum
(CONFIRMED_OUT/DOUBTFUL/...) görs INTE här - det är src/agents/haiku_cleaner.py:s jobb (FAS 4 punkt 4).
Den här modulen levererar bara råa, verifierade fakta.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from src.data_fetchers.tennis_biometrics_loader import fetch_espn_results
from src.utils.net_utils import FetchJson, http_get_json

log = logging.getLogger(__name__)

Sport = Literal["nba", "atp", "wta", "nhl"]
TEAM_SPORTS: tuple[str, ...] = ("nba", "nhl")   # lagsporter: hemma/borta, slutresultat i competitor.score
Tour = Literal["atp", "wta"]

# Verifierad 2026-11-29 mot riktiga svar (se Fas 4-rapporten för fullständiga exempel).
NBA_SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={ymd}"
TENNIS_SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/tennis/{tour}/scoreboard?dates={ymd}"
# NHL (verifierat live 2026-12-01): competitor.score = SLUTRESULTAT inkl. straffläggningens avgörande
# mål (UTA-NSH 6-5 "Final/SO", samma som NHL:s API och Kambi); kommande matcher har
# competitor.probables[name="probableStartingGoalie"] med athlete.id/fullName.
NHL_SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/scoreboard?dates={ymd}"
NBA_TEAMS_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams"
NBA_ROSTER_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{team_id}/roster"
NBA_INJURIES_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
# NHL (verifierat live 2026-12-01): samma format, 30 lag, status t.ex. "Injured Reserve"/"Day-To-Day".
NHL_INJURIES_URL = "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/injuries"
NBA_GAMELOG_URL = "https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{player_id}/gamelog"
TENNIS_SINGLES_SLUG = {"atp": "mens-singles", "wta": "womens-singles"}

_PLAYER_ID_RE = re.compile(r"/id/(\d+)/")


def scoreboard_url(sport: Sport, ymd: str) -> str:
    if sport == "nba":
        return NBA_SCOREBOARD.format(ymd=ymd)
    if sport == "nhl":
        return NHL_SCOREBOARD.format(ymd=ymd)
    return TENNIS_SCOREBOARD.format(tour=sport, ymd=ymd)


# ------------------------------------------------------------------ kommande matcher
@dataclass(frozen=True)
class UpcomingMatch:
    event_id: str
    sport: Sport
    start_time: datetime
    name: str
    competitors: list[dict]           # [{"id","name","home_away"}] (home_away är None för tennis)
    venue_city: Optional[str] = None  # NBA: nba_model (höjd/Denver); tennis: underlagsreserv via stadsnamn


def fetch_upcoming_matches(
    sport: Sport, now: datetime, window_hours: int = 36, fetch: FetchJson = http_get_json
) -> list[UpcomingMatch]:
    """Matcher som INTE är avslutade och vars starttid ligger i [now, now + window_hours].

    Skannar ett UTC-datum i taget över fönstret (samma princip som CLAUDE.md kräver: ett rullande
    36-timmarsfönster så att NBA-nattmatcher i US Eastern Time aldrig tappas vid dygnsbrytning).
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("`now` måste vara tidszonsmedveten (UTC).")
    end = now + timedelta(hours=window_hours)
    out: list[UpcomingMatch] = []
    seen_ids: set[str] = set()
    # ESPN:s datum är AMERIKANSKA: kvällens sena västkustmatcher (02-04 UTC) ligger på föregående datum.
    # Utan föregående dag försvann de ur analysen efter midnatt UTC (verifierat live 2026-12-01:
    # Pelicans-Kings 03:00 UTC och Canadiens-Mammoth 02:30 UTC saknades kl. 01:15 UTC). Starttiden
    # filtreras ändå mot [now, end] nedan.
    day = now - timedelta(days=1)
    while day.date() <= end.date():
        ymd = day.strftime("%Y%m%d")
        data = fetch(scoreboard_url(sport, ymd))
        if data is None:
            log.warning("ESPN scoreboard (%s) ej nåbar för %s", sport, ymd)
            day += timedelta(days=1)
            continue
        for event in data.get("events") or []:
            for comp in _iter_match_competitions(sport, event):
                parsed = _parse_upcoming(sport, event, comp)
                if parsed is None or parsed.event_id in seen_ids:
                    continue
                if not (now <= parsed.start_time <= end):
                    continue
                seen_ids.add(parsed.event_id)
                out.append(parsed)
        day += timedelta(days=1)
    out.sort(key=lambda m: m.start_time)
    return out


def _iter_match_competitions(sport: Sport, event: dict):
    if sport in TEAM_SPORTS:
        yield from event.get("competitions") or []
        return
    slug = TENNIS_SINGLES_SLUG[sport]
    for grouping in event.get("groupings") or []:
        if (grouping.get("grouping") or {}).get("slug", grouping.get("slug")) != slug:
            continue
        yield from grouping.get("competitions") or []


def _parse_upcoming(sport: Sport, event: dict, comp: dict) -> Optional[UpcomingMatch]:
    status = ((comp.get("status") or {}).get("type")) or {}
    if status.get("completed"):
        return None
    raw_date = comp.get("date") or comp.get("startDate")
    if not raw_date:
        return None
    try:
        start = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
    except ValueError:
        return None
    if start.tzinfo is None or start.utcoffset() is None:
        # Aldrig observerat i riktiga ESPN-svar (alltid "Z"/offset) - men gissa ALDRIG tidszon:
        # hoppa över matchen hellre än att riskera en felaktig tidsförskjutning i 36h-fönstret.
        log.warning("Hoppar över %s: naiv starttid utan tidszon (%r).", comp.get("id"), raw_date)
        return None
    competitors = []
    for c in comp.get("competitors") or []:
        if not isinstance(c, dict):
            return None
        name = (c.get("team") or {}).get("displayName") or (c.get("athlete") or {}).get("displayName")
        if name is None:
            return None
        competitors.append({"id": c.get("id"), "name": name, "home_away": c.get("homeAway"),
                            # ESPN:s EGNA lagförkortning (t.ex. "gs", "ny") - krävs för logotyp-URL:en,
                            # som inte använder samma förkortningar som entity_resolver (GSW, NYK).
                            "abbr": (c.get("team") or {}).get("abbreviation")})
        if sport == "nhl":   # ESPN:s troliga startmålvakt ({"id", "name"}) eller None
            competitors[-1]["probable_goalie"] = _probable_goalie(c)
    if len(competitors) != 2:
        return None
    venue_city = None
    if sport in TEAM_SPORTS:
        venue_city = ((comp.get("venue") or {}).get("address") or {}).get("city")
    else:
        # Verifierat 2026-11-30 i riktiga svar: event.venue.displayName = "Brisbane, Australia",
        # comp.venue.fullName = samma. Staden (före första kommatecknet) = Sackmanns turneringsnamn
        # för de flesta tour-event ("Brisbane", "Auckland", "Hong Kong").
        raw = (comp.get("venue") or {}).get("fullName") or (event.get("venue") or {}).get("displayName")
        if isinstance(raw, str) and raw.strip():
            venue_city = raw.split(",")[0].strip() or None
    cid = comp.get("id")
    if cid is None:
        return None
    return UpcomingMatch(event_id=str(cid), sport=sport, start_time=start,
                         name=event.get("name", ""), competitors=competitors, venue_city=venue_city)


# ------------------------------------------------------------------ live-resultat (interface)
@dataclass(frozen=True)
class LiveScore:
    event_id: str
    sport: Sport
    status_state: str                  # "in" (pågår) eller "post" (nyss avslutad)
    period: Optional[int]
    display_clock: Optional[str]
    home_name: str
    away_name: str
    home_score: Optional[int]
    away_score: Optional[int]
    home_logo: Optional[str]           # bara NBA - ESPN:s CDN, verifierat 2026-11-30 (200 OK)
    away_logo: Optional[str]
    # Etapp 4 (matchvy): starttid (UTC ISO) och poäng per period (NBA: quarter/OT) eller games per
    # set (tennis) ur ESPN:s competitor.linescores - tomma när ESPN inte har dem än.
    start_time: Optional[str] = None
    home_lines: tuple[int, ...] = ()
    away_lines: tuple[int, ...] = ()


# Livescore-fönster (etapp 4): kommande matcher upp till PRE_AHEAD fram, avslutade bara om de
# startade inom POST_KEEP (en NBA-match tar ~2.5 h -> avslutad senast ~6.5 h sedan). Utan gränsen
# visade tennis hela turneringsveckans matcher (ESPN:s tennis-scoreboard listar alla rundor).
LIVE_PRE_AHEAD = timedelta(hours=24)
LIVE_POST_KEEP = timedelta(hours=9)


_NBA_LOGO_URL = "https://a.espncdn.com/i/teamlogos/nba/500/{abbr}.png"


def nba_logo_url(espn_abbr: Optional[str]) -> Optional[str]:
    """Logotyp ur ESPN:s EGEN förkortning (competitor.team.abbreviation) - None om den saknas."""
    return _NBA_LOGO_URL.format(abbr=espn_abbr.lower()) if espn_abbr else None


def team_logo_url(sport: str, espn_abbr: Optional[str]) -> Optional[str]:
    """NBA/NHL-logotyp ur ESPN:s CDN (NHL verifierat 2026-12-01: bos/nyr/uta -> 200)."""
    if not espn_abbr or sport not in TEAM_SPORTS:
        return None
    return f"https://a.espncdn.com/i/teamlogos/{sport}/500/{espn_abbr.lower()}.png"


def _probable_goalie(c: dict) -> Optional[dict]:
    """ESPN:s troliga startmålvakt för en NHL-competitor (probables, name="probableStartingGoalie")."""
    for p in c.get("probables") or []:
        if not isinstance(p, dict) or p.get("name") != "probableStartingGoalie":
            continue
        ath = p.get("athlete") or {}
        name = ath.get("fullName") or ath.get("displayName")
        if name:
            return {"id": str(ath.get("id") or p.get("playerId") or ""), "name": name}
    return None


def fetch_live_scores(sport: Sport, now: datetime, fetch: FetchJson = http_get_json) -> list[LiveScore]:
    """Matcher som PÅGÅR ("in"), startar inom LIVE_PRE_AHEAD ("pre") eller NYSS avslutats ("post",
    startade inom LIVE_POST_KEEP) - för livescore och matchvyn i gränssnittet, INTE för gradering
    (grader.py har sin egen avslutad-matchs-skanning). Skannar igår/idag/imorgon (ESPN:s datum är
    amerikanska - en NBA-nattmatch ligger på föregående dag). Matcher utan tolkbar starttid tas bara
    med om de pågår (gissa aldrig om en "post"/"pre" ligger i fönstret)."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("`now` måste vara tidszonsmedveten (UTC).")
    out: list[LiveScore] = []
    seen_ids: set[str] = set()
    for day in (now - timedelta(days=1), now, now + timedelta(days=1)):
        ymd = day.strftime("%Y%m%d")
        data = fetch(scoreboard_url(sport, ymd))
        if data is None:
            log.warning("ESPN scoreboard (%s) ej nåbar för %s (livescore) - hoppar över.", sport, ymd)
            continue
        for event in data.get("events") or []:
            for comp in _iter_match_competitions(sport, event):
                parsed = _parse_live_score(sport, event, comp)
                if parsed is not None and parsed.event_id not in seen_ids and _in_live_window(parsed, now):
                    seen_ids.add(parsed.event_id)
                    out.append(parsed)
    return out


def _in_live_window(s: LiveScore, now: datetime) -> bool:
    if s.status_state == "in":
        return True
    try:
        start = datetime.fromisoformat(str(s.start_time).replace("Z", "+00:00")) if s.start_time else None
    except ValueError:
        start = None
    if start is None or start.tzinfo is None:
        return False
    if s.status_state == "pre":
        return now - timedelta(hours=1) <= start <= now + LIVE_PRE_AHEAD
    return now - LIVE_POST_KEEP <= start <= now


def _linescores(c: dict) -> tuple[int, ...]:
    out: list[int] = []
    for ls in c.get("linescores") or []:
        v = ls.get("value") if isinstance(ls, dict) else None
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out.append(int(v))
    return tuple(out)


def _sets_won(me: dict, other: dict) -> Optional[int]:
    """Tennis: ESPN:s competitor.score saknas - vunna set räknas ur linescores (winner-flaggan per
    set, verifierad i riktiga svar). Pågående set (ingen vinnare än) räknas inte."""
    mine, theirs = me.get("linescores") or [], other.get("linescores") or []
    if not mine:
        return None
    return sum(1 for i, ls in enumerate(mine) if isinstance(ls, dict) and ls.get("winner") is True
               and not (i < len(theirs) and isinstance(theirs[i], dict) and theirs[i].get("winner") is True))


def _parse_live_score(sport: Sport, event: dict, comp: dict) -> Optional[LiveScore]:
    status = comp.get("status") or {}
    state = ((status.get("type")) or {}).get("state")
    if state not in ("in", "post", "pre"):
        return None
    competitors = comp.get("competitors") or []
    if len(competitors) != 2 or not all(isinstance(c, dict) for c in competitors):
        return None
    if any(c.get("homeAway") is None for c in competitors):
        # Tennis har inget riktigt hemma/borta (UpcomingMatch har samma anmärkning) - positionellt.
        home, away = competitors[0], competitors[1]
    else:
        by_role = {c["homeAway"]: c for c in competitors}
        home, away = by_role.get("home"), by_role.get("away")
        if home is None or away is None:
            return None

    def _name(c: dict) -> Optional[str]:
        return (c.get("team") or {}).get("displayName") or (c.get("athlete") or {}).get("displayName")

    def _score(c: dict) -> Optional[int]:
        try:
            return int(c.get("score"))
        except (TypeError, ValueError):
            return None

    def _logo(c: dict) -> Optional[str]:
        if sport not in TEAM_SPORTS:
            return None
        abbr = (c.get("team") or {}).get("abbreviation")
        return team_logo_url(sport, abbr)

    home_name, away_name = _name(home), _name(away)
    cid = comp.get("id")
    if home_name is None or away_name is None or cid is None:
        return None
    period = status.get("period")
    if sport in TEAM_SPORTS:
        home_score, away_score = (_score(home), _score(away)) if state != "pre" else (None, None)
    else:
        home_score, away_score = ((_sets_won(home, away), _sets_won(away, home)) if (home.get("linescores") or away.get("linescores"))
                                  else (_score(home), _score(away))) if state != "pre" else (None, None)
    return LiveScore(
        event_id=str(cid), sport=sport, status_state=state,
        period=period if isinstance(period, int) else None,
        display_clock=status.get("displayClock"),
        home_name=home_name, away_name=away_name, home_score=home_score, away_score=away_score,
        home_logo=_logo(home), away_logo=_logo(away),
        start_time=comp.get("date") or comp.get("startDate") or event.get("date"),
        home_lines=_linescores(home) if state != "pre" else (), away_lines=_linescores(away) if state != "pre" else (),
    )


# ---------------------------------------------------------------------- NBA
@dataclass(frozen=True)
class NbaTeamRef:
    team_id: str
    abbreviation: str
    display_name: str


def fetch_nba_teams(fetch: FetchJson = http_get_json) -> list[NbaTeamRef]:
    data = fetch(NBA_TEAMS_URL)
    if data is None:
        return []
    leagues = (data.get("sports") or [{}])[0].get("leagues") or [{}]
    teams = leagues[0].get("teams") or []
    out = []
    for t in teams:
        team = t.get("team") or {}
        tid = team.get("id")
        if tid is None:
            continue
        out.append(NbaTeamRef(team_id=str(tid), abbreviation=team.get("abbreviation", ""),
                              display_name=team.get("displayName", "")))
    return out


@dataclass(frozen=True)
class NbaRosterPlayer:
    player_id: str
    full_name: str
    position: Optional[str]
    injury_status: Optional[str]   # RÅ ESPN-sträng ("Out", ...) - haiku_cleaner normaliserar, inte vi.


def fetch_nba_roster(team_id: str, fetch: FetchJson = http_get_json) -> list[NbaRosterPlayer]:
    data = fetch(NBA_ROSTER_URL.format(team_id=team_id))
    if data is None:
        return []
    out = []
    for a in data.get("athletes") or []:
        pid = a.get("id")
        if pid is None:
            continue
        injuries = a.get("injuries") or []
        status = injuries[0].get("status") if injuries else None
        out.append(NbaRosterPlayer(player_id=str(pid), full_name=a.get("fullName", ""),
                                   position=(a.get("position") or {}).get("abbreviation"),
                                   injury_status=status))
    return out


@dataclass(frozen=True)
class NbaInjuryReport:
    team_name: str
    player_id: Optional[str]       # extraherat ur spelarkortslänken (ESPN ger ingen direkt id-nyckel här)
    player_name: str
    status: str                    # ESPN:s egen sträng ("Out", "Day-To-Day", ...), onormaliserad
    short_comment: str
    long_comment: str
    return_date: Optional[str]     # ESPN:s details.returnDate ("YYYY-MM-DD") eller None
    date: Optional[datetime]


def fetch_nhl_injuries(fetch: FetchJson = http_get_json) -> Optional[list[NbaInjuryReport]]:
    """ESPN:s NHL-skadelista (samma tolkning som NBA). None = kunde inte hämtas (skilt från en tom lista)."""
    data = fetch(NHL_INJURIES_URL)
    if not isinstance(data, dict) or not isinstance(data.get("injuries"), list):
        return None
    return _parse_injuries(data)


def fetch_nba_injuries(fetch: FetchJson = http_get_json) -> list[NbaInjuryReport]:
    data = fetch(NBA_INJURIES_URL)
    if data is None:
        return []
    return _parse_injuries(data)


def _parse_injuries(data: dict) -> list[NbaInjuryReport]:
    out = []
    for team in data.get("injuries") or []:
        team_name = team.get("displayName", "")
        for inj in team.get("injuries") or []:
            athlete = inj.get("athlete") or {}
            when = None
            if inj.get("date"):
                try:
                    when = datetime.fromisoformat(str(inj["date"]).replace("Z", "+00:00"))
                except ValueError:
                    when = None
            out.append(NbaInjuryReport(
                team_name=team_name, player_id=_extract_player_id(athlete.get("links") or []),
                player_name=athlete.get("displayName", ""), status=inj.get("status", ""),
                short_comment=inj.get("shortComment", ""), long_comment=inj.get("longComment", ""),
                return_date=(inj.get("details") or {}).get("returnDate"), date=when,
            ))
    return out


def _extract_player_id(links: list[dict]) -> Optional[str]:
    """ESPN:s injuries-endpoint ger ingen numerisk athlete-id-nyckel direkt (verifierat) - bara en
    spelarkortslänk som .../player/_/id/<ID>/<slug>. Extraherat deterministiskt, aldrig gissat."""
    for link in links:
        if not isinstance(link, dict):
            continue
        m = _PLAYER_ID_RE.search(link.get("href") or "")
        if m:
            return m.group(1)
    return None


@dataclass(frozen=True)
class NbaGamelogEntry:
    event_id: str
    date: datetime
    minutes: Optional[float]


def fetch_nba_player_recent_minutes(
    player_id: str, n: int = 5, fetch: FetchJson = http_get_json
) -> list[NbaGamelogEntry]:
    """Spelarens senaste `n` matchers speltid, nyast->äldst. Bara innevarande säsong (seasonTypes[0]).
    Minutkolumnens index slås upp via `names`-listan (inte hårdkodat) - robust mot ev. schemaändring."""
    data = fetch(NBA_GAMELOG_URL.format(player_id=player_id))
    if data is None:
        return []
    names = data.get("names", [])
    if "minutes" not in names:
        log.warning("NBA-gamelog för spelare %s saknar 'minutes'-kolumn - hoppar över.", player_id)
        return []
    min_idx = names.index("minutes")
    events_meta = data.get("events", {}) or {}
    season_types = data.get("seasonTypes") or []
    if not season_types:
        return []
    rows: list[NbaGamelogEntry] = []
    for category in season_types[0].get("categories") or []:
        for ev in category.get("events") or []:
            eid = str(ev.get("eventId"))
            stats = ev.get("stats") or []
            if len(stats) <= min_idx:
                continue
            meta = events_meta.get(eid) or {}
            game_date = meta.get("gameDate")
            if not game_date:
                continue
            try:
                when = datetime.fromisoformat(str(game_date).replace("Z", "+00:00"))
            except ValueError:
                continue
            if when.tzinfo is None or when.utcoffset() is None:
                # Aldrig observerat i riktiga svar - men gissa ALDRIG tidszon, hoppa över istället
                # för att riskera fel sorteringsordning bland "senaste 5 matcherna".
                log.warning("Hoppar över gamelog-post %s: naivt gameDate (%r).", eid, game_date)
                continue
            try:
                minutes: Optional[float] = float(stats[min_idx])
            except (TypeError, ValueError):
                minutes = None
            rows.append(NbaGamelogEntry(event_id=eid, date=when, minutes=minutes))
    rows.sort(key=lambda r: r.date, reverse=True)
    return rows[:n]


BBREF_INJURIES_URL = "https://www.basketball-reference.com/friv/injuries.fcgi"
_BBREF_ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
_BBREF_CELL_RE = re.compile(r'data-stat="([^"]+)"[^>]*>(.*?)</t[dh]>', re.S)
_BBREF_STATUS_RE = re.compile(r"^\s*(Out|Day To Day|Day-To-Day|Questionable|Doubtful|Probable|Suspended)\b", re.I)


def parse_bbref_injuries(html: str) -> list[NbaInjuryReport]:
    """Basketball-Reference:s skadetabell (andra, oberoende källa - verifierad live 2026-11-30: 107
    rader med data-stat="player"/"team_name"/"date_update"/"note", status först i anteckningen,
    t.ex. "Out (Hip) - ..."). Saknar ESPN-id och återkomstdatum: player_id/return_date = None.
    "Day To Day" normaliseras till ESPN:s "Day-To-Day"; rader utan känd status hoppas över."""
    from html import unescape
    out: list[NbaInjuryReport] = []
    for row in _BBREF_ROW_RE.findall(html or ""):
        cells = {k: unescape(re.sub(r"<[^>]+>", "", v)).strip() for k, v in _BBREF_CELL_RE.findall(row)}
        name, team, note = cells.get("player"), cells.get("team_name"), cells.get("note", "")
        m = _BBREF_STATUS_RE.match(note)
        if not name or not team or name == "Player" or m is None:
            continue
        status = m.group(1).title()
        status = {"Day To Day": "Day-To-Day", "Suspended": "Suspension"}.get(status, status)
        when = None
        try:
            when = datetime.strptime(cells.get("date_update", ""), "%a, %b %d, %Y").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
        out.append(NbaInjuryReport(team_name=team, player_id=None, player_name=name, status=status,
                                   short_comment=note[:200], long_comment=note, return_date=None, date=when))
    return out


def fetch_bbref_injuries(fetch_text=None) -> list[NbaInjuryReport]:
    """Tom lista om sidan inte kan hämtas (ingen krasch)."""
    from src.utils.net_utils import http_get_text
    html = (fetch_text or http_get_text)(BBREF_INJURIES_URL)
    return parse_bbref_injuries(html) if html else []


@dataclass(frozen=True)
class NbaPlayerGame:
    date: datetime            # tz-medveten UTC (ESPN gameDate)
    team_espn_id: str         # laget spelaren spelade FÖR i just den matchen (trejd mitt i säsongen)
    minutes: float


def fetch_nba_player_season_games(player_id: str, fetch: FetchJson = http_get_json) -> Optional[list[NbaPlayerGame]]:
    """ALLA matcher spelaren spelat (minuter > 0) innevarande säsong, ur samma ESPN-gamelog som
    fetch_nba_player_recent_minutes (verifierat live 2026-11-30: `events[eventId]` har gameDate och
    `team.id`). None om gamelogen inte gick att hämta/tolka - skiljer "ingen data" från "spelade
    inga matcher" (tom lista), så att anroparen aldrig tolkar ett nätverksfel som frånvaro."""
    data = fetch(NBA_GAMELOG_URL.format(player_id=player_id))
    if not isinstance(data, dict):
        return None
    if "names" not in data:
        # Verifierat live 2026-11-30 (Thomas Sorber, Jayden Quaintance - rookies som ännu inte spelat):
        # HTTP 200 men INGEN statistiktabell alls, bara filter-metadata = inga NBA-matcher i säsong.
        return []
    names = data.get("names") or []
    if "minutes" not in names:
        return None   # tabellen finns men utan minutkolumn = schemaändring -> okänt, inte "inga matcher"
    min_idx = names.index("minutes")
    meta_all = data.get("events") or {}
    season_types = data.get("seasonTypes") or []
    if not season_types:
        return []
    out: list[NbaPlayerGame] = []
    for category in season_types[0].get("categories") or []:
        for ev in category.get("events") or []:
            meta = meta_all.get(str(ev.get("eventId"))) or {}
            stats = ev.get("stats") or []
            team_id = str((meta.get("team") or {}).get("id") or "")
            try:
                when = datetime.fromisoformat(str(meta["gameDate"]).replace("Z", "+00:00"))
                minutes = float(stats[min_idx])
            except (KeyError, IndexError, TypeError, ValueError):
                continue
            if when.tzinfo is None or not team_id or minutes <= 0:
                continue
            out.append(NbaPlayerGame(date=when, team_espn_id=team_id, minutes=minutes))
    return out


# -------------------------------------------------------------------- tennis
@dataclass(frozen=True)
class TennisRecentMatch:
    date: datetime
    won: bool
    opponent_espn_id: str
    sets_played: Optional[int]
    total_games: Optional[int]


def fetch_tennis_recent_matches(
    tour: Tour, player_espn_id: str, now: datetime, lookback_days: int = 30, n: int = 5,
    fetch: FetchJson = http_get_json, pause: float = 0.3,
) -> list[TennisRecentMatch]:
    """Återanvänder Fas 2:s VERIFIERADE ESPN-skanning (tennis_biometrics_loader.fetch_espn_results)
    istället för att duplicera eller gissa en tennis-gamelog-endpoint - ESPN har ingen sådan
    (testat empiriskt: 404 på samma mönster som fungerar för NBA)."""
    results = fetch_espn_results(tour, fetch, now, days=lookback_days, pause=pause)
    if results is None:
        return []
    rows: list[TennisRecentMatch] = []
    for r in results:
        if r["winner_espn_id"] == player_espn_id:
            rows.append(TennisRecentMatch(date=r["date"], won=True, opponent_espn_id=r["loser_espn_id"],
                                          sets_played=r.get("sets_played"), total_games=r.get("total_games")))
        elif r["loser_espn_id"] == player_espn_id:
            rows.append(TennisRecentMatch(date=r["date"], won=False, opponent_espn_id=r["winner_espn_id"],
                                          sets_played=r.get("sets_played"), total_games=r.get("total_games")))
    rows.sort(key=lambda r: r.date, reverse=True)
    return rows[:n]
