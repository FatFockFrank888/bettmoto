"""KONSENSUSMOTORN fas A (2026-12-01): Kambi mot skarpa referenser, i skuggläge.

Varje live-körning (oberoende av våra egna modeller och deras spärrar):
  1. hämtar Kambis linjer för kommande NBA-, NHL- och tennismatcher (samma find_lines som analysen),
  2. hämtar referenserna (src/data_fetchers/references.py: Pinnacle, DraftKings via ESPN, Smarkets) och
     kopplar dem till matchen - exakt en referensmatch per källa, annars ingen,
  3. sparar alla priser (ref_quotes: första + senaste före start = stängning, per källa och EXAKT linje),
  4. sparar en KANDIDAT (ref_candidates) när Kambis bästa pris har värde mot konsensus:
         värde = Kambi-odds x konsensus-sannolikhet - 1,  REF_VALUE_MIN <= värde <= REF_VALUE_MAX.
Konsensus i fas A = medel av källornas deviggade sannolikheter; källor som skiljer sig mer än
SOURCE_DISAGREE = datafel -> ingen kandidat. Vikterna skattas ur data i fas B.

Utvärdering (clv_report): CLV = kandidatens odds x stängningens sannolikhet - 1, mot Pinnacles stängning
(huvudmåttet, CLAUDE.md avsnitt 27) och mot konsensusens stängning. En stängning räknas bara om källan
uppdaterats högst CLOSE_FRESH_MIN minuter före start (annars har linjen flyttat och priset är gammalt).
Inga pengar, inga Telegram-förslag, inget i Sheets - detta är beviset som fas B bygger på.
"""
from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from src.data_fetchers import kambi_odds as kambi
from src.data_fetchers.references import RefBook, RefQuote
from src.database.db_manager import DatabaseManager
from src.database.db_manager import parse_utc

log = logging.getLogger(__name__)

REF_VALUE_MIN = 0.01       # fas A registrerar brett; fas B väljer golvet ur CLV per värdeintervall
REF_VALUE_MAX = 0.15       # högre = troligen annan linje/regel hos källan -> ingen kandidat
SOURCE_DISAGREE = 0.06     # källor längre isär (sannolikhet) = datafel
CLOSE_FRESH_MIN = 90
VALUE_BUCKETS = ((0.01, 0.02), (0.02, 0.04), (0.04, 0.07), (0.07, 0.15))
REF_SPORTS = ("nba", "nhl", "tennis")


def _key(market: str, side: str, line: Optional[float]) -> tuple[str, str, int]:
    return market, side, -999999 if line is None else round(float(line) * 1000)


def consensus(fairs: dict[str, float]) -> Optional[float]:
    """Medel av källornas sannolikheter; None utan källor eller när de är oense (datafel)."""
    vals = [v for v in fairs.values() if v is not None and 0 < v < 1]
    if not vals or max(vals) - min(vals) > SOURCE_DISAGREE:
        return None
    return sum(vals) / len(vals)


