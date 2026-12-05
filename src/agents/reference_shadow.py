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
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from src.agents import consensus_engine as ce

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
REF_SPORTS = ("nba", "nhl", "tennis", "soccer")
PROPS_SPORTS = ("props", "nhlprops")     # DraftKings-props (props_reference.py)
TRACK_SPORTS = ("soccer",)       # prisspår (ref_track) - fotbollsuppgraderingen B1/B2
SOCCER_HOURS = 24.0
SOCCER_MAX_EVENTS = 150        # Kambi-anrop: 2 per match (Paf + Svenska Spel)
# Tidsbudget: alla körningar delar kö med "Ta spelet" (bet-taken.yml) - fotbollen får aldrig göra live-körningen
# lång (första versionen: 13.5 min). Närmast avspark först; resten tas nästa körning (var 30:e min).
SOCCER_TIME_BUDGET_S = 180.0


def _key(market: str, side: str, line: Optional[float]) -> tuple[str, str, int]:
    return market, side, -999999 if line is None else round(float(line) * 1000)


def consensus(fairs: dict[str, float]) -> Optional[float]:
    """Medel av källornas sannolikheter; None utan källor eller när de är oense (datafel)."""
    vals = [v for v in fairs.values() if v is not None and 0 < v < 1]
    if not vals or max(vals) - min(vals) > SOURCE_DISAGREE:
        return None
    return sum(vals) / len(vals)


@dataclass
class EngineCtx:
    """Fas B: vad en referensrunda behöver för att fatta riktiga beslut (None = bara skugga)."""
    weights: dict[str, float]
    live: set[str] = field(default_factory=set)          # släppta marknader, "sport:marknad"
    bankroll_sek: float = 10000.0
    telegram_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None


def _row_key(row: dict, names: dict[str, str]) -> Optional[tuple[str, str, int]]:
    """Ett sparat förslags (market, side, line_key) - samma nyckel som Kambi-linjen det kom från."""
    if row["market"] == "totals":
        side = "over" if row.get("pick") == "Over" else "under" if row.get("pick") == "Under" else None
    elif row["market"] == "x12" and row.get("pick") == "Oavgjort":
        side = "draw"
    else:
        side = next((k for k, v in names.items() if v == row.get("pick")), None)
    return None if side is None else _key(row["market"], side, row.get("line"))


def _review_open(db: DatabaseManager, match_id: str, names: dict[str, str], lines: list,
                 fair: dict[tuple, Optional[float]], sources: dict[tuple, dict[str, float]], ctx: EngineCtx,
                 counts: dict) -> None:
    """Drar tillbaka motorns öppna förslag som inte längre håller: linjen borta hos bolagen två körningar
    i rad, minst två källor som är oense, eller värdet under WITHDRAW_VALUE. Saknade källor rör inget."""
    from src.notifications.telegram_sender import format_withdrawal_text, send_text
    by_key = {_key(ln.market, ln.side, ln.line): ln for ln in lines}
    for row in db.get_bets_for_match(match_id):
        if row["status"] != "SUGGESTED" or row.get("engine") != "konsensus":
            continue
        k = _row_key(row, names)
        if k is None:
            continue
        ln = by_key.get(k)
        miss_key = f"cons_missing|{match_id}|{row['market']}|{row['selection']}"
        reason = None
        if ln is None:
            # Kambi stänger ofta en linje en kort stund - först två körningar i rad utan linjen räknas.
            misses = int(db.get_setting(miss_key) or 0) + 1
            db.set_setting(miss_key, str(misses))
            if misses >= 2:
                reason = "linjen finns inte längre hos Paf, Svenska Spel eller ATG"
        elif len(sources.get(k, {})) >= 2 and not ce.agree(sources[k]):
            # Bara VERKLIG oenighet: en källa som saknas (t.ex. Pinnacle nere) är ett dataavbrott, inget bevis.
            reason = "de skarpa källorna är inte längre överens"
        elif fair.get(k) is not None and ln.best_price * fair[k] - 1 < ce.WITHDRAW_VALUE:
            reason = (f"värdet nu {100 * (ln.best_price * fair[k] - 1):+.1f} % vid odds {ln.best_price:.2f} "
                      f"(var {row['edge_pct']:.1f} % vid {row['odds']:.2f})")
        if ln is not None and db.get_setting(miss_key):
            db.set_setting(miss_key, "0")
        if reason:
            # Styrkan vid förslaget följer med orsaken: så kan vi mäta om svaga förslag dras tillbaka oftare.
            try:
                s0 = (json.loads(row.get("analysis_json") or "{}") or {}).get("strength")
            except (ValueError, TypeError):
                s0 = None
            if s0:
                reason += f" [styrka vid förslag: {s0}/10]"
        if reason and db.withdraw_suggestion(match_id, row["market"], row["selection"], reason):
            counts["withdrawn"] += 1
            log.warning("Konsensusförslag indraget: %s %s/%s - %s", match_id, row["market"], row["selection"], reason)
            if ctx.telegram_token and ctx.telegram_chat_id:
                try:
                    send_text(ctx.telegram_token, ctx.telegram_chat_id, format_withdrawal_text(row, reason))
                except Exception:
                    log.exception("Telegram-besked om indraget konsensusförslag misslyckades (%s).", match_id)


