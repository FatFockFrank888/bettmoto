"""Google Sheets-webhook (FAS 5, Apps Script-sidan byggd i FAS 6): skickar GODKÄNDA spel
(stealth_status == "PASS") och senare graderingsresultat till en Apps Script-webhook som routar
till ETT av två separata Google Sheets (tennis/NBA) beroende på payloadens "sport"-fält - se
src/sheets_sync/apps_script/Code.gs.

Dubblettskydd: analyzed_matches har UNIQUE(match_id, market, selection) (Fas 2). Ett spel skrivs
till SQLite FÖRE webhook-POST:en - dubblettskyddet gäller då även om webhooken är nere, men det
betyder att ett spel som misslyckas POSTas ändå räknas som "redan skickat" och INTE skickas om
automatiskt (annars riskerar vi ett dubbelt NEW_BET om ett tidigare svar bara gick förlorat på
vägen, inte faktiskt misslyckades hos Sheets). Loggas tydligt så ett sådant fall syns manuellt.
http_post_json gör dock 2 ANROPSFÖRSÖK (samma mönster som net_utils.py:s GET-hjälpare) innan den
ger upp - en enstaka transient nätverksblipp ska inte räcka för att hamna i det läget.

REJECT_*-beslut skrivs ALDRIG till analyzed_matches - den tabellen är för spel som ska graderas
(PENDING -> WON/LOST/VOID via src/grader.py), inte en logg över varje analyserad match.

AUTENTISERING: en delad hemlighet (`WEBHOOK_SHARED_SECRET` i .env) skickas som ETT FÄLT I JSON-
KROPPEN ("secret"), INTE som en HTTP-header. Verifierat (källa: Google Apps Scripts egen
issue-tracker/community - `doPost(e)` exponerar inte godtyckliga request-headers alls, bara
`e.postData.contents`/`e.parameter` - en header skulle därför aldrig nå fram till Apps Script-
sidan). Utan rätt `secret` kan vem som helst med webhook-URL:en annars skriva falska rader i arket.
"""
from __future__ import annotations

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


def send_approved_bet(
    decision: DecisionResult, webhook_url: str, db: DatabaseManager, post: PostFn = http_post_json,
    secret: Optional[str] = None,
) -> str:
    """Returnerar 'SENT', 'DUPLICATE', 'NOT_PASS' eller 'POST_FAILED'. `secret`: se moduldocstring -
    skickas som "secret" i JSON-kroppen, kontrolleras av Apps Script-sidan innan den skriver något."""
    if decision.stealth_status != "PASS":
        return "NOT_PASS"
    inserted = db.insert_analyzed_match(
        match_id=decision.match_id, sport=decision.sport, match_name=decision.match_name,
        market=decision.market, selection=decision.selection, odds=decision.odds,
        no_vig_prob=decision.no_vig_prob, model_prob=decision.model_prob, edge_pct=decision.edge_pct,
        stake_sek=decision.stake_sek, status="PENDING",
    )
    if not inserted:
        return "DUPLICATE"
    payload = {
        "action": "NEW_BET", "secret": secret, "match_id": decision.match_id, "sport": decision.sport,
        "match": decision.match_name, "market": decision.market, "selection": decision.selection,
        "odds": decision.odds, "no_vig_prob": decision.no_vig_prob, "model_prob": decision.model_prob,
        "edge_pct": decision.edge_pct, "stake_sek": decision.stake_sek,
        "key_factors": decision.key_factors, "risk_flags": decision.risk_flags,
    }
    if post(webhook_url, payload) is None:
        log.warning(
            "Spel %s/%s/%s sparades i SQLite men webhook-POST misslyckades - skickas INTE om "
            "automatiskt (dubblettskyddet skulle blockera ett nytt försök). Kontrollera manuellt.",
            decision.match_id, decision.market, decision.selection,
        )
        return "POST_FAILED"
    return "SENT"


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
