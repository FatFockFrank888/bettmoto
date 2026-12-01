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

REJECT_ANOMALY skrivs ALDRIG till analyzed_matches, och inte heller vanliga REJECT_LOW_EDGE - den
tabellen är för spel som ska föreslås/graderas (SUGGESTED -> PENDING -> WON/LOST/VOID), inte en
logg över varje analyserad match. ENDA undantaget (etapp 3, användarens beslut): det BÄSTA
REJECT_LOW_EDGE-utfallet med positiv edge per match och dimension sparas som SKUGGSPEL
(`record_shadow`, status='SHADOW', is_shadow=1) - graderas lokalt, skickas aldrig live.

Högst ETT spel per match och dimension (sida = h2h/spreads, total = totals) - kontrolleras mot
databasen före varje nytt förslag/skuggspel, så att en linje som rör sig mellan två körningar
aldrig ger ett andra spel i samma dimension.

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

from src.agents.bet_selector import dimension_of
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


def _post_succeeded(resp: Optional[dict]) -> bool:
    """None = nätverksfel. Apps Script svarar ALLTID HTTP 200 även när den avvisar anropet
    (t.ex. {"ok": false, "error": "forbidden"} vid fel hemlighet) - ett sådant svar räknades
    tidigare tyst som lyckat. Nu räknas bara ett svar utan ok == False som lyckat."""
    return resp is not None and not (isinstance(resp, dict) and resp.get("ok") is False)


def _dim(sport: str, market: str) -> str:
    """Fotboll: 1X2, handikapp och total hänger ihop - ett spel per match (konsensusmotorn fas C)."""
    return "match" if sport == "soccer" else dimension_of(market)


def suggest_bet(
    decision: DecisionResult, db: DatabaseManager, telegram_token: Optional[str] = None,
    telegram_chat_id: Optional[str] = None, telegram_post: PostFn = http_post_json,
    engine: Optional[str] = None,
) -> str:
    """Returnerar 'SUGGESTED', 'DUPLICATE' eller 'NOT_PASS'. Lagrar ETT PASS-beslut lokalt som
    status='SUGGESTED' (skickas INTE till Sheets än - se moduldocstring) och pushar ett förslag
    via Telegram med "Ta spelet"-knapp, om Telegram är konfigurerat."""
    if decision.stealth_status != "PASS":
        return "NOT_PASS"
    dim = _dim(decision.sport, decision.market)
    existing = db.get_bets_for_match(decision.match_id)
    # Högst ETT riktigt spel per match och dimension (sida/total; fotboll: hela matchen) - även om linjen
    # eller sidan flyttar sig mellan två körningar ska samma match inte ge ett andra förslag i samma dimension.
    if any(not r.get("is_shadow") and _dim(r.get("sport") or decision.sport, r["market"]) == dim for r in existing):
        return "DUPLICATE"
    same = next((r for r in existing if r["market"] == decision.market and r["selection"] == decision.selection), None)
    if same is not None:
        # Exakt samma utfall finns redan som (oavgjort) skuggspel -> samma rad blir ett förslag.
        promoted = db.promote_shadow_to_suggestion(
            match_id=decision.match_id, market=decision.market, selection=decision.selection,
            odds=decision.odds, no_vig_prob=decision.no_vig_prob, model_prob=decision.model_prob,
            edge_pct=decision.edge_pct, stake_sek=decision.stake_sek, key_factors=decision.key_factors,
            risk_flags=decision.risk_flags, bookmaker=decision.bookmaker, min_odds=decision.min_odds,
            p_push=decision.p_push, analysis=decision.analysis,
        )
        if not promoted:
            return "DUPLICATE"
    else:
        inserted = db.insert_analyzed_match(
            match_id=decision.match_id, sport=decision.sport, match_name=decision.match_name,
            market=decision.market, selection=decision.selection, odds=decision.odds,
            no_vig_prob=decision.no_vig_prob, model_prob=decision.model_prob, edge_pct=decision.edge_pct,
            stake_sek=decision.stake_sek, status="SUGGESTED",
            key_factors=decision.key_factors, risk_flags=decision.risk_flags,
            line=decision.line, pick=decision.pick, bookmaker=decision.bookmaker, min_odds=decision.min_odds,
            p_push=decision.p_push, start_time=decision.start_time, analysis=decision.analysis,
        )
        if not inserted:
            return "DUPLICATE"
    if engine:   # märks FÖRE Telegram - annars kan en modells prövning röra raden om något fallerar efteråt
        db.set_engine(decision.match_id, decision.market, decision.selection, engine)
    if telegram_token and telegram_chat_id:
        from src.notifications.telegram_sender import send_suggestion
        row = db.get_match(decision.match_id, decision.market, decision.selection)
        if not send_suggestion(telegram_token, telegram_chat_id, decision, post=telegram_post,
                               row_id=row.get("id") if row else None):
            log.warning("Telegram-förslag misslyckades för %s/%s/%s - spelet finns ändå lokalt "
                       "(SUGGESTED) och syns på sajten, bara utan push.",
                       decision.match_id, decision.market, decision.selection)
    return "SUGGESTED"


