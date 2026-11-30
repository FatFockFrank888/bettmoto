"""Bygger tennisspelardata: bas-Elo + biometri + matchup-historik (Jeff Sackmann) och
uppdaterar Elo med de senaste 30 dagarnas resultat från ESPN.

Körs från projektroten:  python -m src.data_fetchers.tennis_biometrics_loader

Principer (CLAUDE.md): inga gissningar. Statistik med för litet urval (< MIN_SAMPLE) lagras som NULL.
ESPN:s tennis-API saknar fält för matchminuter och underlag (verifierat empiriskt mot 3000+ avslutade
matcher 2026-11-29: inget duration/minute/elapsed-fält förekommer någonstans). Därför:
  * minutes_played_7d fylls bara från Sackmann (om turneringen startade senaste 7 dagarna), annars NULL.
  * ESPN-resultat uppdaterar endast elo_overall (underlag okänt) och matches_played_7d.
  * Som proxy för "spelade en lång/utdragen match nyligen" (runda-till-runda-trötthet) lagras istället
    last_match_date/last_match_sets_played/last_match_total_games från ESPN:s linescores-fält, som FINNS
    och är verifierade. Detta är en medveten, dokumenterad proxy (antal set/games) - INTE en gissad
    minutsiffra. OBS: ESPN:s "format.regulation.periods"-fält visade sig opålitligt (t.ex. 5 för ATP
    Finals, som alltid är bäst av 3) och används därför inte för att avgöra bäst-av-3/5; den bedömningen
    (t.ex. "gick till avgörande set") görs med turneringskunskap i modell-lagret (Fas 3), inte här.
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import pandas as pd

from src.database.db_manager import DatabaseManager
from src.utils.entity_resolver import normalize_name, resolve_tennis_player
from src.utils.net_utils import FetchJson, FetchText, http_get_json, http_get_text

__all__ = [
    "http_get_text", "http_get_json", "FetchText", "FetchJson",  # re-exporterade för bakåtkompatibilitet
]

log = logging.getLogger(__name__)

# KRITISK HOTFIX 2026-11-30: JeffSackmann/tennis_atp och tennis_wta FINNS INTE LÄNGRE på GitHub
# (verifierat: repot ger 404, kontot listar bara tennis_MatchChartingProject). Pekar nu mot
# Aneeshers/tennis-sackmann-archive (verifierat: samma filnamn/kolumnschema, data t.o.m. 2026,
# en dedikerad arkivspegel skapad specifikt för att hålla datan tillgänglig efter att originalet
# försvann). Filerna ligger under en {tour}/-undermapp där originalet hade dem i repots rot.
SACKMANN_RAW = "https://raw.githubusercontent.com/Aneeshers/tennis-sackmann-archive/main/{tour}/{file}"
ESPN_SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/tennis/{tour}/scoreboard?dates={ymd}"
RAW_DIR = Path(__file__).resolve().parents[2] / "data" / "raw"

SEASONS_BACK = 5            # antal säsonger (inkl. innevarande) för Elo-uppbyggnad
STAT_WINDOW_DAYS = 730      # fönster för SPW/RPW/matchup-statistik
MIN_SAMPLE_MATCHES = 10     # min antal matcher för win%-statistik
MIN_SERVICE_POINTS = 500    # min antal serve-/return-poäng för SPW/RPW
TALL_CM, SHORT_CM = 193, 180
ESPN_LOOKBACK_DAYS = 30
INITIAL_ELO = 1500.0
SURFACES = {"Hard": "hard", "Clay": "clay", "Grass": "grass"}
ESPN_SINGLES_SLUG = {"atp": "mens-singles", "wta": "womens-singles"}


# -------------------------------------------------------------------- Elo
@dataclass
class EloState:
    overall: dict[str, float] = field(default_factory=dict)
    n_overall: dict[str, int] = field(default_factory=dict)
    surface: dict[str, dict[str, float]] = field(default_factory=lambda: {s: {} for s in SURFACES.values()})
    n_surface: dict[str, dict[str, int]] = field(default_factory=lambda: {s: {} for s in SURFACES.values()})

    @staticmethod
    def _k(n: int) -> float:
        return 250.0 / ((n + 5) ** 0.4)  # FiveThirtyEight-stil

    @staticmethod
    def _expected(r_a: float, r_b: float) -> float:
        return 1.0 / (1.0 + 10 ** ((r_b - r_a) / 400.0))

    def _update(self, ratings: dict[str, float], counts: dict[str, int], w: str, l: str) -> None:
        rw, rl = ratings.get(w, INITIAL_ELO), ratings.get(l, INITIAL_ELO)
        ew = self._expected(rw, rl)
        nw, nl = counts.get(w, 0), counts.get(l, 0)
        ratings[w] = rw + self._k(nw) * (1.0 - ew)
        ratings[l] = rl - self._k(nl) * (1.0 - ew)
        counts[w], counts[l] = nw + 1, nl + 1

    def update(self, winner: str, loser: str, surface: Optional[str]) -> None:
        self._update(self.overall, self.n_overall, winner, loser)
        key = SURFACES.get(surface or "")
        if key:
            self._update(self.surface[key], self.n_surface[key], winner, loser)


# --------------------------------------------------------------- Sackmann
def _read_csv(text: str) -> pd.DataFrame:
    return pd.read_csv(io.StringIO(text), low_memory=False)


def fetch_sackmann_csv(tour: str, filename: str, fetch: FetchText, use_cache: bool = True) -> Optional[pd.DataFrame]:
    url = SACKMANN_RAW.format(tour=tour, file=filename)
    text = fetch(url)
    cache_path = RAW_DIR / tour / filename
    if text is None:
        if use_cache and cache_path.exists():
            log.warning("%s ej nåbar – använder cachad kopia %s", url, cache_path)
            return _read_csv(cache_path.read_text(encoding="utf-8"))
        log.warning("%s saknas (404/fel)", url)
        return None
    if use_cache:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(text, encoding="utf-8")
    return _read_csv(text)


def load_sackmann(tour: str, fetch: FetchText, seasons_back: int = SEASONS_BACK,
                  now: Optional[datetime] = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Returnerar (players_df, matches_df). Höjer RuntimeError om ingen matchdata kunde läsas."""
    now = now or datetime.now(timezone.utc)
    players = fetch_sackmann_csv(tour, f"{tour}_players.csv", fetch)
    if players is None:
        raise RuntimeError(f"Kunde inte läsa {tour}_players.csv – avbryter (inga gissningar).")
    frames = []
    for year in range(now.year - seasons_back + 1, now.year + 1):
        df = fetch_sackmann_csv(tour, f"{tour}_matches_{year}.csv", fetch)
        if df is not None:
            frames.append(df)
    if not frames:
        raise RuntimeError(f"Ingen {tour}-matchdata hittades – avbryter.")
    matches = pd.concat(frames, ignore_index=True)
    return players, prepare_matches(matches, tour)


