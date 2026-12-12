"""Live-analys av NBA player props (2026-11-30). STATISTISK modell (src/props/nba_model.py) mot
Kambis deviggade pris - ingen prisjakt, ingen konsensus/Pinnacle som "sanning".

Stealth (lärdom från den limiterade propsboten - den vann på CLV, inte på modellen):
  * bara huvudlinjen per spelare och marknad (inga "X+"-stegar, inga kvartar/halvlekar, inget live);
  * förslag bara 30-90 min före start (efter de officiella skaderapporterna - linjerna är då som
    skarpast, ingen CLV-signatur av att plocka tidiga felpriser);
  * edge 3.2-10 % (> 10 % = REJECT_ANOMALY: missad nyhet eller fel data); högst 1 spel per match och
    PROPS_MAX_PER_DAY per dygn (svensk tid); insats 0.20 Kelly, högst PROPS_MAX_BANKROLL_PCT;
  * bolaget väljs växelvis bland dem med bästa pris (Kambi-priserna är i regel identiska).
Bevis före pengar: en marknad ger RIKTIGA förslag först när den finns i PROPS_LIVE_MARKETS - tom tills
skuggbokföring + modell mot marknad visat att modellen slår marknaden (CLAUDE.md avsnitt 20). Fram
till dess blir varje kandidat ett skuggspel (skäl "unvalidated") och varje huvudlinje en
modell-mot-marknad-rad - den snabba, ärliga utvärderingen.
Skador: spelaren själv Out -> ingen analys; osäker (Questionable/Doubtful/Day-To-Day) -> bara
skuggspel; en lagkamrat med rotationsminuter som är NY frånvaro (spelade senaste 14 dagarna) ->
bara skuggspel för laget (modellen vet inte hur minuterna omfördelas än - gissas inte).
"""
from __future__ import annotations

import logging
import math
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from rapidfuzz import fuzz, process

from src.agents.decision_engine import DecisionResult, KeyFactor, evaluate_bet
from src.data_fetchers import espn_fetcher as ef
from src.data_fetchers import kambi_odds as kambi
from src.database.db_manager import DatabaseManager, parse_utc
from src.models.nba_injuries import ABSENT_STATUSES, InjuredPlayer
from src.props.kambi_props import MARKET_LABELS_SV, PropLine, fetch_game_props
from src.props.nba_stats import PlayerGame, cached_player_games
from src.utils.entity_resolver import normalize_name
from src.utils.math_utils import STAKE_ROUND_SEK, MIN_STAKE_SEK

log = logging.getLogger(__name__)

PROPS_LIVE_MARKETS: frozenset[str] = frozenset()      # tom = bara skugga/utvärdering (se moduldocstring)
PROPS_EDGE_HIGH = 10.0
PROPS_MAX_PER_DAY = 3
PROPS_MAX_BANKROLL_PCT = 0.01
WINDOW_EARLIEST = timedelta(minutes=90)
WINDOW_LATEST = timedelta(minutes=30)
NEW_ABSENCE_DAYS = 14
ROTATION_MIN = 20.0
NAME_SCORE = 88.0
_SWE = ZoneInfo("Europe/Stockholm")


@dataclass
class GameInputs:
    match_id: str                       # ESPN-match-id
    name: str
    start: datetime
    home: dict                          # {"id","name","abbr"} (ESPN)
    away: dict
    lines: list[PropLine]
    rosters: dict[str, list]            # {"home"/"away": [NbaRosterPlayer]}
    injuries: dict[str, list[InjuredPlayer]] = field(default_factory=dict)   # {"home"/"away": [...]}


def season_ids(now: datetime) -> tuple[Optional[int], int]:
    """(innevarande = None för ESPN:s standard, förra säsongens ESPN-år). ESPN kallar 2026-27 för 2027."""
    current = now.year + 1 if now.month >= 9 else now.year
    return None, current - 1


def match_player(name: str, rosters: dict[str, list]) -> Optional[tuple[str, str]]:
    """(side, espn_id) - Kambis namn mot matchens två trupper; exakt en träff >= 88 % krävs."""
    q = normalize_name(name)
    hits = []
    for side, roster in rosters.items():
        idx = {normalize_name(r.full_name): r.player_id for r in roster}
        if q in idx:
            hits.append((side, idx[q], 100.0))
            continue
        h = process.extractOne(q, list(idx), scorer=fuzz.token_sort_ratio, score_cutoff=NAME_SCORE)
        if h:
            hits.append((side, idx[h[0]], float(h[1])))
    if len(hits) == 1:
        return hits[0][0], hits[0][1]
    if len(hits) == 2 and hits[0][2] != hits[1][2]:
        best = max(hits, key=lambda h: h[2])
        return best[0], best[1]
    return None


