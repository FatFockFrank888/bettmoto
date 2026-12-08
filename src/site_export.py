"""Statisk sajt-export (FAS: interface/overlay/livescore, etapp 2). Läser SQLite (öppna/avgjorda
spel) + ESPN:s live-resultat (src/data_fetchers/espn_fetcher.fetch_live_scores), skriver JSON som
web/index.html (ren JS-SPA, inget ramverk - samma mönster som användarens andra projekt,
propsbot) hämtar vid sidladdning. Publiceras via GitHub Pages (.github/workflows/pages.yml).

Döljer ALDRIG data på fel: ett misslyckat livescore-anrop ger en tom lista (sajten visar bara
öppna spel utan livescore-kort) istället för att låta hela byggsteget krascha - samma princip som
övriga delar av projektet (RETURN NULL/skip, gissa aldrig, men stoppa aldrig resten av körningen
för en enskild källas fel).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from src.data_fetchers import espn_fetcher as ef
from src.database.db_manager import DatabaseManager
from src.suggestion_ledger import as_settled_rows, category
from src.utils.entity_resolver import normalize_name, resolve_tennis_player
from src.utils.net_utils import FetchJson, http_get_json

log = logging.getLogger(__name__)

# Förslag och öppna spel överst (det man vill se först), sedan avgjorda.
_STATUS_ORDER: dict[str, int] = {"SUGGESTED": 0, "PENDING": 1, "WON": 2, "LOST": 3, "VOID": 4}
SETTLED: tuple[str, ...] = ("WON", "LOST", "VOID")
# ESPN:s landsflaggor tar IOC-koden direkt (verifierat 2026-11-30: 200 OK för de 60 vanligaste
# IOC-koderna i Sackmanns spelarfiler, t.ex. ger/sui - ingen IOC->ISO-översättning behövs).
FLAG_URL = "https://a.espncdn.com/i/teamlogos/countries/500/{ioc}.png"
CALIBRATION_BINS: tuple[tuple[float, float], ...] = ((0.0, 0.4), (0.4, 0.5), (0.5, 0.6), (0.6, 0.7), (0.7, 1.01))


def _loads(raw: Optional[str], default: Any) -> Any:
    try:
        return json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- CLV (egen måttstock, 2026-12-01)
# Vi JAGAR inte CLV (stealth-regeln), men det är en ärlig måttstock: fick vi bättre pris än marknadens
# slutliga bedömning? Stängning = huvudlinjens SISTA deviggade sannolikhet före matchstart
# (line_snapshots - uppdateras varje körning, fryses vid start). Bara när spelet är på EXAKT samma
# linje som stängningens huvudlinje (motsatt sida = 1 - p); flyttad linje eller alt-linje = ingen CLV.
#   CLV % = (vårt odds x stängningens sannolikhet för vår sida - 1) x 100   (positivt = slog stängningen)
def _clv_index(snapshots: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(str(r["match_id"]), r["market"]): r for r in snapshots}


def closing_prob(row: dict[str, Any], idx: dict[tuple[str, str], dict[str, Any]]) -> Optional[float]:
    snap = idx.get((str(row["match_id"]), row["market"]))
    pick, p = row.get("pick"), (snap or {}).get("no_vig_prob")
    if snap is None or not pick or p is None:
        return None
    same = pick == snap.get("pick")
    if row["market"] == "h2h":
        return p if same else 1.0 - p
    line, sline = row.get("line"), snap.get("line")
    if line is None or sline is None:
        return None
    if row["market"] == "spreads":
        if same and abs(line - sline) < 1e-9:
            return p
        return 1.0 - p if not same and abs(line + sline) < 1e-9 else None
    if abs(line - sline) > 1e-9:
        return None
    return p if same else 1.0 - p


def clv_pct(row: dict[str, Any], idx: dict[tuple[str, str], dict[str, Any]], now: datetime) -> Optional[float]:
    from src.database.db_manager import parse_utc
    start = parse_utc(row.get("start_time"))
    if start is None or start > now:
        return None                     # marknaden har inte stängt än
    p = closing_prob(row, idx)
    return None if p is None else round((float(row["odds"]) * p - 1.0) * 100.0, 2)


def _bet_to_json(row: dict[str, Any]) -> dict[str, Any]:
    analysis = _loads(row.get("analysis_json"), {})
    for p in analysis.get("participants") or []:
        if p.get("ioc") and not p.get("flag"):
            p["flag"] = FLAG_URL.format(ioc=str(p["ioc"]).lower())
    return {
        "match_id": row["match_id"], "match": row["match_name"], "market": row["market"],
        "selection": row["selection"], "odds": row["odds"], "model_prob": row["model_prob"],
        "no_vig_prob": row["no_vig_prob"], "edge_pct": row["edge_pct"], "stake_sek": row["stake_sek"],
        "status": row["status"], "profit_sek": row.get("profit_sek"), "created_at": row["created_at"],
        "line": row.get("line"), "pick": row.get("pick"), "bookmaker": row.get("bookmaker"),
        "min_odds": row.get("min_odds"), "p_push": row.get("p_push") or 0.0,
        "start_time": row.get("start_time"), "is_shadow": bool(row.get("is_shadow")),
        "key_factors": _loads(row.get("key_factors_json"), []),
        "risk_flags": _loads(row.get("risk_flags_json"), []),
        "analysis": analysis,
        "shadow_reason": row.get("shadow_reason"),
        "clv_pct": row.get("clv_pct"),
    }


def _markets(rows: list[dict[str, Any]]) -> list[str]:
    """Matchmarknaderna alltid (sajten visar dem även tomma); props-marknader i den ordning de finns."""
    base = ["h2h", "spreads", "totals"]
    props = sorted({r["market"] for r in rows if str(r.get("market", "")).startswith("prop_")})
    return props if props and not any(r.get("market") in base for r in rows) else base + props


def ledger(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Bokföring ur avgjorda spel (WON/LOST/VOID): totalt, per marknad, resultatkurva och
    kalibrering (modellens sannolikhet mot faktisk träffprocent). VOID räknas som satsat 0 -
    insatsen kom tillbaka - och ingår inte i träffprocenten."""
    settled = sorted((r for r in rows if r["status"] in SETTLED), key=lambda r: (r.get("start_time") or "", r["created_at"]))

    def summarize(subset: list[dict[str, Any]]) -> dict[str, Any]:
        decided = [r for r in subset if r["status"] in ("WON", "LOST")]
        staked = sum(r["stake_sek"] for r in decided)
        profit = sum(r.get("profit_sek") or 0.0 for r in subset)
        won = sum(1 for r in decided if r["status"] == "WON")
        clv = [r["clv_pct"] for r in subset if r.get("clv_pct") is not None]
        return {
            "clv_n": len(clv), "clv_avg_pct": (sum(clv) / len(clv)) if clv else None,
            "clv_beat_pct": (sum(1 for c in clv if c > 0) / len(clv) * 100.0) if clv else None,
            "n": len(subset), "won": won, "lost": len(decided) - won,
            "void": sum(1 for r in subset if r["status"] == "VOID"),
            "staked_sek": staked, "profit_sek": profit,
            "roi_pct": (profit / staked * 100.0) if staked else None,
            "hit_rate_pct": (won / len(decided) * 100.0) if decided else None,
            "avg_odds": (sum(r["odds"] for r in decided) / len(decided)) if decided else None,
            "avg_edge_pct": (sum(r["edge_pct"] for r in decided) / len(decided)) if decided else None,
            "expected_hit_pct": (sum(r["model_prob"] for r in decided) / len(decided) * 100.0) if decided else None,
        }

    curve, running = [], 0.0
    for r in settled:
        running += r.get("profit_sek") or 0.0
        curve.append({"t": r.get("start_time") or r["created_at"], "profit_sek": round(running, 2),
                      "label": r["selection"]})
    calibration = []
    decided = [r for r in settled if r["status"] in ("WON", "LOST")]
    for lo, hi in CALIBRATION_BINS:
        b = [r for r in decided if lo <= r["model_prob"] < hi]
        if b:
            calibration.append({"bin": f"{int(lo * 100)}-{min(100, int(hi * 100))} %", "n": len(b),
                                "model_pct": sum(r["model_prob"] for r in b) / len(b) * 100.0,
                                "actual_pct": sum(1 for r in b if r["status"] == "WON") / len(b) * 100.0})
    return {
        "total": summarize(settled),
        "by_market": {m: summarize([r for r in settled if r["market"] == m]) for m in _markets(rows)},
        "curve": curve, "calibration": calibration,
    }