def _decision(sport: str, match_id: str, match_name: str, names: dict[str, str], start: Optional[str], ln,
              p: float, fairs: dict[str, float], weights: dict[str, float], bankroll: float,
              strength: Optional[dict] = None):
    from src.agents.bet_selector import selection_label
    from src.agents.decision_engine import DecisionResult
    value = ln.best_price * p - 1
    selection, pick = selection_label(ln, names)
    src_txt = " · ".join(f"{SOURCE_LABEL.get(s, s)} {100 * v:.1f} %" for s, v in sorted(fairs.items()))
    return DecisionResult(
        match_id=match_id, sport=sport, match_name=match_name, market=ln.market, selection=selection,
        odds=ln.best_price, no_vig_prob=ln.true_prob, model_prob=p, edge_pct=round(100 * value, 2),
        stake_sek=ce.kelly_stake(p, ln.best_price, bankroll), stealth_status="PASS",
        key_factors=[f"Skarp konsensus: {100 * p:.1f} %", f"Källor: {src_txt}",
                     f"Kambi (utan marginal): {100 * ln.true_prob:.1f} %"],
        risk_flags=[], line=ln.line, pick=pick, bookmaker=ln.best_bookmaker,
        min_odds=round((1 + ce.VALUE_MIN) / p, 3), p_push=0.0, start_time=start, is_main_line=ln.is_main_line,
        analysis={"engine": "konsensus", "sources": {s: round(v, 4) for s, v in fairs.items()},
                  "weights": {s: round(weights.get(s, 0), 3) for s in fairs},
                  "prices": [{"bookmaker": bm, "odds": pr} for bm, pr in ln.prices],
                  "n_bookmakers": ln.n_bookmakers,
                  **({"strength": strength["score"], "strength_parts": strength["parts"]} if strength else {})})


SOURCE_LABEL = {"pinnacle": "Pinnacle", "draftkings": "DraftKings", "smarkets": "Smarkets"}


