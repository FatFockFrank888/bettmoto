"""STAT-API (stat-api.com) NBA-data (FAS 5 uppföljning): löser NBA pace/ORtg/DRtg-luckan.

VERIFIERAT LIVE 2026-11-30 (riktig nyckel i .env som STAT_API_KEY, riktiga svar - inget gissat):
  - Bas-URL https://api.stat-api.com/api/v1/nba, auth: `Authorization: Bearer <nyckel>` (delad
    hjälpfunktion: src/utils/net_utils.http_get_json_bearer, samma som live_tennis_api.py).
  - `season_team_stats` (leverantörens EGEN prosabeskrivning hävdar pace/ratings) har INTE det i
    praktiken - bara 9 fält (wins/losses/points), verifierat både mot deras data dictionary och ett
    riktigt anrop. Litade INTE på prosan - verifierade själv (NOLL-HALLUCINATION gäller även
    tredjeparts dokumentation).
  - `game_team_stats` (per MATCH och lag, 70 fält) HAR `pace`/`offensive_rating`/`defensive_rating`/
    `possessions`, verifierat med en riktig avslutad match (Spurs-Knicks 2026-06-13):
    pace=90.5, offensive_rating=100.0/103.3, defensive_rating=103.3/100.0 - icke-noll, rimliga tal.
  - Gratisnivåns "5 raders smakprov"-spärr slår INTE till när svaret redan är <= 5 rader, t.ex.
    `game_team_stats?game_id=X` (en match = alltid exakt 2 rader) eller `teams/{id}` (en rad).
    `games` är en helt FRI endpoint (ingen spärr alls, verifierat: en hel säsongs 42+ matcher kom
    tillbaka oavkortat, `has_more: false`).
  - `games` filtreras med `home_team_id`/`away_team_id` (inte ett generellt `team_id`) + `season_id`.
    `game_team_stats` kräver `game_id` - ingen bulk-filtrering på lag+säsong finns för pace/ratings.
  - `season_id` = NBA-säsongens startår (verifierat: season_id=2026 gav matcher okt 2026-apr 2027).
  - Lag-id:n är STAT-API:s EGNA (inte ESPN:s, inte NBA.com:s league_team_id) - alla 30 verifierade
    via GET /teams/{id} för id 1-30 (engångskörning 2026-11-30), mappade mot samma 30 förkortningar
    som src/utils/entity_resolver.NBA_TEAMS redan använder (kontrollerat: identisk mängd strängar).

DESIGN: `game_team_stats` kräver ETT anrop PER MATCH (ingen bulk-väg), så "senaste N matchers
snitt" kostar N anrop per lag. `season_sample_n` (standard 30) är därför en DOKUMENTERAD, medveten
förenkling - en representativ senaste-30-baslinje istället för en "sann" hel säsongs 82 matcher -
för att hålla antalet anrop rimligt, inte en gissning av ett tal vi saknar.

Liga-snitt (nba_model.py:s league_avg_pace/league_avg_ortg) beräknas ur ett RIKTIGT stickprov
nyligen spelade matcher över hela ligan (inte en hårdkodad konstant) - körs en gång per
--mode update-db, sparas i databasen (nba_league_averages), läses billigt i --mode live.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlencode

from src.database.db_manager import DatabaseManager
from src.utils.net_utils import FetchJsonAuth, http_get_json_bearer

log = logging.getLogger(__name__)

BASE_URL = "https://api.stat-api.com/api/v1/nba"

# Verifierat 2026-11-30 via GET /teams/{id} för id 1-30 - samma 30 förkortningar som
# entity_resolver.NBA_TEAMS. Stabil referensdata (NBA-lag/id:n ändras inte över en natt).
TEAM_IDS: dict[str, int] = {
    "BOS": 1, "BKN": 2, "NYK": 3, "PHI": 4, "TOR": 5, "CHI": 6, "CLE": 7, "DET": 8, "IND": 9,
    "MIL": 10, "ATL": 11, "CHA": 12, "MIA": 13, "ORL": 14, "WAS": 15, "DEN": 16, "MIN": 17,
    "OKC": 18, "POR": 19, "UTA": 20, "GSW": 21, "LAC": 22, "LAL": 23, "PHX": 24, "SAC": 25,
    "DAL": 26, "HOU": 27, "MEM": 28, "NOP": 29, "SAS": 30,
}

DEFAULT_LAST_N = 10
DEFAULT_SEASON_SAMPLE_N = 30
DEFAULT_LEAGUE_SAMPLE_SIZE = 40


def current_nba_season_id(now: Optional[datetime] = None) -> int:
    """NBA-säsongens startår (verifierat: season_id=2026 => okt 2026-apr 2027). Säsongen börjar i
    oktober; januari-september räknas till FÖREGÅENDE kalenderårs säsong."""
    now = now or datetime.now(timezone.utc)
    return now.year if now.month >= 10 else now.year - 1


def _url(path: str, **params) -> str:
    return f"{BASE_URL}/{path}?{urlencode(params)}"


def _safe_int(value: object, default: int) -> int:
    """Tolkar `value` som int, annars `default` - kraschar aldrig på en oväntad typ (sträng,
    lista, dict) i ett fält vi bara sorterar/jämför på, snarare än att låta ett trasigt API-svar
    stoppa hela körningen."""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _safe_int_or_none(value: object) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class GameRef:
    game_id: int
    day: int
    home_team_id: Optional[int]
    away_team_id: Optional[int]
    status: str
    # Slutresultat (verifierat live 2026-11-30: fälten finns i `games`-svaret för avslutade
    # matcher) - används ENDAST av analysvyn (src/analysis/recent_form.py), inte av modellen.
    home_team_score: Optional[int] = None
    away_team_score: Optional[int] = None


def _parse_games(data: object) -> list[GameRef]:
    if not isinstance(data, dict):
        return []
    games_raw = data.get("games")
    if not isinstance(games_raw, list):
        return []
    out = []
    for g in games_raw:
        if not isinstance(g, dict):
            continue
        gid = _safe_int_or_none(g.get("id"))
        if gid is None:
            continue
        out.append(GameRef(game_id=gid, day=_safe_int(g.get("day"), 0),
                           home_team_id=_safe_int_or_none(g.get("home_team_id")),
                           away_team_id=_safe_int_or_none(g.get("away_team_id")),
                           status=str(g.get("status") or ""),
                           home_team_score=_safe_int_or_none(g.get("home_team_score")),
                           away_team_score=_safe_int_or_none(g.get("away_team_score"))))
    return out


def fetch_team_games(
    team_id: int, season_id: int, api_key: str, fetch: FetchJsonAuth = http_get_json_bearer,
) -> list[GameRef]:
    """Lagets matcher för säsongen (hemma+borta slås ihop, dubbletter kan inte uppstå - en match
    har bara EN hemma- och EN bortaroll), senaste först. `games` är fri (ingen 5-rads-spärr,
    verifierat), så detta ger hela listan, inte ett urval."""
    merged: dict[int, GameRef] = {}
    for key in ("home_team_id", "away_team_id"):
        data = fetch(_url("games", **{key: team_id, "season_id": season_id}), api_key)
        for g in _parse_games(data):
            merged[g.game_id] = g
    return sorted(merged.values(), key=lambda g: g.day, reverse=True)


def _to_float(value: object) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class TeamGameAdvancedStats:
    game_id: int
    team_id: int
    pace: Optional[float]
    offensive_rating: Optional[float]
    defensive_rating: Optional[float]
    possessions: Optional[float]


def fetch_game_team_stats(
    game_id: int, api_key: str, fetch: FetchJsonAuth = http_get_json_bearer,
) -> dict[int, TeamGameAdvancedStats]:
    """{team_id: stats} för EN match - alltid exakt 2 rader (hemmalag + bortalag), alltså alltid
    inom gratisnivåns "5 rader"-gräns (verifierat: ingen kapning observerad för game_id-filtrerade
    anrop). Kraschar aldrig på ett oväntat svar - en trasig rad hoppas bara över."""
    try:
        data = fetch(_url("game_team_stats", game_id=game_id), api_key)
        if not isinstance(data, dict):
            return {}
        out: dict[int, TeamGameAdvancedStats] = {}
        for row in data.get("game_team_stats") or []:
            if not isinstance(row, dict):
                continue
            tid = _safe_int_or_none(row.get("team_id"))
            if tid is None:
                continue
            out[tid] = TeamGameAdvancedStats(
                game_id=game_id, team_id=tid, pace=_to_float(row.get("pace")),
                offensive_rating=_to_float(row.get("offensive_rating")),
                defensive_rating=_to_float(row.get("defensive_rating")),
                possessions=_to_float(row.get("possessions")),
            )
        return out
    except Exception:
        log.exception("STAT-API: oväntat fel vid tolkning av game_team_stats för match %s - hoppar över.", game_id)
        return {}


def fetch_team_recent_advanced_stats(
    team_id: int, season_id: int, api_key: str, n: int = DEFAULT_SEASON_SAMPLE_N,
    fetch: FetchJsonAuth = http_get_json_bearer, games: Optional[list[GameRef]] = None,
    stats_cache: Optional[dict[int, dict[int, "TeamGameAdvancedStats"]]] = None,
) -> list[TeamGameAdvancedStats]:
    """Lagets senaste `n` AVSLUTADE ("Final") matchers avancerade statistik, nyast först - ETT
    API-anrop per match (ingen bulk-endpoint finns för lag+säsong med pace/ratings, se
    moduldocstring). En enskild matchs saknade/trasiga data hoppas över (loggat), stoppar inte
    resten av serien.

    `games` kan skickas in redan hämtad (t.ex. av anroparen för en back-to-back-koll) för att
    undvika ett onödigt dubbelt fetch_team_games-anrop. `stats_cache` ({game_id: {team_id: stats}})
    kan delas mellan flera build_team_inputs-anrop inom samma körning - annars hämtas samma match
    på nytt varje gång den förekommer i två olika lags senaste-N-serier (t.ex. om lagen mötte
    varandra, eller om ett lag spelar flera matcher i samma analyserade slate)."""
    if games is None:
        games = fetch_team_games(team_id, season_id, api_key, fetch=fetch)
    finals = [g for g in games if g.status == "Final"]
    out: list[TeamGameAdvancedStats] = []
    for g in finals[:n]:
        if stats_cache is not None and g.game_id in stats_cache:
            row_map = stats_cache[g.game_id]
        else:
            row_map = fetch_game_team_stats(g.game_id, api_key, fetch=fetch)
            if stats_cache is not None:
                stats_cache[g.game_id] = row_map
        row = row_map.get(team_id)
        if row is None:
            log.warning("STAT-API: ingen game_team_stats-rad för lag %d i match %d - hoppar över.",
                       team_id, g.game_id)
            continue
        out.append(row)
    return out


def average_advanced_stats(rows: list[TeamGameAdvancedStats]) -> dict[str, Optional[float]]:
    """Medelvärden över `rows` per fält, hoppar över None (en enskild matchs saknade värde smittar
    inte de andra fälten/matcherna). None för ett fält om INGEN rad hade ett värde där."""
    result: dict[str, Optional[float]] = {}
    for field_name in ("pace", "offensive_rating", "defensive_rating"):
        values = [getattr(r, field_name) for r in rows if getattr(r, field_name) is not None]
        result[field_name] = (sum(values) / len(values)) if values else None
    return result


def build_team_inputs(
    team_abbr: str, season_id: int, api_key: str, is_back_to_back: bool,
    fetch: FetchJsonAuth = http_get_json_bearer, last_n: int = DEFAULT_LAST_N,
    season_sample_n: int = DEFAULT_SEASON_SAMPLE_N, games: Optional[list[GameRef]] = None,
    stats_cache: Optional[dict[int, dict[int, TeamGameAdvancedStats]]] = None,
) -> Optional[dict]:
    """{"pace_last10","pace_season","ortg","drtg","is_back_to_back"} redo att läggas in i
    nba_model.NbaTeamInputs, eller None om laget inte kunde slås upp eller ingen data hittades
    (ALDRIG ett gissat tal). `season_sample_n`=30 är en dokumenterad, medveten förenkling av en
    "sann" hel säsong - se moduldocstring. `games`/`stats_cache`: se
    fetch_team_recent_advanced_stats - undviker dubbla/upprepade anrop över en hel analyserad slate.

    `last_n` får aldrig vara större än `season_sample_n` - annars blir `pace_last10` identisk med
    `pace_season` av misstag (samma, hela urvalet), inte ett fel som ska tystas ner till None."""
    if last_n > season_sample_n:
        raise ValueError(f"last_n ({last_n}) kan inte vara större än season_sample_n ({season_sample_n}).")
    team_id = TEAM_IDS.get(team_abbr.upper())
    if team_id is None:
        log.warning("STAT-API: okänd lagförkortning %r (inte bland de 30 verifierade).", team_abbr)
        return None
    recent = fetch_team_recent_advanced_stats(team_id, season_id, api_key, n=season_sample_n, fetch=fetch,
                                              games=games, stats_cache=stats_cache)
    if not recent:
        return None
    last10 = average_advanced_stats(recent[:last_n])
    season = average_advanced_stats(recent)
    if any(v is None for v in (last10["pace"], season["pace"], season["offensive_rating"], season["defensive_rating"])):
        return None
    return {
        "pace_last10": last10["pace"], "pace_season": season["pace"],
        "ortg": season["offensive_rating"], "drtg": season["defensive_rating"],
        "is_back_to_back": is_back_to_back,
        # urvalets storlek (matcher MED ORtg, samma som snittet bygger på) - styr regressionen
        "n_games": sum(1 for r in recent if r.offensive_rating is not None),
    }


class PersistentStatsCache(dict):
    """Samma gränssnitt som det vanliga stats_cache-dictet ({game_id: {team_id: stats}}) men backat
    av databasen (nba_game_team_stats): en avslutad match hämtas från STAT-API EN gång, någonsin.
    Bara kompletta svar (båda lagen) sparas - ett trasigt/tomt svar hämtas om nästa gång."""

    def __init__(self, db: DatabaseManager) -> None:
        super().__init__()
        self.db = db

    def __contains__(self, game_id: object) -> bool:
        if dict.__contains__(self, game_id):
            return True
        stored = self.db.get_nba_game_team_stats(int(game_id))   # type: ignore[arg-type]
        if stored is None:
            return False
        dict.__setitem__(self, game_id, {tid: TeamGameAdvancedStats(game_id=int(game_id), team_id=tid, pace=v[0],  # type: ignore[arg-type]
                                                                   offensive_rating=v[1], defensive_rating=v[2],
                                                                   possessions=v[3]) for tid, v in stored.items()})
        return True

    def __setitem__(self, game_id: int, row_map: dict[int, TeamGameAdvancedStats]) -> None:
        dict.__setitem__(self, game_id, row_map)
        if len(row_map) == 2:
            self.db.save_nba_game_team_stats(game_id, {tid: (r.pace, r.offensive_rating, r.defensive_rating,
                                                             r.possessions) for tid, r in row_map.items()})


def fetch_season_games(season_id: int, api_key: str, fetch: FetchJsonAuth = http_get_json_bearer) -> list[GameRef]:
    """HELA ligans matcher för säsongen i ETT anrop (games utan lagfilter - fri endpoint, verifierat)."""
    return _parse_games(fetch(_url("games", season_id=season_id), api_key))


def update_nba_regression(
    db: DatabaseManager, api_key: str, season_id: Optional[int] = None, now: Optional[datetime] = None,
    fetch: FetchJsonAuth = http_get_json_bearer, season_sample_n: int = DEFAULT_SEASON_SAMPLE_N,
) -> bool:
    """Skattar regressionen mot ligasnittet (src/models/nba_regression.py) ur ALLA 30 lags senaste
    `season_sample_n` matcher - exakt samma urval som modellen använder i live - och sparar den.
    Första körningen hämtar alla säsongens matcher (ett anrop per match), därefter bara nya."""
    from src.models.nba_regression import estimate_params
    season = season_id if season_id is not None else current_nba_season_id(now)
    games = sorted((g for g in fetch_season_games(season, api_key, fetch=fetch) if g.status == "Final"),
                   key=lambda g: g.day, reverse=True)
    cache = PersistentStatsCache(db)
    o_samples, d_samples, p_samples = [], [], []
    for team_id in TEAM_IDS.values():
        mine = [g for g in games if team_id in (g.home_team_id, g.away_team_id)]
        rows = fetch_team_recent_advanced_stats(team_id, season, api_key, n=season_sample_n, fetch=fetch,
                                                games=mine, stats_cache=cache)
        o_samples.append([r.offensive_rating for r in rows if r.offensive_rating is not None])
        d_samples.append([r.defensive_rating for r in rows if r.defensive_rating is not None])
        p_samples.append([r.pace for r in rows if r.pace is not None])
    po, pd_ = estimate_params(o_samples), estimate_params(d_samples)
    if po is None or pd_ is None:
        log.warning("STAT-API: för lite data för regression mot ligasnittet (säsong %d) - inget sparat.", season)
        return False
    n_teams = sum(1 for s in o_samples if s)
    mean_games = sum(len(s) for s in o_samples) / max(1, n_teams)
    # Modellens faktiska felspridning, mätt walk-forward på samma säsongs avslutade matcher (alla
    # redan sparade i nba_game_team_stats av loopen ovan - inga extra anrop).
    from src.backtest.nba_walkforward import measured_sds, walk_forward
    sds = measured_sds(walk_forward(games, db.get_nba_game_team_stats, TEAM_IDS["DEN"]))
    # Ligasnitt över EXAKT samma urval som lagens egna snitt (det walk-forward-backtestet validerade).
    # Live använde tidigare snittet av de 40 SENASTE matcherna som nämnare mot lagens 30-matchers-
    # pace - när ligans tempo sjunker under säsongen blåste det upp den förväntade totalen.
    all_p = [x for s_ in p_samples for x in s_]
    all_o = [x for s_ in o_samples for x in s_]
    db.upsert_nba_regression(season, po.tau2, po.sigma2, pd_.tau2, pd_.sigma2, n_teams, mean_games,
                             margin_sd=sds[0] if sds else None, total_sd=sds[1] if sds else None,
                             n_evaluated=sds[2] if sds else None,
                             sample_pace=sum(all_p) / len(all_p) if all_p else None,
                             sample_ortg=sum(all_o) / len(all_o) if all_o else None)
    if sds:
        log.info("NBA uppmätt felspridning (walk-forward, %d matcher): marginal %.2f, total %.2f",
                 sds[2], sds[0], sds[1])
    log.info("NBA-regression säsong %d: ORtg tau=%.2f sigma=%.2f, DRtg tau=%.2f sigma=%.2f, %.1f matcher/lag "
             "(krympfaktor vid snittet: ORtg %.2f, DRtg %.2f)", season, po.tau2 ** .5, po.sigma2 ** .5,
             pd_.tau2 ** .5, pd_.sigma2 ** .5, mean_games, po.shrink_factor(round(mean_games)),
             pd_.shrink_factor(round(mean_games)))
    return True


def sample_recent_league_games(
    season_id: int, api_key: str, fetch: FetchJsonAuth = http_get_json_bearer,
    sample_size: int = DEFAULT_LEAGUE_SAMPLE_SIZE,
) -> list[GameRef]:
    """Ett tvärsnitt av nyligen AVSLUTADE matcher över HELA ligan (inte ett specifikt lag) - grund
    för ett RIKTIGT beräknat liga-snitt, inte en hårdkodad/gissad konstant."""
    data = fetch(_url("games", season_id=season_id), api_key)
    games = [g for g in _parse_games(data) if g.status == "Final"]
    games.sort(key=lambda g: g.day, reverse=True)
    return games[:sample_size]


def compute_league_averages(
    season_id: int, api_key: str, fetch: FetchJsonAuth = http_get_json_bearer,
    sample_size: int = DEFAULT_LEAGUE_SAMPLE_SIZE,
) -> Optional[dict[str, float]]:
    """{"avg_pace","avg_ortg"} ur ett riktigt stickprov nyligen avslutade matcher över hela ligan
    (BÅDA lagens pace/offensive_rating räknas in per match) - körs en gång per --mode update-db,
    inte per analyserad match. None om stickprovet var helt tomt (t.ex. säsongsstart, inga
    avslutade matcher än) - sparar då INGET snarare än att gissa."""
    sample = sample_recent_league_games(season_id, api_key, fetch=fetch, sample_size=sample_size)
    paces: list[float] = []
    ortgs: list[float] = []
    for g in sample:
        for row in fetch_game_team_stats(g.game_id, api_key, fetch=fetch).values():
            if row.pace is not None:
                paces.append(row.pace)
            if row.offensive_rating is not None:
                ortgs.append(row.offensive_rating)
    if not paces or not ortgs:
        return None
    return {"avg_pace": sum(paces) / len(paces), "avg_ortg": sum(ortgs) / len(ortgs)}


def update_nba_league_averages(
    db: DatabaseManager, api_key: str, season_id: Optional[int] = None,
    fetch: FetchJsonAuth = http_get_json_bearer, sample_size: int = DEFAULT_LEAGUE_SAMPLE_SIZE,
    now: Optional[datetime] = None,
) -> bool:
    """Beräknar och sparar ligasnitt i databasen (--mode update-db anropar denna). Returnerar
    True om sparat, False om stickprovet var tomt (sparar då INGET)."""
    season = season_id if season_id is not None else current_nba_season_id(now)
    averages = compute_league_averages(season, api_key, fetch=fetch, sample_size=sample_size)
    if averages is None:
        log.warning("STAT-API: inget stickprov av avslutade matcher för säsong %d - inget ligasnitt sparat.", season)
        return False
    db.upsert_nba_league_averages(season, averages["avg_pace"], averages["avg_ortg"])
    return True