def _live_to_json(s: ef.LiveScore) -> dict[str, Any]:
    return {
        "event_id": s.event_id, "state": s.status_state, "period": s.period, "clock": s.display_clock,
        "home": s.home_name, "away": s.away_name, "home_score": s.home_score, "away_score": s.away_score,
        "home_logo": s.home_logo, "away_logo": s.away_logo, "start_time": s.start_time,
        "home_lines": list(s.home_lines), "away_lines": list(s.away_lines), "sport": s.sport,
    }


# Spelarprofil i tennisens matchvy (ESPN har ingen matchstatistik för tennis - summary-anropet ger
# 400 och competitor.statistics är tom, verifierat 2026-11-30): bara värden ur vår egen databas.
_PROFILE_FIELDS: tuple[str, ...] = ("tour", "hand", "height_cm", "elo_overall", "elo_hard", "elo_clay", "elo_grass",
                                    "spw_pct", "rpw_pct", "overall_win_pct", "matches_played_7d", "last_match_date",
                                    "last_match_sets_played", "last_match_total_games")
SHADOW_REASONS: tuple[str, ...] = ("low_edge", "questionable", "totals_off", "match_block")


def _tennis_profiles(db: DatabaseManager, names: set[str]) -> dict[str, dict[str, Any]]:
    """{ESPN-namn: profil} för spelarna i våra tennisspel - samma rapidfuzz-matchning (>= 88 %) som
    analysen; ingen träff = ingen profil (aldrig en gissad spelare)."""
    if not names:
        return {}
    players = {p["player_id"]: p for p in db.get_tennis_players()}
    index = {normalize_name(p["full_name"]): pid for pid, p in players.items()}
    out: dict[str, dict[str, Any]] = {}
    for name in names:
        hit = resolve_tennis_player(name, index)
        if hit is not None:
            p = players[hit[0]]
            out[name] = {"name": p["full_name"], **{k: p.get(k) for k in _PROFILE_FIELDS}}
    return out