def record_match(db: DatabaseManager, book: RefBook, sport: str, match_id: str, match_name: str,
                 name_a: str, name_b: str, start: Optional[datetime], lines: list, now: datetime,
                 espn_id: Optional[str] = None, ctx: Optional[EngineCtx] = None) -> dict[str, int]:
    """Sparar Kambi + referenser för en match, registrerar kandidater och (fas B, ctx given) föreslår
    spel på släppta marknader samt prövar motorns öppna förslag. Returnerar räknare."""
    refs: list[RefQuote] = book.for_match(sport, name_a, name_b, start, espn_id)
    st = start.isoformat() if start else None
    rows: list[dict[str, Any]] = []
    by_key: dict[tuple, dict[str, float]] = {}
    pin_limit: dict[tuple, Optional[float]] = {}
    open_by_key: dict[tuple, dict[str, Optional[float]]] = {}      # källornas öppningspris (för styrkepoängens rörelse)
    for q in refs:
        if q.market == "x12" and sport != "soccer":
            continue                       # trevägs finns bara i fotboll bland Kambi-linjerna vi läser
        if q.source == "pinnacle":
            pin_limit[_key(q.market, q.side, q.line)] = q.limit
        rows.append({"match_id": match_id, "sport": sport, "source": q.source, "market": q.market, "side": q.side,
                     "line": q.line, "is_main": q.is_main, "odds": q.odds, "fair_prob": q.fair_prob,
                     "src_open_odds": q.open_odds, "src_open_fair": q.open_fair, "limit_amt": q.limit, "start_time": st})
        by_key.setdefault(_key(q.market, q.side, q.line), {})[q.source] = q.fair_prob
        open_by_key.setdefault(_key(q.market, q.side, q.line), {})[q.source] = q.open_fair
    # Kambi bara för huvudlinjer och linjer som någon referens har (alt-linjerna är ~130 rader per NBA-match).
    for ln in lines:
        if ln.is_main_line or _key(ln.market, ln.side, ln.line) in by_key:
            rows.append({"match_id": match_id, "sport": sport, "source": "kambi", "market": ln.market,
                         "side": ln.side, "line": ln.line, "is_main": ln.is_main_line, "odds": ln.best_price,
                         "fair_prob": ln.true_prob, "book": ln.best_bookmaker, "start_time": st})
    db.upsert_ref_quotes(rows, now=now)
    weights = ctx.weights if ctx else dict(ce.SOURCE_PRIOR)
    # Källkontroll per marknad: huvudlinjen har minst två eniga källor inklusive Pinnacle.
    main_ok = {ln.market for ln in lines if ln.is_main_line
               and "pinnacle" in by_key.get(_key(ln.market, ln.side, ln.line), {})
               and ce.agree(by_key.get(_key(ln.market, ln.side, ln.line), {}))}
    counts = {"refs": len(refs), "candidates": 0, "disagree": 0, "with_ref": 0, "suggested": 0, "withdrawn": 0,
              "ref_match": int(bool(refs)), "fair_ok": 0, "decisions": 0}
    fair: dict[tuple, Optional[float]] = {}
    best: dict[str, tuple[float, Any, float, dict]] = {}
    best_market: dict[str, tuple[float, Any, float, dict]] = {}
    for ln in lines:
        k = _key(ln.market, ln.side, ln.line)
        fairs = by_key.get(k)
        if not fairs:
            continue
        counts["with_ref"] += 1
        min_lim = ce.PIN_MIN_LIMIT.get(sport)
        if min_lim is not None and "pinnacle" in fairs and (pin_limit.get(k) or 0) < min_lim:
            fairs = {s2: v for s2, v in fairs.items() if s2 != "pinnacle"}   # svag Pinnacle-linje räknas inte
        p = ce.fair_prob(fairs, weights, ln.market in main_ok, solo_ok=min_lim is not None) if fairs else None
        fair[k] = p
        if p is None:
            counts["disagree"] += len(fairs) >= 2
            continue
        counts["fair_ok"] += 1
        value = ln.best_price * p - 1
        if REF_VALUE_MIN <= value <= REF_VALUE_MAX:
            db.upsert_ref_candidate({"match_id": match_id, "sport": sport, "market": ln.market, "side": ln.side,
                                     "line": ln.line, "match_name": match_name, "is_main": ln.is_main_line,
                                     "odds": ln.best_price, "book": ln.best_bookmaker, "ref_fair": p,
                                     "sources_json": json.dumps({k2: round(v, 5) for k2, v in fairs.items()}),
                                     "value_pct": round(100 * value, 3), "start_time": st}, now=now)
            counts["candidates"] += 1
        if ce.eligible(value, p, ln.is_main_line, sport, ln.best_price):
            if ln.market not in best_market or value > best_market[ln.market][0]:
                best_market[ln.market] = (value, ln, p, fairs)
            if ctx and f"{sport}:{ln.market}" in ctx.live:
                dim = ce.dimension(sport, ln.market)
                if dim not in best or value > best[dim][0]:
                    best[dim] = (value, ln, p, fairs)
    if sport in TRACK_SPORTS and best_market:
        db.append_ref_track([{"match_id": match_id, "sport": sport, "market": ln.market, "side": ln.side,
                              "line": ln.line, "kambi_odds": ln.best_price, "cons_fair": p, "start_time": st,
                              "pin_fair": by_key.get(_key(ln.market, ln.side, ln.line), {}).get("pinnacle")}
                             for _v, ln, p, _f in best_market.values()], now=now)
    # Motorns beslut i skugga (grindens underlag): första spelbara utfallet per marknad, med priset just då.
    hours = None if start is None else (start - now).total_seconds() / 3600.0
    counts["decisions"] = len(best_market)
    for value, ln, p, fairs in best_market.values():
        k = _key(ln.market, ln.side, ln.line)
        sh = ce.strength(value, ln.best_price, fairs, pin_limit.get(k), open_by_key.get(k),
                         [pr for _bm, pr in ln.prices], hours, sport)
        db.insert_engine_shadow({"match_id": match_id, "sport": sport, "market": ln.market, "side": ln.side,
                                 "line": ln.line, "odds": ln.best_price, "fair_prob": p,
                                 "value_pct": round(100 * value, 3), "is_main": ln.is_main_line, "start_time": st,
                                 "strength": sh["score"], "strength_parts": sh["parts"]}, now=now)
    if ctx is None:
        return counts
    if start is not None and start <= now:
        return counts                       # efter start: förslag löper ut (EXPIRED), inget nytt, ingen prövning
    names = {"a": name_a, "b": name_b}
    if refs:                                # utan referenser i den här körningen = dataavbrott, ingen prövning
        _review_open(db, match_id, names, lines, fair, by_key, ctx, counts)
    from src.sheets_sync.webhook_sender import suggest_bet
    for value, ln, p, fairs in best.values():
        k = _key(ln.market, ln.side, ln.line)
        st_info = ce.strength(value, ln.best_price, fairs, pin_limit.get(k), open_by_key.get(k),
                              [pr for _bm, pr in ln.prices], hours, sport)
        d = _decision(sport, match_id, match_name, names, st, ln, p, fairs, weights, ctx.bankroll_sek, st_info)
        if suggest_bet(d, db, telegram_token=ctx.telegram_token, telegram_chat_id=ctx.telegram_chat_id,
                       engine="konsensus") == "SUGGESTED":
            counts["suggested"] += 1
            log.info("Konsensusförslag: %s %s %s @ %.2f, värde %.1f %%", match_name, d.market, d.selection,
                     d.odds, d.edge_pct)
    return counts


