"""Telegram-push (FAS: interface/overlay, "Ta spelet"-knappen). Ett PASS-beslut skickas som ett
FÖRSLAG (inte ett redan bokfört spel) med en inline-knapp "✅ Ta spelet".

Knapptryck läses av via POLLING (`poll_callback_queries`), INTE Telegrams egen webhook. Verifierat
LIVE 2026-11-30 (inget gissat): Google Apps Scripts doPost(e) svarar ALLTID med en 302-
omdirigering, och Telegrams webhook-leverans följer inte omdirigeringar - ett tryck på knappen
nådde aldrig fram den vägen (bekräftat både mot en gammal OCH en helt färsk, korrekt deployad
Apps Script-URL - `getWebhookInfo` visade "Wrong response from the webhook: 302 Found" båda
gångerna). Sajtens "Ta spelet"-knapp (web/index.html, vanlig `fetch()`) påverkas INTE av detta -
webbläsare följer omdirigeringar transparent, vilket redan var bevisat fungera sedan tidigare.

callback_data (knappens "identitet" när den trycks) kodas som "<sport>:<match_id>|<market>|
<selection>" - Telegram tillåter MAX 64 BYTES här (dokumenterad gräns, inte gissad). Ett för
långt lagnamn/match-id skulle tyst trunkeras av Telegram och bli ett knapptryck ingen rad matchar
- kontrolleras därför explicit innan sändning; om det inte får plats skickas meddelandet ändå,
bara UTAN knapp (aldrig en knapp som skulle kunna peka fel).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.parse import quote
from typing import Optional

from src.agents.decision_engine import DecisionResult
from src.sheets_sync.webhook_sender import PostFn, http_post_json

log = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"
SITE_URL = "https://fatfockfrank888.github.io/bettmoto/"
MAX_CALLBACK_DATA_BYTES = 64


def _take_callback_data(sport: str, match_id: str, market: str, selection: str,
                        row_id: Optional[int] = None) -> Optional[str]:
    data = f"{sport}:{match_id}|{market}|{selection}"
    if len(data.encode("utf-8")) > MAX_CALLBACK_DATA_BYTES and row_id is not None:
        # Player props har långa val ("Jamal Murray över 22.5 poäng") - då pekar knappen på
        # databasradens id i stället ("props:#123"); poll_callback_queries slår upp raden.
        data = f"{sport}:#{int(row_id)}"
    if len(data.encode("utf-8")) > MAX_CALLBACK_DATA_BYTES:
        log.warning("Telegram: callback_data för %s/%s/%s överskrider %d bytes - skickar utan "
                   "'Ta spelet'-knapp (ett knapptryck skulle annars kunna peka på fel rad).",
                   match_id, market, selection, MAX_CALLBACK_DATA_BYTES)
        return None
    return data


MARKET_LABELS: dict[str, str] = {"x12": "1X2 (90 min)", "h2h": "Matchvinnare", "spreads": "Handikapp", "totals": "Totalt",
                                 "prop_pts": "Spelarpoäng", "prop_reb": "Spelarreturer", "prop_ast": "Spelarassist",
                                 "prop_fg3m": "Trepoängare", "prop_pr": "Poäng + returer", "prop_pa": "Poäng + assist",
                                 "prop_ra": "Returer + assist", "prop_pra": "Poäng + returer + assist",
                                 "prop_sog": "Skott på mål", "prop_ppp": "Powerplay-poäng"}
BOOKMAKER_LABELS: dict[str, str] = {"paf": "Paf", "svenskaspel": "Svenska Spel", "atg": "ATG"}


_SRC = {"pinnacle": "Pinnacle", "draftkings": "DraftKings", "smarkets": "Smarkets"}


def format_suggestion_text(decision: DecisionResult) -> str:
    """Förslagets text: marknad, linje (ingår i selection), bolag, odds, "spelbar till", modell- vs
    marknadssannolikhet, edge och insats - allt användaren behöver för att lägga spelet själv."""
    from src.utils.labels import short_selection
    market = MARKET_LABELS.get(decision.market, decision.market)
    bookmaker = BOOKMAKER_LABELS.get(decision.bookmaker or "", decision.bookmaker or "okänt bolag")
    lines = [
        f"🎯 {decision.match_name}",
        f"{market}: {short_selection(decision.market, decision.selection, decision.pick, decision.line, decision.sport)}",
        f"Odds {decision.odds:.2f} hos {bookmaker}"
        + (f"  ·  spelbar till {decision.min_odds:.2f}" if decision.min_odds else ""),
        f"Modell {decision.model_prob * 100:.1f} % vs marknad {decision.no_vig_prob * 100:.1f} %",
        f"Edge {decision.edge_pct:.1f} %  ·  Insats {decision.stake_sek:.0f} kr",
    ]
    if (decision.analysis or {}).get("engine") == "konsensus":
        # Konsensusmotorn: sannolikheten är de skarpa källornas, inte en egen modells.
        src = " · ".join(f"{_SRC.get(k, k)} {v * 100:.1f} %" for k, v in sorted(decision.analysis.get("sources", {}).items()))
        lines[3] = f"Skarp konsensus {decision.model_prob * 100:.1f} % vs Kambi {decision.no_vig_prob * 100:.1f} %"
        lines[4] = f"Värde {decision.edge_pct:.1f} %  ·  Insats {decision.stake_sek:.0f} kr"
        lines.insert(4, f"Källor: {src}")
        a = decision.analysis
        if a.get("strength"):
            names = (("sources", "källor"), ("edge", "värde"), ("move", "rörelse"), ("price", "pris"),
                     ("time", "tid"), ("odds", "odds"))
            parts = a.get("strength_parts") or {}
            lines.insert(6, f"Styrka {a['strength']}/10 · " + " · ".join(f"{n} {parts[k]}" for k, n in names if k in parts))
    if decision.p_push > 0:
        lines.append(f"Push-risk {decision.p_push * 100:.1f} % (heltalslinje)")
    # Direktlänk till sajtens analysflik för rätt sport (underlaget bakom spelet: serier, faktorer, priser)
    lines.append(f"📊 Analys: {SITE_URL}?sport={decision.sport}&m={quote(decision.match_id, safe='')}#analys")
    return "\n".join(lines)


def send_suggestion(
    token: str, chat_id: str, decision: DecisionResult, post: PostFn = http_post_json,
    row_id: Optional[int] = None,
) -> bool:
    """Skickar ett FÖRSLAGET spel (inte bokfört) med "Ta spelet"-knapp om callback_data får plats,
    annars samma meddelande utan knapp. Returnerar True vid lyckad POST till Telegrams API
    (säger inget om huruvida användaren sedan trycker knappen)."""
    text = format_suggestion_text(decision)
    payload: dict = {"chat_id": chat_id, "text": text}
    callback_data = _take_callback_data(decision.sport, decision.match_id, decision.market, decision.selection,
                                        row_id=row_id)
    if callback_data is not None:
        payload["reply_markup"] = {"inline_keyboard": [[{"text": "✅ Ta spelet", "callback_data": callback_data}]]}
    return post(TELEGRAM_API.format(token=token, method="sendMessage"), payload) is not None


def _http_get_json(url: str, timeout: int = 15) -> Optional[dict]:
    import requests
    try:
        resp = requests.get(url, timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except requests.RequestException as exc:
        log.warning("GET mot Telegram misslyckades: %s", exc)
        return None


@dataclass
class TakeRequest:
    sport: str
    match_id: str
    market: str
    selection: str
    callback_query_id: str


def poll_callback_queries(
    token: str, chat_id: str, offset: Optional[int] = None, fetch=_http_get_json,
) -> tuple[list[TakeRequest], Optional[int]]:
    """FAS: 'Ta spelet' via Telegram - POLLING (inte webhook). Google Apps Scripts doPost(e)
    svarar ALLTID med en 302-omdirigering (verifierat live 2026-11-30, inget gissat) - Telegrams
    webhook-leverans följer inte omdirigeringar, så ett knapptryck når aldrig fram den vägen
    (bekräftat: `getWebhookInfo` visade "Wrong response from the webhook: 302 Found" även mot en
    helt ny, korrekt deployad URL). getUpdates kräver inget sådant svar - Telegram levererar
    direkt i JSON-kroppen till OSS, inget mellanled.

    `offset`: Telegrams egen `update_id`-baserade paginering - skickas som `offset+1` i nästa
    anrop (se Telegrams API-dokumentation) så samma knapptryck aldrig bearbetas två gånger.
    Returnerar (lista TakeRequest, NYTT offset att spara - None om inga uppdateringar alls kom).
    Ignorerar tyst: uppdateringar från andra chattar än `chat_id` (skydd mot missbruk - samma
    princip som Code.gs:s TELEGRAM_CHAT_ID-koll), och callback_data som inte går att tolka
    (format "<sport>:<match_id>|<market>|<selection>" - se _take_callback_data)."""
    params = "" if offset is None else f"&offset={offset + 1}"
    data = fetch(f"{TELEGRAM_API.format(token=token, method='getUpdates')}?timeout=0{params}")
    if not isinstance(data, dict) or not data.get("ok"):
        return [], None
    results = data.get("result") or []
    requests_out: list[TakeRequest] = []
    new_offset: Optional[int] = None
    for upd in results:
        if not isinstance(upd, dict):
            continue
        uid = upd.get("update_id")
        if isinstance(uid, int):
            new_offset = uid if new_offset is None else max(new_offset, uid)
        cq = upd.get("callback_query")
        if not isinstance(cq, dict):
            continue
        from_id = str((cq.get("from") or {}).get("id") or "")
        if from_id != str(chat_id):
            log.warning("Telegram: callback_query från okänt chat-id %r - ignoreras.", from_id)
            continue
        raw = str(cq.get("data") or "")
        sep = raw.find(":")
        if sep < 0:
            continue
        rest = raw[sep + 1:]
        # Kort form "<sport>:#<radens id>" (player props) - main.mode_poll_telegram slår upp raden.
        parts = [rest, "", ""] if rest.startswith("#") and rest[1:].isdigit() else rest.split("|")
        if len(parts) != 3:
            continue
        cq_id = cq.get("id")
        if not cq_id:
            continue
        requests_out.append(TakeRequest(sport=raw[:sep], match_id=parts[0], market=parts[1],
                                        selection=parts[2], callback_query_id=str(cq_id)))
    return requests_out, new_offset


def answer_callback_query(token: str, callback_query_id: str, text: str, post: PostFn = http_post_json) -> bool:
    return post(TELEGRAM_API.format(token=token, method="answerCallbackQuery"),
               {"callback_query_id": callback_query_id, "text": text}) is not None


def format_withdrawal_text(row: dict, reason: str) -> str:
    from src.utils.labels import short_selection
    market = MARKET_LABELS.get(row["market"], row["market"])
    sel = short_selection(row["market"], row["selection"], row.get("pick"), row.get("line"), row.get("sport") or "")
    return (f"⚠️ Förslaget dras tillbaka\n🎯 {row['match_name']}\n{market}: {sel} @ {row['odds']:.2f}\n"
            f"Skäl: {reason}\nTa inte spelet. \"Ta spelet\" på det här förslaget avvisas nu.")


def send_text(token: str, chat_id: str, text: str, post: PostFn = http_post_json, silent: bool = False) -> bool:
    """silent=True: meddelandet kommer fram men utan ljud/vibration (Telegrams disable_notification)."""
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if silent:
        payload["disable_notification"] = True
    resp = post(TELEGRAM_API.format(token=token, method="sendMessage"), payload)
    return resp is not None and not (isinstance(resp, dict) and resp.get("ok") is False)


def send_confirmation(
    token: str, chat_id: str, match_name: str, selection: str, stake_sek: float, post: PostFn = http_post_json,
) -> bool:
    """Skickar en enkel bekräftelse efter att --mode process-taken faktiskt publicerat spelet
    till Sheets (se webhook_sender.confirm_and_publish)."""
    text = f"✅ Taget: {match_name}\n{selection} · {stake_sek:.0f} kr - nu bokfört."
    return post(TELEGRAM_API.format(token=token, method="sendMessage"), {"chat_id": chat_id, "text": text}) is not None