def prepare_matches(matches: pd.DataFrame, tour: str) -> pd.DataFrame:
    required = {"winner_id", "loser_id", "tourney_date"}
    missing = required - set(matches.columns)
    if missing:
        raise RuntimeError(f"Sackmann-matchfil saknar kolumner {sorted(missing)} – formatet har ändrats.")
    m = matches.copy()
    optional_text = ["surface", "score", "winner_hand", "loser_hand"]
    optional_num = ["match_num", "minutes", "winner_ht", "loser_ht", "best_of"] + [
        f"{p}_{c}" for p in ("w", "l") for c in ("svpt", "1stWon", "2ndWon")
    ]
    for c in optional_text:
        if c not in m.columns:
            m[c] = None
    for c in optional_num:
        m[c] = pd.to_numeric(m[c], errors="coerce") if c in m.columns else float("nan")
    m["tourney_date"] = pd.to_datetime(m["tourney_date"].astype("Int64").astype(str), format="%Y%m%d", errors="coerce")
    m["winner_id"] = pd.to_numeric(m["winner_id"], errors="coerce")
    m["loser_id"] = pd.to_numeric(m["loser_id"], errors="coerce")
    m = m.dropna(subset=["tourney_date", "winner_id", "loser_id"]).copy()
    prefix = tour.upper()
    m["winner_pid"] = prefix + "_" + m["winner_id"].astype(int).astype(str)
    m["loser_pid"] = prefix + "_" + m["loser_id"].astype(int).astype(str)
    score = m["score"].fillna("").astype(str).str.upper()
    m = m[~score.str.contains("W/O|DEF", regex=True)].copy()  # walkover/default spelades inte
    m = m.sort_values(["tourney_date", "match_num"], kind="stable").reset_index(drop=True)
    return m