def weight_errors(db: DatabaseManager, now: datetime) -> dict[str, list[float]]:
    """Logit-fel för varje källas TIDIGA pris (>= EARLY_HOURS före start) mot de ANDRA källornas färska
    stängning (lämna-en-utanför: Pinnacle mäts aldrig mot sin egen stängning). En sida per linje
    (a / över - motsatt sida är samma information)."""
    groups: dict[tuple, list[dict]] = {}
    for q in db.get_ref_quotes():
        if q["side"] in ("a", "over") and q["source"] != "kambi":
            groups.setdefault((q["match_id"], q["market"], q["side"], q["line_key"]), []).append(q)
    out: dict[str, list[float]] = {}
    for qs in groups.values():
        start = parse_utc(qs[0]["start_time"])
        if start is None or start > now:
            continue
        closes = _close(qs, start)
        for q in qs:
            others = [ce._logit(v) for s2, v in closes.items() if s2 != q["source"]]
            first = parse_utc(q["first_at"])
            if others and first is not None and first <= start - timedelta(hours=ce.EARLY_HOURS):
                out.setdefault(q["source"], []).append(ce._logit(q["first_fair"]) - sum(others) / len(others))
    return out


def gate_clvs(db: DatabaseManager, now: datetime) -> dict[str, list[tuple[str, float]]]:
    """CLV mot Pinnacles stängning för motorns skuggbeslut (engine_shadow: en per match och marknad, oddset
    när beslutet hade fattats), per 'sport:marknad', i starttidsordning: [(start, clv)]."""
    quotes: dict[tuple, list[dict]] = {}
    for q in db.get_ref_quotes():
        quotes.setdefault((q["match_id"], q["market"], q["side"], q["line_key"]), []).append(q)
    out: dict[str, list[tuple[str, float]]] = {}
    for c in db.get_engine_shadow():
        start = parse_utc(c["start_time"])
        if start is None or start > now:
            continue
        closes = _close(quotes.get((c["match_id"], c["market"], c["side"], c["line_key"]), []), start)
        # Props: Pinnacle har få props - DraftKings är referensen (kompletteras av utfallsbeviset, outcome_evidence).
        close = closes.get("pinnacle") or (closes.get("draftkings") if c["sport"] in PROPS_SPORTS else None)
        if close is not None:
            out.setdefault(f"{c['sport']}:{c['market']}", []).append((c["start_time"], c["odds"] * close - 1))
    return {k: sorted(v) for k, v in out.items()}