MVM_MIN_LINES = 300     # bevisregeln (CLAUDE.md avsnitt 20/22/23): ingen slutsats förrän så många rättade linjer


def mvm_verdict(s: dict[str, Any]) -> str:
    """'model' / 'market' / 'unsure' / 'too_few' - samma regel på sajten och i morgonsammanfattningen."""
    if not s.get("n"):
        return "too_few"
    se = s.get("edge_se")
    if se is None or abs(s["edge_logloss"]) <= 2 * se:
        return "unsure"
    if s["n"] < MVM_MIN_LINES:
        return "too_few"
    return "model" if s["edge_logloss"] > 0 else "market"


def model_vs_market(snapshots: list[dict[str, Any]]) -> dict[str, Any]:
    """Modell mot marknad på rättade huvudlinjer (WON/LOST; push/void räknas inte). Samma utfall
    bedöms av båda - den med lägst log-loss/Brier förutsäger bäst. `edge_logloss` = marknadens minus
    modellens log-loss (positivt = modellen bättre), med standardfel för den parade skillnaden:
    först när |edge| > 2 standardfel är skillnaden statistiskt säker, inte slump."""
    import math

    def stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
        rows = [r for r in rows if r["status"] in ("WON", "LOST")]
        n = len(rows)
        if not n:
            return {"n": 0}
        clip = lambda p: min(max(p, 1e-6), 1 - 1e-6)
        ll_m = [-math.log(clip(r["model_prob"]) if r["status"] == "WON" else 1 - clip(r["model_prob"])) for r in rows]
        ll_k = [-math.log(clip(r["no_vig_prob"]) if r["status"] == "WON" else 1 - clip(r["no_vig_prob"])) for r in rows]
        diff = [k - m for k, m in zip(ll_k, ll_m)]
        mean_d = sum(diff) / n
        sd = math.sqrt(sum((d - mean_d) ** 2 for d in diff) / (n - 1)) if n > 1 else float("nan")
        won = [r["status"] == "WON" for r in rows]
        return {
            "n": n, "model_logloss": sum(ll_m) / n, "market_logloss": sum(ll_k) / n,
            "model_brier": sum((r["model_prob"] - w) ** 2 for r, w in zip(rows, won)) / n,
            "market_brier": sum((r["no_vig_prob"] - w) ** 2 for r, w in zip(rows, won)) / n,
            "edge_logloss": mean_d, "edge_se": sd / math.sqrt(n) if n > 1 else None,
        }

    def with_verdict(s: dict[str, Any]) -> dict[str, Any]:
        return {**s, "verdict": mvm_verdict(s)} if s.get("n") else s

    return {"total": with_verdict(stats(snapshots)),
            "by_market": {m: with_verdict(stats([r for r in snapshots if r["market"] == m])) for m in _markets(snapshots)}}