def build_elo(matches: pd.DataFrame) -> EloState:
    state = EloState()
    for w, l, s in zip(matches["winner_pid"], matches["loser_pid"], matches["surface"]):
        state.update(w, l, s if isinstance(s, str) else None)
    return state


def _long_form(m: pd.DataFrame) -> pd.DataFrame:
    parts = []
    for me, opp, my_id, my_hand, my_ht, opp_hand, opp_ht, won in (
        ("w", "l", "winner_pid", "winner_hand", "winner_ht", "loser_hand", "loser_ht", 1),
        ("l", "w", "loser_pid", "loser_hand", "loser_ht", "winner_hand", "winner_ht", 0),
    ):
        parts.append(pd.DataFrame({
            "pid": m[my_id],
            "date": m["tourney_date"],
            "won": won,
            "opp_hand": m[opp_hand],
            "opp_ht": m[opp_ht],
            "svpt": m[f"{me}_svpt"],
            "svwon": m[f"{me}_1stWon"] + m[f"{me}_2ndWon"],
            "opp_svpt": m[f"{opp}_svpt"],
            "opp_svwon": m[f"{opp}_1stWon"] + m[f"{opp}_2ndWon"],
            "minutes": m["minutes"],
        }))
    return pd.concat(parts, ignore_index=True)


def compute_player_stats(matches: pd.DataFrame, window_days: int = STAT_WINDOW_DAYS) -> pd.DataFrame:
    """Per-spelare-statistik över senaste window_days (ankrat vid senaste matchdatum i datan)."""
    anchor = matches["tourney_date"].max()
    window = matches[matches["tourney_date"] >= anchor - pd.Timedelta(days=window_days)]
    long = _long_form(window)
    rows: dict[str, dict[str, Any]] = {}
    for pid, g in long.groupby("pid"):
        n = len(g)
        stats: dict[str, Any] = {"matches_in_window": n}
        stats["overall_win_pct"] = g["won"].mean() if n >= MIN_SAMPLE_MATCHES else None

        sv = g.dropna(subset=["svpt", "svwon"])
        stats["spw_pct"] = (sv["svwon"].sum() / sv["svpt"].sum()) if sv["svpt"].sum() >= MIN_SERVICE_POINTS else None
        rt = g.dropna(subset=["opp_svpt", "opp_svwon"])
        stats["rpw_pct"] = (
            (rt["opp_svpt"].sum() - rt["opp_svwon"].sum()) / rt["opp_svpt"].sum()
            if rt["opp_svpt"].sum() >= MIN_SERVICE_POINTS else None
        )

        def win_rate(subset: pd.DataFrame) -> Optional[float]:
            return float(subset["won"].mean()) if len(subset) >= MIN_SAMPLE_MATCHES else None

        stats["win_vs_lefty_pct"] = win_rate(g[g["opp_hand"] == "L"])
        stats["win_vs_tall_pct"] = win_rate(g[g["opp_ht"] >= TALL_CM])
        stats["win_vs_short_pct"] = win_rate(g[g["opp_ht"] <= SHORT_CM])
        rows[pid] = stats
    return pd.DataFrame.from_dict(rows, orient="index")


def minutes_last_7d(matches: pd.DataFrame, now: datetime) -> dict[str, float]:
    """Minuter från turneringar som startade senaste 7 dagarna (Sackmann har bara turneringsstart).
    Tom dict om datan inte når så nära nutid – då lagras NULL."""
    cutoff = pd.Timestamp(now.date()) - pd.Timedelta(days=7)
    recent = matches[matches["tourney_date"] >= cutoff]
    long = _long_form(recent).dropna(subset=["minutes"])
    return long.groupby("pid")["minutes"].sum().to_dict() if len(long) else {}


