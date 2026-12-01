"""Drifthälsa (2026-11-30): botten körs obevakat, så tysta fel måste synas utan att någon läser loggar.

  * record_run: varje live-körning sparar sina räknare (app_settings "run_log", senaste 200).
  * detect_problems: SYSTEMfel som gör att en hel sport inte analyseras (inte enskilda matcher):
    saknad NBA-regression, saknade skadelistor, STAT-API som inte svarar, många oväntade fel.
  * alert: Telegram-larm, högst ett per problemtyp och ALERT_THROTTLE (annars larm var 30:e minut).
  * health_line: en rad till morgonsammanfattningen (körningar senaste dygnet, senaste körning, fel).

Normala tillstånd larmar INTE: matcher utan odds än (morgondagens matcher), okända tennisspelare i
lågsäsong, enstaka fel i en match.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from src.database.db_manager import DatabaseManager, parse_utc

RUN_LOG_KEY = "run_log"
RUN_LOG_KEEP = 200
ALERT_THROTTLE = timedelta(hours=6)
ERROR_ALERT_MIN = 3
_SWE = ZoneInfo("Europe/Stockholm")


def record_run(db: DatabaseManager, nba: dict, tennis: dict, now: Optional[datetime] = None,
               nhl: Optional[dict] = None) -> None:
    now = now or datetime.now(timezone.utc)
    log = json.loads(db.get_setting(RUN_LOG_KEY) or "[]")
    log.append({"t": now.isoformat(), "nba": nba, "tennis": tennis, "nhl": nhl or {}})
    db.set_setting(RUN_LOG_KEY, json.dumps(log[-RUN_LOG_KEEP:]))


def detect_problems(nba: dict, tennis: dict, nhl: Optional[dict] = None) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    nhl = nhl or {}
    if nhl.get("skipped_no_history"):
        out.append(("nhl_no_history", "NHL analyseras inte: matchhistoriken från NHL:s API saknas "
                                      "(den dagliga uppdateringen har inte körts?)."))
    if nba.get("skipped_no_regression"):
        out.append(("nba_no_regression", "NBA analyseras inte: regressionen mot ligasnittet saknas "
                                         "(den dagliga uppdateringen har inte körts)."))
    if nba.get("skipped_no_injury_data"):
        out.append(("nba_no_injuries", "NBA analyseras inte: varken ESPN:s eller Basketball-References "
                                       "skadelista gick att hämta."))
    if nba.get("skipped_no_stats", 0) >= 3 and not nba.get("analyzed"):
        out.append(("nba_no_stats", f"NBA: lagstatistik saknas för {nba['skipped_no_stats']} matcher "
                                    "(STAT-API svarar inte?)."))
    for sport, counts in (("NBA", nba), ("Tennis", tennis), ("NHL", nhl)):
        if counts.get("errors", 0) >= ERROR_ALERT_MIN:
            out.append((f"{sport.lower()}_errors", f"{sport}: {counts['errors']} oväntade fel i senaste körningen."))
    return out


def alert(db: DatabaseManager, problems: list[tuple[str, str]], send: Callable[[str], bool],
          now: Optional[datetime] = None) -> int:
    """Skickar varje problem högst en gång per ALERT_THROTTLE. Returnerar antal skickade larm."""
    now = now or datetime.now(timezone.utc)
    sent = 0
    for key, text in problems:
        last = parse_utc(db.get_setting(f"alert_{key}"))
        if last is not None and now - last < ALERT_THROTTLE:
            continue
        if send(f"⚠️ BettMoto-larm\n{text}"):
            db.set_setting(f"alert_{key}", now.isoformat())
            sent += 1
    return sent


def health_line(db: DatabaseManager, now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    log = json.loads(db.get_setting(RUN_LOG_KEY) or "[]")
    day = [r for r in log if (t := parse_utc(r.get("t"))) is not None and now - t <= timedelta(hours=24)]
    if not day:
        return "⚙️ Drift: INGEN körning senaste dygnet – kontrollera utlösarna i Apps Script."
    last = parse_utc(day[-1]["t"]).astimezone(_SWE)
    analyzed = sum(r["nba"].get("analyzed", 0) + r["tennis"].get("analyzed", 0) + r.get("nhl", {}).get("analyzed", 0)
                   for r in day)
    errors = sum(r["nba"].get("errors", 0) + r["tennis"].get("errors", 0) + r.get("nhl", {}).get("errors", 0)
                 for r in day)
    return (f"⚙️ Drift: {len(day)} körningar senaste dygnet, senast {last:%H:%M} · "
            f"{analyzed} matchanalyser · {errors} fel")