def _row_id(r: dict[str, Any]) -> tuple[str, str, str]:
    return str(r["match_id"]), r["market"], r["selection"]


def _consensus_clvs(db: DatabaseManager, sport: str, rows: list[dict[str, Any]], now: datetime) -> dict[tuple, float]:
    """CLV för konsensusmotorns förslag (engine = 'konsensus'): förslagets odds x Pinnacles stängning - 1,
    ur ref_quotes (samma mått som släpp/stäng-grinden). Förslag på matcher som inte startat, eller utan färsk
    Pinnacle-stängning, får ingen CLV. Fel ger tom dict - sajten bygger alltid klart."""
    cons = [r for r in rows if r.get("engine") == "konsensus" and r.get("clv_pct") is None]
    if not cons or sport not in _CONS_SPORT:
        return {}
    try:
        from src.agents.reference_shadow import _close, _row_key
        from src.database.db_manager import parse_utc
        quotes: dict[tuple, list[dict]] = {}
        for q in db.get_ref_quotes(sport):
            quotes.setdefault((q["match_id"], q["market"], q["side"], q["line_key"]), []).append(q)
        match_names = {c["match_id"]: c.get("match_name") or "" for c in db.get_ref_candidates(sport)}
        out: dict[tuple, float] = {}
        for r in cons:
            start = parse_utc(r.get("start_time"))
            if start is None or start > now:
                continue
            nm = match_names.get(str(r["match_id"])) or r.get("match_name") or ""
            if " – " in nm:
                home, _, away = nm.partition(" – ")
            else:
                away, _, home = nm.partition(" at ")
            key = _row_key(r, {"a": home, "b": away})
            if key is None:
                continue
            close = _close(quotes.get((str(r["match_id"]), *key), []), start).get("pinnacle")
            if close is not None:
                out[_row_id(r)] = round(100 * (float(r["odds"]) * close - 1), 2)
        return out
    except Exception:
        log.exception("CLV för konsensusförslag kunde inte räknas för %s.", sport)
        return {}


def _sport_payload(db: DatabaseManager, sport: str, live_scores: list[ef.LiveScore], now: datetime) -> dict[str, Any]:
    snapshots = db.get_line_snapshots(sport=sport)
    clv_idx = _clv_index(snapshots)
    rows = [{**r, "clv_pct": clv_pct(r, clv_idx, now)} for r in db.get_recent_analyzed_matches(sport=sport, limit=1000)]
    ref_clv = _consensus_clvs(db, sport, rows, now)
    rows = [{**r, "clv_pct": r["clv_pct"] if r["clv_pct"] is not None else ref_clv.get(_row_id(r))} for r in rows]
    real = [r for r in rows if not r.get("is_shadow") and r["status"] not in ("EXPIRED", "WITHDRAWN")]
    shadow = [r for r in rows if r.get("is_shadow")]
    real.sort(key=lambda r: (_STATUS_ORDER.get(r["status"], 9), r.get("start_time") or "", r["created_at"]))
    shadow.sort(key=lambda r: (0 if r["status"] == "SHADOW" else 1, r.get("start_time") or "", r["created_at"]))
    bets_json = [_bet_to_json(r) for r in real[:300]]
    shadow_json = [_bet_to_json(r) for r in shadow[:300]]
    if sport in ("props", "nhlprops"):
        games = {str(r["match_id"]).split(":")[0] for r in rows}
        live_scores = [s for s in live_scores if s.event_id in games]
    if sport == "tennis":
        # Lågsäsong/Challengers: ESPN listar dussintals tennismatcher vi aldrig rör - visa bara de vi
        # har ett spel eller skuggspel på (etapp 4).
        ours = {r["match_id"] for r in rows}
        live_scores = [s for s in live_scores if s.event_id in ours]
    profiles: dict[str, dict[str, Any]] = {}
    if sport == "tennis":
        names = {p["name"] for b in bets_json + shadow_json for p in (b["analysis"].get("participants") or [])
                 if p.get("name")}
        try:
            profiles = _tennis_profiles(db, names)
        except Exception:
            log.exception("Kunde inte bygga spelarprofiler - matchvyn visas utan dem.")
    return {
        "generated_at": now.isoformat(),
        "live": [_live_to_json(s) for s in live_scores],
        "players": profiles,
        "shadow_by_reason": {reason: ledger([r for r in shadow if (r.get("shadow_reason") or "unknown") == reason])["total"]
                             for reason in SHADOW_REASONS + ("unknown",)},
        "bets": bets_json,
        "shadow": shadow_json,
        "ledger": ledger(real),
        "shadow_ledger": ledger(shadow),
        "model_vs_market": model_vs_market(snapshots),
        # Modellens bokföring: alla rekommendationer, tagna eller inte (src/suggestion_ledger.py)
        "recommended_ledger": ledger(as_settled_rows(rows)),
        "recommended": [{**_bet_to_json(r), "category": r["category"]} for r in sorted(
            as_settled_rows(rows), key=lambda r: (r.get("start_time") or "", r["created_at"]), reverse=True)[:300]],
        "consensus": _consensus_status(db, sport, now),
        "funnel": _funnel_status(db, sport),
        # Props: DraftKings mot Kambi på rättade linjer (samma uträkning som modell mot marknad) - det
        # oberoende beviset bakom grinden. 'model' = DraftKings, 'market' = Kambi.
        "dk_vs_market": (model_vs_market(db.get_line_snapshots(sport=f"{sport}_dk"))
                         if sport in _PROPS_CONS else None),
        "engine_shadow": _engine_shadow_rows(db, sport, now),
        "suggestions": {cat or "all": ledger(as_settled_rows(rows, cat))["total"]
                        for cat in (None, "taken", "untaken", "withdrawn")}
                       | {"open": sum(1 for r in rows if category(r) == "open")},
    }