# ------------------------------------------------------------------- ESPN
def fetch_espn_results(tour: str, fetch: FetchJson, now: datetime, days: int = ESPN_LOOKBACK_DAYS,
                       pause: float = 0.3) -> Optional[list[dict[str, Any]]]:
    """Avslutade singelmatcher senaste `days` dagarna: [{date, winner, loser}]. None om ingen dag kunde hämtas."""
    results: dict[str, dict[str, Any]] = {}
    any_ok = False
    slug = ESPN_SINGLES_SLUG[tour]
    for offset in range(days + 1):
        day = (now - timedelta(days=offset)).strftime("%Y%m%d")
        data = fetch(ESPN_SCOREBOARD.format(tour=tour, ymd=day))
        if data is None:
            continue
        any_ok = True
        for event in data.get("events", []):
            for grouping in event.get("groupings", []):
                if grouping.get("grouping", {}).get("slug", grouping.get("slug")) != slug:
                    continue
                for comp in grouping.get("competitions", []):
                    parsed = parse_espn_competition(comp)
                    if parsed:
                        results[str(comp.get("id"))] = parsed
        if pause:
            time.sleep(pause)
    return list(results.values()) if any_ok else None


def _match_sets_and_games(competitors: list[dict[str, Any]]) -> tuple[Optional[int], Optional[int]]:
    """(sets_played, total_games) ur ESPN:s linescores. (None, None) om data saknas/är inkonsekvent/oväntad.
    Proxy för matchlängd - ALDRIG en gissad minutsiffra (se moduldocstring). Får ALDRIG kasta undantag:
    en enskild matchs trasiga/oväntade fält ska ge NULL för just den matchen, inte stoppa hela
    ESPN-hämtningen för alla spelare (se fix 2026-11-29 efter granskning som hittade krasch på
    strängvärden som "6.0" och på icke-dict-element i linescores)."""
    try:
        if len(competitors) != 2:
            return None, None
        lines = [c.get("linescores") or [] for c in competitors]
        if not lines[0] or not lines[1] or len(lines[0]) != len(lines[1]):
            return None, None
        sets_played = len(lines[0])
        games = 0
        for ls in lines[0] + lines[1]:
            if not isinstance(ls, dict):
                return sets_played, None
            value = ls.get("value")
            if value is None:
                return sets_played, None  # set-resultat ofullständigt -> games okänt, sets vet vi ändå
            games += int(float(value))
        return sets_played, games
    except (TypeError, ValueError, AttributeError):
        return None, None