def outcome_evidence(db: DatabaseManager, key: str) -> Optional[tuple[bool, str]]:
    """Bara props ('props:pts', 'nhlprops:sog'): referensens mot Kambis log-loss på rättade linjer
    (line_snapshots sport '<props>_dk'). None för övriga marknader (de styrs av CLV mot Pinnacle)."""
    import math
    sport, _, market = key.partition(":")
    if sport not in PROPS_SPORTS:
        return None
    rows = [r for r in db.get_line_snapshots(sport=f"{sport}_dk")
            if r["market"] == f"prop_{market}" and r["status"] in ("WON", "LOST")]
    clip = lambda p: min(max(p, 1e-6), 1 - 1e-6)
    edges = []
    for r in rows:
        won = r["status"] == "WON"
        pk, pm = clip(r["no_vig_prob"]), clip(r["model_prob"])
        edges.append(-math.log(pk if won else 1 - pk) + math.log(pm if won else 1 - pm))
    return ce.outcome_gate(edges)


def update_gates(db: DatabaseManager, now: datetime, telegram_token: Optional[str] = None,
                 telegram_chat_id: Optional[str] = None) -> set[str]:
    """Släpper/stänger marknader efter CLV (consensus_engine.gate_transition); besked i Telegram vid ändring.
    En STÄNGD marknad prövas bara på beslut med start EFTER stängningen - annars släpper den gamla historiken
    den igen nästa körning (fladder)."""
    prev = set(json.loads(db.get_setting("consensus_live") or "[]"))
    closed = json.loads(db.get_setting("consensus_closed") or "{}")
    clvs = gate_clvs(db, now)
    live: set[str] = set()
    messages = []
    for key in sorted(set(clvs) | prev):
        hist = clvs.get(key, [])
        if key not in prev and key in closed:
            hist = [h for h in hist if h[0] > closed[key]]
        on, why = ce.gate_transition([x for _t, x in hist], key in prev, outcome_evidence(db, key))
        if on:
            live.add(key)
            closed.pop(key, None)
        elif key in prev:
            closed[key] = now.isoformat()
        if on != (key in prev):
            note = " (props: förslagsflödet är inte byggt än - inga spel läggs automatiskt)" if key.split(":")[0] in PROPS_SPORTS else ""
            messages.append(f"✅ Konsensusmotorn: {key} SLÄPPT för riktiga förslag{note} – {why}" if on
                            else f"⛔ Konsensusmotorn: {key} STÄNGD (tillbaka till skugga) – {why}")
    db.set_setting("consensus_live", json.dumps(sorted(live)))
    db.set_setting("consensus_closed", json.dumps(closed))
    for msg in messages:                    # läget sparas FÖRST - ett Telegram-fel ger aldrig dubbla besked
        log.warning(msg)
        if telegram_token and telegram_chat_id:
            try:
                from src.notifications.telegram_sender import send_text
                send_text(telegram_token, telegram_chat_id, msg)
            except Exception:
                log.exception("Telegram-besked om marknadsläge misslyckades.")
    return live