def _engine_shadow_rows(db: DatabaseManager, sport: str, now: datetime, limit: int = 300) -> list[dict[str, Any]]:
    """Konsensusmotorns skuggbeslut (engine_shadow) som läsbara rader: match, spelval, odds, rättvis
    sannolikhet, värde och - efter start - CLV mot Pinnacles stängning. Nyaste först."""
    if sport not in _CONS_SPORT:
        return []
    try:
        from src.agents.reference_shadow import _close
        from src.database.db_manager import parse_utc
        rows = [r for r in db.get_engine_shadow() if r["sport"] == sport]
        if not rows:
            return []
        cands = {(c["match_id"], c["market"], c["side"], c["line_key"]): c for c in db.get_ref_candidates(sport)}
        names = {c["match_id"]: c.get("match_name") for c in cands.values()}
        quotes: dict[tuple, list[dict]] = {}
        for q in db.get_ref_quotes(sport):
            quotes.setdefault((q["match_id"], q["market"], q["side"], q["line_key"]), []).append(q)
        out = []
        for r in sorted(rows, key=lambda x: (x.get("start_time") or "", x["first_at"]), reverse=True)[:limit]:
            k = (r["match_id"], r["market"], r["side"], r["line_key"])
            name = names.get(r["match_id"]) or r["match_id"]
            home, _, away = name.partition(" – ")
            if sport in _PROPS_CONS:
                from src.props.kambi_props import MARKET_LABELS_SV
                pick = f"{'Över' if r['side'] == 'over' else 'Under'} {r['line']:g} {MARKET_LABELS_SV.get(r['market'], r['market']).lower()}"
            elif r["market"] == "totals":
                pick = f"{'Över' if r['side'] == 'over' else 'Under'} {r['line']:g}"
            elif r["side"] == "draw":
                pick = "Oavgjort"
            else:
                team = home if r["side"] == "a" else away
                pick = f"{team} {r['line']:+g}" if r["market"] == "spreads" and r["line"] is not None else team
            start = parse_utc(r.get("start_time"))
            clv = None
            if start is not None and start <= now:
                closes = _close(quotes.get(k, []), start)
                close = closes.get("pinnacle") or (closes.get("draftkings") if sport in _PROPS_CONS else None)
                if close is not None:
                    clv = round(100 * (r["odds"] * close - 1), 2)
            c = cands.get(k) or {}
            out.append({"match_name": name, "market": r["market"], "selection": pick, "odds": r["odds"],
                        "book": c.get("book"), "fair_prob": round(r["fair_prob"], 4),
                        "value_pct": r["value_pct"], "start_time": r.get("start_time"),
                        "decided_at": r["first_at"], "clv_pct": clv, "started": start is not None and start <= now,
                        "strength": r.get("strength"), "strength_parts": _loads(r.get("strength_parts"), {})})
        return out
    except Exception:
        log.exception("Konsensusmotorns skuggbeslut kunde inte byggas för %s.", sport)
        return []