SHADOW_NOMINAL_STAKE_SEK: float = 100.0


def record_shadow(decision: DecisionResult, db: DatabaseManager) -> str:
    """Skuggspel (REJECT_LOW_EDGE med positiv edge, se bet_selector). Lagras ENDAST lokalt
    (status='SHADOW', is_shadow=1) - aldrig Telegram, aldrig Sheets. Insatsen är en NOMINELL
    100 SEK (stealth-Kelly ger 0 SEK under edge-golvet) så att skuggspelens resultat kan jämföras
    i samma enhet som minsta riktiga insats. Returnerar 'SHADOW', 'DUPLICATE' eller 'NOT_SHADOW'."""
    if decision.stealth_status != "REJECT_LOW_EDGE" or decision.edge_pct <= 0.0:
        return "NOT_SHADOW"
    dim = dimension_of(decision.market)
    if any(dimension_of(r["market"]) == dim for r in db.get_bets_for_match(decision.match_id)):
        return "DUPLICATE"
    inserted = db.insert_analyzed_match(
        match_id=decision.match_id, sport=decision.sport, match_name=decision.match_name,
        market=decision.market, selection=decision.selection, odds=decision.odds,
        no_vig_prob=decision.no_vig_prob, model_prob=decision.model_prob, edge_pct=decision.edge_pct,
        stake_sek=SHADOW_NOMINAL_STAKE_SEK, status="SHADOW",
        key_factors=decision.key_factors, risk_flags=decision.risk_flags,
        line=decision.line, pick=decision.pick, bookmaker=decision.bookmaker, min_odds=decision.min_odds,
        p_push=decision.p_push, is_shadow=True, start_time=decision.start_time, analysis=decision.analysis,
        shadow_reason=decision.shadow_reason or "low_edge",
    )
    return "SHADOW" if inserted else "DUPLICATE"


def confirm_and_publish(
    match_id: str, market: str, selection: str, sport: str, db: DatabaseManager, webhook_url: str,
    post: PostFn = http_post_json, secret: Optional[str] = None,
) -> str:
    """"Ta spelet" bekräftad (--mode process-taken). SUGGESTED -> PENDING lokalt, sedan FÖRST nu
    skickas NEW_BET till Sheets - med den odds/edge/stake som gällde när förslaget skickades, inte
    omräknat. Returnerar 'PUBLISHED', 'NOT_FOUND' (ingen matchande SUGGESTED-rad - t.ex. redan
    bekräftad, eller ett förfalskat anrop mot ett påhittat match_id/market/selection: INGET spel
    skapas då, se db_manager.confirm_suggested_match), 'EXPIRED' (förslaget fanns men matchen har
    redan startat - oddsen gäller inte längre) eller 'POST_FAILED'."""
    if not db.confirm_suggested_match(match_id, market, selection):
        row = db.get_match(match_id, market, selection)
        # Raden finns och är fortfarande SUGGESTED -> enda skälet är att matchen redan startat.
        if row is not None and row["status"] == "WITHDRAWN":
            return "WITHDRAWN"
        return "EXPIRED" if row is not None and row["status"] == "SUGGESTED" else "NOT_FOUND"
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
        "line": row.get("line"), "bookmaker": row.get("bookmaker"), "min_odds": row.get("min_odds"),
    }
    resp = post(webhook_url, payload)
    if not _post_succeeded(resp):
        log.warning(
            "Spel %s/%s/%s bekräftat lokalt men webhook-POST misslyckades/avvisades (%s) - skickas "
            "INTE om automatiskt (dubblettskyddet skulle blockera ett nytt försök). Kontrollera manuellt.",
            match_id, market, selection, resp,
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
    resp = post(webhook_url, payload)
    # Apps Script svarar {"ok": true, "updated": false} om ingen rad matchade - då är arket ur synk.
    return _post_succeeded(resp) and not (isinstance(resp, dict) and resp.get("updated") is False)
