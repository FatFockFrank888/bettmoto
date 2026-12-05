"""Rättning av NHL-props mot NHL:s OFFICIELLA statistik per spelare och match (nhl_player_games, ur
statistik-API:t - samma siffror som bolagen avräknar på: skott på mål och powerplay-poäng inkl. förlängning).

  * match_id = "<ESPN-match-id>:<NHL-spelar-id>:<NHL-match-id>";
  * matchdagen måste vara hämtad (nhl_player_days) och matchen avslutad (nhl_games) - annars väntar vi;
  * spelaren saknas i matchens rader -> spelade inte -> VOID (insatsen tillbaka, som hos bolagen);
  * exakt på en heltalslinje -> VOID (Kambis linjer är x.5, men kontrolleras ändå).
Rättar spel (PENDING/SHADOW), ej tagna/indragna förslag (hypotetiskt) och modell mot marknad-raderna.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from src.data_fetchers.nhl_stats import game_day_et
from src.database.db_manager import DatabaseManager, parse_utc

log = logging.getLogger(__name__)

SPORT = "nhlprops"
LOOKBACK = timedelta(days=5)
_STAT = {"prop_sog": "sog", "prop_ppp": "pp_points"}


def split_id(match_id: str) -> Optional[tuple[str, int, int]]:
    parts = str(match_id).split(":")
    if len(parts) != 3:
        return None
    try:
        return parts[0], int(parts[1]), int(parts[2])
    except ValueError:
        return None


def outcome(db: DatabaseManager, r: dict, pick: str, odds: float, stake: float, days: set[str], games: set[int]
            ) -> Optional[tuple[str, float, str]]:
    """(status, vinst_kr, notering) - None = inte klar att rätta än (eller okänd marknad)."""
    ids = split_id(r["match_id"])
    key = _STAT.get(r.get("market", ""))
    if ids is None or key is None or r.get("line") is None or pick not in ("Over", "Under"):
        return None
    _espn, pid, gid = ids
    start = parse_utc(r.get("start_time"))
    if start is None or game_day_et(start.isoformat()).isoformat() not in days or gid not in games:
        return None
    row = db.get_nhl_player_game(pid, gid)
    if row is None:
        return "VOID", 0.0, "spelaren spelade inte - insatsen tillbaka"
    v, line = int(row[key]), float(r["line"])
    if abs(v - line) < 1e-9:
        return "VOID", 0.0, f"exakt på linjen ({v})"
    won = v > line if pick == "Over" else v < line
    return ("WON", round(stake * (odds - 1.0), 2), f"utfall {v}") if won else ("LOST", -stake, f"utfall {v}")


def grade_nhl_props(db: DatabaseManager, now: Optional[datetime] = None,
                    on_real_graded: Optional[Callable[[dict, str, float, str], None]] = None) -> dict[str, int]:
    now = now or datetime.now(timezone.utc)
    counts = {"graded": 0, "graded_shadow": 0, "graded_untaken": 0, "graded_snapshots": 0, "void": 0, "not_ready": 0}
    started = lambda r: (st := parse_utc(r.get("start_time"))) is not None and now - LOOKBACK <= st <= now
    bets = [r for r in db.get_matches_by_status("PENDING") + db.get_matches_by_status("SHADOW")
            if r.get("sport") == SPORT and started(r)]
    untaken = [r for r in db.get_untaken_to_grade() if r.get("sport") == SPORT and started(r)]
    snaps = [r for sp in (SPORT, SPORT + "_dk") for r in db.get_line_snapshots(status="OPEN", sport=sp) if started(r)]   # _dk = DraftKings mot Kambi
    if not (bets or untaken or snaps):
        return counts
    days, games = db.nhl_player_days(), db.nhl_game_ids()
    for r in bets:
        res = outcome(db, r, r.get("pick") or "", float(r["odds"]), float(r["stake_sek"]), days, games)
        if res is None:
            counts["not_ready"] += 1
            continue
        status, profit, note = res
        db.update_match_result(r["match_id"], r["market"], r["selection"], status, profit)
        counts["void"] += status == "VOID"
        if r.get("is_shadow"):
            counts["graded_shadow"] += 1
        else:
            counts["graded"] += 1
            if on_real_graded:
                on_real_graded(r, status, profit, note)
    for r in untaken:
        res = outcome(db, r, r.get("pick") or "", float(r["odds"]), float(r["stake_sek"]), days, games)
        if res is not None and db.set_hypothetical_result(r["match_id"], r["market"], r["selection"], res[0], res[1]):
            counts["graded_untaken"] += 1
    for r in snaps:
        res = outcome(db, r, r.get("pick") or "Over", 2.0, 100.0, days, games)
        if res is not None:
            db.set_line_snapshot_status(r["match_id"], r["market"], r["selection"], res[0])
            counts["graded_snapshots"] += 1
    return counts