def parse_espn_competition(comp: dict[str, Any]) -> Optional[dict[str, Any]]:
    stype = comp.get("status", {}).get("type", {})
    if not stype.get("completed"):
        return None
    if any(w in str(stype.get("description", "")).lower() for w in ("walkover", "w/o", "default")):
        return None
    competitors = comp.get("competitors", [])
    winners = [c for c in competitors if c.get("winner") is True]
    losers = [c for c in competitors if c.get("winner") is False]
    if len(competitors) != 2 or len(winners) != 1 or len(losers) != 1:
        return None
    try:
        when = datetime.fromisoformat(str(comp["startDate"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return None
    w_name = winners[0].get("athlete", {}).get("displayName")
    l_name = losers[0].get("athlete", {}).get("displayName")
    if not w_name or not l_name:
        return None
    sets_played, total_games = _match_sets_and_games(competitors)
    w_games, l_games, w_sets = _per_player_games(winners[0], losers[0])
    return {
        "date": when,
        "winner": w_name, "winner_espn_id": str(winners[0].get("id")),
        "loser": l_name, "loser_espn_id": str(losers[0].get("id")),
        "sets_played": sets_played, "total_games": total_games,
        # Etapp 3 (analysvyn): games per spelare, vunna set av vinnaren (=> best-of), avbruten match
        "winner_games": w_games, "loser_games": l_games, "winner_sets": w_sets,
        "retired": "retir" in str(stype.get("description", "")).lower(),
    }


def _per_player_games(winner: dict[str, Any], loser: dict[str, Any]) -> tuple[Optional[int], Optional[int], Optional[int]]:
    """(vinnarens games, förlorarens games, set vunna av vinnaren) ur linescores - (None,)*3 vid
    ofullständig/inkonsekvent data. Ett tiebreak-set är 7-6 i `value` (verifierat live)."""
    try:
        wl, ll = winner.get("linescores") or [], loser.get("linescores") or []
        if not wl or len(wl) != len(ll):
            return None, None, None
        wg = [int(float(s["value"])) for s in wl]
        lg = [int(float(s["value"])) for s in ll]
    except (TypeError, ValueError, KeyError, AttributeError):
        return None, None, None
    if any(g > 7 for g in wg + lg):   # match-tiebreak redovisat som "set" - inte games, se grader.py
        return None, None, None
    return sum(wg), sum(lg), sum(1 for a, b in zip(wg, lg) if a > b)


# ------------------------------------------------------- senaste matcher (analysvyn)
RECENT_MATCHES_KEEP: int = 10
_SET_TOKEN = re.compile(r"^(\d+)-(\d+)(\(\d+(-\d+)?\))?$")


def parse_sackmann_score(score: object) -> Optional[tuple[int, int, int]]:
    """'6-4 3-6 7-6(5)' -> (vinnarens games, förlorarens games, set vunna av vinnaren). None om
    matchen inte spelades färdigt (RET/W/O/DEF/ABD) eller strängen inte går att tolka säkert -
    gissas aldrig. Ett tiebreak-set räknas 7-6 (tiebreak-poängen inom parentes ignoreras)."""
    if not isinstance(score, str) or not score.strip():
        return None
    wg = lg = w_sets = l_sets = 0
    for token in score.split():
        m = _SET_TOKEN.match(token)
        if m is None:
            return None
        a, b = int(m.group(1)), int(m.group(2))
        if a == b:
            return None
        wg, lg = wg + a, lg + b
        w_sets, l_sets = w_sets + (a > b), l_sets + (b > a)
    if w_sets not in (2, 3) or l_sets >= w_sets:
        return None
    return wg, lg, w_sets


def build_recent_matches(
    matches: pd.DataFrame, espn_results: Optional[list[dict[str, Any]]], name_index: dict[str, str],
    names_by_pid: dict[str, str], now: datetime, keep: int = RECENT_MATCHES_KEEP,
) -> dict[str, list[dict[str, Any]]]:
    """{pid: [{"d", "opp", "gw", "gl", "bo"}, ...]} nyast först, högst `keep` per spelare.

    Källor: Sackmanns score-strängar (äldre) + ESPN:s linescores (senaste ESPN_LOOKBACK_DAYS
    dagarna, exakta matchdatum). Samma match från båda källorna räknas EN gång: en Sackmann-rad
    stryks om ESPN har samma spelarpar 0-21 dagar efter turneringsstarten (samma fönster som
    Elo-dubblettskyddet ovan). Sackmanns datum är turneringens STARTdatum (källans begränsning)."""
    entries: dict[str, list[dict[str, Any]]] = {}
    espn_pairs: set[tuple[str, str]] = set()
    espn_dates: dict[tuple[str, str], list[date]] = {}
    for r in espn_results or []:
        if r.get("retired") or r.get("winner_games") is None or r.get("winner_sets") not in (2, 3):
            continue
        w = resolve_tennis_player(r["winner"], name_index)
        l = resolve_tennis_player(r["loser"], name_index)
        d = r["date"].date()
        for me, opp_name, opp_hit, gw, gl in ((w, r["loser"], l, r["winner_games"], r["loser_games"]),
                                               (l, r["winner"], w, r["loser_games"], r["winner_games"])):
            if me is None:
                continue
            # vinnaren av en bäst-av-3 vinner exakt 2 set, av en bäst-av-5 exakt 3 -> best-of utan gissning
            entries.setdefault(me[0], []).append({"d": d.isoformat(), "opp": opp_name, "gw": gw, "gl": gl,
                                                   "bo": 5 if r["winner_sets"] == 3 else 3})
        if w is not None and l is not None:
            key = tuple(sorted((w[0], l[0])))
            espn_pairs.add(key)   # type: ignore[arg-type]
            espn_dates.setdefault(key, []).append(d)   # type: ignore[arg-type]

    cutoff = pd.Timestamp(now.date()) - pd.Timedelta(days=400)
    recent = matches[matches["tourney_date"] >= cutoff]
    for wp, lp, td, score in zip(recent["winner_pid"], recent["loser_pid"], recent["tourney_date"], recent["score"]):
        parsed = parse_sackmann_score(score)
        if parsed is None:
            continue
        key = tuple(sorted((wp, lp)))
        start = td.date()
        if key in espn_pairs and any(0 <= (d - start).days <= 21 for d in espn_dates[key]):   # type: ignore[index]
            continue
        gw, gl, w_sets = parsed
        bo = 5 if w_sets == 3 else 3
        for me, opp, a, b in ((wp, lp, gw, gl), (lp, wp, gl, gw)):
            entries.setdefault(me, []).append({"d": start.isoformat(), "opp": names_by_pid.get(opp, "?"),
                                               "gw": a, "gl": b, "bo": bo})
    return {pid: sorted(rows, key=lambda x: x["d"], reverse=True)[:keep] for pid, rows in entries.items()}


def apply_espn_results(
    results: list[dict[str, Any]], state: EloState, name_index: dict[str, str],
    sackmann_recent: set[tuple[str, str, date]], now: datetime,
) -> tuple[int, dict[str, int], dict[str, str], list[str], dict[str, dict[str, Any]]]:
    """Uppdatera Elo med ESPN-matcher. Returnerar (antal_applicerade, matcher_7d per pid, espn_id per pid,
    omatchade namn, senaste_match per pid: {date, sets_played, total_games})."""
    applied, unmatched = 0, []
    played_7d: dict[str, int] = {}
    espn_ids: dict[str, str] = {}
    last_match: dict[str, dict[str, Any]] = {}
    seven_days_ago = now - timedelta(days=7)
    for r in sorted(results, key=lambda x: x["date"]):
        w = resolve_tennis_player(r["winner"], name_index)
        l = resolve_tennis_player(r["loser"], name_index)
        # sorterat ascending -> senaste skrivningen per pid blir alltid den kronologiskt senaste matchen.
        # Skrivs för varje sida som gick att lösa, ÄVEN om motståndaren inte kunde matchas - vi vet
        # ändå att den identifierade spelaren spelade just denna match (sets/games), oavsett motpart.
        match_info = {
            "date": r["date"], "sets_played": r.get("sets_played"), "total_games": r.get("total_games"),
        }
        if w is not None:
            last_match[w[0]] = match_info
        if l is not None:
            last_match[l[0]] = match_info
        if w is None or l is None:
            unmatched += [n for n, hit in ((r["winner"], w), (r["loser"], l)) if hit is None]
            continue
        wid, lid = w[0], l[0]
        espn_ids[wid], espn_ids[lid] = r["winner_espn_id"], r["loser_espn_id"]
        if r["date"] >= seven_days_ago:
            played_7d[wid] = played_7d.get(wid, 0) + 1
            played_7d[lid] = played_7d.get(lid, 0) + 1
        # dubblettskydd mot Sackmann: samma par i turnering som startade 0-21 dagar före ESPN-matchen
        d = r["date"].date()
        if any((wid, lid, d - timedelta(days=k)) in sackmann_recent for k in range(0, 22)):
            continue
        state.update(wid, lid, None)  # underlag okänt i ESPN -> endast overall-Elo
        applied += 1
    return applied, played_7d, espn_ids, sorted(set(unmatched)), last_match


# --------------------------------------------------------------- orkestrering
def _player_static(players: pd.DataFrame, tour: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for rec in players.to_dict("records"):
        pid_raw = pd.to_numeric(rec.get("player_id"), errors="coerce")
        if pd.isna(pid_raw):
            continue
        first, last = str(rec.get("name_first") or "").strip(), str(rec.get("name_last") or "").strip()
        name = f"{first} {last}".strip()
        hand = str(rec.get("hand") or "U").upper()
        height = pd.to_numeric(rec.get("height"), errors="coerce")
        ioc = rec.get("ioc")
        out[f"{tour.upper()}_{int(pid_raw)}"] = {
            "full_name": name,
            "hand": hand if hand in ("R", "L") else "U",
            "height_cm": None if pd.isna(height) else float(height),
            # IOC-landskod (t.ex. 'SWE') - sajtens flaggor. NULL om fältet saknas, aldrig gissat.
            "ioc": ioc.strip().upper() if isinstance(ioc, str) and len(ioc.strip()) == 3 else None,
        }
    return out


def build_tour_rows(tour: str, fetch_text: FetchText, fetch_json: Optional[FetchJson],
                    now: datetime, include_espn: bool = True) -> list[dict[str, Any]]:
    players, matches = load_sackmann(tour, fetch_text, now=now)
    static = _player_static(players, tour)
    state = build_elo(matches)
    stats = compute_player_stats(matches)
    minutes = minutes_last_7d(matches, now)
    log.info("%s: %d matcher, %d aktiva spelare i statistikfönstret", tour.upper(), len(matches), len(stats))

    name_index = {
        normalize_name(static[pid]["full_name"]): pid for pid in stats.index if pid in static
    }

    played_7d: dict[str, int] = {}
    espn_ids: dict[str, str] = {}
    last_match: dict[str, dict[str, Any]] = {}
    espn_ok = False
    espn: Optional[list[dict[str, Any]]] = None
    if include_espn and fetch_json is not None:
        espn = fetch_espn_results(tour, fetch_json, now)
        if espn is None:
            log.warning("ESPN %s ej nåbar – Elo/dagsform uppdateras inte (matches_played_7d = NULL).", tour.upper())
        else:
            espn_ok = True
            recent_cut = pd.Timestamp(now.date()) - pd.Timedelta(days=ESPN_LOOKBACK_DAYS + 25)
            recent = matches[matches["tourney_date"] >= recent_cut]
            sackmann_recent = {
                (w, l, d.date()) for w, l, d in zip(recent["winner_pid"], recent["loser_pid"], recent["tourney_date"])
            }
            applied, played_7d, espn_ids, unmatched, last_match = apply_espn_results(
                espn, state, name_index, sackmann_recent, now
            )
            log.info("ESPN %s: %d matcher hämtade, %d applicerade på Elo", tour.upper(), len(espn), applied)
            if unmatched:
                log.warning("ESPN %s: %d namn kunde ej matchas (>=88%%): %s", tour.upper(), len(unmatched), unmatched[:20])

    names_by_pid = {pid: info["full_name"] for pid, info in static.items()}
    recent_matches = build_recent_matches(matches, espn if espn_ok else None, name_index, names_by_pid, now)

    rows: list[dict[str, Any]] = []
    for pid, st in stats.iterrows():
        if pid not in static:
            continue
        info = static[pid]
        rows.append({
            "player_id": pid, "tour": tour.upper(),
            "full_name": info["full_name"], "normalized_name": normalize_name(info["full_name"]),
            "hand": info["hand"], "height_cm": info["height_cm"],
            "elo_overall": state.overall.get(pid),
            "elo_hard": state.surface["hard"].get(pid),
            "elo_clay": state.surface["clay"].get(pid),
            "elo_grass": state.surface["grass"].get(pid),
            "spw_pct": _nn(st["spw_pct"]), "rpw_pct": _nn(st["rpw_pct"]),
            "overall_win_pct": _nn(st["overall_win_pct"]),
            "win_vs_lefty_pct": _nn(st["win_vs_lefty_pct"]),
            "win_vs_tall_pct": _nn(st["win_vs_tall_pct"]),
            "win_vs_short_pct": _nn(st["win_vs_short_pct"]),
            "minutes_played_7d": minutes.get(pid),
            "matches_played_7d": played_7d.get(pid, 0) if espn_ok else None,
            "last_match_date": last_match[pid]["date"].isoformat() if pid in last_match else None,
            "last_match_sets_played": last_match.get(pid, {}).get("sets_played"),
            "last_match_total_games": last_match.get(pid, {}).get("total_games"),
            "espn_id": espn_ids.get(pid),
            "ioc": info.get("ioc"),
            "recent_matches_json": json.dumps(recent_matches.get(pid, [])),
        })
    return rows


def _nn(value: Any) -> Optional[float]:
    return None if value is None or pd.isna(value) else float(value)


def run_update(db: Optional[DatabaseManager] = None, tours: tuple[str, ...] = ("atp", "wta"),
               include_espn: bool = True, fetch_text: FetchText = http_get_text,
               fetch_json: Optional[FetchJson] = http_get_json, now: Optional[datetime] = None) -> int:
    db = db or DatabaseManager()
    now = now or datetime.now(timezone.utc)
    total = 0
    for tour in tours:
        rows = build_tour_rows(tour, fetch_text, fetch_json, now, include_espn)
        total += db.upsert_tennis_players(rows)
        log.info("%s: %d spelare skrivna till databasen", tour.upper(), len(rows))
    return total


def main() -> None:
    parser = argparse.ArgumentParser(description="Ladda tennisdata (Sackmann + ESPN) till SQLite")
    parser.add_argument("--tours", nargs="+", default=["atp", "wta"], choices=["atp", "wta"])
    parser.add_argument("--no-espn", action="store_true", help="hoppa över ESPN-uppdateringen")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    n = run_update(tours=tuple(args.tours), include_espn=not args.no_espn)
    log.info("Klart: %d spelare uppdaterade", n)


if __name__ == "__main__":
    main()