def player_status(espn_id: str, name: str, injured: list[InjuredPlayer], game_day) -> Optional[str]:
    """'out' / 'questionable' / None."""
    for p in injured:
        if (p.espn_id and p.espn_id == espn_id) or normalize_name(p.name) == normalize_name(name):
            st = p.status.strip().lower()
            if st in ABSENT_STATUSES:
                back = p.return_date[:10] if p.return_date else None
                return "out" if back is None or back > game_day.isoformat() else "questionable"
            return "questionable"
    return None


def new_rotation_absences(injured: list[InjuredPlayer], games_of: Callable[[str], Optional[list[PlayerGame]]],
                          start: datetime) -> list[tuple[str, str]]:
    """Lagkamrater som är Out, hade rotationsminuter och spelade nyligen - deras frånvaro finns inte i
    lagkamraternas historik än, så modellen skulle missa omfördelningen."""
    out = []
    for p in injured:
        if p.status.strip().lower() not in ABSENT_STATUSES or not p.espn_id:
            continue
        games = [g for g in (games_of(p.espn_id) or []) if g.date < start]
        recent = [g for g in games if start - g.date <= timedelta(days=NEW_ABSENCE_DAYS)]
        last10 = games[-10:]
        if recent and last10 and sum(g.minutes for g in last10) / len(last10) >= ROTATION_MIN:
            out.append((p.name, p.espn_id))
    return out


def _stake_cap(d: DecisionResult, bankroll_sek: float) -> DecisionResult:
    if d.stealth_status != "PASS":
        return d
    if d.edge_pct > PROPS_EDGE_HIGH:
        return d.model_copy(update={"stealth_status": "REJECT_ANOMALY", "stake_sek": 0.0})
    cap = PROPS_MAX_BANKROLL_PCT * bankroll_sek
    # floor, not round: a rounded-up cap (275 -> 300) would break the 1 % props cap (2026-12-12)
    stake = min(d.stake_sek, max(MIN_STAKE_SEK, math.floor(cap / STAKE_ROUND_SEK) * STAKE_ROUND_SEK))
    return d.model_copy(update={"stake_sek": float(stake)})


def _book_for(match_id: str, books: list[str]) -> str:
    """Växelvis bland bolagen med bästa pris - deterministiskt per spel (samma förslag = samma bolag)."""
    books = sorted(books)
    return books[zlib.crc32(match_id.encode()) % len(books)]


def _series(history: list[PlayerGame], market: str, line: float) -> dict:
    from src.props.grader import _COMPONENTS
    key = {"pts": "pts", "reb": "reb", "ast": "ast", "fg3m": "fg3m"}
    comp = {"PTS": "pts", "REB": "reb", "AST": "ast", "3PT": "fg3m"}
    items = []
    for g in history[-10:][::-1]:
        v = sum(getattr(g, comp[c]) for c in _COMPONENTS[market]) if market not in key else getattr(g, key[market])
        items.append({"label": g.date.astimezone(_SWE).strftime("%d/%m"), "value": v,
                      "hit": True if v > line else False if v < line else None})
    return {"title": f"Senaste {len(items)} matcherna – {MARKET_LABELS_SV[market].lower()} mot {line}",
            "market": "totals", "line": line, "items": items, "n": len(items),
            "hits": sum(1 for i in items if i["hit"] is True)}


