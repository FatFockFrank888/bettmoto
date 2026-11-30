"""Synk av ALLA rekommenderade spel till Google Sheets (2026-12-01) - modellens bokföring, skild från
användarens personliga (fliken "Bets" = bara tagna spel).

Flikar (Apps Script, action SUGGESTION_UPSERT): "Rekommenderade" i tennis- resp. NBA-arket och
"PropsRekommenderade" i NBA-arket. Kolumnerna A-R är EXAKT samma som i "Bets" (så att översiktens
formler och diagram återanvänds rakt av), plus S "Tagen?" (Tagen/Ej tagen/Indragen/Öppen),
T "Skäl" (indragningens) och U "Matchstart". Status (K) = förslagets utfall: WON/LOST/VOID, eller
PENDING tills matchen är rättad - oavsett om spelet togs. Insats och odds = förslagets egna.

Varje rad synkas när dess läge ändras (kategori, utfall, resultat) - läget sparas i
analyzed_matches.sheet_sync, så ett misslyckat anrop försöks igen nästa körning och redan synkade
rader skickas aldrig om. Gamla förslag tas med automatiskt första gången (inget läge sparat).
"""
from __future__ import annotations

import logging
from typing import Optional

from src.database.db_manager import DatabaseManager
from src.sheets_sync.webhook_sender import PostFn, http_post_json
from src.suggestion_ledger import CATEGORY_SV, category, outcome

log = logging.getLogger(__name__)

MAX_PER_RUN = 40      # Apps Script-kvoten skonas; resten tas nästa körning (var 30:e minut)


def _state(row: dict) -> str:
    st, profit = outcome(row)
    return f"{category(row)}|{st or ''}|{'' if profit is None else round(float(profit), 2)}"


def build_payload(row: dict, secret: Optional[str]) -> dict:
    st, profit = outcome(row)
    import json
    kf = json.loads(row.get("key_factors_json") or "[]")
    rf = json.loads(row.get("risk_flags_json") or "[]")
    return {
        "action": "SUGGESTION_UPSERT", "secret": secret, "sport": row["sport"],
        "created_at": row.get("created_at"), "match_id": row["match_id"], "match": row["match_name"],
        "market": row["market"], "selection": row["selection"], "odds": row["odds"],
        "no_vig_prob": row["no_vig_prob"], "model_prob": row["model_prob"], "edge_pct": row["edge_pct"],
        "stake_sek": row["stake_sek"], "status": st or "PENDING", "profit_sek": profit,
        "key_factors": kf, "risk_flags": rf, "line": row.get("line"), "bookmaker": row.get("bookmaker"),
        "min_odds": row.get("min_odds"), "taken": CATEGORY_SV.get(category(row) or "", ""),
        "reason": row.get("withdraw_reason") or "", "start_time": row.get("start_time"),
    }


def sync_suggestions(db: DatabaseManager, webhook_url: Optional[str], secret: Optional[str],
                     post: PostFn = http_post_json, limit: int = MAX_PER_RUN) -> dict[str, int]:
    counts = {"synced": 0, "failed": 0, "pending": 0}
    if not webhook_url:
        return counts
    todo = [r for r in db.get_suggestion_rows() if category(r) is not None and r.get("sheet_sync") != _state(r)]
    counts["pending"] = max(0, len(todo) - limit)
    for row in todo[:limit]:
        resp = post(webhook_url, build_payload(row, secret))
        if isinstance(resp, dict) and resp.get("ok"):
            db.set_sheet_sync(row["match_id"], row["market"], row["selection"], _state(row))
            counts["synced"] += 1
        else:
            counts["failed"] += 1
            log.warning("Förslagssynk till Sheets misslyckades för %s/%s (%s) - försöker igen nästa körning.",
                        row["match_id"], row["selection"], resp)
    return counts