_CONS_SPORT = {"nba": "nba", "nhl": "nhl", "tennis": "tennis", "soccer": "soccer", "props": "props", "nhlprops": "nhlprops"}
_PROPS_CONS = ("props", "nhlprops")     # referens = DraftKings (src/agents/props_reference.py)
_PROPS_MARKETS = {"props": ("pts", "reb", "ast", "fg3m", "pr", "pa", "ra", "pra"), "nhlprops": ("sog", "ppp")}


def _gate_pace(shadow: list[dict[str, Any]], market: str, n: int, now: datetime, window_days: int = 7) -> dict[str, Any]:
    """Framstegsraden mot släpp: beslut som väntar på stängning (pending), tempo (nya beslut per dygn, senaste
    veckan) och grov prognos för dagar kvar till GATE_MIN_N. Prognosen bygger på tempot och säger inget om CLV."""
    from src.agents.consensus_engine import GATE_MIN_N
    from src.database.db_manager import parse_utc
    rows = [r for r in shadow if r["market"] == market]
    pending = sum(1 for r in rows if (parse_utc(r.get("start_time")) or now) > now)
    firsts = [t for t in (parse_utc(r["first_at"]) for r in rows) if t is not None]
    if not firsts:
        return {"pending": 0, "per_day": None, "eta_days": None}
    days = min(window_days, max((now - min(firsts)).total_seconds() / 86400.0, 1.0))
    recent = sum(1 for t in firsts if t >= now - timedelta(days=window_days))
    per_day = recent / days
    left = max(GATE_MIN_N - n - pending, 0)
    eta = 0.0 if left == 0 else (round(left / per_day, 1) if per_day > 0 else None)
    return {"pending": pending, "per_day": round(per_day, 1), "eta_days": eta}


def _funnel_status(db: DatabaseManager, sport: str) -> Optional[dict[str, Any]]:
    """Senaste referensrundans tratt för sporten (reference_shadow.collect sparar den): var matcher och linjer
    försvinner på vägen mot ett motorbeslut. Enheter: matcher t.o.m. 'ref_match', därefter linjer, sist marknader."""
    try:
        return json.loads(db.get_setting(f"cons_funnel|{sport}") or "null")
    except Exception:
        log.exception("Trattmätningen kunde inte läsas för %s.", sport)
        return None


def _consensus_status(db: DatabaseManager, sport: str, now: datetime) -> list[dict[str, Any]]:
    """Konsensusmotorns läge per marknad för sporten: skuggbeslut med Pinnacle-stängning, snitt-CLV ± SE
    och om marknaden är släppt (samma uträkning som grinden, reference_shadow.gate_clvs)."""
    if sport not in _CONS_SPORT:
        return []
    try:
        from src.agents.consensus_engine import GATE_MIN_N, GATE_T
        from src.agents.reference_shadow import gate_clvs
        live = set(json.loads(db.get_setting("consensus_live") or "[]"))
        out = []
        markets = (("x12", "spreads", "totals") if sport == "soccer" else _PROPS_MARKETS.get(sport)
                   or ("h2h", "spreads", "totals"))
        clvs = gate_clvs(db, now)
        shadow = [r for r in db.get_engine_shadow() if r["sport"] == sport]
        for m in markets:
            xs = [x for _t, x in clvs.get(f"{sport}:{m}", [])]
            n = len(xs)
            avg = sum(xs) / n if n else None
            se = ((sum((x - avg) ** 2 for x in xs) / (n - 1)) ** 0.5 / n ** 0.5) if n > 1 else None
            pace = _gate_pace(shadow, m, n, now)
            out.append({"market": m, "n": n, "avg_pct": round(100 * avg, 2) if avg is not None else None,
                        "se_pct": round(100 * se, 2) if se is not None else None, "live": f"{sport}:{m}" in live,
                        "need_n": GATE_MIN_N, "need_t": GATE_T,
                        "t": round(avg / se, 2) if avg is not None and se else None, **pace})
        return out
    except Exception:
        log.exception("Konsensusläget kunde inte byggas för %s.", sport)
        return []