def evaluate_game(game: GameInputs, project: Callable, games_of: Callable[[str], Optional[list[PlayerGame]]],
                  bankroll_sek: float, now: datetime, adjust: Optional[Callable] = None,
                  ) -> tuple[list[DecisionResult], list[dict], dict[str, str], dict]:
    """(beslut för båda sidor av varje linje, modell-mot-marknad-rader, {match_id: skuggskäl}, räknare).

    `adjust(history, {namn: gamelog}, as_of) -> TeammateAdjustment` (nba_model.teammate_adjustment):
    lagkamraters frånvaro. En KVANTIFIERAD justering ger ett vanligt beslut (med riskflagga); en
    frånvaro som inte går att mäta (för få matcher utan honom) förblir skuggspel ("teammate_out")."""
    from src.props.nba_model import PropContext, rest_days_before
    counts = {"lines": len(game.lines), "unmatched_player": 0, "out": 0, "no_projection": 0, "evaluated": 0,
              "out_ids": set(), "unpriced_ids": set()}
    decisions: list[DecisionResult] = []
    snapshots: list[dict] = []
    shadow_reason: dict[str, str] = {}
    game_day = game.start.astimezone(ZoneInfo("America/New_York")).date()
    teammate_out = {side: new_rotation_absences(game.injuries.get(side, []), games_of, game.start) for side in ("home", "away")}
    proj_cache: dict[str, object] = {}
    for ln in game.lines:
        hit = match_player(ln.player, game.rosters)
        if hit is None:
            counts["unmatched_player"] += 1
            continue
        side, pid = hit
        status = player_status(pid, ln.player, game.injuries.get(side, []), game_day)
        if status == "out":
            counts["out"] += 1
            counts["out_ids"].add(f"{game.match_id}:{pid}")
            continue
        if pid not in proj_cache:
            history = [g for g in (games_of(pid) or []) if g.date < game.start]
            team, opp = (game.home, game.away) if side == "home" else (game.away, game.home)
            position = next((r.position for r in game.rosters.get(side, []) if r.player_id == pid), None)
            ctx = PropContext(as_of=game.start, home=side == "home", team_id=str(team["id"]), opp_id=str(opp["id"]),
                              rest_days=rest_days_before(history, game.start), position=position)
            adj = None
            absent = {name: games_of(aid) or [] for name, aid in teammate_out[side] if aid != pid}
            if absent and adjust is not None and history:
                try:
                    adj = adjust(history, absent, game.start, team_id=str(team["id"]))
                except Exception:
                    log.exception("Lagkamratsjustering misslyckades för %s - behandlas som ej kvantifierad.", ln.player)
                    adj = None
            # Justeringen används ALLTID (även populationsbaserad - den förbättrade prognosen i walk-forward-
            # testet); men bara en för spelaren själv MÄTT effekt får ge riktiga spel (se shadow_reason).
            if history and adj is not None:
                proj = project(history, ctx, adjustment=adj)
            else:
                proj = project(history, ctx) if history else None
            proj_cache[pid] = (proj, history, team, adj, bool(absent))
        proj, history, team, adj, has_absence = proj_cache[pid]
        p_over = proj.p_over(ln.market, ln.line) if proj is not None else None
        if p_over is None or not (0.0 < p_over < 1.0):
            counts["no_projection"] += 1
            counts["unpriced_ids"].add(f"{game.match_id}:{pid}")
            continue
        counts["evaluated"] += 1
        match_id = f"{game.match_id}:{pid}"
        label = MARKET_LABELS_SV[ln.market].lower()
        mean, sd = proj.mean(ln.market), proj.sd(ln.market)
        analysis = {"participants": [{"name": ln.player, "logo": ef.nba_logo_url(team.get("abbr"))}],
                    "context": {"tournament": game.name, "surface": label, "best_of": "–"},
                    "expected": {f"Förväntat {label} (modell)": round(mean, 1), "Spridning (SD)": round(sd, 1),
                                 **({"Minuter, justering för frånvaro": round(adj.minutes_delta, 1)}
                                    if adj is not None and has_absence else {})},
                    "series": [_series(history, ln.market, ln.line)], "unit": label,
                    "prices": [{"bookmaker": b, "odds": o} for b, o, _u in ln.prices], "n_bookmakers": ln.n_books,
                    "player_espn_id": pid, "game_id": game.match_id}
        snapshots.append({"match_id": match_id, "sport": "props", "market": f"prop_{ln.market}",
                          "selection": f"{ln.player} över {ln.line:g} {label}", "pick": "Over", "line": ln.line,
                          "model_prob": p_over, "no_vig_prob": ln.p_over, "odds": ln.over_price,
                          "start_time": game.start.isoformat()})
        flags = []
        if status == "questionable":
            flags.append(f"{ln.player}: osäker inför matchen")
        if has_absence:
            names = ", ".join(n for n, a in teammate_out[side] if a != pid)
            if adj is not None and adj.quantified:
                flags.append(f"Ny frånvaro i laget: {names} - justerat ur {adj.n_without} matcher utan "
                             f"(minuter {adj.minutes_delta:+.1f})")
            elif adj is not None:
                flags.append(f"Ny frånvaro i laget: {names} - uppskattad ur ligans snitt (minuter {adj.minutes_delta:+.1f}),"
                             " bara skuggspel")
            else:
                flags.append(f"Ny frånvaro i laget: {names} - kunde inte justeras (bara skuggspel)")
        for pick, p, price, book in (("Over", p_over, ln.over_price, ln.over_book), ("Under", 1 - p_over, ln.under_price, ln.under_book)):
            books = [b for b, o, u in ln.prices if (o if pick == "Over" else u) == price] or [book]
            sel = f"{ln.player} {'över' if pick == 'Over' else 'under'} {ln.line:g} {label}"
            d = evaluate_bet(match_id=match_id, sport="props", match_name=f"{ln.player} ({game.name})",
                             market=f"prop_{ln.market}", selection=sel, best_price=price,
                             no_vig_prob=ln.p_over if pick == "Over" else 1 - ln.p_over, model_prob=p,
                             bankroll_sek=bankroll_sek,
                             key_diagnostics={"mean": KeyFactor(f"Förväntat {label}", mean, ""),
                                              "sd": KeyFactor("Spridning", sd, "")},
                             line=ln.line, pick=pick, bookmaker=_book_for(match_id + pick, books),
                             start_time=game.start.isoformat(), analysis=analysis, extra_risk_flags=flags)
            decisions.append(_stake_cap(d, bankroll_sek))
            if status == "questionable":
                shadow_reason[match_id] = "questionable"
            elif has_absence and not (adj is not None and adj.quantified):
                shadow_reason[match_id] = "teammate_out"
    return decisions, snapshots, shadow_reason, counts


