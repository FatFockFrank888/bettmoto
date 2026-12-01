"""Resultatbesked i Telegram (etapp 5, 2026-11-30): när ett RIKTIGT spel avgjorts (WON/LOST/VOID)
får användaren ett meddelande inom en körning (var 30:e minut) - inte först i morgonsammanfattningen.

Flöde (en kö i app_settings, ingen ny tabell/migrering):
  * grader.grade_pending_bets anropar `enqueue_result` EXAKT EN gång per spel - i samma ögonblick som
    raden går från PENDING till WON/LOST/VOID (en redan rättad rad rättas aldrig igen, så samma spel
    köas aldrig två gånger).
  * `flush_results` skickar köade besked; ett misslyckat utskick ligger kvar till nästa körning, högst
    MAX_ATTEMPTS försök (Telegram nere ett dygn ska inte ge en evig kö).
Skuggspel får inget besked (brus) - de finns i morgonsammanfattningen och på sajten.
"""
from __future__ import annotations

import json
import logging
from typing import Callable, Optional
from urllib.parse import quote

from src.notifications.telegram_sender import BOOKMAKER_LABELS, MARKET_LABELS, SITE_URL, TELEGRAM_API
from src.sheets_sync.webhook_sender import PostFn, http_post_json

log = logging.getLogger(__name__)

QUEUE_KEY = "result_queue"
MAX_ATTEMPTS = 48          # = ett dygn med en körning var 30:e minut
_ICON = {"WON": "✅ VUNNET", "LOST": "❌ FÖRLORAT", "VOID": "↩️ VOID"}
_SPORT = {"nba": "NBA", "tennis": "tennis", "props": "props", "nhl": "NHL", "nhlprops": "NHL-props"}


def score_line(comp: dict, sport: str) -> Optional[str]:
    """Slutresultat ur ESPN-tävlingen som rättningen just använde. NBA: "Borta 105 – 112 Hemma"
    (amerikansk ordning, samma som matchnamnet "A at B"); tennis: setsiffror "6-4 3-6 7-6" sett från
    första spelaren. None om något saknas - då visas ingen resultatrad (aldrig gissad)."""
    cs = [c for c in (comp.get("competitors") or []) if isinstance(c, dict)]
    if len(cs) != 2:
        return None

    def name(c: dict) -> Optional[str]:
        return (c.get("team") or {}).get("displayName") or (c.get("athlete") or {}).get("displayName")

    if sport in ("nba", "nhl"):    # NHL: slutresultat inkl. förlängning/straffläggning (ESPN:s score)
        by = {c.get("homeAway"): c for c in cs}
        home, away = by.get("home"), by.get("away")
        if home is None or away is None or not name(home) or not name(away):
            return None
        try:
            hs, as_ = int(float(home.get("score"))), int(float(away.get("score")))
        except (TypeError, ValueError):
            return None
        return f"{name(away)} {as_} – {hs} {name(home)}"
    a, b = cs
    la, lb = a.get("linescores") or [], b.get("linescores") or []
    if not la or len(la) != len(lb) or not name(a) or not name(b):
        return None
    try:
        sets = " ".join(f"{int(float(x['value']))}-{int(float(y['value']))}" for x, y in zip(la, lb))
    except (TypeError, ValueError, KeyError):
        return None
    return f"{name(a)} – {name(b)}: {sets}"


def format_result_text(bet: dict, status: str, profit_sek: float, note: Optional[str],
                       score: Optional[str], totals: Optional[dict]) -> str:
    from src.utils.labels import short_selection
    market = MARKET_LABELS.get(bet["market"], bet["market"])
    sel = short_selection(bet["market"], bet["selection"], bet.get("pick"), bet.get("line"), bet["sport"])
    book = BOOKMAKER_LABELS.get(bet.get("bookmaker") or "", bet.get("bookmaker") or "")
    money = f"{profit_sek:+.0f} kr".replace("+0 kr", "±0 kr")
    lines = [f"{_ICON[status]} – {sel} @ {bet['odds']:.2f} · {money}",
             f"{bet['match_name']} · {market}{' · ' + book if book else ''}"]
    if score:
        lines.append(f"Resultat: {score}")
    if status == "VOID" and note:
        lines.append(f"Void: {note}")
    if totals and totals.get("n"):
        roi = totals.get("roi_pct")
        lines.append(f"Hittills {_SPORT.get(bet['sport'], bet['sport'])}: {totals['profit_sek']:+.0f} kr på {totals['n']} spel"
                     + (f" (ROI {roi:+.1f} %)" if roi is not None else ""))
    lines.append(f"📊 Matchen: {SITE_URL}?sport={bet['sport']}&match={quote(str(bet['match_id']), safe='')}#spel")
    return "\n".join(lines)


def _load(db) -> list[dict]:
    try:
        q = json.loads(db.get_setting(QUEUE_KEY) or "[]")
        return q if isinstance(q, list) else []
    except (TypeError, ValueError):
        return []


def enqueue_result(db, bet: dict, status: str, profit_sek: float, note: Optional[str],
                   comp: Optional[dict], totals_fn: Optional[Callable[[str], dict]] = None,
                   score: Optional[str] = None) -> None:
    """Köar ett besked. Får aldrig stoppa rättningen - fel loggas bara. `score` ersätter
    slutresultatet ur `comp` (player props: spelarens eget utfall)."""
    try:
        totals = totals_fn(bet["sport"]) if totals_fn else None
        text = format_result_text(bet, status, profit_sek, note,
                                  score if score is not None else (score_line(comp, bet["sport"]) if comp else None), totals)
        key = f"{bet['match_id']}|{bet['market']}|{bet['selection']}"
        q = [item for item in _load(db) if item.get("key") != key]
        q.append({"key": key, "text": text, "attempts": 0})
        db.set_setting(QUEUE_KEY, json.dumps(q))
    except Exception:
        log.exception("Resultatbesked kunde inte köas för %s - rättningen påverkas inte.", bet.get("match_id"))


def flush_results(db, token: Optional[str], chat_id: Optional[str], post: PostFn = http_post_json) -> dict[str, int]:
    counts = {"sent": 0, "failed": 0, "dropped": 0}
    q = _load(db)
    if not q:
        return counts
    if not token or not chat_id:
        log.warning("Resultatbesked: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID saknas - %d besked väntar i kön.", len(q))
        return counts
    remaining: list[dict] = []
    for item in q:
        resp = post(TELEGRAM_API.format(token=token, method="sendMessage"),
                    {"chat_id": chat_id, "text": item["text"], "disable_web_page_preview": True})
        ok = resp is not None and not (isinstance(resp, dict) and resp.get("ok") is False)
        if ok:
            counts["sent"] += 1
            continue
        item["attempts"] = int(item.get("attempts", 0)) + 1
        if item["attempts"] >= MAX_ATTEMPTS:
            log.error("Resultatbesked för %s gav upp efter %d försök.", item.get("key"), item["attempts"])
            counts["dropped"] += 1
        else:
            counts["failed"] += 1
            remaining.append(item)
    db.set_setting(QUEUE_KEY, json.dumps(remaining))
    return counts