def _fetch_live_safely(sport: ef.Sport, now: datetime, fetch: FetchJson) -> list[ef.LiveScore]:
    try:
        return ef.fetch_live_scores(sport, now, fetch=fetch)
    except Exception:
        log.exception("Kunde inte hämta %s-livescore - sajten byggs utan den för den sporten.", sport)
        return []


def build_site(
    db: DatabaseManager, out_dir: Path, now: Optional[datetime] = None, web_src: Optional[Path] = None,
    fetch: FetchJson = http_get_json, webhook_url: Optional[str] = None, take_secret: Optional[str] = None,
) -> None:
    """Skriver `out_dir/nba/data.json`, `out_dir/tennis/data.json` och kopierar `web_src/index.html`
    till `out_dir/index.html` - med `__WEBHOOK_URL__`/`__TAKE_SECRET__`-platshållarna ersatta med
    de RIKTIGA värdena (GitHub Secrets vid byggtillfället). Dessa checkas ALDRIG in i repots egen
    `web/index.html` (publik källkod) - bara i den byggda `out_dir/index.html` som faktiskt
    publiceras. `out_dir` skapas om den saknas. Anropas av .github/workflows/pages.yml."""
    now = now or datetime.now(timezone.utc)
    out_dir = Path(out_dir)
    (out_dir / "nba").mkdir(parents=True, exist_ok=True)
    (out_dir / "tennis").mkdir(parents=True, exist_ok=True)
    (out_dir / "props").mkdir(parents=True, exist_ok=True)
    (out_dir / "nhl").mkdir(parents=True, exist_ok=True)
    (out_dir / "nhlprops").mkdir(parents=True, exist_ok=True)
    (out_dir / "soccer").mkdir(parents=True, exist_ok=True)

    nba_live = _fetch_live_safely("nba", now, fetch)
    nhl_live = _fetch_live_safely("nhl", now, fetch)
    tennis_live = _fetch_live_safely("atp", now, fetch) + _fetch_live_safely("wta", now, fetch)

    (out_dir / "nba" / "data.json").write_text(
        json.dumps(_sport_payload(db, "nba", nba_live, now)), encoding="utf-8")
    (out_dir / "tennis" / "data.json").write_text(
        json.dumps(_sport_payload(db, "tennis", tennis_live, now)), encoding="utf-8")
    (out_dir / "props" / "data.json").write_text(
        json.dumps(_sport_payload(db, "props", nba_live, now)), encoding="utf-8")
    (out_dir / "nhl" / "data.json").write_text(
        json.dumps(_sport_payload(db, "nhl", nhl_live, now)), encoding="utf-8")
    (out_dir / "nhlprops" / "data.json").write_text(
        json.dumps(_sport_payload(db, "nhlprops", nhl_live, now)), encoding="utf-8")
    # Fotboll (konsensusmotorn fas C): ingen livescore än - spelen, bokföringen och motorns läge.
    (out_dir / "soccer" / "data.json").write_text(
        json.dumps(_sport_payload(db, "soccer", [], now)), encoding="utf-8")

    web_src = web_src or (Path(__file__).resolve().parent.parent / "web")
    index_src = web_src / "index.html"
    if index_src.exists():
        html = index_src.read_text(encoding="utf-8")
        html = html.replace("__WEBHOOK_URL__", webhook_url or "")
        html = html.replace("__TAKE_SECRET__", take_secret or "")
        (out_dir / "index.html").write_text(html, encoding="utf-8")
    else:
        log.warning("%s saknas - sajten byggs utan startsida.", index_src)
    # Installerbar app (PWA): manifest, service worker och ikoner kopieras som de är. sw.js får ett
    # unikt bygg-id så att en ny version av sajten tar över direkt och gamla cachade filer rensas.
    import shutil
    for name in ("manifest.webmanifest", "sw.js"):
        src = web_src / name
        if src.exists():
            text = src.read_text(encoding="utf-8")
            if name == "sw.js":
                text = text.replace("__BUILD_ID__", now.strftime("%Y%m%d%H%M%S"))
            (out_dir / name).write_text(text, encoding="utf-8")
    if (web_src / "icons").is_dir():
        shutil.copytree(web_src / "icons", out_dir / "icons", dirs_exist_ok=True)