def select_game(decisions: list[DecisionResult], reasons: dict[str, str], in_window: bool,
                day_quota_left: int, live_markets: Optional[frozenset[str]] = None,
                ) -> tuple[list[DecisionResult], list[DecisionResult]]:
    """(riktiga förslag, skuggspel) för EN match: högst ett spel per match. Riktigt förslag bara i
    tidsfönstret, för en bevisad marknad, utan blockerande skäl och inom dagskvoten."""
    if not in_window:
        return [], []               # varken riktiga spel eller skuggspel utanför fönstret
    passes = sorted((d for d in decisions if d.stealth_status == "PASS"), key=lambda d: -d.edge_pct)
    if passes:
        best = passes[0]
        live = PROPS_LIVE_MARKETS if live_markets is None else live_markets
        reason = reasons.get(best.match_id) or (None if best.market[5:] in live else "unvalidated")
        if reason is None and day_quota_left <= 0:
            reason = "quota"
        if reason is None:
            return [best], []
        return [], [best.model_copy(update={"stealth_status": "REJECT_LOW_EDGE", "shadow_reason": reason})]
    near = sorted((d for d in decisions if d.stealth_status == "REJECT_LOW_EDGE" and d.edge_pct > 0.0),
                  key=lambda d: -d.edge_pct)
    return ([], [near[0].model_copy(update={"shadow_reason": "low_edge"})]) if near else ([], [])


def in_bet_window(start: datetime, now: datetime) -> bool:
    return start - WINDOW_EARLIEST <= now <= start - WINDOW_LATEST


PROPS_SPORTS: tuple[str, ...] = ("props", "nhlprops")   # gemensam dagskvot: stealth gäller kontot, inte sporten


def props_today(db: DatabaseManager, start: datetime) -> int:
    """Riktiga props-förslag/spel (NBA + NHL) med matchstart samma svenska dag som `start` (kandidatmatchens
    start - nattmatcherna 01-04 har fönster som korsar midnatt, så "idag" vore fel dag; granskningsfynd)."""
    day = start.astimezone(_SWE).date()
    n = 0
    for status in ("SUGGESTED", "PENDING", "WON", "LOST", "VOID"):
        for r in db.get_matches_by_status(status):
            st = parse_utc(r.get("start_time"))
            if r.get("sport") in PROPS_SPORTS and not r.get("is_shadow") and st and st.astimezone(_SWE).date() == day:
                n += 1
    return n
