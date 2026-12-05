"""Rättning av player props mot ESPN:s box score (summary-anropet, verifierat live 2026-11-30:
boxscore.players[].statistics[0] har labels MIN/PTS/REB/AST/3PT ("2-6" = gjorda-försök) och per
spelare athlete.id, stats[] och didNotPlay).

Regler (samma som bolagen tillämpar):
  * spelaren spelade inte (didNotPlay / inga stats / 0 minuter) -> VOID, insatsen tillbaka;
  * resultatet exakt på en heltalslinje -> VOID (push); Kambis props är x.5, men det kontrolleras ändå;
  * matchen ej avslutad -> ingen rättning (försöks igen nästa körning).
Rättar både spel (analyzed_matches, sport 'props', PENDING/SHADOW) och modell-mot-marknad-raderna
(line_snapshots, sport 'props', OPEN). match_id = "<ESPN-match-id>:<ESPN-spelar-id>".
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from src.database.db_manager import DatabaseManager, parse_utc
from src.utils.net_utils import FetchJson, http_get_json

log = logging.getLogger(__name__)

SUMMARY_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event={gid}"
LOOKBACK = timedelta(days=4)
_COMPONENTS = {"pts": ("PTS",), "reb": ("REB",), "ast": ("AST",), "fg3m": ("3PT",),
               "pr": ("PTS", "REB"), "pa": ("PTS", "AST"), "ra": ("REB", "AST"), "pra": ("PTS", "REB", "AST")}


def split_match_id(match_id: str) -> Optional[tuple[str, str]]:
    parts = str(match_id).split(":")
    return (parts[0], parts[1]) if len(parts) == 2 and parts[0] and parts[1] else None


def parse_box(summary: object) -> Optional[dict]:
    """{"completed": bool, "players": {espn_id: {"PTS": int, ...} | None (spelade inte)}} eller None."""
    if not isinstance(summary, dict):
        return None
    comp = (((summary.get("header") or {}).get("competitions")) or [{}])[0]
    st = ((comp.get("status") or {}).get("type")) or {}
    completed = bool(st.get("completed")) or st.get("state") == "post"
    players: dict[str, Optional[dict[str, int]]] = {}
    for team in (summary.get("boxscore") or {}).get("players") or []:
        block = ((team or {}).get("statistics") or [{}])[0]
        labels = block.get("labels") or []
        for a in block.get("athletes") or []:
            pid = str(((a or {}).get("athlete") or {}).get("id") or "")
            if not pid:
                continue
            stats = a.get("stats") or []
            if a.get("didNotPlay") or len(stats) != len(labels):
                players[pid] = None
                continue
            row: dict[str, int] = {}
            for lab, raw in zip(labels, stats):
                txt = str(raw).split("-")[0].strip()
                if lab == "MIN":
                    try:
                        row["MIN"] = int(float(txt))
                    except ValueError:
                        row["MIN"] = 0
                elif lab in ("PTS", "REB", "AST", "3PT"):
                    try:
                        row[lab] = int(float(txt))
                    except ValueError:
                        pass
            players[pid] = row if row.get("MIN", 0) > 0 and all(k in row for k in ("PTS", "REB", "AST", "3PT")) else None
    return {"completed": completed, "players": players}


def stat_value(row: dict[str, int], market: str) -> Optional[int]:
    key = market[5:] if market.startswith("prop_") else market
    comps = _COMPONENTS.get(key)
    return sum(row[c] for c in comps) if comps else None


def outcome(row: Optional[dict[str, int]], market: str, pick: str, line: float, odds: float, stake: float
            ) -> Optional[tuple[str, float, str]]:
    """(status, vinst_kr, notering) eller None om marknaden är okänd."""
    if row is None:
        return "VOID", 0.0, "spelaren spelade inte - insatsen tillbaka"
    v = stat_value(row, market)
    if v is None:
        return None
    if abs(v - line) < 1e-9:
        return "VOID", 0.0, f"exakt på linjen ({v})"
    won = v > line if pick == "Over" else v < line
    return ("WON", round(stake * (odds - 1.0), 2), f"utfall {v}") if won else ("LOST", -stake, f"utfall {v}")


def grade_props(db: DatabaseManager, now: Optional[datetime] = None, fetch: FetchJson = http_get_json,
                on_real_graded: Optional[Callable[[dict, str, float, str], None]] = None) -> dict[str, int]:
    now = now or datetime.now(timezone.utc)
    counts = {"graded": 0, "graded_shadow": 0, "graded_snapshots": 0, "void": 0, "not_finished": 0}
    started = lambda r: (st := parse_utc(r.get("start_time"))) is not None and now - LOOKBACK <= st <= now
    bets = [r for r in db.get_matches_by_status("PENDING") + db.get_matches_by_status("SHADOW")
            if r.get("sport") == "props" and started(r)]
    snaps = [r for sp in ("props", "props_dk") for r in db.get_line_snapshots(status="OPEN", sport=sp) if started(r)]   # _dk = DraftKings mot Kambi
    untaken = [r for r in db.get_untaken_to_grade() if r.get("sport") == "props" and started(r)]
    counts["graded_untaken"] = 0
    boxes: dict[str, Optional[dict]] = {}
    for gid in {g for r in bets + snaps + untaken if (ids := split_match_id(r["match_id"])) for g in (ids[0],)}:
        boxes[gid] = parse_box(fetch(SUMMARY_URL.format(gid=gid)))
    for r in bets:
        gid, pid = split_match_id(r["match_id"]) or (None, None)
        box = boxes.get(gid)
        if not box or not box["completed"] or r.get("line") is None or r.get("pick") not in ("Over", "Under"):
            counts["not_finished"] += 1
            continue
        res = outcome(box["players"].get(pid), r["market"], r["pick"], float(r["line"]), float(r["odds"]),
                      float(r["stake_sek"]))
        if res is None:
            counts["not_finished"] += 1
            continue
        status, profit, note = res
        if pid not in box["players"]:
            # Matchen är klar men spelaren finns inte i boxen alls (inaktiv) - bolagen voidar då spelet.
            note = "spelaren fanns inte med i matchen - insatsen tillbaka"
        db.update_match_result(r["match_id"], r["market"], r["selection"], status, profit)
        counts["void"] += status == "VOID"
        if r.get("is_shadow"):
            counts["graded_shadow"] += 1
        else:
            counts["graded"] += 1
            if on_real_graded:
                on_real_graded(r, status, profit, note)
    for r in untaken:   # ej tagna/indragna förslag: hypotetiskt utfall med förslagets insats
        gid, pid = split_match_id(r["match_id"]) or (None, None)
        box = boxes.get(gid)
        if not box or not box["completed"] or r.get("line") is None or r.get("pick") not in ("Over", "Under"):
            continue
        res = outcome(box["players"].get(pid), r["market"], r["pick"], float(r["line"]), float(r["odds"]),
                      float(r["stake_sek"]))
        if res is not None and db.set_hypothetical_result(r["match_id"], r["market"], r["selection"], res[0], res[1]):
            counts["graded_untaken"] += 1
    for r in snaps:
        gid, pid = split_match_id(r["match_id"]) or (None, None)
        box = boxes.get(gid)
        if not box or not box["completed"] or r.get("line") is None:
            continue
        res = outcome(box["players"].get(pid), r["market"], r.get("pick") or "Over", float(r["line"]), 2.0, 100.0)
        if res is not None:
            db.set_line_snapshot_status(r["match_id"], r["market"], r["selection"], res[0])
            counts["graded_snapshots"] += 1
    return counts
