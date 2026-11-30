"""Google Sheets-webhook (FAS 5, Apps Script-sidan byggd i FAS 6): skickar till en Apps
Script-webhook som routar till ETT av två separata Google Sheets (tennis/NBA) beroende på
payloadens "sport"-fält - se src/sheets_sync/apps_script/Code.gs.

FAS: "Ta spelet" (2026-11-30) ÄNDRADE FLÖDET: ett PASS-beslut skrivs INTE längre direkt till
Sheets. `suggest_bet` lagrar det lokalt som status='SUGGESTED' och skickar ett FÖRSLAG via
Telegram (src/notifications/telegram_sender.py) med en "Ta spelet"-knapp - raden når Sheets
FÖRST när användaren bekräftar (`confirm_and_publish`, anropad av --mode process-taken, triggad
av Apps Script via GitHubs repository_dispatch när knappen trycks, på sajten eller i Telegram).

Dubblettskydd: analyzed_matches har UNIQUE(match_id, market, selection) (Fas 2). `suggest_bet`
skriver till SQLite FÖRE Telegram-sändningen - samma "redan skickat, skickas inte om automatiskt"-
princip som tidigare gäller, nu för SUGGESTED-raden istället för webhook-POST:en.
http_post_json gör 2 ANROPSFÖRSÖK (samma mönster som net_utils.py:s GET-hjälpare) innan den ger
upp - en enstaka transient nätverksblipp ska inte räcka för att hamna i "kräver manuell koll".

REJECT_*-beslut skrivs ALDRIG till analyzed_matches - den tabellen är för spel som ska föreslås/
graderas (SUGGESTED -> PENDING -> WON/LOST/VOID), inte en logg över varje analyserad match.

AUTENTISERING: en delad hemlighet (`WEBHOOK_SHARED_SECRET` i .env) skickas som ETT FÄLT I JSON-
KROPPEN ("secret"), INTE som en HTTP-header. Verifierat (källa: Google Apps Scripts egen
issue-tracker/community - `doPost(e)` exponerar inte godtyckliga request-headers alls, bara
`e.postData.contents`/`e.parameter` - en header skulle därför aldrig nå fram till Apps Script-
sidan). Utan rätt `secret` kan vem som helst med webhook-URL:en annars skriva falska rader i arket.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Callable, Optional

import requests

from src.agents.decision_engine import DecisionResult
from src.database.db_manager import DatabaseManager

log = logging.getLogger(__name__)

PostFn = Callable[[str, dict], Optional[dict]]


def http_post_json(url: str, payload: dict, timeout: int = 15, retries: int = 2) -> Optional[dict]:
    for attempt in range(retries + 1):
        try:
            resp = requests.post(url, json=payload, timeout=timeout)
            resp.raise_for_status()
            try:
                return resp.json()
            except ValueError:
                return {}
        except requests.RequestException as exc:
            log.warning("POST till Google Sheets-webhook misslyckades (försök %d): %s", attempt + 1, exc)
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    return None


def suggest_bet(
    decision: DecisionResult, db: DatabaseManager, telegram_token: Optional[str] = None,
    telegram_chat_id: Optional[str] = None, telegram_post: PostFn = http_post_json,
) -> str:
    """Returnerar 'SUGGESTED', 'DUPLICATE' eller 'NOT_PASS'. Lagrar ETT PASS-beslut lokalt som
    status='SUGGESTED' (skickas INTE till Sheets än - se moduldocstring) och pushar ett förslag
    via Telegram med "Ta spelet"-knapp, om Telegram är konfigurerat."""
    if decision.stealth_status != "PASS":
        return "NOT_PASS"
    inserted = db.insert_analyzed_match(
        match_id=decision.match_id, sport=decision.sport, match_name=decision.match_name,
        market=decision.market, selection=decision.selection, odds=decision.odds,
        no_vig_prob=decision.no_vig_prob, model_prob=decision.model_prob, edge_pct=decision.edge_pct,
        stake_sek=decision.stake_sek, status="SUGGESTED",
        key_factors=decision.key_factors, risk_flags=decision.risk_flags,
    )
    if not inserted:
        return "DUPLICATE"
    if telegram_token and telegram_chat_id:
        from src.notifications.telegram_sender import send_suggestion
        if not send_suggestion(telegram_token, telegram_chat_id, decision, post=telegram_post):
            log.warning("Telegram-förslag misslyckades för %s/%s/%s - spelet finns ändå lokalt "
                       "(SUGGESTED) och syns på sajten, bara utan push.",
                       decision.match_id, decision.market, decision.selection)
    return "SUGGESTED"


def confirm_and_publish(
    match_id: str, market: str, selection: str, sport: str, db: DatabaseManager, webhook_url: str,
    post: PostFn = http_post_json, secret: Optional[str] = None,
) -> str:
    """"Ta spelet" bekräftad (--mode process-taken). SUGGESTED -> PENDING lokalt, sedan FÖRST nu
    skickas NEW_BET till Sheets - med den odds/edge/stake som gällde när förslaget skickades, inte
    omräknat. Returnerar 'PUBLISHED', 'NOT_FOUND' (ingen matchande SUGGESTED-rad - t.ex. redan
    bekräftad, eller ett förfalskat anrop mot ett påhittat match_id/market/selection: INGET spel
    skapas då, se db_manager.confirm_suggested_match) eller 'POST_FAILED'."""
    if not db.confirm_suggested_match(match_id, market, selection):
        return "NOT_FOUND"
    row = db.get_match(match_id, market, selection)
    if row is None:   # kan inte hända (confirm_suggested_match lyckades precis), men gissa aldrig
        return "NOT_FOUND"
    payload = {
        "action": "NEW_BET", "secret": secret, "match_id": row["match_id"], "sport": sport,
        "match": row["match_name"], "market": row["market"], "selection": row["selection"],
        "odds": row["odds"], "no_vig_prob": row["no_vig_prob"], "model_prob": row["model_prob"],
        "edge_pct": row["edge_pct"], "stake_sek": row["stake_sek"],
        "key_factors": json.loads(row["key_factors_json"] or "[]"),
        "risk_flags": json.loads(row["risk_flags_json"] or "[]"),
    }
    if post(webhook_url, payload) is None:
        log.warning(
            "Spel %s/%s/%s bekräftat lokalt men webhook-POST misslyckades - skickas INTE om "
            "automatiskt (dubblettskyddet skulle blockera ett nytt försök). Kontrollera manuellt.",
            match_id, market, selection,
        )
        return "POST_FAILED"
    return "PUBLISHED"


def send_grade_update(
    match_id: str, market: str, selection: str, status: str, profit_sek: Optional[float],
    sport: str, webhook_url: str, post: PostFn = http_post_json, secret: Optional[str] = None,
) -> bool:
    """Skickar action: 'GRADE'. Returnerar True vid lyckad POST. `sport` krävs (Apps Script-sidan
    kan annars inte avgöra VILKET av de två arken (tennis/NBA) raden som ska uppdateras ligger i -
    hämtas av anroparen (grader.py) från den lokala databasraden, aldrig gissat)."""
    payload = {
        "action": "GRADE", "secret": secret, "match_id": match_id, "sport": sport,
        "market": market, "selection": selection, "status": status, "profit_sek": profit_sek,
    }
    return post(webhook_url, payload) is not None