def record_match(db: DatabaseManager, book: RefBook, sport: str, match_id: str, match_name: str,
                 name_a: str, name_b: str, start: Optional[datetime], lines: list, now: datetime,
                 espn_id: Optional[str] = None) -> dict[str, int]:
    """Sparar Kambi + referenser för en match och registrerar kandidater. Returnerar räknare."""
    refs: list[RefQuote] = book.for_match(sport, name_a, name_b, start, espn_id)
    st = start.isoformat() if start else None
    rows: list[dict[str, Any]] = []
    by_key: dict[tuple, dict[str, float]] = {}
    for q in refs:
        if q.market == "x12":
            continue                       # trevägs finns inte bland Kambi-linjerna vi läser (NBA/NHL/tennis)
        rows.append({"match_id": match_id, "sport": sport, "source": q.source, "market": q.market, "side": q.side,
                     "line": q.line, "is_main": q.is_main, "odds": q.odds, "fair_prob": q.fair_prob,
                     "src_open_odds": q.open_odds, "src_open_fair": q.open_fair, "limit_amt": q.limit, "start_time": st})
        by_key.setdefault(_key(q.market, q.side, q.line), {})[q.source] = q.fair_prob
    # Kambi bara för huvudlinjer och linjer som någon referens har (alt-linjerna är ~130 rader per NBA-match).
    for ln in lines:
        if ln.is_main_line or _key(ln.market, ln.side, ln.line) in by_key:
            rows.append({"match_id": match_id, "sport": sport, "source": "kambi", "market": ln.market,
                         "side": ln.side, "line": ln.line, "is_main": ln.is_main_line, "odds": ln.best_price,
                         "fair_prob": ln.true_prob, "book": ln.best_bookmaker, "start_time": st})
    db.upsert_ref_quotes(rows, now=now)
    counts = {"refs": len(refs), "candidates": 0, "disagree": 0, "with_ref": 0}
    for ln in lines:
        fairs = by_key.get(_key(ln.market, ln.side, ln.line))
        if not fairs:
            continue
        counts["with_ref"] += 1
        cons = consensus(fairs)
        if cons is None:
            counts["disagree"] += 1
            continue
        value = ln.best_price * cons - 1
        if REF_VALUE_MIN <= value <= REF_VALUE_MAX:
            db.upsert_ref_candidate({"match_id": match_id, "sport": sport, "market": ln.market, "side": ln.side,
                                     "line": ln.line, "match_name": match_name, "is_main": ln.is_main_line,
                                     "odds": ln.best_price, "book": ln.best_bookmaker, "ref_fair": cons,
                                     "sources_json": json.dumps({k: round(v, 5) for k, v in fairs.items()}),
                                     "value_pct": round(100 * value, 3), "start_time": st}, now=now)
            counts["candidates"] += 1
    return counts


def collect(db: DatabaseManager, now: Optional[datetime] = None, book: Optional[RefBook] = None,
            sports: tuple[str, ...] = REF_SPORTS) -> dict[str, Any]:
    """En referensrunda för alla sporter. Ett fel i en match/sport stoppar aldrig resten."""
    from src.data_fetchers import espn_fetcher as ef
    now = now or datetime.now(timezone.utc)
    book = book or RefBook(now)
    total: dict[str, Any] = {"matches": 0, "refs": 0, "with_ref": 0, "candidates": 0, "disagree": 0, "errors": 0}
    for sport in sports:
        for kkey in (("atp", "wta") if sport == "tennis" else (sport,)):
            try:
                upcoming = ef.fetch_upcoming_matches(kkey, now, window_hours=36)
                kambi_matches = kambi.fetch_matches(kkey)
            except Exception:
                log.exception("Referenser: kunde inte hämta %s-matcher.", kkey)
                total["errors"] += 1
                continue
            if not kambi_matches:
                continue
            for m in upcoming:
                try:
                    if len(m.competitors) != 2:
                        continue
                    if sport == "tennis":
                        name_a, name_b = m.competitors[0]["name"], m.competitors[1]["name"]
                        espn_id, mname = None, f"{name_a} – {name_b}"
                    else:
                        home = next((c for c in m.competitors if c.get("home_away") == "home"), None)
                        away = next((c for c in m.competitors if c.get("home_away") == "away"), None)
                        if home is None or away is None:
                            continue
                        name_a, name_b, espn_id, mname = home["name"], away["name"], m.event_id, m.name
                    lines = kambi.find_lines(kambi_matches, name_a, name_b, kkey, near_time=m.start_time)
                    if not lines:
                        continue
                    c = record_match(db, book, sport, m.event_id, mname, name_a, name_b, m.start_time, lines, now,
                                     espn_id=espn_id)
                    total["matches"] += 1
                    for k in ("refs", "with_ref", "candidates", "disagree"):
                        total[k] += c[k]
                except Exception:
                    log.exception("Referenser: fel i %s %s - fortsätter.", kkey, m.event_id)
                    total["errors"] += 1
    total["sources"] = dict(book.status)
    return total


