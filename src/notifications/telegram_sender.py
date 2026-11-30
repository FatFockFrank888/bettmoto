"""Telegram-push (FAS: interface/overlay, "Ta spelet"-knappen). Ett PASS-beslut skickas som ett
FÖRSLAG (inte ett redan bokfört spel) med en inline-knapp "✅ Ta spelet" - trycks den, routas
knapptrycket (Telegrams egen webhook, satt att peka på samma Apps Script som webhook_sender.py
använder, se src/sheets_sync/apps_script/Code.gs) till GitHubs repository_dispatch och
--mode process-taken bekräftar och publicerar spelet på riktigt (src/sheets_sync/webhook_sender.py).

callback_data (knappens "identitet" när den trycks) kodas som "<sport>:<match_id>|<market>|
<selection>" - Telegram tillåter MAX 64 BYTES här (dokumenterad gräns, inte gissad). Ett för
långt lagnamn/match-id skulle tyst trunkeras av Telegram och bli ett knapptryck ingen rad matchar
- kontrolleras därför explicit innan sändning; om det inte får plats skickas meddelandet ändå,
bara UTAN knapp (aldrig en knapp som skulle kunna peka fel).
"""
from __future__ import annotations

import logging
from typing import Optional

from src.agents.decision_engine import DecisionResult
from src.sheets_sync.webhook_sender import PostFn, http_post_json

log = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"
MAX_CALLBACK_DATA_BYTES = 64


def _take_callback_data(sport: str, match_id: str, market: str, selection: str) -> Optional[str]:
    data = f"{sport}:{match_id}|{market}|{selection}"
    if len(data.encode("utf-8")) > MAX_CALLBACK_DATA_BYTES:
        log.warning("Telegram: callback_data för %s/%s/%s överskrider %d bytes - skickar utan "
                   "'Ta spelet'-knapp (ett knapptryck skulle annars kunna peka på fel rad).",
                   match_id, market, selection, MAX_CALLBACK_DATA_BYTES)
        return None
    return data


def send_suggestion(
    token: str, chat_id: str, decision: DecisionResult, post: PostFn = http_post_json,
) -> bool:
    """Skickar ett FÖRSLAGET spel (inte bokfört) med "Ta spelet"-knapp om callback_data får plats,
    annars samma meddelande utan knapp. Returnerar True vid lyckad POST till Telegrams API
    (säger inget om huruvida användaren sedan trycker knappen)."""
    text = (
        f"🎯 {decision.match_name}\n"
        f"{decision.selection} @ {decision.odds:.2f}\n"
        f"Edge: {decision.edge_pct:.1f}%  ·  Insats: {decision.stake_sek:.0f} kr"
    )
    payload: dict = {"chat_id": chat_id, "text": text}
    callback_data = _take_callback_data(decision.sport, decision.match_id, decision.market, decision.selection)
    if callback_data is not None:
        payload["reply_markup"] = {"inline_keyboard": [[{"text": "✅ Ta spelet", "callback_data": callback_data}]]}
    return post(TELEGRAM_API.format(token=token, method="sendMessage"), payload) is not None


def send_confirmation(
    token: str, chat_id: str, match_name: str, selection: str, stake_sek: float, post: PostFn = http_post_json,
) -> bool:
    """Skickar en enkel bekräftelse efter att --mode process-taken faktiskt publicerat spelet
    till Sheets (se webhook_sender.confirm_and_publish)."""
    text = f"✅ Taget: {match_name}\n{selection} · {stake_sek:.0f} kr - nu bokfört."
    return post(TELEGRAM_API.format(token=token, method="sendMessage"), {"chat_id": chat_id, "text": text}) is not None