def collect(db: DatabaseManager, now: Optional[datetime] = None, book: Optional[RefBook] = None,
            sports: tuple[str, ...] = REF_SPORTS, bankroll_sek: Optional[float] = None,
            telegram_token: Optional[str] = None, telegram_chat_id: Optional[str] = None) -> dict[str, Any]:
    """En referensrunda för alla sporter. Ett fel i en match/sport stoppar aldrig resten.
    bankroll_sek given = fas B (riktiga förslag på släppta marknader), annars bara skugga."""
    from src.data_fetchers import espn_fetcher as ef
    now = now or datetime.now(timezone.utc)
    book = book or RefBook(now)
    ctx = None
    if bankroll_sek is not None:
        ctx = EngineCtx(weights=ce.estimate_weights(weight_errors(db, now)),
                        live=update_gates(db, now, telegram_token, telegram_chat_id),
                        bankroll_sek=bankroll_sek, telegram_token=telegram_token, telegram_chat_id=telegram_chat_id)
    total: dict[str, Any] = {"matches": 0, "refs": 0, "with_ref": 0, "candidates": 0, "disagree": 0,
                             "suggested": 0, "withdrawn": 0, "errors": 0}
    import time
    timing: dict[str, float] = {}
    fun: dict[str, dict[str, int]] = {s: {} for s in sports}      # trattmätning per sport (sajtens "Var försvinner volymen")
    for sport in sports:
        t_sport = time.monotonic()
        if sport == "soccer":
            _collect_soccer(db, book, now, ctx, total, fun["soccer"])
            timing[sport] = round(time.monotonic() - t_sport, 1)
            continue
        for kkey in (("atp", "wta") if sport == "tennis" else (sport,)):
            try:
                upcoming = ef.fetch_upcoming_matches(kkey, now, window_hours=36)
                kambi_matches = kambi.fetch_matches(kkey)
            except Exception:
                log.exception("Referenser: kunde inte hämta %s-matcher.", kkey)
                total["errors"] += 1
                continue
            _fun_add(fun[sport], upcoming=len(upcoming), kambi_matches=len(kambi_matches))
            if not kambi_matches:
                continue
            for m in upcoming:
                try:
                    if len(m.competitors) != 2:
                        continue
                    if sport == "tennis":
                        # Fast ordning (ESPN kan byta plats på spelarna mellan körningar - a/b måste betyda samma)
                        name_a, name_b = sorted((m.competitors[0]["name"], m.competitors[1]["name"]), key=str.lower)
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
                                     espn_id=espn_id, ctx=ctx)
                    total["matches"] += 1
                    _fun_add(fun[sport], kambi_lines=1, **{k: c[k] for k in _FUN_KEYS})
                    for k in ("refs", "with_ref", "candidates", "disagree", "suggested", "withdrawn"):
                        total[k] += c[k]
                except Exception:
                    log.exception("Referenser: fel i %s %s - fortsätter.", kkey, m.event_id)
                    total["errors"] += 1
        timing[sport] = round(time.monotonic() - t_sport, 1)
    for s, d in fun.items():
        try:
            db.set_setting(f"cons_funnel|{s}", json.dumps({"at": now.isoformat(), **d}))
        except Exception:
            log.exception("Kunde inte spara trattmätningen för %s.", s)
    try:
        db.prune_ref_track(now)
    except Exception:
        log.exception("Kunde inte rensa prisspåret.")
    total["sources"] = dict(book.status)
    total["seconds"] = timing
    from src.data_fetchers import references as _refs
    total["http_seconds"] = {h: round(v, 1) for h, v in _refs.CALL_SECONDS.items()}
    if _refs._BLOCKED:
        total["blocked"] = sorted(_refs._BLOCKED)
    if ctx:
        total["live_markets"] = sorted(ctx.live)
        total["weights"] = {s: round(v, 3) for s, v in ctx.weights.items()}
    return total


_FUN_KEYS = ("ref_match", "with_ref", "fair_ok", "candidates", "decisions", "suggested")


def _fun_add(fun: dict[str, int], **kv: int) -> None:
    for k, v in kv.items():
        fun[k] = fun.get(k, 0) + int(v)