def _close(quotes: list[dict], start: datetime) -> dict[str, float]:
    fresh = start - timedelta(minutes=CLOSE_FRESH_MIN)
    out = {}
    for q in quotes:
        upd = parse_utc(q["updated_at"])
        if q["source"] != "kambi" and upd is not None and upd >= fresh:
            out[q["source"]] = q["fair_prob"]
    return out


def _summ(xs: list[float]) -> dict[str, Any]:
    if not xs:
        return {"n": 0}
    n = len(xs)
    m = sum(xs) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1)) if n > 1 else 0.0
    return {"n": n, "avg_pct": round(100 * m, 2), "se_pct": round(100 * sd / math.sqrt(n), 2) if n > 1 else None,
            "beat_pct": round(100 * sum(x > 0 for x in xs) / n, 1)}


def clv_report(db: DatabaseManager, now: Optional[datetime] = None) -> dict[str, Any]:
    """CLV för startade kandidater, mot Pinnacles stängning och mot konsensusens, per sport och värdeintervall."""
    now = now or datetime.now(timezone.utc)
    quotes: dict[tuple, list[dict]] = {}
    for q in db.get_ref_quotes():
        quotes.setdefault((q["match_id"], q["market"], q["side"], q["line_key"]), []).append(q)
    pin: dict[str, list[float]] = {}
    cons: dict[str, list[float]] = {}
    n_open = n_started = n_no_pin = n_no_close = 0
    for c in db.get_ref_candidates():
        start = parse_utc(c["start_time"])
        if start is None or start > now:
            n_open += 1
            continue
        n_started += 1
        close = _close(quotes.get((c["match_id"], c["market"], c["side"], c["line_key"]), []), start)
        # Utan färsk stängning (linjen flyttade sent) faller kandidaten ur CLV - räknas separat, så att ett
        # urval av just de linjer där Kambi låg fel inte döljs.
        n_no_pin += "pinnacle" not in close
        n_no_close += not close
        bucket = next((f"{int(100 * lo)}-{int(100 * hi)} %" for lo, hi in VALUE_BUCKETS
                       if lo * 100 <= c["value_pct"] < hi * 100), "övrigt")
        groups = ("alla", c["sport"], f"{c['sport']} {c['market']}", f"värde {bucket}")
        if "pinnacle" in close:
            for g in groups:
                pin.setdefault(g, []).append(c["odds"] * close["pinnacle"] - 1)
        cc = consensus(close)
        if cc is not None:
            for g in groups:
                cons.setdefault(g, []).append(c["odds"] * cc - 1)
    keys = sorted(set(pin) | set(cons), key=lambda g: (g != "alla", g))
    return {"open": n_open, "started": n_started, "no_pinnacle_close": n_no_pin, "no_close": n_no_close,
            "groups": {g: {"pinnacle": _summ(pin.get(g, [])), "konsensus": _summ(cons.get(g, []))}
                                       for g in keys}}


def summary_line(rep: dict[str, Any]) -> Optional[str]:
    """En rad för morgonsammanfattningen; None innan någon kandidat har en stängning."""
    g = rep.get("groups", {}).get("alla")
    if not g:
        return None
    parts = []
    for label, key in (("Pinnacle", "pinnacle"), ("konsensus", "konsensus")):
        s = g[key]
        if s.get("n"):
            parts.append(f"{label} {s['avg_pct']:+.2f} % ({s['beat_pct']:.0f} % slog, n={s['n']})")
    if not parts:
        return None
    miss = f" · {rep['no_close']} utan stängning" if rep.get("no_close") else ""
    return "🎯 Kambi mot skarp stängning (skugga): " + ", ".join(parts) + miss
