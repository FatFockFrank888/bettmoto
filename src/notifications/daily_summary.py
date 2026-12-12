"""Daglig sammanfattning till Telegram (2026-11-30). Skickas en gång per morgon av
.github/workflows/update-db.yml (06:13 UTC = 07:13 svensk vintertid), efter databasuppdateringen.

Innehåll, allt läst ur den lokala databasen (inget gissat, inga nya nätverksanrop utom själva
Telegram-meddelandet):
  * gårdagens avgjorda riktiga spel (vunnet/förlorat/void + resultat i kr) per sport,
  * öppna spel (tagna, väntar på resultat) och förslag som väntar på "Ta spelet",
  * resultat hittills per sport (antal, träff, ROI) - samma uträkning som sajtens Bokföring,
  * skuggspelens resultat hittills (nominellt 100 kr/st),
  * länk till appen.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from src.database.db_manager import DatabaseManager, parse_utc
from src.notifications.telegram_sender import SITE_URL  # en enda källa för sajtens adress
from src.site_export import ledger, model_vs_market

log = logging.getLogger(__name__)
_SWE = ZoneInfo("Europe/Stockholm")
_SPORT_LABEL = {"nba": "🏀 NBA", "tennis": "🎾 Tennis", "props": "🎯 Props", "nhl": "🏒 NHL", "nhlprops": "🏒 NHL-props",
                "soccer": "⚽ Fotboll"}
_STATUS_ICON = {"WON": "✅", "LOST": "❌", "VOID": "↩️"}


def _kr(v: Optional[float]) -> str:
    return "–" if v is None else f"{'+' if v > 0 else ''}{round(v):,} kr".replace(",", " ")


def build_summary(db: DatabaseManager, now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(_SWE).date()
    yesterday = today - timedelta(days=1)
    rows = db.get_recent_analyzed_matches(limit=2000)
    lines = [f"📊 BettMoto – {today.day}/{today.month}"]
    any_activity = False
    for sport in ("nba", "tennis", "props", "nhl", "nhlprops", "soccer"):
        real = [r for r in rows if r["sport"] == sport and not r.get("is_shadow")]
        settled_y = [r for r in real if r["status"] in _STATUS_ICON
                     and (start := parse_utc(r.get("start_time"))) is not None
                     and start.astimezone(_SWE).date() == yesterday]
        open_bets = [r for r in real if r["status"] == "PENDING"]
        suggested = [r for r in real if r["status"] == "SUGGESTED"]
        total = ledger(real)["total"]
        shadow_total = ledger([r for r in rows if r["sport"] == sport and r.get("is_shadow")])["total"]
        if not (settled_y or open_bets or suggested or total["n"] or shadow_total["n"]
                or db.get_line_snapshots(sport=sport)):
            continue
        any_activity = True
        lines.append("")
        lines.append(_SPORT_LABEL[sport])
        if settled_y:
            lines.append(f"Igår: {_kr(sum(r.get('profit_sek') or 0 for r in settled_y))}")
            lines += [f"  {_STATUS_ICON[r['status']]} {r['selection']} @ {r['odds']:.2f} ({_kr(r.get('profit_sek'))})"
                      for r in settled_y]
        if open_bets:
            lines.append(f"Öppna spel: {len(open_bets)}")
        if suggested:
            lines.append(f"Förslag som väntar: {len(suggested)}")
        if total["n"]:
            hit = f"{total['hit_rate_pct']:.0f} %" if total["hit_rate_pct"] is not None else "–"
            roi = f"{total['roi_pct']:+.1f} %" if total["roi_pct"] is not None else "–"
            lines.append(f"Hittills: {total['n']} avgjorda · träff {hit} · ROI {roi} · {_kr(total['profit_sek'])}")
        mvm = model_vs_market(db.get_line_snapshots(sport=sport))["total"]
        if mvm["n"]:
            verdict = {"model": "modellen bättre", "market": "marknaden bättre", "unsure": "ej säkert än",
                       "too_few": f"för få linjer, {mvm['n']}/300"}[mvm.get("verdict") or "unsure"]
            lines.append(f"Modell mot marknad: {mvm['n']} linjer, log-loss {mvm['model_logloss']:.3f} mot "
                         f"{mvm['market_logloss']:.3f} ({verdict})")
        if shadow_total["n"]:
            lines.append(f"Skuggspel: {shadow_total['n']} avgjorda · {_kr(shadow_total['profit_sek'])} (100 kr/st)")
    if not any_activity:
        lines.append("")
        lines.append("Inga spel eller förslag ännu – boten letar var 30:e minut.")
    lines.append("")
    try:   # referensskuggan (konsensusmotorn fas A) - får aldrig fälla sammanfattningen
        from src.agents.reference_shadow import clv_report, summary_line
        ref_line = summary_line(clv_report(db, now))
        if ref_line:
            lines.append(ref_line)
        import json as _json
        live = _json.loads(db.get_setting("consensus_live") or "[]")
        lines.append("Konsensusmotorn släppt: " + (", ".join(live) if live else
                                                  "inga marknader än (kräver 50 skuggspel med CLV > 2 SE)"))
    except Exception:
        log.exception("Dagsammanfattning: konsensusraderna kunde inte byggas - skickas utan dem.")
    from src.notifications.health import health_line
    lines.append(health_line(db, now))
    lines.append(f"Öppna appen: {SITE_URL}")
    return "\n".join(lines)


def send_daily_summary(db: DatabaseManager, token: str, chat_id: str, now: Optional[datetime] = None,
                       post=None) -> bool:
    from src.notifications.telegram_sender import TELEGRAM_API
    from src.sheets_sync.webhook_sender import http_post_json
    post = post or http_post_json
    text = build_summary(db, now)
    return post(TELEGRAM_API.format(token=token, method="sendMessage"),
                {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}) is not None