def _collect_soccer(db: DatabaseManager, book: RefBook, now: datetime, ctx: Optional[EngineCtx],
                    total: dict[str, Any], fun: Optional[dict[str, int]] = None) -> None:
    """Fotboll: Kambis matcher (alla ligor, utan e-sport) som har en skarp referens (Pinnacle eller
    DraftKings i bulk) - först då hämtas Kambis priser (sparar anrop). Match-id 'k<Kambi-id>'."""
    from src.data_fetchers import kambi_football as kf
    from src.data_fetchers.references import match_side_map
    try:
        events = kf.fetch_events(now, hours=SOCCER_HOURS)
        bulk = book._load("soccer")
    except Exception:
        log.exception("Referenser: kunde inte hämta fotbollsmatcher.")
        total["errors"] += 1
        return
    refs = {(q.source, q.ref_id): q for q in bulk}
    wanted = [ev for ev in sorted(events, key=lambda e: e.start)
              if any(match_side_map("soccer", ev.home, ev.away, ev.start, q.home, q.away, q.start)
                     for q in refs.values())]
    total["soccer_kambi_events"] = len(events)
    total["soccer_with_ref"] = len(wanted)
    fun = fun if fun is not None else {}
    _fun_add(fun, upcoming=len(events), kambi_matches=len(events), ref_events=len(wanted))
    import time
    t0 = time.monotonic()
    for ev in wanted[:SOCCER_MAX_EVENTS]:
        if time.monotonic() - t0 > SOCCER_TIME_BUDGET_S:
            total["soccer_budget_stop"] = total.get("soccer_budget_stop", 0) + 1
            continue
        try:
            t1 = time.monotonic()
            lines = kf.fetch_lines(ev)
            total["soccer_kambi_s"] = round(total.get("soccer_kambi_s", 0) + time.monotonic() - t1, 1)
            if not lines:
                continue
            c = record_match(db, book, "soccer", f"k{ev.event_id}", f"{ev.home} – {ev.away}", ev.home, ev.away,
                             ev.start, lines, now, ctx=ctx)
            total["matches"] += 1
            _fun_add(fun, kambi_lines=1, **{k: c[k] for k in _FUN_KEYS})
            for k in ("refs", "with_ref", "candidates", "disagree", "suggested", "withdrawn"):
                total[k] += c[k]
        except Exception:
            log.exception("Referenser: fel i fotbollsmatch %s - fortsätter.", ev.event_id)
            total["errors"] += 1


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


TRACK_HOUR_BUCKETS = ((0, 3, "0-3 h"), (3, 8, "3-8 h"), (8, 16, "8-16 h"), (16, 1e9, "16 h+"))


def track_report(db: DatabaseManager, now: Optional[datetime] = None, sport: str = "soccer") -> dict[str, Any]:
    """Fördröjningsstudie ur prisspåret: för varje spårat steg (Kambi-odds, Pinnacle-sannolikhet) - CLV = Kambis odds x
    Pinnacles STÄNGNING - 1, uppdelat på timmar före avspark och på 'fördröjning' = Pinnacle har flyttat sig
    >= 1 pe MOT utfallet sedan förra steget medan Kambis odds inte följt (oförändrade). Stegen på samma linje
    hänger ihop, så standardfelet är i underkant - tolkas som riktning, inte som bevis."""
    now = now or datetime.now(timezone.utc)
    quotes: dict[tuple, list[dict]] = {}
    for q in db.get_ref_quotes(sport):
        quotes.setdefault((q["match_id"], q["market"], q["side"], q["line_key"]), []).append(q)
    steps: dict[tuple, list[dict]] = {}
    for r in db.get_ref_track(sport):
        steps.setdefault((r["match_id"], r["market"], r["side"], r["line_key"]), []).append(r)
    groups: dict[str, list[float]] = {}
    for k, rs in steps.items():
        start = parse_utc(rs[0]["start_time"])
        if start is None or start > now:
            continue
        close = _close(quotes.get(k, []), start).get("pinnacle")
        if close is None:
            continue
        for i, r in enumerate(rs):
            ts = parse_utc(r["ts"])
            if ts is None:
                continue
            hrs = (start - ts).total_seconds() / 3600
            clv = r["kambi_odds"] * close - 1
            labels = ["alla", next(f"{lbl}" for lo, hi, lbl in TRACK_HOUR_BUCKETS if lo <= hrs < hi)]
            if i > 0 and r["pin_fair"] is not None and rs[i - 1]["pin_fair"] is not None:
                moved = r["pin_fair"] - rs[i - 1]["pin_fair"]
                kambi_same = abs(r["kambi_odds"] - rs[i - 1]["kambi_odds"]) < 1e-9
                labels.append("Pinnacle flyttat mot, Kambi kvar" if moved >= 0.01 and kambi_same else
                              "Pinnacle flyttat mot, Kambi följt" if moved >= 0.01 else
                              "Pinnacle flyttat ifrån" if moved <= -0.01 else "Pinnacle stilla")
            else:
                labels.append("första steget")
            for lbl in labels:
                groups.setdefault(lbl, []).append(clv)
    return {"lines": len(steps), "groups": {g: _summ(v) for g, v in sorted(groups.items(), key=lambda kv: (kv[0] != "alla", kv[0]))}}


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
